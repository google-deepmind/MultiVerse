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

"""Tests of what `multiverse eval` draws for the state of a call.

The states are the scenes of tools/preview_eval_display.py, a scripted call of
four task settings, and small calls built here. Each is drawn on a recording
console of a fixed size.
"""

import dataclasses
import io
import re
import shlex

from multiverse_cli import commands
from multiverse_cli import views
from multiverse_cli.progress import CallInfo
from multiverse_cli.progress import EvaluationProgress
import pytest

from tools import preview_eval_display as preview

# The Unicode block of the characters that boxes and rules are drawn with.
_BOX_CHARACTERS = re.compile("[\\u2500-\\u257f]")
_SETTINGS = ("ST", "IF", "MT", "MTIF")


def _console(width=110, height=40, **options):
  return views.terminal_console(
      io.StringIO(),
      record=True,
      force_terminal=True,
      width=width,
      height=height,
      **options,
  )


def _drawn(progress, now, *, width=110, height=40, info=None) -> str:
  console = _console(width, height)
  console.print(
      views.progress_view(console, progress, info or preview.call_info(), now)
  )
  return console.export_text()


def _summary(progress, *, width=110, info=None) -> str:
  console = _console(width)
  views.print_summary(console, progress, info or preview.call_info())
  return console.export_text()


def _event(name, **fields):
  return {"v": 1, "event": name, **fields}


def _line_with(text: str, fragment: str) -> str:
  return next(line for line in text.splitlines() if fragment in line)


def _case_rows(text: str) -> list[tuple[str, list[str]]]:
  """The rows of the case tables: the number of a case and its cells."""
  return [
      (number, cells.split())
      for number, cells in re.findall(
          r"^(\d{5})_\S+\s+(.*?)\s*$", text, re.MULTILINE
      )
  ]


def _setting_rows(text: str) -> dict[str, list[str]]:
  """The rows of the summary table, by task setting."""
  return {
      line.split()[0]: line.split()[1:]
      for line in text.splitlines()
      if line.split() and line.split()[0] in _SETTINGS
  }


# While the call is going.


def test_the_image_build_is_one_line_with_the_time_it_has_taken():
  progress, now = preview.scripted_call("build")

  text = _drawn(progress, now)

  assert "sol-validation    gpt_5_6_sol" in text
  assert "MultiVerse v1.1.0 validation, built-in agent" in text
  assert "ST    IF    MT    MTIF" in text
  assert "Building the evaluation image  0:42" in text
  assert "Full output: output/logs/eval_console_" in text
  assert "--full_output prints it here instead" in text
  # Nothing can be stopped and resumed before a run has started.
  assert "Ctrl-C" not in text

  harness = dataclasses.replace(preview.call_info(), harness="openclaw")
  with_harness = _drawn(progress, now, info=harness)
  assert "Building the evaluation and harness images" in with_harness
  assert "validation, openclaw harness" in with_harness
  progress.images_built(now)
  assert "Checking the host dependencies  0:05" in _drawn(progress, now + 5)


def test_a_run_shows_its_progress_its_running_and_its_finished_cases():
  progress, now = preview.scripted_call("progress")

  text = _drawn(progress, now)

  # The settings of the call: one finished, one running, two to come.
  assert "ST 48/100 passed    IF running    MT    MTIF" in text
  assert "37/100  19:07 elapsed, about 33 min left" in text
  assert "16 passed   19 failed   2 skipped   pass rate 45.7%" in text
  running = text[text.index("Running now") : text.index("Finished")]
  assert _case_rows(running) == [
      ("00037", ["verifiers", "2:30"]),
      ("00038", ["agent", "1:50"]),
      ("00039", ["agent", "1:10"]),
      ("00040", ["agent", "0:30"]),
  ]
  # A case is named by the start of its ID.
  assert "00037_f8af0173-7ec5-502…" in running
  finished = text[text.index("Finished") :]
  assert _line_with(finished, "assertion").split() == [
      "case",
      "assertion",
      "DB",
      "state",
      "inspection",
      "rubric",
      "result",
      "time",
  ]
  # The newest case first: one mark for each check, the result and the time.
  assert _case_rows(finished) == [
      ("00036", ["✓", "✓", "✓", "✓", "pass", "1:56"]),
      (
          "00035",
          ["·", "·", "·", "·", "skipped", "(provider_rate_limit)", "1:49"],
      ),
      ("00034", ["✓", "✓", "·", "✗", "fail", "1:42"]),
      ("00033", ["✗", "✓", "✓", "·", "fail", "1:35"]),
      ("00032", ["✓", "✗", "·", "✓", "fail", "2:45"]),
  ]
  assert "Ctrl-C stops the run; the same command resumes it" in text


