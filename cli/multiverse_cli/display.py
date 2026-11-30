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

"""The terminal displays of `multiverse eval` and `multiverse submit`.

The command owns the terminal and the runner only reports events. In a
terminal, `evaluation_display` gives a `ProgressDisplay`: it sends the output
of the call to a console log, reads the events of each runner from a pipe and
draws their state. Elsewhere, and with --full_output, it gives a
`PlainOutput`, which reads the same events and draws nothing, so everything is
printed as it is produced. Both keep the state of the call in `progress`,
which tells the command how each run ended.

`submission_display` does the same for `multiverse submit`: in a terminal it
gives a `SubmissionDisplay`, and elsewhere nothing, so the command prints as
it always has.

What is drawn is in `multiverse_cli.views`, the only module that imports rich.
It is loaded when a display is entered, so the plain output and the other
commands do not need rich.
"""

from __future__ import annotations

from datetime import datetime
from datetime import timezone
import fcntl
import functools
import json
import os
from pathlib import Path
import select
import shlex
import signal
import sys
import threading
import time

from multiverse_cli.progress import CallInfo
from multiverse_cli.progress import EvaluationProgress
from multiverse_cli.progress import SubmissionProgress
from multiverse_cli.runtime import PROGRAM

_SETUP_LINES_ON_FAILURE = 40
_RUNNER_LINES_ON_FAILURE = 30
_TAIL_BYTES = 256 * 1024
_EVENT_PIPE_BYTES = 1024 * 1024
_REFRESHES_PER_SECOND = 4
_TERMINATION_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def _dataset_label(runs) -> str:
  """Names the dataset of the call for the header."""
  setting, reference, _ = runs[0]
  if setting is None:
    return f"dataset {reference}"
  # A released task setting is hf://datasets/<repository>@<version>/data/<S>.
  version = str(reference).partition("@")[2].partition("/")[0]
  return " ".join(
      part for part in ("MultiVerse", version, "validation") if part
  )


def console_log_path(command: str, log_directory) -> str:
  """Returns the path of a new console log of a command.

  Args:
    command: What wrote the log (`eval`, `submit`, or `viewer` for the result
      viewer of an evaluation), which the file name starts with.
    log_directory: Where the log goes, by default output/logs of the
      checkout, next to the log directories of the runs.
  """
  if log_directory is None:
    log_directory = Path(__file__).resolve().parents[2] / "output" / "logs"
  stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_%f")
  return os.path.join(log_directory, f"{command}_console_{stamp}.log")


def _fit_to_terminal(console) -> None:
  # rich measures the terminal behind the standard streams, which are the
  # log while a display is entered.
  try:
    size = os.get_terminal_size(console.file.fileno())
  except (OSError, ValueError):
    return
  if size.columns > 0 and size.lines > 0:
    console.size = size


def _live_view(console, view):
  """Returns the part of a display that is redrawn, not yet started.

  Args:
    console: The rich console to draw on.
    view: Gives what is shown, each time it is drawn.
  """
  from rich.live import Live

  return Live(
      console=console,
      get_renderable=view,
      refresh_per_second=_REFRESHES_PER_SECOND,
      transient=True,
      redirect_stdout=False,
      redirect_stderr=False,
      vertical_overflow="crop",
  )


def output_tail(path, start: int, count: int) -> list[str]:
  """Returns the last `count` lines of a log, read from the offset `start`.

  A line that a progress bar rewrote in place is taken as a terminal shows
  it, and empty lines are left out.
  """
  try:
    with open(path, "rb") as log:
      end = log.seek(0, os.SEEK_END)
      log.seek(max(start, end - _TAIL_BYTES))
      text = log.read().decode("utf-8", errors="replace")
  except OSError:
    return []
  lines = [line.rstrip("\r").rpartition("\r")[2] for line in text.split("\n")]
  return [line for line in lines if line.strip()][-count:]


