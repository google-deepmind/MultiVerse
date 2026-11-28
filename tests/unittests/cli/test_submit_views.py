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

"""Tests of what `multiverse submit` draws, and of the events it draws from.

The events are those the command reports on a pipe when it checks four
evaluation folders without sending anything. A test changes a copy of them
for the case it draws, on a recording console of a fixed size.
"""

import contextlib
import copy
import io
import json
import os
import re

from multiverse_cli import progress
from multiverse_cli import views
import pytest
from rich.console import Group

from multiverse.leaderboard import run_folders
from multiverse.leaderboard import submission_format as fmt
from multiverse.leaderboard import submit
from multiverse.utils import progress_pipe
from tests.unittests.multiverse.leaderboard import builders

_ENTRY_OPTIONS = [
    "--model_name",
    builders.MODEL_NAME,
    "--model_developer",
    "Trial Lab",
    "--model_access",
    "open",
    "--model_url",
    builders.MODEL_URL,
    "--submitter",
    "Trial Lab",
]
_CHANGED_PATHS = ["multiverse/model_registry/configs/trial-model.json"]
_PULL_REQUEST = "https://github.com/multiverse-benchmark/example/pull/7"
# An address for the two activities of the display that name one. The command
# no longer reports them: the trajectory archive goes into the pull request.
_ARCHIVE_URL = "https://example.org/trial_model-bare/trajectories.tar.gz"
# The Unicode block of the characters that boxes and rules are drawn with.
_BOX_CHARACTERS = re.compile("[\\u2500-\\u257f]")
# The settings the cases of one real evaluation recorded: most of them, two
# that ran with a larger context window, and one whose invocation recorded
# the version of the server as well.
_MOST = {
    "name": "trial-model-001",
    "provider": "vllm",
    "context_window": 262144,
    "max_tokens": 32768,
    "supports_sampling": True,
    "vllm_profile": "local",
}
_SETTINGS_GROUPS = [
    {"tasks": 397, "settings": _MOST},
    {
        "tasks": 2,
        "settings": {
            **{key: _MOST[key] for key in _MOST if key != "vllm_profile"},
            "context_window": 1048576,
            "tool_call_parser": "trial",
        },
    },
    {"tasks": 1, "settings": {**_MOST, "vllm_version": "0.34.1"}},
]


def _report(arguments):
  """Runs the command here with a progress pipe.

  Returns its exit status, what it printed and the events it reported.
  """
  read_fd, write_fd = os.pipe()
  printed = io.StringIO()
  with pytest.MonkeyPatch.context() as patched:
    patched.setenv(progress_pipe.PROGRESS_FD_ENV, str(write_fd))
    patched.setattr(
        run_folders, "changed_paths", lambda *_: list(_CHANGED_PATHS)
    )
    with contextlib.redirect_stdout(printed):
      status = submit.main(arguments)
  os.close(write_fd)
  with os.fdopen(read_fd, encoding="ascii") as pipe:
    events = [json.loads(line) for line in pipe]
  return status, printed.getvalue(), events


@pytest.fixture(scope="module", name="folders")
def _folders(tmp_path_factory):
  """Four finished evaluations of all 400 tasks. Tests must not change them."""
  return builders.write_evaluations(tmp_path_factory.mktemp("evaluations"))


@pytest.fixture(scope="module", name="dry_run")
def _dry_run(folders, tmp_path_factory):
  """A call that checks the four evaluations and sends nothing."""
  output = tmp_path_factory.mktemp("submission")
  status, printed, events = _report(
      [*folders, *_ENTRY_OPTIONS, "--output", str(output)]
  )
  return {
      "status": status,
      "printed": printed,
      "events": events,
      "output": output,
  }


@pytest.fixture(name="checked")
def _checked(dry_run):
  """The event of a submission that passed its checks, free to change."""
  return copy.deepcopy(dry_run["events"][-1])


def _state(*events) -> progress.SubmissionProgress:
  state = progress.SubmissionProgress(0.0)
  for event in events:
    state.apply(event)
  return state


def _event(name, **fields):
  return {"v": 1, "event": name, **fields}


def _console(width=110, file=None):
  return views.terminal_console(
      file or io.StringIO(),
      record=True,
      force_terminal=True,
      width=width,
      height=40,
  )


def _drawn(*events, width=110, file=None) -> str:
  console = _console(width, file)
  views.print_submission(console, _state(*events))
  return console.export_text()


