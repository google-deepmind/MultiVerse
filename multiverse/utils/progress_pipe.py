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

"""The pipe on which a process reports events to the command that started it."""

from __future__ import annotations

import functools
import json
import os
import stat
import threading

# Environment variable through which a `multiverse` command hands the process
# it starts the write end of its progress pipe. `multiverse_cli.commands` holds
# the same name; that package does not import this code, and a test compares
# the two.
PROGRESS_FD_ENV = "MULTIVERSE_PROGRESS_FD"

# Version of the event lines. Every line carries it as "v".
EVENT_VERSION = 1


def reporting(method):
  """Makes an event method do nothing without a reader, and never raise.

  Any error while an event is built or written ends the reporting, and the
  work of the process goes on.
  """

  @functools.wraps(method)
  def report(self, *args, **kwargs) -> None:
    if self._descriptor is None:
      return
    try:
      method(self, *args, **kwargs)
    except Exception:  # pylint: disable=broad-exception-caught
      self._descriptor = None

  return report


class ProgressPipe:
  """Reports the events of this process as a JSON object on each line.

  The lines go to the pipe that the command reads for its display. Without
  that pipe every method returns at once, so a process that nobody watches
  does no extra work.
  """

  def __init__(self, descriptor: int | None = None):
    """Creates a reporter.

    Args:
      descriptor: Write end of the progress pipe, or None to report nothing.
    """
    self._descriptor = descriptor
    self._lock = threading.Lock()

  @classmethod
  def from_environment(cls, environment=None):
    """Creates the reporter of this process and takes its pipe.

    The variable is removed, and the pipe is closed to child processes, so
    neither a container nor a helper process can write to it. The pipe is
    also made non-blocking: a reader that stopped reading ends the reporting
    and cannot hold up the process.

    Args:
      environment: The environment to read, `os.environ` by default.
    """
    environment = os.environ if environment is None else environment
    raw_descriptor = environment.pop(PROGRESS_FD_ENV, None)
    if raw_descriptor is None:
      return cls()
    try:
      descriptor = int(raw_descriptor)
      if not stat.S_ISFIFO(os.fstat(descriptor).st_mode):
        return cls()
      os.set_inheritable(descriptor, False)
      os.set_blocking(descriptor, False)
    except (OSError, ValueError):
      return cls()
    return cls(descriptor)

  @property
  def enabled(self) -> bool:
    """Whether events are still written."""
    return self._descriptor is not None

  def _write(self, event: str, **fields) -> None:
    line = (
        json.dumps(
            {"v": EVENT_VERSION, "event": event, **fields},
            separators=(",", ":"),
        ).encode("ascii")
        + b"\n"
    )
    with self._lock:
      # One write for one line: threads report on their own, and a line that
      # fits the pipe is written whole or not at all.
      if os.write(self._descriptor, line) != len(line):
        raise OSError("progress event was written in part")

  @reporting
  def report(self, event: str, **fields) -> None:
    """Reports one event with the facts that belong to it."""
    self._write(event, **fields)