class _OutputToLog:
  """Sends standard output and standard error of this process to a file.

  The two descriptors themselves are replaced, so every process started in
  the meantime writes to the file as well: the image builds and the runners
  inherit them. `terminal` is a stream on what standard output was.
  """

  def __init__(self, path):
    self.path = path
    self.terminal = None
    self._log = None
    self._saved = ()

  def __enter__(self) -> _OutputToLog:
    os.makedirs(os.path.dirname(self.path), exist_ok=True)
    self._log = open(self.path, "ab")
    sys.stdout.flush()
    sys.stderr.flush()
    self._saved = (os.dup(1), os.dup(2))
    self.terminal = os.fdopen(
        os.dup(1),
        "w",
        encoding=getattr(sys.stdout, "encoding", None) or "utf-8",
        errors="replace",
    )
    os.dup2(self._log.fileno(), 1)
    os.dup2(self._log.fileno(), 2)
    return self

  def position(self) -> int:
    """Returns the size of the file, the offset of what is written next."""
    return os.fstat(self._log.fileno()).st_size

  def __exit__(self, *exc_info) -> None:
    for stream in (sys.stdout, sys.stderr):
      try:
        stream.flush()
      except (OSError, ValueError):
        pass
    for saved, descriptor in zip(self._saved, (1, 2)):
      os.dup2(saved, descriptor)
      os.close(saved)
    self._saved = ()
    self._log.close()


class _EventPipe:
  """The pipe on which one runner reports, and the thread that reads it.

  The thread also learns of a termination signal through the wakeup
  descriptor of the `signal` module, which Python writes to before the
  signal handlers of `multiverse eval` run. Those handlers stay as they are.
  """

  def __init__(self, on_event, on_stop_signal):
    self._on_event = on_event
    self._on_stop_signal = on_stop_signal
    self._read_fd, self.write_fd = os.pipe()
    try:
      # The runner never waits for the display: an event that does not fit
      # the pipe ends its reporting. This is room for the events of
      # thousands of cases while the terminal cannot be drawn on.
      fcntl.fcntl(self.write_fd, fcntl.F_SETPIPE_SZ, _EVENT_PIPE_BYTES)
    except (AttributeError, OSError):
      pass
    self._wake_read_fd, self._wake_write_fd = os.pipe()
    os.set_blocking(self._wake_write_fd, False)
    self._closing = threading.Event()
    self._watches_signals = False
    try:
      self._previous_wakeup_fd = signal.set_wakeup_fd(
          self._wake_write_fd, warn_on_full_buffer=False
      )
      self._watches_signals = True
    except ValueError:
      # Only the main thread may set it; the display then shows no notice
      # between the signal and the end of the run.
      pass
    self._thread = threading.Thread(
        target=self._read, name="multiverse-progress-events", daemon=True
    )
    self._thread.start()

  def _read(self) -> None:
    pending = b""
    while True:
      closing = self._closing.is_set()
      readable, _, _ = select.select(
          [self._read_fd, self._wake_read_fd], [], [], 0 if closing else 0.2
      )
      if self._wake_read_fd in readable:
        if any(
            number in _TERMINATION_SIGNALS
            for number in os.read(self._wake_read_fd, 64)
        ):
          self._on_stop_signal()
      if self._read_fd in readable:
        chunk = os.read(self._read_fd, 65536)
        if not chunk:
          return
        *lines, pending = (pending + chunk).split(b"\n")
        for line in lines:
          # A line that cannot be read or used is left out; the lines after
          # it are still read.
          try:
            self._on_event(json.loads(line))
          except Exception:  # pylint: disable=broad-exception-caught
            continue
      elif closing:
        return

  def close(self) -> None:
    """Reads what the runner still wrote and releases the descriptors."""
    if self._watches_signals:
      signal.set_wakeup_fd(self._previous_wakeup_fd)
    os.close(self.write_fd)
    self._closing.set()
    self._thread.join(timeout=5)
    if not self._thread.is_alive():
      for descriptor in (
          self._read_fd,
          self._wake_read_fd,
          self._wake_write_fd,
      ):
        os.close(descriptor)