def _sentences(text: str) -> str:
  """The text of a drawing without its frames and its line breaks."""
  return " ".join(_BOX_CHARACTERS.sub(" ", text).split())


def _line_with(text: str, fragment: str) -> str:
  return next(line for line in text.splitlines() if fragment in line)


# What the command reports.


def test_a_call_that_sends_nothing_reports_what_it_prints(dry_run):
  events, output = dry_run["events"], dry_run["output"]
  archive = output / f"{builders.ENTRY_ID}.trajectories.tar.gz"

  assert dry_run["status"] == 0
  assert {event["v"] for event in events} == {progress.EVENT_VERSION}
  # Every line of the reading is reported as it is printed.
  reading = [
      event["text"] for event in events if event.get("activity") == "reading"
  ]
  assert len(reading) == 16
  assert [f"  {text}" for text in reading] == [
      line for line in dry_run["printed"].splitlines() if ": read " in line
  ]
  assert [event["event"] for event in events[16:]] == [
      "submission_activity",
      "submission_checked",
  ]
  assert events[16]["activity"] == "writing"
  assert events[17] == {
      "v": 1,
      "event": "submission_checked",
      "evaluations": 4,
      "publish": False,
      "release": "v1.1.0",
      "split": "validation",
      "entry_id": builders.ENTRY_ID,
      "model": {
          "id": "trial_model",
          "name": builders.MODEL_NAME,
          "developer": "Trial Lab",
          "access": "open",
          "url": builders.MODEL_URL,
      },
      "harness": None,
      "submitter": "Trial Lab",
      "summary": {
          "Average": {"passed": 400, "scored": 400},
          **{
              setting: {"passed": 100, "scored": 100}
              for setting in fmt.SETTINGS
          },
      },
      "warnings": {},
      "notes": [],
      "left_out": [],
      "changed_paths": _CHANGED_PATHS,
      "model_settings": [{"tasks": 400, "settings": builders.MODEL_SETTINGS}],
      "developer_instruction_placement": "system",
      "attempts": {"rerun_after_score": 0, "retried_after_skip": 0},
      "model_call_timeout_seconds": [240],
      "default_model_call_timeout_seconds": 240,
      "score_file": str(output / f"{builders.ENTRY_ID}.json"),
      "archive": str(archive),
      "archive_bytes": archive.stat().st_size,
  }
  # The settings are reported in the order the command prints them.
  assert list(events[17]["model_settings"][0]["settings"]) == [
      field
      for field in fmt.MODEL_SETTING_FIELDS
      if field in builders.MODEL_SETTINGS
  ]


def test_evaluations_that_cannot_be_submitted_report_the_printed_reasons(
    folders, tmp_path
):
  status, printed, events = _report(
      [folders[0], *_ENTRY_OPTIONS, "--output", str(tmp_path / "submission")]
  )

  reason = (
      "no evaluation of IF, MT, MTIF: a submission needs one finished"
      " evaluation of each of ST, IF, MT, MTIF"
  )
  assert status == 1
  assert f"  - {reason}" in printed.splitlines()
  assert events[-1] == _event(
      "submission_refused", stage="evaluations", reasons=[reason], notes=[]
  )
  assert not (tmp_path / "submission").exists()


def test_without_a_pipe_nothing_is_reported(folders, tmp_path, monkeypatch):
  def unexpected(*arguments, **options):
    raise AssertionError("an event was built or written")

  monkeypatch.delenv(progress_pipe.PROGRESS_FD_ENV, raising=False)
  monkeypatch.setattr(run_folders, "changed_paths", lambda *_: [])
  monkeypatch.setattr(submit, "run_warnings", unexpected)
  monkeypatch.setattr(os, "write", unexpected)
  printed = io.StringIO()

  with contextlib.redirect_stdout(printed):
    status = submit.main(
        [*folders, *_ENTRY_OPTIONS, "--output", str(tmp_path / "submission")]
    )

  assert status == 0
  assert f"All checks passed for {builders.ENTRY_ID}." in printed.getvalue()


# The reasons for the warning mark of an entry.


def _document(**run):
  document, _ = builders.submission()
  document["run"].update(run)
  return document


def test_a_run_under_the_defaults_gets_no_warning_mark():
  assert submit.run_warnings(_document()) == {}
  # A longer limit on one model request is no reason for the mark.
  assert (
      submit.run_warnings(_document(model_call_timeout_seconds=[240, 900]))
      == {}
  )


