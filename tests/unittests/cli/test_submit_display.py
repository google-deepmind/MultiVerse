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

"""Tests of `multiverse submit` with and without its display.

The command is run in a process of its own on four evaluation folders: with
its output in a pipe, where it prints as it always has, and on a
pseudo-terminal, where it draws. No call sends anything.
"""

import fcntl
import os
from pathlib import Path
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time

from multiverse_cli import commands
from multiverse_cli import display
from multiverse_cli import progress
import pytest

from multiverse.leaderboard import submit
from multiverse.utils import progress_pipe
from tests.unittests.multiverse.leaderboard import builders

_REPO_ROOT = Path(commands.__file__).resolve().parents[2]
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
_MISSING_SETTINGS = (
    "no evaluation of IF, MT, MTIF: a submission needs one finished"
    " evaluation of each of ST, IF, MT, MTIF"
)

# The command: `multiverse submit` as it is, except that the console log
# goes to a given folder. In the mode "broken_view" the summary cannot be
# drawn.
_LAUNCHER = """
import sys
from unittest.mock import patch

from multiverse_cli import commands, display, views
import os as _os
from multiverse_cli import env_setup as _env_setup
# The folder of the test stands for the checkout: its .env, not a real one.
_env_setup.checkout_dir = _os.getcwd

log_directory, mode = sys.argv[1:3]
sys.argv[1:] = ["submit", *sys.argv[3:]]
broken = RuntimeError("no view") if mode == "broken_view" else None
original_display = display.SubmissionDisplay
with (
    # In place of the logs/ of --output as well.
    patch.object(
        display, "SubmissionDisplay",
        lambda **options: original_display(
            **{**options, "log_directory": log_directory}
        ),
    ),
    patch.object(
        views, "print_submission",
        side_effect=broken, wraps=None if broken else views.print_submission,
    ),
):
  commands.cli()
"""


class _Stream:

  def __init__(self, terminal: bool):
    self._terminal = terminal

  def isatty(self) -> bool:
    return self._terminal


def _environment(**changes) -> dict:
  environment = {
      key: value
      for key, value in os.environ.items()
      if key not in (
          "NO_COLOR",
          "COLUMNS",
          "LINES",
          progress_pipe.PROGRESS_FD_ENV,
      )
  }
  environment.update(
      TERM="xterm-256color",
      PYTHONPATH=os.pathsep.join([str(_REPO_ROOT / "cli"), str(_REPO_ROOT)]),
  )
  environment.update(changes)
  return environment


@pytest.fixture(scope="module", name="folders")
def _folders(tmp_path_factory):
  """Four finished evaluations of all 400 tasks. Tests must not change them."""
  return builders.write_evaluations(tmp_path_factory.mktemp("evaluations"))


@pytest.fixture(scope="module", name="passing")
def _passing(folders, tmp_path_factory):
  """The arguments of a call that passes, and what the module prints for it."""
  output = tmp_path_factory.mktemp("submission")
  arguments = [*folders, *_ENTRY_OPTIONS, "--output", str(output)]
  printed = subprocess.run(
      [sys.executable, "-m", "multiverse.leaderboard.submit", *arguments],
      env=_environment(),
      capture_output=True,
      text=True,
      check=False,
  )
  assert printed.returncode == 0, printed.stderr
  return arguments, printed.stdout


def _launcher(tmp_path) -> list[str]:
  path = tmp_path / "launcher.py"
  path.write_text(_LAUNCHER)
  return [sys.executable, str(path), str(tmp_path / "logs")]


def _console_logs(tmp_path) -> list[str]:
  return [
      log.read_text()
      for log in sorted((tmp_path / "logs").glob("submit_console_*.log"))
  ]


def _submit_in_a_terminal(tmp_path, arguments, mode="shown", **environment):
  """Runs `multiverse submit` on a pseudo-terminal.

  Returns:
    The exit status, and what the terminal received with and without its
    control sequences.
  """
  master, slave = pty.openpty()
  fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 110, 0, 0))
  process = subprocess.Popen(
      [*_launcher(tmp_path), mode, *arguments],
      stdin=slave,
      stdout=slave,
      stderr=slave,
      cwd=tmp_path,
      env=_environment(**environment),
      start_new_session=True,
  )
  os.close(slave)
  received = b""
  deadline = time.monotonic() + 120
  try:
    while time.monotonic() < deadline:
      readable, _, _ = select.select([master], [], [], 0.1)
      if readable:
        try:
          chunk = os.read(master, 65536)
        except OSError:
          break
        if not chunk:
          break
        received += chunk
      elif process.poll() is not None:
        break
    exit_code = process.wait(timeout=10)
  finally:
    if process.poll() is None:
      process.kill()
      process.wait(timeout=10)
    os.close(master)
  raw = received.decode("utf-8", errors="replace")
  text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw).replace("\r", "")
  return exit_code, raw, text