class PlainOutput:
  """The display of a call that prints the full output of the evaluation.

  Nothing is drawn and nothing is redirected: the image build and the runners
  write to the terminal, a file or a pipe as they always have. The events of
  the runners are still read, so that the command knows how each run ended.
  """

  def __init__(self, runs, *, max_retries=0, clock=time.monotonic):
    """Creates the display of a call.

    Args:
      runs: The (task setting, dataset reference, run name) of each run.
      max_retries: The --max_retries of the call.
      clock: Monotonic time source.
    """
    self._clock = clock
    self._lock = threading.Lock()
    self.progress = EvaluationProgress(
        [(setting, name) for setting, _, name in runs], clock(), max_retries
    )
    self._pipe = None

  def __enter__(self) -> PlainOutput:
    return self

  def __exit__(self, *exc_info) -> None:
    if self._pipe is not None:
      pipe, self._pipe = self._pipe, None
      pipe.close()
    with self._lock:
      # A call that ended before its first run stays in the phase it ended in.
      if self.progress.phase == "runs":
        self.progress.finish()
    return None

  def _on_event(self, event) -> None:
    with self._lock:
      self.progress.apply(event, self._clock())

  def images_built(self) -> None:
    """The images are built; the host dependencies are checked next."""
    with self._lock:
      self.progress.images_built(self._clock())

  def run_started(self, position: int) -> int:
    """Starts the run at the one-based `position` of the call.

    Returns:
      The descriptor that the runner of this run writes its events to. It
      stays open in this process until `run_finished`.
    """
    self._pipe = _EventPipe(self._on_event, lambda: None)
    with self._lock:
      self.progress.start_run(position, self._clock())
    return self._pipe.write_fd

  def run_finished(self, return_code: int, requested_signal) -> None:
    """Ends the current run with the exit status of its runner."""
    pipe, self._pipe = self._pipe, None
    pipe.close()
    with self._lock:
      self.progress.finish_run(
          return_code, requested_signal is not None, self._clock()
      )


def _contained(method):
  """Keeps an error of the display away from the evaluation.

  After an error the display gives the terminal back, and the output of the
  evaluation is printed there from then on.
  """

  @functools.wraps(method)
  def call(self, *args, **kwargs):
    if self._abandoned:
      return None
    try:
      return method(self, *args, **kwargs)
    except Exception as error:  # pylint: disable=broad-exception-caught
      self._abandon(error)
      return None

  return call


