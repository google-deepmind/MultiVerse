# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests of `multiverse eval --max_retries`.

A run that ended with cases that are not scored is started again, until
every case is scored or the retries are used up. The command reads how a run
ended from the events of its runner; the runner here is a stand-in that
writes such events and returns an exit status.
"""

import io
import json
import os
import signal

from multiverse_cli import display
from multiverse_cli import runtime
from multiverse_cli import views
from multiverse_cli.progress import CallInfo
from multiverse_cli.progress import EvaluationProgress
import pytest

from tests.unittests.cli.test_eval_display import _eval_in_a_terminal
from tests.unittests.cli.test_eval_display import _invoke_eval
from tests.unittests.cli.test_eval_display import _last_frame


def _event(name, **fields):
  return {"v": 1, "event": name, **fields}


def _started(scheduled, name="name/ST"):
  return _event(
      "run_started",
      eval_name=name,
      action_models=["some_model"],
      scheduled=scheduled,
      reused=0,
      workers=1,
  )


def _finished(declared, scored, skipped=0, failed=0):
  return _event(
      "run_finished",
      declared=declared,
      scored=scored,
      skipped=skipped,
      failed=failed,
      not_started=0,
      models=None,
  )


def _incomplete(declared=3, scored=2, scheduled=3, name="name/ST"):
  """A start that ends with `declared - scored` skipped cases."""
  return 1, [
      _started(scheduled, name),
      _finished(declared, scored, skipped=declared - scored),
  ]


def _complete(declared=3, scheduled=1, name="name/ST"):
  return 0, [_started(scheduled, name), _finished(declared, declared)]


def _runner(starts):
  """Stands in for the runner process: each start reports and then ends.

  Args:
    starts: For each start in turn, the exit status and the events it writes
      to the progress pipe.
  """
  remaining = iter(starts)

  def run(command, *, env, runtime_build_attestation=None, progress_fd=None):
    del command, env, runtime_build_attestation
    return_code, events = next(remaining)
    for event in events:
      os.write(progress_fd, (json.dumps(event) + "\n").encode())
    return return_code, None

  return run


def _eval(arguments, starts):
  result, run, _ = _invoke_eval(
      ["--eval_name", "name", "--settings", "ST", *arguments], _runner(starts)
  )
  return result, [call.args[0] for call in run.call_args_list]


# The state of a call.


def test_a_run_that_is_started_again_is_a_retry_with_its_own_counts():
  progress = EvaluationProgress([("ST", "name/ST")], 0.0, max_retries=4)
  progress.start_run(1, 1.0)
  for event in _incomplete()[1]:
    progress.apply(event, 2.0)
  progress.finish_run(1, False, 3.0)
  first = progress.runs[0]
  assert (first.retry, first.status) == (0, "incomplete")
  assert first.retry_evaluates_cases

  progress.start_run(1, 4.0)

  again = progress.runs[0]
  assert again is progress.current and again is not first
  assert (again.retry, again.max_retries) == (1, 4)
  assert (again.setting, again.name, again.status) == (
      "ST",
      "name/ST",
      "running",
  )
  # What the first start reported is not carried over.
  assert again.totals is None and again.scheduled is None
  assert again.started_at == 4.0


@pytest.mark.parametrize(
    "return_code, events, evaluates",
    [
        # Cases without a score, and the runner evaluated cases this time.
        (*_incomplete(), True),
        # Every case is scored.
        (*_complete(), False),
        # The runner found only cases it does not evaluate again.
        (*_incomplete(scheduled=0), False),
        # The runner ended with an error of another kind, before any count.
        (1, [], False),
    ],
)
def test_a_retry_has_cases_only_after_an_incomplete_run_that_evaluated_some(
    return_code, events, evaluates
):
  progress = EvaluationProgress([("ST", "name/ST")], 0.0)
  progress.start_run(1, 1.0)
  for event in events:
    progress.apply(event, 2.0)
  progress.finish_run(return_code, False, 3.0)

  assert progress.runs[0].retry_evaluates_cases is evaluates


# The plain output.


def test_the_plain_output_reads_the_events_of_its_runner():
  shown = display.PlainOutput(
      [("ST", "hf://dataset", "name/ST")], max_retries=2
  )
  with shown:
    descriptor = shown.run_started(1)
    for event in _incomplete()[1]:
      os.write(descriptor, (json.dumps(event) + "\n").encode())
    shown.run_finished(1, None)

    run = shown.progress.runs[0]
    assert run.status == "incomplete"
    assert run.totals["declared"] - run.totals["scored"] == 1
    assert run.max_retries == 2
    # The pipe of a run is closed when the run has ended.
    with pytest.raises(OSError):
      os.fstat(descriptor)
  assert shown.progress.phase == "done"


def _signal_wakeup_descriptor() -> int:
  current = signal.set_wakeup_fd(-1)
  signal.set_wakeup_fd(current)
  return current


def test_the_plain_output_leaves_the_signal_handling_as_it_found_it():
  # The pipe of a run listens for signals through the wakeup descriptor of
  # the process, and gives it back when the run has ended.
  before = _signal_wakeup_descriptor()
  shown = display.PlainOutput([("ST", "hf://dataset", "name/ST")])

  with shown:
    shown.run_started(1)
    assert _signal_wakeup_descriptor() != before
    shown.run_finished(0, None)
    assert _signal_wakeup_descriptor() == before


def test_the_plain_output_of_a_call_without_a_run_stays_in_its_phase():
  shown = display.PlainOutput([("ST", "hf://dataset", "name/ST")])

  with shown:
    pass

  assert shown.progress.phase == "images"
  assert shown.progress.runs[0].status == "pending"


# What the terminal shows.


def _console():
  return views.terminal_console(
      io.StringIO(), record=True, force_terminal=True, width=110, height=40
  )


def _info():
  return CallInfo(
      eval_name="name",
      action_model="some_model",
      dataset="MultiVerse v1.1.0 validation",
      harness=None,
      log_path="output/logs/eval_console.log",
      command="multiverse eval --eval_name name --max_retries 4",
  )


def _retried_call(last_start):
  """A call whose run was incomplete once and then started again."""
  progress = EvaluationProgress([("ST", "name/ST")], 0.0, max_retries=4)
  progress.start_run(1, 1.0)
  for event in _incomplete()[1]:
    progress.apply(event, 2.0)
  progress.finish_run(1, False, 3.0)
  progress.start_run(1, 4.0)
  for event in last_start:
    progress.apply(event, 5.0)
  return progress


def test_the_display_names_the_retry_that_is_running():
  progress = _retried_call([_started(1)])
  console = _console()

  console.print(views.progress_view(console, progress, _info(), 6.0))

  assert "ST, retry 1 of 4" in console.export_text()


def test_a_first_start_is_not_called_a_retry():
  progress = EvaluationProgress([("ST", "name/ST")], 0.0, max_retries=4)
  progress.start_run(1, 1.0)
  progress.apply(_started(3), 2.0)
  console = _console()

  console.print(views.progress_view(console, progress, _info(), 3.0))

  assert "retry" not in console.export_text()


def test_the_summary_says_after_how_many_retries_cases_are_not_scored():
  progress = _retried_call(_incomplete(scheduled=1)[1])
  progress.finish_run(1, False, 6.0)
  progress.finish()
  console = _console()

  views.print_summary(console, progress, _info())

  text = " ".join(console.export_text().split())
  assert "ST: 1 of 3 cases are not scored (1 skipped) after 1 retry." in text


# The command.


def test_without_the_option_an_incomplete_run_is_not_started_again():
  result, commands = _eval([], [_incomplete()])

  assert result.exit_code == 1
  assert len(commands) == 1


def test_an_incomplete_run_is_started_again_until_every_case_is_scored():
  result, commands = _eval(
      ["--max_retries", "5"], [_incomplete(), _incomplete(), _complete()]
  )

  assert result.exit_code == 0, result.output
  # Two retries, although five were allowed: the third start scored the rest.
  assert len(commands) == 3
  assert commands[0] == commands[1] == commands[2]
  assert "### ST: 1 of 3 cases are not scored. Retry 1 of 5. ###" in (
      result.output
  )
  assert "Retry 2 of 5." in result.output
  assert "Retry 3 of 5." not in result.output


def test_the_retries_end_at_the_limit_with_the_status_of_an_incomplete_run():
  result, commands = _eval(
      ["--max_retries", "2"], [_incomplete(), _incomplete(), _incomplete()]
  )

  assert result.exit_code == 1
  assert len(commands) == 3


def test_each_task_setting_has_its_own_retries():
  result, run, _ = _invoke_eval(
      ["--eval_name", "name", "--settings", "ST", "MT", "--max_retries", "1"],
      _runner([
          _incomplete(),
          _incomplete(),
          _incomplete(name="name/MT"),
          _complete(name="name/MT"),
      ]),
  )

  # ST is still incomplete after its one retry; MT is complete after its own.
  assert result.exit_code == 1
  names = [
      call.args[0][call.args[0].index("--eval_name") + 1]
      for call in run.call_args_list
  ]
  assert names == ["name/ST", "name/ST", "name/MT", "name/MT"]


@pytest.mark.parametrize(
    "start",
    [
        # Nothing was evaluated this time, so nothing would be the next time.
        _incomplete(scheduled=0),
        # An error of another kind: the runner reported no counts.
        (1, []),
    ],
)
def test_a_run_that_a_retry_cannot_help_is_not_started_again(start):
  result, commands = _eval(["--max_retries", "5"], [start])

  assert result.exit_code == 1
  assert len(commands) == 1


def test_an_endpoint_that_stopped_answering_ends_the_call_without_a_retry():
  result, commands = _eval(["--max_retries", "5"], [(74, _incomplete()[1])])

  assert result.exit_code == 74
  assert len(commands) == 1


def test_only_the_first_start_deletes_results_with_force():
  result, commands = _eval(
      ["--force", "--max_retries", "3"], [_incomplete(), _complete()]
  )

  assert result.exit_code == 0, result.output
  assert "--force" in commands[0]
  # A retry with --force would delete what the first start scored.
  assert "--force" not in commands[1]
  assert [part for part in commands[0] if part != "--force"] == commands[1]


def test_a_retry_continues_the_name_that_the_command_generated():
  # Without --eval_name the command names the evaluation once, after the
  # date among other things, and every retry runs under that name.
  generated = runtime.generated_eval_name("some_model", "llm_agent")
  result, run, _ = _invoke_eval(
      ["--settings", "ST", "--max_retries", "1"],
      _runner([
          _incomplete(name=f"{generated}/ST"),
          _complete(name=f"{generated}/ST"),
      ]),
  )

  assert result.exit_code == 0, result.output
  first, second = (call.args[0] for call in run.call_args_list)
  assert first[first.index("--eval_name") + 1] == f"{generated}/ST"
  assert second[second.index("--eval_name") + 1] == f"{generated}/ST"


def test_retries_are_not_combined_with_force_score():
  result, commands = _eval(["--force_score", "--max_retries", "2"], [])

  assert result.exit_code == 2
  assert "--force_score evaluates no case" in result.output
  assert not commands


def test_the_help_says_what_a_retry_is():
  result, _ = _eval(["--help"], [])

  text = " ".join(result.output.split())
  assert "--max_retries INTEGER RANGE" in text
  assert "A retry is the same command run again: scored cases are reused." in (
      text
  )


# `multiverse eval` on a pseudo-terminal, with its real display.


def test_eval_in_a_terminal_retries_the_setting_that_is_incomplete(tmp_path):
  # In this scripted call ST and MTIF are complete, IF always ends with one
  # skipped case, and the runner of MT ends with an error of its own.
  exit_code, _, text, log = _eval_in_a_terminal(
      tmp_path, "mixed", "--max_retries", "2"
  )

  assert exit_code == 1, text
  logged = log.splitlines()
  # IF is started three times, and every other setting once.
  assert [
      logged.count(f"RUNNER OUTPUT OF {s}") for s in ("ST", "IF", "MTIF")
  ] == [
      1,
      3,
      1,
  ]
  assert logged.count("RUNNER CRASH LINE") == 1
  assert [line for line in logged if "Retry" in line] == [
      "### IF: 1 of 3 cases are not scored. Retry 1 of 2. ###",
      "### IF: 1 of 3 cases are not scored. Retry 2 of 2. ###",
  ]
  # The display names the retry while it runs, and the summary counts them.
  assert "IF, retry 2 of 2" in text
  summary = _last_frame(text)
  assert "IF: 1 of 3 cases are not scored (1 skipped) after 2 retries." in (
      summary
  )
  assert "IF 1/2 passed, incomplete" in summary
