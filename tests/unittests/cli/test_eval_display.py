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

"""Tests of `multiverse eval` with its progress display.

The first part runs the command with a stand-in for the display. The second
part runs it on a pseudo-terminal with the real display and a scripted runner
process; no image is built and no evaluation is started.
"""

import fcntl
import os
from pathlib import Path
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from unittest.mock import MagicMock
from unittest.mock import patch

import click
from click.testing import CliRunner
from multiverse_cli import commands
from multiverse_cli import progress
from multiverse_cli import runtime
import pytest

from multiverse.benchmark import progress_events

_SETTINGS = ("ST", "IF", "MT", "MTIF")


def test_the_command_line_reads_what_the_runner_writes():
  """The two packages do not import each other; their constants must agree."""
  assert commands._PROGRESS_FD_ENV == progress_events.PROGRESS_FD_ENV
  assert progress.EVENT_VERSION == progress_events.EVENT_VERSION
  assert progress.CHECKS == tuple(progress_events.SUMMARY_CHECKS)


def test_eval_help_names_the_option_for_the_full_output():
  result = CliRunner().invoke(commands.cli, ["eval", "--help"])

  assert result.exit_code == 0
  normalized = " ".join(result.output.split())
  assert (
      "--full_output Print the full output of the evaluation in place of the"
      " progress display. This is also what happens when the output is not a"
      " terminal."
  ) in normalized


class _RecordingDisplay:
  """Stands in for the display and records what `eval` tells it."""

  def __init__(self):
    self.calls = []

  def __enter__(self):
    self.calls.append("enter")
    return self

  def __exit__(self, exc_type, exc_value, traceback):
    self.calls.append(("exit", exc_type))

  def images_built(self):
    self.calls.append("images_built")

  def run_started(self, position):
    self.calls.append(("run_started", position))
    return 900 + position

  def run_finished(self, return_code, requested_signal):
    self.calls.append(("run_finished", return_code, requested_signal))


def _invoke_eval(arguments, run_results=None, shown=None):
  """Runs `multiverse eval` with every step outside the command mocked.

  Args:
    arguments: Options after `eval --agent_model some_model`.
    run_results: What each runner process returns, (0, None) by default.
    shown: A stand-in for the display; without one the command chooses its
      own, which is the plain output under the test runner.

  Returns:
    The result, the mock of the runner process and the mock that made the
    display.
  """

  def build(_arguments):
    if shown is not None:
      shown.calls.append("build")
    return "sha256:" + "e" * 64

  factory = (
      patch.object(commands, "_evaluation_display", return_value=shown)
      if shown is not None
      else patch.object(
          commands, "_evaluation_display", wraps=commands._evaluation_display
      )
  )
  with (
      patch.object(
          commands, "_check_default_settings_or_exit", return_value=None
      ),
      patch.object(commands, "check_uv_installed"),
      patch.object(commands, "resolve_content_tar", return_value="content.tar"),
      patch.object(commands, "_sync_host_environment", return_value=False),
      patch.object(commands, "_preflight_dataset_or_exit"),
      patch.object(commands, "_preflight_samples_or_exit"),
      patch.object(commands, "_preflight_evaluation_model_or_exit"),
      patch.object(commands, "_build_docker_image", side_effect=build),
      patch.object(
          commands,
          "_run_evaluation_process",
          side_effect=run_results,
          return_value=(0, None),
      ) as run,
      factory as created,
  ):
    result = CliRunner().invoke(
        commands.cli, ["eval", "--agent_model", "some_model", *arguments]
    )
  return result, run, created


def test_eval_tells_the_display_what_it_does_and_hands_on_its_pipe():
  shown = _RecordingDisplay()

  result, run, created = _invoke_eval(
      ["--eval_name", "name", "--settings", "ST", "MT"], shown=shown
  )

  assert result.exit_code == 0, result.output
  created.assert_called_once_with(
      [
          ("ST", runtime.released_dataset_reference("ST", "v1.1.0"), "name/ST"),
          ("MT", runtime.released_dataset_reference("MT", "v1.1.0"), "name/MT"),
      ],
      eval_name="name",
      action_model="some_model",
      harness=None,
      full_output=False,
      viewer_address=None,
      max_retries=0,
      output=None,
  )
  # The display is entered before the build, so the build output is its to
  # keep, and it is left when the command ends.
  assert shown.calls == [
      "enter",
      "build",
      "images_built",
      ("run_started", 1),
      ("run_finished", 0, None),
      ("run_started", 2),
      ("run_finished", 0, None),
      ("exit", None),
  ]
  assert [call.kwargs["progress_fd"] for call in run.call_args_list] == [
      901,
      902,
  ]