class ProgressDisplay:
  """Draws the progress of one `multiverse eval` call on the terminal.

  While the display is entered, the output of the call goes to a console log
  in the log directory: what this process prints, and what the image builds
  and the runners print. The terminal shows the header, the build, the
  progress of the current run, and at the end one summary of all runs.
  """

  def __init__(
      self,
      runs,
      *,
      eval_name,
      action_model,
      harness,
      viewer_address=None,
      max_retries=0,
      log_directory=None,
      output=None,
      clock=time.monotonic,
  ):
    """Creates the display of a call.

    Args:
      runs: The (task setting, dataset reference, run name) of each run.
      eval_name: The --eval_name of the call, if one was given.
      action_model: The action model of the call.
      harness: The harness of the call, or None for the bare harness.
      viewer_address: The address of the result viewer of the call, if one
        runs.
      max_retries: The --max_retries of the call.
      log_directory: Where the console log goes, by default output/logs of
        the checkout, next to the log directories of the runs.
      output: The --output folder of the call, which the commands it
        suggests name, or None for the default one.
      clock: Monotonic time source.
    """
    log_path = console_log_path("eval", log_directory)
    shown_path = os.path.relpath(log_path)
    self._clock = clock
    self._lock = threading.Lock()
    self._progress = EvaluationProgress(
        [(setting, name) for setting, _, name in runs], clock(), max_retries
    )
    self._info = CallInfo(
        eval_name=eval_name,
        action_model=action_model,
        dataset=_dataset_label(runs),
        harness=harness,
        log_path=log_path if shown_path.startswith("..") else shown_path,
        command=shlex.join([*PROGRAM, *sys.argv[1:]]),
        viewer_address=viewer_address,
        output=output,
    )
    self._output = _OutputToLog(log_path)
    self._console = None
    self._live = None
    self._pipe = None
    self._run_output_start = 0
    self._abandoned = False

  @property
  def progress(self) -> EvaluationProgress | None:
    """The state of the call, as the events of the runners gave it.

    None once the display stopped after an internal error: it reads no
    events from then on, so the state no longer says how the runs ended.
    """
    return None if self._abandoned else self._progress

  def __enter__(self) -> ProgressDisplay:
    try:
      self._output.__enter__()
    except OSError as error:
      self._abandoned = True
      print(
          "The progress display is not shown, because the console log"
          f" {self._info.log_path} cannot be written ({error}). The full"
          " output is printed.",
          file=sys.stderr,
      )
      return self
    try:
      from multiverse_cli import views

      self._console = views.terminal_console(self._output.terminal)
      self._live = _live_view(self._console, self._view)
      self._live.start(refresh=True)
    except Exception as error:  # pylint: disable=broad-exception-caught
      self._abandon(error)
    return self

  def _view(self):
    """What the live display shows now; called from its refresh thread."""
    from multiverse_cli import views

    try:
      _fit_to_terminal(self._console)
      with self._lock:
        return views.progress_view(
            self._console, self._progress, self._info, self._clock()
        )
    except Exception:  # pylint: disable=broad-exception-caught
      return f"Full output: {self._info.log_path}"

  def _redraw(self) -> None:
    # Called from the thread that reads the events, so a change is on the
    # terminal at once and not at the next refresh.
    live = self._live
    if live is not None:
      try:
        live.refresh()
      except Exception:  # pylint: disable=broad-exception-caught
        pass

  def _on_event(self, event) -> None:
    with self._lock:
      self._progress.apply(event, self._clock())
    self._redraw()

  def _on_stop_signal(self) -> None:
    with self._lock:
      self._progress.stop_requested()
    self._redraw()

  def _release_terminal(self) -> None:
    if self._pipe is not None:
      pipe, self._pipe = self._pipe, None
      pipe.close()
    if self._live is not None:
      live, self._live = self._live, None
      live.stop()

  def _abandon(self, error: Exception) -> None:
    """Gives the terminal back after an error of the display itself."""
    self._abandoned = True
    try:
      self._release_terminal()
    except Exception:  # pylint: disable=broad-exception-caught
      pass
    self._output.__exit__(None, None, None)
    print(
        "The progress display stopped after an internal error"
        f" ({type(error).__name__}: {error}). The evaluation goes on and its"
        " output is printed here from now on. The output so far is in"
        f" {self._info.log_path}.",
        file=sys.stderr,
    )

  @_contained
  def images_built(self) -> None:
    """The images are built; the host dependencies are checked next."""
    with self._lock:
      self._progress.images_built(self._clock())

  @_contained
  def run_started(self, position: int) -> int | None:
    """Starts the run at the one-based `position` of the call.

    Returns:
      The descriptor that the runner of this run writes its events to. It
      stays open in this process until `run_finished`.
    """
    self._pipe = _EventPipe(self._on_event, self._on_stop_signal)
    self._run_output_start = self._output.position()
    with self._lock:
      self._progress.start_run(position, self._clock())
    return self._pipe.write_fd

  @_contained
  def run_finished(self, return_code: int, requested_signal) -> None:
    """Ends the current run with the exit status of its runner.

    Args:
      return_code: Exit status of the runner process.
      requested_signal: The signal that ended the run, or None.
    """
    pipe, self._pipe = self._pipe, None
    pipe.close()
    tail = output_tail(
        self._output.path, self._run_output_start, _RUNNER_LINES_ON_FAILURE
    )
    with self._lock:
      self._progress.finish_run(
          return_code, requested_signal is not None, self._clock(), tail
      )

  def __exit__(self, exc_type, exc_value, traceback) -> None:
    del exc_value, traceback
    if self._abandoned:
      return None
    from multiverse_cli import views

    try:
      try:
        self._release_terminal()
      finally:
        self._output.__exit__(None, None, None)
      _fit_to_terminal(self._console)
      if self._progress.phase == "runs":
        self._progress.finish()
        views.print_summary(self._console, self._progress, self._info)
      else:
        views.print_setup_failure(
            self._console,
            self._progress,
            self._info,
            output_tail(self._output.path, 0, _SETUP_LINES_ON_FAILURE),
            exc_type is not None and issubclass(exc_type, KeyboardInterrupt),
        )
    except Exception:  # pylint: disable=broad-exception-caught
      # The exit status of the command is decided by the evaluation, never
      # by a summary that could not be printed.
      pass
    finally:
      try:
        self._output.terminal.close()
      except (OSError, ValueError):
        pass
    return None