def test_the_command_line_reads_what_the_submission_writes():
  """The two packages do not import each other; their constants must agree."""
  assert commands._PROGRESS_FD_ENV == progress_pipe.PROGRESS_FD_ENV
  assert progress.EVENT_VERSION == progress_pipe.EVENT_VERSION


def test_output_folder_agrees_with_submit_for_repeated_options_and_links(
    tmp_path, monkeypatch
):
  monkeypatch.chdir(tmp_path)
  target = tmp_path / "disk" / "workspace"
  target.mkdir(parents=True)
  (tmp_path / "link").symlink_to(target, target_is_directory=True)
  arguments = [
      *_ENTRY_OPTIONS,
      "--output=first",
      "--output",
      "link/../runs",
      "--",
      "trial",
      "--output=run-name",
  ]
  parsed = submit._parser().parse_args(arguments)
  shown = commands._output_folder(commands._option_value(arguments, "--output"))
  assert (
      shown == str(Path(parsed.output).resolve()) == str(target.parent / "runs")
  )


def test_the_display_is_for_a_terminal_and_not_for_the_help():
  terminal, file = _Stream(True), _Stream(False)
  arguments = ["trial", "--model_name", "Trial Model"]

  def shown(arguments, stream=terminal, term="xterm"):
    return display.submission_display(arguments, stream, {"TERM": term})

  assert isinstance(shown(arguments), display.SubmissionDisplay)
  # A pipe or a file, a terminal that cannot be drawn on, and the help.
  assert shown(arguments, stream=file) is None
  assert shown(arguments, term="dumb") is None
  assert shown([*arguments, "--help"]) is None
  assert shown(["-h"]) is None


def test_the_console_log_is_in_the_log_directory_of_the_checkout(tmp_path):
  default = display.SubmissionDisplay()
  elsewhere = display.SubmissionDisplay(log_directory=tmp_path)

  log = Path(default._output.path)
  assert log.parent == _REPO_ROOT / "output" / "logs"
  assert log.name.startswith("submit_console_") and log.suffix == ".log"
  assert Path(elsewhere._output.path).parent == tmp_path


def test_a_log_that_cannot_be_written_leaves_the_plain_output(tmp_path, capfd):
  blocked = tmp_path / "file"
  blocked.write_text("not a directory")
  shown = display.SubmissionDisplay(log_directory=blocked / "logs")

  with shown:
    # The command gets no pipe and prints to the terminal.
    assert shown.progress_fd is None
    os.write(1, b"printed as always\n")
    shown.finished(0)

  captured = capfd.readouterr()
  assert captured.out == "printed as always\n"
  assert (
      "The display of the submission is not shown, because the console log"
      in captured.err
  )
  assert "cannot be written" in captured.err
  assert captured.err.rstrip().endswith("The full output is printed.")


def test_without_a_terminal_the_output_is_what_the_module_prints(
    passing, folders, tmp_path
):
  arguments, printed = passing

  def run(arguments, **environment):
    return subprocess.run(
        [*_launcher(tmp_path), "shown", *arguments],
        env=_environment(**environment),
        capture_output=True,
        check=False,
    )

  through_the_command = run(arguments)
  refused = run([folders[0], *_ENTRY_OPTIONS, "--output", str(tmp_path / "s")])

  # Byte for byte, and nothing of a display: no log, no control sequence.
  assert through_the_command.returncode == 0
  assert through_the_command.stdout == printed.encode()
  assert through_the_command.stderr == b""
  assert b"\x1b" not in through_the_command.stdout
  assert refused.returncode == 1
  assert refused.stdout.decode().splitlines()[-2:] == [
      "These evaluations cannot be submitted:",
      f"  - {_MISSING_SETTINGS}",
  ]
  assert _console_logs(tmp_path) == []


def test_a_terminal_that_cannot_be_drawn_on_gets_the_plain_output(
    passing, tmp_path
):
  arguments, printed = passing

  exit_code, raw, text = _submit_in_a_terminal(tmp_path, arguments, TERM="dumb")

  assert exit_code == 0, text
  assert text == printed
  assert "\x1b" not in raw
  assert _console_logs(tmp_path) == []