@pytest.mark.parametrize("arguments", [[], ["--full_output"]])
def test_eval_follows_the_runner_of_the_plain_output_and_prints_everything(
    arguments,
):
  result, run, created = _invoke_eval(
      ["--eval_name", "name", "--settings", "ST", *arguments]
  )

  assert result.exit_code == 0, result.output
  assert created.call_args.kwargs["full_output"] is bool(arguments)
  # The runner reports its events here too: the command reads how the run
  # ended from them, and draws nothing.
  assert isinstance(run.call_args.kwargs["progress_fd"], int)
  # Everything is printed, as without the display.
  assert "### Building Docker image (content: content.tar)... ###" in (
      result.output
  )
  assert "### Running evaluation: " in result.output


def test_eval_creates_no_display_for_a_command_it_rejects():
  result, run, created = _invoke_eval(["--force", "--force_score"])

  assert result.exit_code == 2
  created.assert_not_called()
  run.assert_not_called()


@pytest.mark.parametrize(
    "run_results, exit_code, calls",
    [
        # A failed run does not stop the settings after it.
        (
            [(1, None), (0, None), (0, None), (0, None)],
            1,
            [
                ("run_finished", 1, None),
                ("run_finished", 0, None),
                ("run_finished", 0, None),
                ("run_finished", 0, None),
                ("exit", SystemExit),
            ],
        ),
        # An endpoint that stopped answering does.
        (
            [(0, None), (74, None)],
            74,
            [
                ("run_finished", 0, None),
                ("run_finished", 74, None),
                ("exit", SystemExit),
            ],
        ),
        # So does a signal, whose number is the exit status.
        (
            [(130, signal.SIGINT)],
            130,
            [
                ("run_finished", 130, signal.SIGINT),
                ("exit", click.exceptions.Exit),
            ],
        ),
        ([(143, signal.SIGTERM)], 143, None),
    ],
)
def test_the_exit_status_of_eval_is_the_same_with_and_without_the_display(
    run_results, exit_code, calls
):
  shown = _RecordingDisplay()

  plain, _, _ = _invoke_eval(["--eval_name", "name"], list(run_results))
  with_display, _, _ = _invoke_eval(
      ["--eval_name", "name"], list(run_results), shown
  )

  assert plain.exit_code == with_display.exit_code == exit_code
  if calls is not None:
    assert [
        call for call in shown.calls if call[0] in ("run_finished", "exit")
    ] == calls


@patch("multiverse_cli.commands.subprocess.Popen")
def test_the_runner_inherits_the_progress_pipe_of_a_display(popen):
  process = MagicMock(pid=7401)
  process.wait.return_value = 0
  popen.return_value = process
  read_fd, write_fd = os.pipe()
  try:
    outcome = commands._run_evaluation_process(
        ["python", "runner.py"], env={"TEST": "1"}, progress_fd=write_fd
    )

    assert outcome == (0, None)
    options = popen.call_args.kwargs
    assert options["env"]["MULTIVERSE_PROGRESS_FD"] == str(write_fd)
    watchdog_fd = int(options["env"]["MULTIVERSE_LAUNCHER_WATCHDOG_FD"])
    assert options["pass_fds"] == (watchdog_fd, write_fd)
    # The output of the runner is not redirected here: it inherits standard
    # output and standard error, which the display has sent to the log.
    assert set(options) == {"env", "start_new_session", "pass_fds"}
    # The display owns the pipe and closes it when the run has ended.
    os.fstat(write_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)


@patch("multiverse_cli.commands.subprocess.Popen")
def test_a_runner_started_without_a_progress_pipe_gets_none(popen):
  process = MagicMock(pid=7402)
  process.wait.return_value = 0
  popen.return_value = process

  commands._run_evaluation_process(["python", "runner.py"], env={"TEST": "1"})

  options = popen.call_args.kwargs
  assert "MULTIVERSE_PROGRESS_FD" not in options["env"]
  assert len(options["pass_fds"]) == 1
  assert set(options) == {"env", "start_new_session", "pass_fds"}