def test_a_narrow_terminal_gets_short_titles_and_whole_columns():
  progress, now = preview.scripted_call("progress")

  text = _drawn(progress, now, width=80)

  assert max(len(line) for line in text.splitlines()) <= 80
  assert _line_with(text, "assert").split() == [
      "case",
      "assert",
      "DB",
      "inspect",
      "rubric",
      "result",
      "time",
  ]
  finished = text[text.index("Finished") :]
  assert _case_rows(finished)[1] == (
      "00035",
      ["·", "·", "·", "·", "skipped", "1:49"],
  )
  # The path of the log is never cut, so it is on a line of its own.
  assert (
      "Full output: output/logs/eval_console_20261128_101502_114201.log\n"
      "--full_output prints it here instead"
  ) in "\n".join(line.rstrip() for line in text.splitlines())


def test_a_low_terminal_keeps_the_running_cases_before_the_finished_ones():
  progress, now = preview.scripted_call("progress")

  low = _drawn(progress, now, height=24)
  lower = _drawn(progress, now, height=18)

  assert "Running now" in low and "Finished" not in low
  assert len(_case_rows(low)) == 4
  assert len(_case_rows(lower)) == 1
  assert "and 3 more" in lower


def test_a_notice_of_the_runner_is_shown_while_the_run_goes_on():
  progress, now = preview.scripted_call("progress")
  progress.apply(
      _event("notice", level="warning", text="The model endpoint is gone."),
      now,
  )

  assert "The model endpoint is gone." in _drawn(progress, now)


def test_a_signal_is_acknowledged_until_the_runner_has_shut_down():
  progress, now = preview.scripted_call("progress")
  progress.stop_requested()

  text = _drawn(progress, now)

  assert "Stopping. The running cases are shut down first" in text
  assert "Ctrl-C" not in text


def test_a_run_says_so_before_and_without_scheduled_cases():
  progress = EvaluationProgress([("ST", "a-ST")], 0.0)
  progress.start_run(1, 100.0)

  assert "Starting ST: reading the dataset and scheduling the cases  0:07" in (
      _drawn(progress, 107.0)
  )

  progress.apply(
      _event("run_started", eval_name="a-ST", scheduled=0, reused=100), 108.0
  )
  text = " ".join(_drawn(progress, 109.0).split())
  assert (
      "ST: no case to evaluate. The results of 100 cases of earlier runs are"
      " kept, and the summary is written."
  ) in text


def test_colours_follow_no_color():
  progress, now = preview.scripted_call("progress")
  info = preview.call_info()

  def written(environment):
    console = _console(_environ={"TERM": "xterm-256color", **environment})
    console.print(views.progress_view(console, progress, info, now))
    return console.file.getvalue()

  coloured, plain = written({}), written({"NO_COLOR": "1"})

  # Green for the passed cases, and the setting that runs in the accent
  # colour. Without colours the text is the same, and bold and dim still tell
  # the parts apart.
  assert "\x1b[32m16 passed\x1b[0m" in coloured
  assert "\x1b[1;36mIF running\x1b[0m" in coloured
  assert not re.search(r"\x1b\[[0-9;]*3[0-7]m", plain)
  assert "16 passed" in plain
  assert "\x1b[2m" in plain


def test_a_terminal_without_unicode_gets_ascii_marks():
  verdicts = (True, False, None)

  assert [views.check_mark(verdict).plain for verdict in verdicts] == [
      "✓",
      "✗",
      "·",
  ]
  assert [
      views.check_mark(verdict, ascii_only=True).plain for verdict in verdicts
  ] == ["+", "x", "."]


# When the call has ended.


def test_the_summary_has_a_row_for_each_setting_and_says_what_is_left():
  progress, _ = preview.scripted_call("summary")

  text = _summary(progress)

  assert (
      "ST 48/100 passed    IF 16/35 passed, incomplete    MT not started"
      "    MTIF not started"
  ) in text
  assert _line_with(text, "pass rate").split() == [
      "setting",
      "scored",
      "passed",
      "pass",
      "rate",
      "assertion",
      "DB",
      "state",
      "inspection",
      "rubric",
      "skipped",
  ]
  rows = _setting_rows(text[text.index("setting") :])
  assert rows["ST"] == [
      "100/100",
      "48",
      "48.0%",
      "75/100",
      "80/100",
      "23/34",
      "43/50",
      "0",
  ]
  # The cases of this call are all the scored cases of IF, so their pass
  # rate is shown although the setting is not complete.
  assert rows["IF"] == [
      "35/100",
      "16",
      "45.7%",
      "26/35",
      "28/35",
      "9/13",
      "16/18",
      "6",
  ]
  assert rows["MT"] == rows["MTIF"] == ["–"] * 8
  flowed = " ".join(text.split())
  assert "59 scheduled case(s) were not started. Restart the model server" in (
      flowed
  )
  assert "IF: 65 of 100 cases are not scored (6 skipped, 59 not started)." in (
      flowed
  )
  assert "MT, MTIF: not started." in text
  assert views.next_steps(progress, preview.call_info()) == [
      (
          "Evaluate the cases that are not scored; finished cases are reused",
          (
              "multiverse eval --eval_name sol-validation --action_models"
              " gpt_5_6_sol"
          ),
      ),
      (
          "View the results",
          "multiverse view sol-validation-ST sol-validation-IF",
      ),
  ]