def progress_display_selected(
    full_output: bool, stream=None, environment=None
) -> bool:
  """Returns whether a call shows the progress display.

  It does when standard output is a terminal that can be drawn on and the
  full output was not asked for.

  Args:
    full_output: Whether --full_output was given.
    stream: The stream to look at, `sys.stdout` by default.
    environment: The environment to read TERM from, `os.environ` by default.
  """
  stream = sys.stdout if stream is None else stream
  environment = os.environ if environment is None else environment
  if full_output or environment.get("TERM") == "dumb":
    return False
  try:
    return bool(stream.isatty())
  except (AttributeError, ValueError):
    return False


def evaluation_display(
    runs,
    *,
    eval_name,
    action_model,
    harness,
    full_output: bool,
    viewer_address=None,
    max_retries: int = 0,
    output=None,
):
  """Returns the display of one `multiverse eval` call.

  Args:
    runs: The (task setting, dataset reference, run name) of each run.
    eval_name: The --eval_name of the call, if one was given.
    action_model: The action model of the call.
    harness: The harness of the call, or None for the bare harness.
    full_output: Whether --full_output was given.
    viewer_address: The address of the result viewer of the call, if one
      runs.
    max_retries: The --max_retries of the call.
    output: The absolute --output folder of the call, if one was given; the
      console log goes to its logs/.
  """
  if not progress_display_selected(full_output):
    return PlainOutput(runs, max_retries=max_retries)
  # Without --output the display keeps its own default folder.
  folder = (
      {"log_directory": os.path.join(output, "logs"), "output": output}
      if output
      else {}
  )
  return ProgressDisplay(
      runs,
      eval_name=eval_name,
      action_model=action_model,
      harness=harness,
      viewer_address=viewer_address,
      max_retries=max_retries,
      **folder,
  )


