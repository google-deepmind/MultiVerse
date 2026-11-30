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

"""The result viewer that `multiverse eval` runs beside its evaluation."""

from __future__ import annotations

import ctypes
import os
import signal
import socket
import subprocess
import sys
import time

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 5000

# Ports tried from the requested one on, and how long the viewer may take to
# listen. It imports the code that reads results, which takes a few seconds.
_PORTS_TRIED = 50
_SECONDS_TO_LISTEN = 30.0
_SECONDS_TO_STOP = 5.0

_ALL_INTERFACES = ("0.0.0.0", "::", "")


def free_port(host: str, first: int) -> int:
  """Returns `first`, or the next port after it that nothing listens on.

  Args:
    host: The address the viewer will listen on.
    first: The port that was asked for.

  Raises:
    OSError: None of the ports tried is free, or the host cannot be bound.
  """
  family = socket.AF_INET6 if ":" in host else socket.AF_INET
  last_error = None
  for port in range(first, min(first + _PORTS_TRIED, 65536)):
    with socket.socket(family, socket.SOCK_STREAM) as probe:
      probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
      try:
        probe.bind((host, port))
      except OSError as error:
        last_error = error
        continue
      return port
  raise OSError(
      f"no free port from {first} to {first + _PORTS_TRIED - 1} on"
      f" {host or 'every address'}: {last_error}"
  )


def shown_address(host: str, port: int) -> str:
  """Returns the address to open in a browser for a viewer on host and port.

  A viewer that listens on every address is reached under the address of
  this machine, which is the one its outgoing connections use. No packet is
  sent to find it.
  """
  if host in _ALL_INTERFACES:
    try:
      with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as outgoing:
        outgoing.connect(("192.0.2.1", 9))
        host = outgoing.getsockname()[0]
    except OSError:
      host = socket.gethostname()
  if ":" in host:
    host = f"[{host}]"
  return f"http://{host}:{port}"


def _end_with_parent() -> None:
  """Asks Linux to end this process when its parent is gone.

  The viewer is stopped when the command ends. This covers a command that
  was killed and could not stop it.
  """
  try:
    ctypes.CDLL("libc.so.6", use_errno=True).prctl(1, signal.SIGTERM)
  except OSError:
    pass


class ResultViewer:
  """Runs the result viewer of one evaluation for as long as it is entered.

  `address` is the address of the viewer once it listens, and None when it
  could not be started; `problem` then says why. A viewer that cannot be
  started never stops the evaluation.
  """

  def __init__(
      self,
      evaluation: str,
      *,
      host: str = DEFAULT_HOST,
      port: int = DEFAULT_PORT,
      log_path: str,
      command=None,
      output: str | None = None,
  ):
    """Creates the viewer of an evaluation without starting it.

    Args:
      evaluation: The name of the evaluation, as `multiverse view` takes it.
      host: The address to listen on.
      port: The port to listen on; the next free one is used if it is taken.
      log_path: The file that receives what the viewer prints.
      command: The command that serves `evaluation` on a host and a port, as
        a function of the three. Replaced in tests.
      output: The --output folder of the evaluation, if one was given.
    """
    self._evaluation = evaluation
    self._host = host
    self._port = port
    self._log_path = log_path
    self._command = command or _viewer_command
    self._output = output
    self._process = None
    self._log = None
    self.address: str | None = None
    self.problem: str | None = None

  def __enter__(self) -> ResultViewer:
    try:
      port = free_port(self._host, self._port)
      os.makedirs(os.path.dirname(self._log_path), exist_ok=True)
      self._log = open(self._log_path, "ab")
      command = self._command(self._evaluation, self._host, port)
      if self._output:
        command = [*command, "--output", self._output]
      self._process = subprocess.Popen(
          command,
          stdin=subprocess.DEVNULL,
          stdout=self._log,
          stderr=subprocess.STDOUT,
          preexec_fn=_end_with_parent,
      )
    except OSError as error:
      self.problem = str(error)
      self._close()
      return self
    if self._listens(port):
      self.address = shown_address(self._host, port)
    else:
      self.problem = f"it did not start; see {self._log_path}"
      self._close()
    return self

  def __exit__(self, *_exc) -> None:
    self._close()

  def _listens(self, port: int) -> bool:
    """Waits until the viewer accepts connections, or has ended."""
    target = "127.0.0.1" if self._host in _ALL_INTERFACES else self._host
    deadline = time.monotonic() + _SECONDS_TO_LISTEN
    while time.monotonic() < deadline:
      if self._process.poll() is not None:
        return False
      try:
        with socket.create_connection((target, port), timeout=0.5):
          return True
      except OSError:
        time.sleep(0.2)
    return False

  def _close(self) -> None:
    if self._process is not None and self._process.poll() is None:
      self._process.terminate()
      try:
        self._process.wait(timeout=_SECONDS_TO_STOP)
      except subprocess.TimeoutExpired:
        self._process.kill()
        self._process.wait()
    self._process = None
    if self._log is not None:
      self._log.close()
      self._log = None


def _viewer_command(evaluation: str, host: str, port: int) -> list[str]:
  return [
      sys.executable,
      "-m",
      "multiverse.results.viewer",
      evaluation,
      "--host",
      host,
      "--port",
      str(port),
      # The evaluation has not written anything yet when its viewer starts.
      "--await_runs",
  ]