def test_the_commands_after_a_call_take_the_name_of_every_run():
  """One function names the results of a call for the commands after it."""
  names = [f"my-model-{setting}" for setting in _SETTINGS]

  view, submit = views.result_commands("my-model", names)
  quoted_view, with_model = views.result_commands(None, ["a b"], True)

  assert view == (
      "multiverse view my-model-ST my-model-IF my-model-MT my-model-MTIF"
  )
  assert submit.startswith(
      "multiverse submit my-model-ST my-model-IF my-model-MT my-model-MTIF"
      " --model_name "
  )
  assert "--action_model" not in submit
  # A name is quoted for the shell, and several action models need a choice.
  assert quoted_view == "multiverse view 'a b'"
  assert with_model.endswith(' --action_model "<action model>"')


def test_four_complete_settings_can_be_viewed_and_submitted():
  progress, _ = preview.scripted_call("summary_complete")
  names = [f"sol-validation-{setting}" for setting in _SETTINGS]

  steps = dict(views.next_steps(progress, preview.call_info()))
  view_line = steps["View the results"]
  submit_line = steps[
      "Submit to the leaderboard, with the quoted fields filled in"
  ]

  assert view_line == "multiverse view " + " ".join(names)
  assert submit_line == (
      "multiverse submit "
      + " ".join(names)
      + ' --model_name "<model name>" --model_developer "<organization>"'
      ' --model_access "<open or closed>" --model_url "<https page of the'
      ' model>" --submitter "<your name>"'
  )
  # Each line is read by the command it names. The evaluations are the
  # arguments of `multiverse view`.
  viewed = commands.view.make_context("view", shlex.split(view_line)[2:])
  assert viewed.params["evaluations"] == tuple(names)
  # The submission names every field that `multiverse submit` requires, and
  # is accepted once the fields are filled in.
  from multiverse.leaderboard import submit

  parser = submit._parser()
  required = {
      action.option_strings[0]
      for action in parser._actions
      if action.required and action.option_strings
  }
  assert required == {
      word for word in submit_line.split() if word.startswith("--")
  }
  filled = shlex.split(submit_line.replace("<open or closed>", "open"))[2:]
  assert parser.parse_args(filled).evaluations == names


@pytest.mark.parametrize("width", [110, 80, 60])
def test_a_command_of_the_summary_is_a_line_that_can_be_copied(width):
  progress, _ = preview.scripted_call("summary_complete")
  info = preview.call_info()

  lines = _summary(progress, width=width).splitlines()

  for _, command in views.next_steps(progress, info):
    # The whole command on one line, with nothing drawn around or inside it,
    # however narrow the terminal is.
    assert "  " + command in lines
    assert not _BOX_CHARACTERS.search(command)


def test_three_settings_are_not_a_submission():
  progress = EvaluationProgress(
      [(setting, f"a-{setting}") for setting in _SETTINGS[:3]], 0.0
  )
  for position in (1, 2, 3):
    progress.start_run(position, 1.0)
    progress.apply(_event("run_started", eval_name=f"a-{position}"), 1.0)
    progress.finish_run(0, False, 2.0)
  progress.finish()

  steps = views.next_steps(progress, preview.call_info())

  assert [description for description, _ in steps] == ["View the results"]


def test_a_runner_that_failed_shows_the_last_lines_of_its_output():
  progress, _ = preview.scripted_call("failure")

  text = _summary(progress)

  assert (
      "ST error    IF 5/12 passed    MT 5/12 passed    MTIF 5/12 passed" in text
  )
  tail = text[text.index("Last lines of the output of ST:") :]
  assert (
      "  multiverse.exceptions.SetupInfrastructureError: the current run"
      " metadata snapshot could not be persisted before evaluation"
  ) in tail.splitlines()
  assert (
      "ST: the run ended with an error (exit status 1). The last lines of its"
      " output are shown above."
  ) in text
  assert "Full output: output/logs/eval_console_" in text
  assert "Evaluate the cases that are not scored" in text


def test_a_narrow_summary_keeps_every_number():
  progress, _ = preview.scripted_call("summary")

  text = _summary(progress, width=80)

  assert _line_with(text, "assert").split() == [
      "setting",
      "scored",
      "passed",
      "rate",
      "assert",
      "DB",
      "inspect",
      "rubric",
      "skipped",
  ]
  table = text[text.index("setting") : text.index("The model endpoint")]
  assert _setting_rows(table)["ST"] == [
      "100/100",
      "48",
      "48.0%",
      "75/100",
      "80/100",
      "23/34",
      "43/50",
      "0",
  ]
  assert "…" not in table