def test_in_a_terminal_a_submission_is_drawn_and_its_output_is_logged(
    passing, tmp_path
):
  arguments, printed = passing

  exit_code, raw, text = _submit_in_a_terminal(tmp_path, arguments)

  assert exit_code == 0, text
  # What the module prints is in the console log, whole and in order.
  assert _console_logs(tmp_path) == [printed]
  # The terminal: one line while the evaluations are read, then the summary.
  assert "Reading the evaluations" in text
  summary = text[text.rindex("╭─ Checks") :]
  lines = summary.splitlines()
  assert (
      "│ ✓ The 4 evaluations hold a scored result for each of the 400"
      " validation tasks of v1.1.0."
  ) in summary
  assert any(
      line.startswith("╭─ Entry as the board will show it ─") for line in lines
  )
  assert "│ Trial Model   Trial Lab · open · bare harness" in summary
  assert "Settings of the agent model, as the cases recorded them" in lines
  assert f"All checks passed for {builders.ENTRY_ID}." in lines
  score_file = next(
      line for line in printed.splitlines() if "Score file" in line
  )
  assert score_file in lines
  assert "Nothing was sent. To submit, run the same command with --publish" in (
      summary
  )
  # The lines of the plain output are not printed as well.
  assert ": read 100 of 100 cases" in printed
  assert "read 100 of 100 cases\n" not in text
  assert "Success rate (passed of scored tasks):" not in text
  # The cursor that the display hid is shown again, and nothing follows the
  # next step.
  assert raw.rindex("\x1b[?25h") > raw.rindex("\x1b[?25l")
  assert " ".join(text.split()).endswith(
      "To submit, run the same command with --publish."
  )


def test_in_a_terminal_a_refused_submission_is_a_panel_with_its_reasons(
    folders, tmp_path
):
  output = tmp_path / "submission"
  arguments = [folders[0], *_ENTRY_OPTIONS, "--output", str(output)]

  exit_code, raw, text = _submit_in_a_terminal(tmp_path, arguments)

  assert exit_code == 1, text
  panel = text[text.rindex("╭─ These evaluations cannot be submitted ─") :]
  assert f"- {_MISSING_SETTINGS}" in " ".join(panel.replace("│", " ").split())
  assert "Checks" not in text and "All checks passed" not in text
  # The plain output says the same, in the console log.
  (log,) = _console_logs(tmp_path)
  assert log.splitlines()[-2:] == [
      "These evaluations cannot be submitted:",
      f"  - {_MISSING_SETTINGS}",
  ]
  assert not (output / "submissions").exists()
  assert raw.rindex("\x1b[?25h") > raw.rindex("\x1b[?25l")


def test_in_a_terminal_a_usage_error_is_printed_as_the_module_wrote_it(
    folders, tmp_path
):
  # The module ends with the status 2 before it reads an evaluation: the
  # trajectory archive goes into the pull request and has no address to give.
  arguments = [folders[0], *_ENTRY_OPTIONS, "--trajectories_repo", "a/b"]

  exit_code, _, text = _submit_in_a_terminal(tmp_path, arguments)

  assert exit_code == 2, text
  assert "usage: multiverse submit" in text
  assert text.splitlines()[-1] == (
      "multiverse submit: error: unrecognized arguments: --trajectories_repo"
      " a/b"
  )
  assert "╭" not in text
  # The console log holds the same: the usage and the error.
  (log,) = _console_logs(tmp_path)
  assert log.startswith("usage: multiverse submit")
  assert log.splitlines()[-1] == text.splitlines()[-1]


def test_in_a_terminal_the_help_is_printed_and_nothing_is_logged(tmp_path):
  exit_code, raw, text = _submit_in_a_terminal(tmp_path, ["--help"])

  assert exit_code == 0, text
  assert text.startswith("usage: multiverse submit")
  assert "Without --publish nothing leaves this machine" in text
  assert "\x1b" not in raw
  assert _console_logs(tmp_path) == []


def test_a_summary_that_cannot_be_drawn_leaves_the_plain_output(
    passing, tmp_path
):
  arguments, printed = passing

  exit_code, _, text = _submit_in_a_terminal(
      tmp_path, arguments, mode="broken_view"
  )

  # The exit status is the one of the submission.
  assert exit_code == 0, text
  assert (
      "The display of the submission is not shown, because of an internal"
      " error (RuntimeError: no view). The full output is printed."
  ) in " ".join(text.split())
  assert text.endswith(printed)
