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

"""Tests of the display of `multiverse eval`: its modes, log and event pipe."""

import os
from pathlib import Path
import signal
import subprocess
import sys
import textwrap
import time
from unittest.mock import patch

from multiverse_cli import commands
from multiverse_cli import display
from multiverse_cli import runtime
import pytest


class _Stream:

  def __init__(self, terminal: bool):
    self._terminal = terminal

  def isatty(self) -> bool:
    return self._terminal


def _child_environment() -> dict:
  return {
      **os.environ,
      "PYTHONPATH": str(Path(commands.__file__).resolve().parents[1]),
  }


def test_the_display_is_shown_in_a_terminal_only():
  terminal, file = _Stream(True), _Stream(False)

  assert display.progress_display_selected(False, terminal, {"TERM": "xterm"})
  assert display.progress_display_selected(False, terminal, {})
  # --full_output, a pipe or a file, and a terminal that cannot be drawn on.
  assert not display.progress_display_selected(
      True, terminal, {"TERM": "xterm"}
  )
  assert not display.progress_display_selected(False, file, {"TERM": "xterm"})
  assert not display.progress_display_selected(
      False, terminal, {"TERM": "dumb"}
  )
  assert not display.progress_display_selected(False, object(), {})


def test_the_plain_output_draws_and_redirects_nothing(capfd):
  runs = [("ST", runtime.released_dataset_reference("ST", "v1.1.0"), "a-ST")]
  options = dict(eval_name="a", action_model="m", harness=None)

  with patch.dict(os.environ, {"TERM": "xterm"}):
    with patch.object(display.sys, "stdout", _Stream(True)):
      shown = display.evaluation_display(runs, full_output=False, **options)
      asked_for = display.evaluation_display(runs, full_output=True, **options)
  with patch.dict(os.environ, {"TERM": "dumb"}):
    with patch.object(display.sys, "stdout", _Stream(True)):
      dumb = display.evaluation_display(runs, full_output=False, **options)
  not_a_terminal = display.evaluation_display(
      runs, full_output=False, **options
  )

  assert isinstance(shown, display.ProgressDisplay)
  for plain in (asked_for, dumb, not_a_terminal):
    assert isinstance(plain, display.PlainOutput)
    with plain as entered:
      entered.images_built()
      # The runner gets a pipe for its events, which are read and not drawn.
      assert isinstance(entered.run_started(1), int)
      os.write(1, b"printed as always\n")
      entered.run_finished(0, None)
    assert entered.progress.runs[0].status == "complete"
  assert capfd.readouterr().out == "printed as always\n" * 3