class SubmissionDisplay:
  """Draws one `multiverse submit` call on the terminal.

  While the display is entered, what the command prints goes to a console
  log in the log directory. The terminal shows one line that says what the
  command is doing, and at the end what the command reported: the checks, the
  entry and the files of a submission, or why there is none.

  The events do not tell the outcome of every call: a usage error and an
  error of the program end the command before it reports one. The output of
  such a call is printed as the command wrote it.
  """

  def __init__(self, log_directory=None, clock=time.monotonic):
    """Creates the display of a call.

    Args:
      log_directory: Where the console log goes, by default output/logs of
        the checkout.
      clock: Monotonic time source.
    """
    self._clock = clock
    self._lock = threading.Lock()
    self._progress = SubmissionProgress(clock())
    self._output = _OutputToLog(console_log_path("submit", log_directory))
    self._console = None
    self._live = None
    self._pipe = None
    self._return_code = None

  def __enter__(self) -> SubmissionDisplay:
    try:
      self._output.__enter__()
    except OSError as error:
      self._not_shown(
          f"the console log {self._output.path} cannot be written ({error})"
      )
      return self
    try:
      from multiverse_cli import views

      self._console = views.terminal_console(self._output.terminal)
      self._live = _live_view(self._console, self._view)
      self._live.start(refresh=True)
      self._pipe = _EventPipe(self._on_event, lambda: None)
    except Exception as error:  # pylint: disable=broad-exception-caught
      self._release_terminal()
      self._output.terminal.close()
      self._not_shown(f"of an internal error ({type(error).__name__}: {error})")
    return self

  def _not_shown(self, cause: str) -> None:
    self._console = None
    print(
        f"The display of the submission is not shown, because {cause}. The"
        " full output is printed.",
        file=sys.stderr,
    )

  @property
  def progress_fd(self) -> int | None:
    """The descriptor that the command writes its events to.

    None when the display is not shown; the command then gets no pipe and
    prints to the terminal as it always has.
    """
    return None if self._pipe is None else self._pipe.write_fd

  def _view(self):
    """The line the display shows now; called from its refresh thread."""
    from multiverse_cli import views

    try:
      _fit_to_terminal(self._console)
      with self._lock:
        return views.submission_view(
            self._console, self._progress, self._clock()
        )
    except Exception:  # pylint: disable=broad-exception-caught
      return ""

  def _on_event(self, event) -> None:
    with self._lock:
      self._progress.apply(event)

  def _release_terminal(self) -> None:
    """Reads the last events, ends the drawing and restores the output."""
    try:
      if self._pipe is not None:
        pipe, self._pipe = self._pipe, None
        pipe.close()
      if self._live is not None:
        live, self._live = self._live, None
        live.stop()
    finally:
      self._output.__exit__(None, None, None)

  def finished(self, return_code: int) -> None:
    """The command has ended with this exit status."""
    self._return_code = return_code

  def _print_outcome(self) -> None:
    from multiverse_cli import views

    _fit_to_terminal(self._console)
    if self._progress.tells_the_outcome(self._return_code):
      try:
        views.print_submission(self._console, self._progress)
        return
      except Exception as error:  # pylint: disable=broad-exception-caught
        # What the command printed says the same.
        self._not_shown(
            f"of an internal error ({type(error).__name__}: {error})"
        )
    with open(self._output.path, "rb") as log:
      self._output.terminal.write(log.read().decode("utf-8", errors="replace"))
    self._output.terminal.flush()

  def __exit__(self, exc_type, exc_value, traceback) -> None:
    del exc_value, traceback
    if self._console is None:
      return None
    try:
      self._release_terminal()
      # A call that was interrupted has no outcome to show.
      if exc_type is None and self._return_code is not None:
        self._print_outcome()
    except Exception:  # pylint: disable=broad-exception-caught
      # The exit status of the command is the one of the submission, never
      # that of an outcome that could not be printed.
      pass
    finally:
      try:
        self._output.terminal.close()
      except (OSError, ValueError):
        pass
    return None


def submission_display(
    arguments, stream=None, environment=None, log_directory=None
):
  """Returns the display of one `multiverse submit` call, or None.

  The display is shown when standard output is a terminal that can be drawn
  on. Elsewhere, and for the help of the command, there is none: the command
  prints as it always has.

  Args:
    arguments: The arguments of the call.
    stream: The stream to look at, `sys.stdout` by default.
    environment: The environment to read TERM from, `os.environ` by default.
    log_directory: Where the console log goes, by default output/logs of the
      checkout.
  """
  if {"-h", "--help"} & set(arguments):
    return None
  if not progress_display_selected(False, stream, environment):
    return None
  # Without --output the display keeps its own default folder.
  return SubmissionDisplay(
      **({"log_directory": log_directory} if log_directory else {})
  )