# `multiverse eval` on a pseudo-terminal.

# The runner: it prints, reports the events of its task setting, and ends
# with the exit status of the scripted case.
_RUNNER_STUB = """
import json, os, signal, sys, time

mode, setting, run_name = sys.argv[1:4]
descriptor = os.environ.get("MULTIVERSE_PROGRESS_FD")

def emit(event, **fields):
  if descriptor is not None:
    line = json.dumps({"v": 1, "event": event, **fields}) + "\\n"
    os.write(int(descriptor), line.encode())

def case(index, outcome="scored", passed=True):
  identity = {"sample_id": f"0000{index}_task", "action_model": "some_model"}
  emit("case_started", **identity)
  emit("case_scoring", **identity)
  emit("case_finished", **identity, outcome=outcome, seconds=1.5,
       passed=passed if outcome == "scored" else None,
       checks={"final_assertion": True, "db_state": passed,
               "final_response": None, "instruction": None}
       if outcome == "scored" else {})

def counts(scored, passed):
  return [{"action_model": "some_model", "scored": scored, "passed": passed,
           "checks": {"final_assertion": {"passed": scored, "total": scored},
                      "db_state": {"passed": passed, "total": scored},
                      "final_response": None, "instruction": None}}]

print(f"RUNNER OUTPUT OF {setting}", flush=True)
if mode == "mixed" and setting == "MT":
  print("RUNNER CRASH LINE", file=sys.stderr, flush=True)
  sys.exit(1)
emit("run_started", eval_name=run_name, action_models=["some_model"],
     scheduled=3, reused=0, workers=2)
if mode == "interrupt":
  stop = []
  signal.signal(signal.SIGINT, lambda *_: stop.append(1))
  emit("case_started", sample_id="00000_task", action_model="some_model")
  while not stop:
    time.sleep(0.02)
  print("RUNNER CLEANUP", flush=True)
  time.sleep(1.0)
  sys.exit(130)
if mode == "endpoint":
  case(0)
  emit("notice", level="warning", text="The model endpoint is gone.")
  case(1, "skipped")
  emit("run_finished", declared=3, scored=1, skipped=1, failed=0,
       not_started=1, models=None)
  sys.exit(74)
if mode == "mixed" and setting == "IF":
  case(0); case(1, passed=False); case(2, "skipped")
  emit("run_finished", declared=3, scored=2, skipped=1, failed=0,
       not_started=0, models=None)
  print("The selected sample/model matrix is not completely scored",
        file=sys.stderr, flush=True)
  sys.exit(1)
case(0); case(1, passed=False); case(2)
emit("run_finished", declared=3, scored=3, skipped=0, failed=0,
     not_started=0, models=counts(3, 2))
"""

# The command: `multiverse eval` as it is, except that the image build and
# the runner are the stand-ins and the console log goes to a given folder.
_EVAL_LAUNCHER = """
import functools, subprocess, sys
from unittest.mock import patch

from multiverse_cli import commands, display
import os as _os
from multiverse_cli import env_setup as _env_setup
# The folder of the test stands for the checkout: its .env, not a real one.
_env_setup.checkout_dir = _os.getcwd

stub, log_directory, mode = sys.argv[1:4]
sys.argv[1:] = ["eval", "--eval_name", "demo", "--agent_model", "some_model",
                *sys.argv[4:]]
run_evaluation_process = commands._run_evaluation_process

def run_stub(command, **options):
  # The dataset of a task setting ends with the setting; the run name is
  # whatever the command gave the runner.
  setting = command[command.index("--input") + 1].rsplit("/", 1)[-1]
  run_name = command[command.index("--eval_name") + 1]
  return run_evaluation_process(
      [sys.executable, stub, mode, setting, run_name], **options)

def build(_arguments):
  subprocess.run(["sh", "-c", "echo BUILD OUTPUT; echo BUILD WARNING >&2"],
                 check=True)
  if mode == "build_failure":
    raise subprocess.CalledProcessError(1, ["docker", "build"])
  return "sha256:" + "e" * 64

with (
    patch.object(commands, "_preflight_dataset_or_exit"),
    patch.object(commands, "_preflight_samples_or_exit"),
    patch.object(commands, "_preflight_evaluation_model_or_exit"),
    patch.object(commands, "_check_default_settings_or_exit", return_value=None),
    patch.object(commands, "check_uv_installed"),
    patch.object(commands, "resolve_content_tar", return_value="content.tar"),
    patch.object(commands, "_sync_host_environment", return_value=False),
    patch.object(commands, "_build_docker_image", side_effect=build),
    patch.object(commands, "_run_evaluation_process", side_effect=run_stub),
    patch.object(
        display, "ProgressDisplay",
        functools.partial(display.ProgressDisplay, log_directory=log_directory),
    ),
):
  commands.cli()
"""