def test_tasks_run_again_after_a_scored_result_are_a_reason():
  document = _document()
  first, second, third = sorted(document["tasks"])[:3]
  document["tasks"][first]["attempts"] = {"scored": 2, "skipped": 0}
  # A task that was retried after an infrastructure failure is none.
  document["tasks"][third]["attempts"] = {"scored": 1, "skipped": 4}

  assert submit.run_warnings(document) == {
      "rerun_after_score": "1 task was run again after a scored result."
  }
  document["tasks"][second]["attempts"] = {"scored": 3, "skipped": 1}
  assert submit.run_warnings(document) == {
      "rerun_after_score": "2 tasks were run again after a scored result."
  }


def test_developer_instructions_outside_the_system_message_are_a_reason():
  assert submit.run_warnings(
      _document(developer_instruction_placement="user")
  ) == {
      "developer_instruction_placement": (
          "The tasks ran under a different setting than the default.\n"
          "Developer instructions: in the user message (default: the system"
          " message)"
      )
  }


def test_tasks_under_other_model_settings_are_a_reason():
  document = _document(action_model_behavior=_SETTINGS_GROUPS)
  only_more = _document(
      action_model_behavior=[_SETTINGS_GROUPS[0], _SETTINGS_GROUPS[2]]
  )

  # The two tasks with the larger context window ran under other settings.
  # The task whose record only states one setting more did not.
  assert submit.run_warnings(document) == {
      "action_model_behavior": (
          "2 tasks ran under different model settings than the other 398."
      )
  }
  assert submit.run_warnings(only_more) == {}


def test_every_reason_is_given_in_the_order_the_entry_lists_them():
  document = _document(
      developer_instruction_placement="user",
      action_model_behavior=[
          {"tasks": 399, "settings": _MOST},
          {"tasks": 1, "settings": {**_MOST, "max_tokens": 8192}},
      ],
  )
  document["tasks"][sorted(document["tasks"])[0]]["attempts"]["scored"] = 2

  assert list(submit.run_warnings(document)) == [
      "rerun_after_score",
      "developer_instruction_placement",
      "action_model_behavior",
  ]
  assert submit.run_warnings(document)["action_model_behavior"] == (
      "1 task ran under different model settings than the other 399."
  )


# While the command goes on.


def _progress_line(state, now=83.0, width=110) -> str:
  """The line as the display draws it: on its own, not joined to other text."""
  console = _console(width)
  console.print(Group(views.submission_view(console, state, now)))
  return console.export_text().rstrip("\n")


def test_one_line_says_what_the_command_is_doing():
  line = _progress_line

  assert line(_state()) == "⠋ Reading the evaluations  1:23"
  reading = _event(
      "submission_activity",
      activity="reading",
      text="trial/ST: read 25 of 100 cases",
  )
  assert line(_state(reading)) == (
      "⠋ Reading the evaluations  trial/ST: read 25 of 100 cases  1:23"
  )
  # The line of a later evaluation replaces the one before it.
  later = {**reading, "text": "trial/IF: read 50 of 100 cases"}
  assert line(_state(reading, later)) == (
      "⠋ Reading the evaluations  trial/IF: read 50 of 100 cases  1:23"
  )
  assert line(
      _state(reading, _event("submission_activity", activity="writing"))
  ) == (
      "⠋ Writing the score file and the trajectory archive, and checking them"
      "  1:23"
  )
  for activity, said in (
      (
          {"activity": "uploading", "repository": "trial-lab/trajectories"},
          "Uploading the trajectory archive to trial-lab/trajectories",
      ),
      (
          {"activity": "checking_archive", "url": _ARCHIVE_URL},
          f"Checking the trajectory archive at {_ARCHIVE_URL}",
      ),
      (
          {"activity": "opening_pull_request", "repository": "owner/board"},
          "Opening the pull request on owner/board",
      ),
  ):
    state = _state(_event("submission_activity", **activity))
    assert line(state) == f"⠋ {said}  1:23"


def test_the_line_is_cut_and_never_wrapped_in_a_narrow_terminal():
  state = _state(
      _event(
          "submission_activity",
          activity="reading",
          text="a-long-evaluation-name/MTIF: read 75 of 100 cases",
      )
  )

  line = _progress_line(state, width=40)

  assert line == "⠋ Reading the evaluations  a-long-evalu…"


# When the command has ended.