def test_results_of_earlier_runs_leave_the_pass_rate_open():
  progress = EvaluationProgress([("ST", "a-ST")], 0.0)
  progress.start_run(1, 1.0)
  progress.apply(
      _event("run_started", eval_name="a-ST", scheduled=2, reused=8), 1.0
  )
  progress.apply(
      _event("case_finished", sample_id="a", outcome="skipped", checks={}), 2.0
  )
  progress.apply(
      _event(
          "run_finished",
          declared=10,
          scored=9,
          skipped=1,
          failed=0,
          not_started=0,
          models=None,
      ),
      3.0,
  )
  progress.finish_run(1, False, 4.0)
  progress.finish()

  text = _summary(progress)

  assert _line_with(text, "9/10").split() == ["ST", "9/10", *["–"] * 6, "1"]
  assert (
      "ST: 1 of 10 cases are not scored (1 skipped). Its pass rate is shown"
      " when every case is scored, because the run has results of earlier"
      " runs."
  ) in " ".join(text.split())


def test_several_action_models_get_a_row_each():
  info = preview.call_info(action_models=("first", "second"))
  progress = EvaluationProgress([("ST", "a-ST")], 0.0)
  progress.start_run(1, 1.0)
  progress.apply(
      _event(
          "run_started",
          eval_name="a-ST",
          action_models=["first", "second"],
          scheduled=4,
          reused=0,
          workers=2,
      ),
      1.0,
  )
  checks = {"final_assertion": True, "db_state": True}
  for model, sample, passed in (
      ("first", "00001_a", True),
      ("second", "00001_a", False),
      ("first", "00002_b", True),
  ):
    progress.apply(
        _event(
            "case_finished",
            sample_id=sample,
            action_model=model,
            outcome="scored",
            passed=passed,
            checks=checks,
            seconds=5,
        ),
        2.0,
    )
  progress.apply(
      _event("case_started", sample_id="00002_b", action_model="second"), 3.0
  )

  live = _drawn(progress, 10.0, info=info)

  assert "first, second" in live
  assert "first 2/2   second 0/1" in live
  assert re.search(r"00002_b\s+second\s+agent\s+0:07", live)
  assert re.search(r"00001_a\s+second\s+✓\s+✓\s+·\s+·\s+fail", live)

  progress.finish_run(130, True, 11.0)
  progress.finish()
  text = _summary(progress, info=info)

  rows = [line.split() for line in text.splitlines() if line.startswith("ST ")]
  assert [row[:5] for row in rows] == [
      ["ST", "first", "2", "2", "100.0%"],
      ["ST", "second", "1", "0", "0.0%"],
  ]
  assert "ST: interrupted after 3 of 4 cases." in text


def test_an_input_dataset_is_one_run_without_setting_names():
  info = CallInfo(
      eval_name="my-run",
      action_models=("model",),
      dataset="dataset /data/tasks.parquet",
      harness=None,
      log_path="output/logs/eval_console.log",
      command="multiverse eval --eval_name my-run --input /data/tasks.parquet",
  )
  progress = EvaluationProgress([(None, "my-run")], 0.0)
  progress.start_run(1, 1.0)
  progress.apply(_event("run_started", eval_name="my-run", scheduled=2), 1.0)

  header = _drawn(progress, 2.0, info=info).split("╰")[0]

  assert "dataset /data/tasks.parquet, built-in agent" in header
  assert "running" not in header

  progress.finish_run(0, False, 3.0)
  progress.finish()
  text = _summary(progress, info=info)
  assert _line_with(text, "scored").split()[0] == "run"
  assert "  multiverse view my-run" in text.splitlines()
  assert "multiverse submit" not in text


def test_a_failed_setup_shows_the_last_output_and_an_interrupt_does_not():
  progress, _ = preview.scripted_call("build")
  info = preview.call_info()
  lines = ["Step 4/9 : RUN uv sync", "Error building Docker image: exit 1"]

  failed, interrupted = _console(), _console()
  views.print_setup_failure(failed, progress, info, lines, False)
  views.print_setup_failure(interrupted, progress, info, lines, True)
  progress.images_built(50.0)
  host = _console()
  views.print_setup_failure(host, progress, info, ["uv: not found"], False)

  text = failed.export_text()
  assert "The evaluation did not start: the image build failed." in text
  assert "  Error building Docker image: exit 1" in text.splitlines()
  assert "Full output: output/logs/eval_console_" in text
  assert "Interrupted during the image build." in interrupted.export_text()
  assert "Docker" not in interrupted.export_text()
  assert "the check of the host dependencies failed" in host.export_text()