def _eval_in_a_terminal(tmp_path, mode, *arguments, interrupt_at=None):
  """Runs `multiverse eval` on a pseudo-terminal with a scripted runner.

  The image build and the runner are stand-ins; the command, its display, its
  signal handling and the pipes between them are the real ones.

  Args:
    tmp_path: Folder for the scripts and the console log.
    mode: The case the runner plays: mixed, endpoint, interrupt or
      build_failure.
    *arguments: Further options of `multiverse eval`.
    interrupt_at: Text of the terminal at which the command gets SIGINT.

  Returns:
    The exit status, what the terminal received with and without its control
    sequences, and the console log if one was written.
  """
  stub = tmp_path / "runner_stub.py"
  stub.write_text(_RUNNER_STUB)
  launcher = tmp_path / "launcher.py"
  launcher.write_text(_EVAL_LAUNCHER)
  log_directory = tmp_path / "logs"
  environment = {
      key: value
      for key, value in os.environ.items()
      if key not in ("NO_COLOR", "COLUMNS", "LINES", "MULTIVERSE_PROGRESS_FD")
  }
  environment.update(
      TERM="xterm-256color",
      PYTHONPATH=str(Path(commands.__file__).resolve().parents[1]),
  )
  master, slave = pty.openpty()
  fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 100, 0, 0))
  process = subprocess.Popen(
      [sys.executable, str(launcher), str(stub), str(log_directory), mode]
      + list(arguments),
      stdin=slave,
      stdout=slave,
      stderr=slave,
      cwd=tmp_path,
      env=environment,
      start_new_session=True,
  )
  os.close(slave)
  received = b""
  interrupted = False
  deadline = time.monotonic() + 60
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
        if interrupt_at and not interrupted and interrupt_at in received:
          os.kill(process.pid, signal.SIGINT)
          interrupted = True
      elif process.poll() is not None:
        break
    exit_code = process.wait(timeout=10)
  finally:
    if process.poll() is None:
      os.killpg(process.pid, signal.SIGKILL)
      process.wait(timeout=10)
    os.close(master)
  raw = received.decode("utf-8", errors="replace")
  text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", raw).replace("\r", "")
  logs = sorted(log_directory.glob("eval_console_*.log"))
  assert len(logs) <= 1
  return exit_code, raw, text, logs[0].read_text() if logs else None


def _last_frame(text: str) -> str:
  """What stays on the terminal: the summary, from its header on."""
  return text[text.rindex("╭─ MultiVerse evaluation") :]