def test_a_submission_that_passed_shows_everything_the_command_prints(
    dry_run, checked
):
  text = _drawn(checked, width=150)
  lines = text.splitlines()
  printed = dry_run["printed"].splitlines()

  # The checks, each with its mark.
  checks = text[text.index("╭─ Checks") : text.index("╭─ Entry")]
  assert [line.split()[1] for line in checks.splitlines()[1:-1]] == (
      ["✓"] * 7 + ["·"] * 2
  )
  assert (
      "✓ The 4 evaluations hold a scored result for each of the 400"
      " validation tasks of v1.1.0."
  ) in checks
  assert "Developer instructions were placed in the system message." in printed
  assert "· Developer instructions were placed in the system message." in checks
  assert (
      "· No task was run again after a scored result. Tasks retried after an"
      " infrastructure failure: 0. The newest result of a task is the one"
      " submitted."
  ) in _sentences(checks)
  # The entry: no warning mark, and the scores of the plain output.
  entry = text[text.index("╭─ Entry as the board will show it") :]
  entry = entry[: entry.index("╰")]
  assert "│ Trial Model   Trial Lab · open · built-in agent" in entry
  assert "│ Submitted by Trial Lab" in entry
  assert "⚠" not in text
  assert _line_with(entry, "Average").split()[1:-1] == [
      "Average",
      *fmt.SETTINGS,
  ]
  # Each row of numbers says what it holds, as the plain output does.
  assert _line_with(entry, "100.0%").split()[1:-1] == [
      "Success",
      "rate",
      *["100.0%"] * 5,
  ]
  assert _line_with(entry, "400/400").split()[1:-1] == [
      *"Passed of scored tasks".split(),
      "400/400",
      *["100/100"] * 4,
  ]
  assert "Success rate (passed of scored tasks):" in printed
  assert "  Average  100.0%  (400 of 400)" in printed
  # The settings of the action model, every one the plain output prints.
  assert "Settings of the action model, as the cases recorded them" in lines
  assert "  400 tasks" in lines
  settings = [line for line in printed if line.startswith("    ")]
  assert len(settings) == len(builders.MODEL_SETTINGS)
  for setting in settings:
    field, value = setting.strip().split(": ")
    assert _line_with(text, f"    {field} ").split() == [field, value]
  # The paths, the files and the next step are lines of the plain output.
  for line in (
      "Paths in which the code of the run differs from the public code",
      f"  {_CHANGED_PATHS[0]}",
      f"All checks passed for {builders.ENTRY_ID}.",
      f"  Score file:          {checked['score_file']}",
      f"  Trajectory archive:  {checked['archive']} (0.0 MB)",
  ):
    assert line in lines
    assert line.rstrip(":") in [
        printed_line.rstrip(":") for printed_line in printed
    ]
  next_step = (
      "Nothing was sent. To submit, run the same command with --publish."
  )
  assert next_step in printed
  assert _sentences(text).endswith(next_step)


@pytest.mark.parametrize("width", [150, 80, 50])
def test_a_path_is_a_line_that_can_be_copied(checked, width):
  lines = _drawn(checked, width=width).splitlines()

  # Each on one line, with nothing drawn around it, however narrow the
  # terminal is.
  for path in (
      f"  {_CHANGED_PATHS[0]}",
      f"  Score file:          {checked['score_file']}",
      f"  Trajectory archive:  {checked['archive']} (0.0 MB)",
  ):
    assert path in lines


def test_a_narrow_terminal_keeps_every_check_inside_its_frame(checked):
  text = _drawn(checked, width=60)

  checks = text[text.index("╭─ Checks") : text.index("╭─ Entry")].splitlines()
  assert {len(line) for line in checks} == {60}
  assert all(
      line.startswith("│ ") and line.endswith(" │") for line in checks[1:-1]
  )
  # A line that is wrapped goes on under its text, not under its mark.
  assert "│ ✓ The 4 evaluations hold a scored result for each of the" in text
  assert "│   400 validation tasks of v1.1.0." in text


@pytest.mark.parametrize("width", [80, 60, 50])
def test_a_narrow_terminal_keeps_every_number_of_the_entry(checked, width):
  checked["summary"]["Average"] = {"passed": 183, "scored": 400}

  text = _drawn(checked, width=width)

  entry = text[text.index("╭─ Entry as the board will show it") :]
  entry = entry[: entry.index("╰")]
  # The names of the rows give way; a number is never cut.
  assert _line_with(entry, "45.8%").split()[-6:-1] == [
      "45.8%",
      *["100.0%"] * 4,
  ]
  assert _line_with(entry, "183/400").split()[-6:-1] == [
      "183/400",
      *["100/100"] * 4,
  ]