def test_the_command_line_does_not_load_rich_for_the_plain_output():
  completed = subprocess.run(
      [
          sys.executable,
          "-c",
          (
              "import sys; from multiverse_cli import commands, display;"
              " shown = display.evaluation_display([(None, 'd', 'n')],"
              " eval_name='n', action_model='m', harness=None,"
              " full_output=True);"
              " shown.__enter__(); shown.run_started(1); shown.run_finished(0,"
              " None); shown.__exit__(None, None, None);"
              " print('rich' in sys.modules)"
          ),
      ],
      env=_child_environment(),
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr
  assert completed.stdout.strip() == "False"


def test_the_header_names_the_released_dataset_or_the_input():
  released = [
      (setting, runtime.released_dataset_reference(setting, "v1.0.0"), None)
      for setting in runtime.TASK_SETTINGS
  ]

  assert display._dataset_label(released) == "MultiVerse v1.0.0 validation"
  assert (
      display._dataset_label([(None, "/data/tasks.parquet", "name")])
      == "dataset /data/tasks.parquet"
  )


def test_the_console_log_is_next_to_the_logs_of_the_runs(tmp_path):
  runs = [(None, "/data/tasks.parquet", "name")]
  options = dict(eval_name="name", action_model="m", harness=None)

  with patch.object(
      display.sys, "argv", ["multiverse", "eval", "--limit", "2"]
  ):
    default = display.ProgressDisplay(runs, **options)
    elsewhere = display.ProgressDisplay(runs, log_directory=tmp_path, **options)

  checkout = Path(display.__file__).resolve().parents[2]
  log = Path(default._output.path)
  assert log.parent == checkout / "output" / "logs"
  assert log.name.startswith("eval_console_") and log.suffix == ".log"
  assert Path(elsewhere._output.path).parent == tmp_path
  # The command to run again is the one that was given.
  assert default._info.command == "uv run multiverse eval --limit 2"


def test_the_tail_of_a_log_is_what_a_terminal_would_show(tmp_path):
  log = tmp_path / "console.log"
  log.write_bytes(
      b"build line 1\nbuild line 2\n"
      b"runner line 1\n\n"
      b"Samples completed:  10%|#  |\rSamples completed:  50%|### |\r"
      b"Samples completed: 100%|#####|\n"
      b"runner line 2\r\n"
      b"\xff not utf-8\n"
  )
  start = len(b"build line 1\nbuild line 2\n")
  # A byte that is not UTF-8 is shown as the replacement character.
  undecoded = "\N{REPLACEMENT CHARACTER} not utf-8"

  assert display.output_tail(log, start, 30) == [
      "runner line 1",
      "Samples completed: 100%|#####|",
      "runner line 2",
      undecoded,
  ]
  assert display.output_tail(log, 0, 2) == ["runner line 2", undecoded]
  assert display.output_tail(log, 0, 30)[0] == "build line 1"
  assert display.output_tail(tmp_path / "missing.log", 0, 30) == []


def test_output_goes_to_the_log_only_while_the_display_owns_the_terminal(
    tmp_path,
):
  """What Python prints, what is written to the descriptors, and what a
  child process prints all reach the log, and the terminal gets them again
  afterwards."""
  log = tmp_path / "logs" / "console.log"
  script = textwrap.dedent(f"""
      import os, subprocess, sys
      from multiverse_cli import display

      child = [sys.executable, "-u", "-c",
               "import sys; print('child out'); print('child err', file=sys.stderr)"]
      print("before")
      with display._OutputToLog({str(log)!r}) as output:
        print("python print")
        print("python error", file=sys.stderr)
        os.write(1, b"descriptor write\\n")
        subprocess.run(child, check=True)
        output.terminal.write("drawn on the terminal\\n")
        output.terminal.flush()
        print("position", output.position() > 0, file=output.terminal)
      output.terminal.close()
      print("after")
      subprocess.run(child, check=True)
      """)

  # -u: standard output is written line by line, as it is in a terminal.
  completed = subprocess.run(
      [sys.executable, "-u", "-c", script],
      env=_child_environment(),
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr
  assert log.read_text().splitlines() == [
      "python print",
      "python error",
      "descriptor write",
      "child out",
      "child err",
  ]
  assert completed.stdout.splitlines() == [
      "before",
      "drawn on the terminal",
      "position True",
      "after",
      "child out",
  ]
  assert completed.stderr.splitlines() == ["child err"]


def test_events_of_a_runner_are_read_until_it_has_ended():
  events, stops = [], []

  def use(event):
    if not isinstance(event, dict):
      raise TypeError("not an event")
    events.append(event)

  pipe = display._EventPipe(use, lambda: stops.append(True))

  os.write(pipe.write_fd, b'{"v": 1, "event": "a"}\n{"v": 1, "ev')
  os.write(
      pipe.write_fd, b'ent": "b"}\nnot json\n[1]\n{"v": 1, "event": "c"}\n'
  )
  os.write(pipe.write_fd, b'{"v": 1, "event": "cut off')
  pipe.close()

  # A line that is not JSON, one that cannot be used, and one that was cut
  # off are left out; the lines around them are read.
  assert events == [
      {"v": 1, "event": "a"},
      {"v": 1, "event": "b"},
      {"v": 1, "event": "c"},
  ]
  assert stops == []
  with pytest.raises(OSError):
    os.fstat(pipe.write_fd)


def test_a_termination_signal_reaches_the_display_and_the_handlers_stay():
  events, stops = [], []
  handled = []
  previous_handler = signal.signal(signal.SIGINT, lambda *_: handled.append(1))
  previous_wakeup = signal.set_wakeup_fd(-1)
  signal.set_wakeup_fd(previous_wakeup)
  try:
    pipe = display._EventPipe(events.append, lambda: stops.append(True))
    try:
      signal.raise_signal(signal.SIGINT)
      deadline = time.monotonic() + 5
      while not stops and time.monotonic() < deadline:
        time.sleep(0.01)
    finally:
      pipe.close()
    after_close = signal.set_wakeup_fd(previous_wakeup)
  finally:
    signal.signal(signal.SIGINT, previous_handler)

  # The handler of the command still ran, exactly once.
  assert handled == [1]
  assert stops == [True]
  assert after_close == previous_wakeup


def test_an_error_of_the_display_gives_the_terminal_back(tmp_path):
  """The evaluation goes on with its output printed; nothing is raised."""
  script = textwrap.dedent(f"""
      import sys
      from unittest.mock import patch
      from multiverse_cli import display

      shown = display.ProgressDisplay(
          [("ST", "hf://datasets/google/MultiVerse@v1.1.0/data/ST", "a-ST")],
          eval_name="a", action_model="m", harness=None,
          log_directory={str(tmp_path / "logs")!r})
      with shown:
        print("to the log")
        with patch.object(display, "_EventPipe", side_effect=OSError("no pipes")):
          print("pipe", shown.run_started(1))
        print("after the error")
        shown.run_finished(0, None)
        shown.images_built()
      print("done")
      """)

  completed = subprocess.run(
      [sys.executable, "-u", "-c", script],
      env=_child_environment(),
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr
  (log,) = (tmp_path / "logs").glob("eval_console_*.log")
  assert log.read_text().splitlines() == ["to the log"]
  printed = [
      line
      for line in completed.stdout.splitlines()
      if not line.startswith("\x1b")
  ]
  assert printed[-3:] == ["pipe None", "after the error", "done"]
  assert (
      "The progress display stopped after an internal error (OSError: no"
      " pipes). The evaluation goes on and its output is printed here from"
      " now on."
  ) in completed.stderr


def test_a_log_that_cannot_be_written_leaves_the_plain_output(tmp_path, capfd):
  blocked = tmp_path / "file"
  blocked.write_text("not a directory")
  shown = display.ProgressDisplay(
      [(None, "/data/tasks.parquet", "name")],
      eval_name="name",
      action_model="m",
      harness=None,
      log_directory=blocked / "logs",
  )

  with shown:
    os.write(1, b"printed as always\n")
    assert shown.run_started(1) is None
    shown.run_finished(0, None)

  captured = capfd.readouterr()
  assert captured.out == "printed as always\n"
  assert "The progress display is not shown, because the console log" in (
      captured.err
  )