def test_eval_in_a_terminal_shows_the_display_and_logs_the_output(tmp_path):
  exit_code, raw, text, log = _eval_in_a_terminal(tmp_path, "mixed")

  # One setting failed, so the command ends with 1, as without the display.
  assert exit_code == 1, text
  # The output of the build and of the runners is in the log, in order, with
  # the lines the command itself prints.
  assert "BUILD OUTPUT" not in text
  assert "### Running evaluation" not in text
  logged = log.splitlines()
  in_order = [
      "### Building Docker image (content: content.tar)... ###",
      "BUILD OUTPUT",
      "BUILD WARNING",
      "### Checking host dependencies... ###",
      "RUNNER OUTPUT OF ST",
      "RUNNER OUTPUT OF IF",
      "RUNNER CRASH LINE",
      "RUNNER OUTPUT OF MTIF",
      (
          "The evaluation of IF, MT ended with an error; see the messages"
          " above. Run the same command again to resume: finished cases are"
          " reused."
      ),
  ]
  assert [line for line in logged if line in in_order] == in_order
  # The terminal: the display while the call went on, the summary at the end.
  assert "Building the evaluation image" in text
  assert "Running now" in text
  summary = _last_frame(text)
  assert (
      "ST 2/3 passed    IF 1/2 passed, incomplete    MT error    MTIF 2/3"
      " passed"
      in summary
  )
  assert "Last lines of the output of MT:" in summary
  assert "  RUNNER CRASH LINE" in summary.splitlines()
  # The run that says which cases have no score does not get its output shown.
  assert "matrix is not completely scored" not in summary
  rows = {
      line.split()[0]: line.split()[1:]
      for line in summary.splitlines()
      if line.split() and line.split()[0] in _SETTINGS and "/" in line
  }
  assert rows == {
      "ST": ["3/3", "2", "66.7%", "3/3", "2/3", "–", "–", "0"],
      "IF": ["2/3", "1", "50.0%", "2/2", "1/2", "–", "–", "1"],
      "MTIF": ["3/3", "2", "66.7%", "3/3", "2/3", "–", "–", "0"],
  }
  assert "IF: 1 of 3 cases are not scored (1 skipped)." in summary
  assert (
      "  uv run multiverse eval --eval_name demo --agent_model some_model" in (
          summary.splitlines()
      )
  )
  assert "  uv run multiverse view demo" in summary.splitlines()
  # The cursor that the display hid is shown again.
  assert raw.rindex("\x1b[?25h") > raw.rindex("\x1b[?25l")


def test_eval_in_a_terminal_stops_after_the_endpoint_is_gone(tmp_path):
  exit_code, _, text, log = _eval_in_a_terminal(tmp_path, "endpoint")

  assert exit_code == 74, text
  summary = _last_frame(text)
  assert "The model endpoint is gone." in summary
  assert (
      "ST: 2 of 3 cases are not scored (1 skipped, 1 not started)." in summary
  )
  assert "IF, MT, MTIF: not started." in summary
  assert "RUNNER OUTPUT OF IF" not in log
  assert (
      "The task settings IF, MT, MTIF were not started, because the model"
      " endpoint stopped answering."
  ) in log


def test_ctrl_c_in_a_terminal_ends_the_display_and_keeps_the_exit_status(
    tmp_path,
):
  exit_code, raw, text, log = _eval_in_a_terminal(
      tmp_path, "interrupt", interrupt_at=b"Running now"
  )

  assert exit_code == 130, text
  # The signal is acknowledged while the runner shuts its cases down.
  assert "Stopping. The running cases are shut down first" in text
  assert "RUNNER CLEANUP" in log
  summary = _last_frame(text)
  assert "ST interrupted    IF not started" in summary
  assert "ST: interrupted after 0 of 3 cases." in summary
  assert "IF, MT, MTIF: not started." in summary
  assert (
      "  uv run multiverse eval --eval_name demo --agent_model some_model" in (
          summary.splitlines()
      )
  )
  # The terminal is left as it was found: the cursor is shown, and nothing
  # of the display follows the summary.
  assert raw.rindex("\x1b[?25h") > raw.rindex("\x1b[?25l")
  assert text.rstrip().splitlines()[-1].startswith("─")


def test_a_failed_build_in_a_terminal_shows_the_end_of_its_output(tmp_path):
  exit_code, raw, text, log = _eval_in_a_terminal(tmp_path, "build_failure")

  assert exit_code == 1, text
  end = text[text.index("The evaluation did not start") :]
  assert "the image build failed. Last lines of the output:" in end
  assert "  BUILD WARNING" in end.splitlines()
  assert any(
      line.startswith("  Error building Docker image: ")
      for line in end.splitlines()
  )
  assert "Full output: " in end
  assert "Error building Docker image" in log
  assert raw.rindex("\x1b[?25h") > raw.rindex("\x1b[?25l")


def test_full_output_in_a_terminal_prints_everything_and_writes_no_log(
    tmp_path,
):
  exit_code, raw, text, log = _eval_in_a_terminal(
      tmp_path, "mixed", "--full_output", "--settings", "ST"
  )

  assert exit_code == 0, text
  assert log is None
  lines = text.splitlines()
  for line in (
      "### Building Docker image (content: content.tar)... ###",
      "BUILD OUTPUT",
      "BUILD WARNING",
      "RUNNER OUTPUT OF ST",
  ):
    assert line in lines
  assert "MultiVerse evaluation" not in text
  assert "\x1b[?25l" not in raw