def test_the_facts_off_their_default_are_lines_of_the_checks(checked):
  checked["model_call_timeout_seconds"] = [240, 900]
  checked["attempts"]["retried_after_skip"] = 3
  checked["left_out"] = [["message of type 'chat'", 2]]
  checked["notes"] = ["A note of the command."]
  checked["changed_paths"] = None

  text = _drawn(checked, width=150)

  for line in (
      (
          "· No task was run again after a scored result. Tasks retried after"
          " an infrastructure failure: 3. The newest result of a task is the"
          " one submitted."
      ),
      (
          "· Limits on one model request that the cases ran under: 240 s, 900"
          " s. The default is 240 s."
      ),
      "! A note of the command.",
      "! Left out of the archive: 2 x message of type 'chat'.",
      (
          "! This checkout does not have the commit of the run, so the"
          " submission does not list how its code differs from the public code."
      ),
  ):
    assert f"│ {line}" in text
  # Without the commit there is no list of paths.
  assert "Paths in which" not in text
  # None of them puts a warning mark on the entry.
  assert "⚠" not in text


def test_an_entry_with_a_warning_mark_lists_the_reasons_under_its_name(checked):
  checked["warnings"] = {
      "rerun_after_score": "2 tasks were run again after a scored result.",
      "developer_instruction_placement": (
          "The tasks ran under a different setting than the default.\n"
          "Developer instructions: in the user message (default: the system"
          " message)"
      ),
      "action_model_behavior": (
          "2 tasks ran under different model settings than the other 398."
      ),
  }
  checked["attempts"] = {"rerun_after_score": 2, "retried_after_skip": 1}
  checked["developer_instruction_placement"] = "user"
  checked["harness"] = "openclaw"

  text = _drawn(checked, width=150)

  entry = text[text.index("╭─ Entry as the board will show it") :]
  entry = entry[: entry.index("╰")].splitlines()
  # The mark before the name, and the reasons under the name.
  assert [line.rstrip(" │") for line in entry[1:7]] == [
      "│ ⚠ Trial Model   Trial Lab · open · openclaw harness",
      "│   Submitted by Trial Lab",
      "│   2 tasks were run again after a scored result.",
      "│   The tasks ran under a different setting than the default.",
      (
          "│   Developer instructions: in the user message (default: the"
          " system message)"
      ),
      "│   2 tasks ran under different model settings than the other 398.",
  ]
  # A fact that is a reason for the mark is stated once, with the entry.
  assert text.count("run again after a scored result") == 1
  assert text.count("user message") == 1
  assert "Developer instructions were placed" not in text
  assert (
      "│ · Tasks retried after an infrastructure failure: 1. The newest"
      " result of a task is the one submitted."
  ) in text


def test_a_group_of_other_settings_shows_only_what_differs(checked):
  checked["model_settings"] = copy.deepcopy(_SETTINGS_GROUPS)

  assert views.differing_settings(_SETTINGS_GROUPS[1]["settings"], _MOST) == {
      "context_window": 1048576,
      "tool_call_parser": "trial",
      "vllm_profile": "not recorded",
  }
  assert views.differing_settings(_SETTINGS_GROUPS[2]["settings"], _MOST) == {
      "vllm_version": "0.34.1"
  }
  assert views.differing_settings(_MOST, _MOST) == {}

  text = _drawn(checked, width=150)

  shown = text[text.index("Settings of the action model") :]
  shown = [line.rstrip() for line in shown[: shown.index("\n\n")].splitlines()]
  # The largest group in full, in the order it was reported. Of every other
  # group its number of tasks and the settings in which it differs. The
  # values of all groups start in one column.
  assert shown == [
      "Settings of the action model, as the cases recorded them",
      "  397 tasks",
      "    name               trial-model-001",
      "    provider           vllm",
      "    context_window     262144",
      "    max_tokens         32768",
      "    supports_sampling  True",
      "    vllm_profile       local",
      "  2 tasks, which differ from the 397 in",
      "    context_window     1048576",
      "    tool_call_parser   trial",
      "    vllm_profile       not recorded",
      "  1 task, which differs from the 397 in",
      "    vllm_version       0.34.1",
  ]


