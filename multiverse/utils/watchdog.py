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

"""Liveness-based watchdog that interrupts hung evaluation runs.

Per-call SDK timeouts protect the LLM HTTP path, but they don't catch hangs
elsewhere: pre-flight client construction, scenario/DB priming that talks to
external services, slow-drip HTTP reads where every recv() resets the SDK's
read timer, or tokenization paths that run before the timeout-protected SDK
call. A run can sit in any of those for the full container budget.

This watchdog distinguishes "running for a long time" from "hung." Active
operations heartbeat via TimingCollector.time_phase / time_call. A hung path
emits no heartbeats, and the watchdog raises TimeoutError on the main thread
once the inactivity gap exceeds the configured threshold. Long but
progressing runs are unaffected.

Linux only. Uses signal.pthread_kill + a SIGUSR1 handler to deliver the
exception. On other platforms it is a no-op.

Enabled with the environment variable MULTIVERSE_WATCHDOG_ENABLED=true.
"""

from __future__ import annotations

import os
import signal
import sys
import threading
import time
from typing import Optional

_ENV_FLAG = "MULTIVERSE_WATCHDOG_ENABLED"


def _is_enabled() -> bool:
  return os.environ.get(_ENV_FLAG, "").strip().lower() in ("1", "true", "yes")


def _is_supported_platform() -> bool:
  # signal.pthread_kill exists on Unix; we additionally restrict to Linux
  # where SIGUSR1 + signal.signal-from-thread behaves predictably under
  # the conditions our containers run in.
  return sys.platform.startswith("linux") and hasattr(signal, "pthread_kill")


class WatchdogTimeout(TimeoutError):
  """Raised on the main thread when the watchdog detects inactivity.

  Subclasses TimeoutError so the existing rotatable-error classification
  in is_rotatable_error() and the retry layer treat it like any other
  network-stall timeout.
  """


class _Watchdog:
  """Singleton liveness monitor.

  The orchestration entry point calls start(); each progress hook (LLM
  call return, tool return, phase boundary) calls heartbeat(); the entry
  point calls stop() on cleanup.
  """

  _instance: Optional["_Watchdog"] = None
  _instance_lock = threading.Lock()

  def __new__(cls):
    if cls._instance is None:
      with cls._instance_lock:
        if cls._instance is None:
          cls._instance = super().__new__(cls)
          cls._instance._initialized = False
    return cls._instance

  def __init__(self):
    if getattr(self, "_initialized", False):
      return
    self._initialized = True
    self._lock = threading.Lock()
    self._last_heartbeat: float = 0.0
    self._threshold: float = 0.0
    self._target_thread_id: Optional[int] = None
    self._stop_event = threading.Event()
    self._poller: Optional[threading.Thread] = None
    self._previous_handler = None
    self._fired = False

  def heartbeat(self) -> None:
    """Update the last-progress timestamp.

    Called from TimingCollector.time_phase / time_call so every named
    phase or LLM/tool call automatically signals progress. Cheap: one
    time.monotonic() call under a lock.
    """
    if self._poller is None:
      return
    with self._lock:
      self._last_heartbeat = time.monotonic()

  def start(self, threshold_seconds: float, *, force: bool = False) -> bool:
    """Begin monitoring. Returns True if the watchdog is now active.

    Returns False (no-op) if the env flag is disabled, the platform
    doesn't support signal-based interrupt, or a watchdog is already
    running. Pass force=True from tests to bypass the env flag check.
    """
    if not force and not _is_enabled():
      return False
    if not _is_supported_platform():
      return False
    if self._poller is not None and self._poller.is_alive():
      return False

    self._threshold = float(threshold_seconds)
    self._target_thread_id = threading.get_ident()
    self._fired = False
    self._stop_event.clear()
    with self._lock:
      self._last_heartbeat = time.monotonic()

    self._previous_handler = signal.signal(signal.SIGUSR1, self._handle_signal)

    self._poller = threading.Thread(
        target=self._poll_loop,
        name="multiverse-watchdog",
        daemon=True,
    )
    self._poller.start()
    return True

  def stop(self) -> None:
    """Tear down monitoring. Safe to call when not started."""
    if self._poller is None:
      return
    self._stop_event.set()
    self._poller.join(timeout=2.0)
    self._poller = None
    if self._previous_handler is not None:
      signal.signal(signal.SIGUSR1, self._previous_handler)
      self._previous_handler = None
    self._target_thread_id = None

  def _poll_loop(self) -> None:
    # Poll once per second. Cheaper than scheduling a one-shot timer
    # because heartbeats reset the deadline; a polling loop reads the
    # latest timestamp without needing to coordinate timer cancellation.
    while not self._stop_event.wait(1.0):
      with self._lock:
        last = self._last_heartbeat
        threshold = self._threshold
      if last <= 0 or threshold <= 0:
        continue
      gap = time.monotonic() - last
      if gap < threshold:
        continue
      if self._fired:
        continue
      self._fired = True
      self._fire()
      return

  def _fire(self) -> None:
    target = self._target_thread_id
    if target is None:
      return
    try:
      print(
          f"[watchdog] Inactivity exceeded {self._threshold:.0f}s; "
          "interrupting main thread.",
          flush=True,
      )
      signal.pthread_kill(target, signal.SIGUSR1)
    except Exception as exc:
      print(f"[watchdog] failed to deliver SIGUSR1: {exc}", flush=True)

  def _handle_signal(self, signum, frame):  # pragma: no cover - signal path
    raise WatchdogTimeout(
        f"Evaluation hung: no progress for {self._threshold:.0f}s "
        "(no LLM call return, tool return, or phase transition)."
    )


# Module-level singleton accessor — keeps the heartbeat call site short.
_watchdog = _Watchdog()


def heartbeat() -> None:
  _watchdog.heartbeat()


def start(threshold_seconds: float, *, force: bool = False) -> bool:
  return _watchdog.start(threshold_seconds, force=force)


def stop() -> None:
  _watchdog.stop()


def is_running() -> bool:
  return _watchdog._poller is not None and _watchdog._poller.is_alive()