def test_a_refused_submission_is_a_panel_with_the_printed_reasons(folders):
  reasons = [
      (
          "trial-ST: 3 cases are not scored (skipped, or a check has no"
          " verdict); resume the evaluation until every case is scored (for"
          " example 00001_task)"
      ),
      (
          "no evaluation of MTIF: a submission needs one finished evaluation of"
          " each of ST, IF, MT, MTIF"
      ),
  ]
  refused = _event(
      "submission_refused",
      stage="evaluations",
      reasons=reasons,
      notes=["A note of the command."],
  )

  text = _drawn(refused, width=100)
  coloured = _console(100)
  views.print_submission(coloured, _state(refused))

  lines = text.splitlines()
  assert lines[0] == "! A note of the command."
  assert lines[1].startswith("╭─ These evaluations cannot be submitted ─")
  # Every reason starts a line, and a long one goes on under its text.
  assert sum(line.startswith("│ - ") for line in lines) == 2
  assert "│   until every case is scored (for example 00001_task)" in text
  for reason in reasons:
    assert f"- {reason}" in _sentences(text)
  # The frame and its title are red.
  assert "\x1b[1;31mThese evaluations cannot be submitted\x1b[0m" in (
      coloured.export_text(styles=True)
  )
  checks = {**refused, "stage": "checks", "reasons": ["ST has 99 results"]}
  assert "╭─ The submission does not pass the leaderboard's checks ─" in (
      _drawn(checks, width=100)
  )


def test_a_submission_that_was_sent_ends_with_its_pull_request(checked):
  checked["publish"] = True
  archive_check = _event(
      "submission_activity",
      activity="checking_archive",
      url=_ARCHIVE_URL,
  )
  sent = _event("submission_publication", pull_request=_PULL_REQUEST)

  text = _drawn(checked, archive_check, sent, width=150)

  lines = text.splitlines()
  assert f"  Archive address:     {_ARCHIVE_URL}" in lines
  assert lines[-2:] == [
      f"Submitted. Pull request: {_PULL_REQUEST}",
      (
          "The repository checks it automatically; a maintainer then merges it"
          " and the leaderboard is rebuilt."
      ),
  ]
  assert "Nothing was sent" not in text


def test_a_submission_that_was_not_sent_says_why_in_a_panel(checked):
  checked["publish"] = True
  error = (
      "No GitHub token: set GITHUB_TOKEN, or log in with `gh auth login`."
      " You can also open the pull request yourself."
  )
  not_sent = _event("submission_publication", error=error)

  text = _drawn(checked, not_sent, width=100)

  # The files were written, and their check passed.
  assert f"All checks passed for {builders.ENTRY_ID}." in text.splitlines()
  panel = text[text.index("╭─ The submission was not sent ─") :]
  assert error in _sentences(panel)
  assert "Submitted." not in text and "Nothing was sent" not in text


def test_the_events_tell_the_outcome_of_a_call_that_reported_one(checked):
  refused = _event("submission_refused", stage="checks", reasons=[], notes=[])
  sending = {**checked, "publish": True}
  sent = _event("submission_publication", pull_request=_PULL_REQUEST)
  not_sent = _event("submission_publication", error="No GitHub token.")

  assert _state(checked).tells_the_outcome(0)
  assert _state(refused).tells_the_outcome(1)
  assert _state(sending, sent).tells_the_outcome(0)
  assert _state(sending, not_sent).tells_the_outcome(1)
  # A usage error, the help of the command, and an error of the program:
  # the command ended before it reported, or after its last report.
  assert not _state().tells_the_outcome(2)
  assert not _state().tells_the_outcome(0)
  assert not _state(checked).tells_the_outcome(1)
  assert not _state(sending).tells_the_outcome(1)
  assert not _state(sending, sent).tells_the_outcome(1)
  # A line of another version, or one that is no event, changes nothing.
  assert not _state({**checked, "v": 2}).tells_the_outcome(0)
  assert not _state("checked", None, {"v": 1}).tells_the_outcome(0)


def test_a_terminal_without_unicode_gets_ascii_marks(checked):
  checked["warnings"] = {
      "rerun_after_score": "2 tasks were run again after a scored result."
  }
  file = io.TextIOWrapper(io.BytesIO(), encoding="ascii")

  text = _drawn(checked, file=file, width=120)

  text.encode("ascii")
  assert "| + No case ran from code with uncommitted changes." in text
  assert "| . Developer instructions were placed in the system message." in text
  assert "| ! Trial Model   Trial Lab - open - built-in agent" in text
