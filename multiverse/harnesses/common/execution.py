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

"""Shared execution state for external harness turns."""

import time
from typing import Any

from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import UnscoredExecutionError

MODEL_CALL_WATCHDOG_JOIN_TIMEOUT_SECONDS = 2.0


class ModelCallWatchdog:
  """Shared mid-turn model-call enforcement for harness backends.

  While a harness turn is in flight (a single blocking HTTP call), a daemon
  thread polls `poll_usage` — returning (used_tokens, used_model_calls) —
  every `poll_interval` seconds. When the call cap trips, it records the
  values, calls `abort` once to cancel the in-flight turn, and stops.

  `raise_if_tripped()` raises the canonical RuntimeError whose message text
  downstream classification maps to model_call_budget. Do not reword it.

  Replaces three near-identical inline copies (OpenCode/OpenClaw/Hermes)
  that had started to drift. Use as a context manager around the blocking
  send; `__exit__` stops the thread.
  """

  def __init__(
      self,
      label: str,
      poll_usage,
      abort,
      max_model_calls=None,
      poll_interval: float = 1.0,
      wait_first: bool = False,
      track_progress: bool = False,
      clock=None,
  ):
    import threading as _threading

    self.label = label
    self._poll_usage = poll_usage
    self._abort = abort
    self.max_model_calls = max_model_calls
    self._poll_interval = poll_interval
    self._wait_first = wait_first
    self._track_progress = track_progress
    self._clock = clock or time.monotonic
    self._stop_evt = _threading.Event()
    self._lock = _threading.Lock()
    self._thread = None
    self.calls_over = False
    self.calls_used = 0
    # Freshest successful poll, retained on EVERY iteration (not just on a
    # trip). The abort/timeout usage stashes read these so they don't depend
    # on a post-abort fresh read that fails once the container is torn down.
    # Monotonic — usage only grows within a task — so a transient 0 from a
    # poll hiccup can't clobber a good value. Cumulative (not per-turn).
    self.last_tokens = 0
    self.last_calls = 0
    # Progress is meaningful only relative to a successful pre-turn baseline.
    # A first successful poll after the turn has started becomes the baseline;
    # it is never misrepresented as current-turn activity.
    self.baseline_tokens = None
    self.baseline_calls = None
    self.last_poll_at = None
    self.last_progress_at = None
    self.progress_timing_unavailable = False
    # Cumulative-counter restarts (a hermes session rollover mid-turn resets
    # state.db usage) are folded into these offsets so effective counters
    # stay monotonic and recency evidence survives the rollover, instead of
    # latching "recency unknowable" for the remainder of the turn.
    self._offset_tokens = 0
    self._offset_calls = 0

  def __enter__(self):
    import threading as _threading

    if self._track_progress:
      self.prime()
    if self.max_model_calls or self._track_progress:
      self._thread = _threading.Thread(target=self._run, daemon=True)
      self._thread.start()
    return self

  def __exit__(self, exc_type, exc, tb):
    self.stop()
    return False

  def stop(self):
    self._stop_evt.set()
    if self._thread is not None:
      self._thread.join(timeout=MODEL_CALL_WATCHDOG_JOIN_TIMEOUT_SECONDS)

  def _run(self):
    if self._wait_first and self._stop_evt.wait(self._poll_interval):
      return
    while not self._stop_evt.is_set():
      reading = self.poll_once()
      if reading is None:
        used_tokens, used_calls = 0, 0
      else:
        used_tokens, used_calls = reading
      over_calls = bool(
          self.max_model_calls and used_calls > self.max_model_calls
      )
      if over_calls:
        self.calls_over, self.calls_used = over_calls, used_calls
        try:
          self._abort()
        except Exception as e:  # noqa: BLE001
          print(f"{self.label} watchdog abort failed: {e}")
        return
      if self._stop_evt.wait(self._poll_interval):
        return

  def prime(self) -> bool:
    """Capture the cumulative pre-turn baseline without claiming progress."""
    return self.poll_once() is not None

  def poll_once(self):
    """Poll and retain one trusted cumulative usage reading.

    ``None`` means the adapter could not read its native counter. It is not
    converted to zero: doing that would make a later recovery look like new
    model activity even when the recovered count came from an earlier turn.
    """
    try:
      reading = self._poll_usage()
      if reading is None:
        return None
      used_tokens, used_calls = reading
      used_tokens = max(0, int(used_tokens or 0))
      used_calls = max(0, int(used_calls or 0))
    except Exception:  # noqa: BLE001 — poll hiccups must not kill the dog
      return None

    observed_at = self._clock()
    with self._lock:
      # A slow native poll may return after the blocking turn has already hit
      # its deadline and stop() has frozen the evidence boundary. Never let a
      # post-boundary read retroactively make that deadline look active.
      if self._stop_evt.is_set():
        return None
      if (
          used_tokens == 0
          and used_calls == 0
          and (self.last_tokens or self.last_calls)
      ):
        # An all-zero read after real usage is the adapters' known hiccup
        # shape (e.g. the hermes bridge's zero-shaped fallback dict), not a
        # counter restart. It carries no information either way.
        return None
      eff_tokens = used_tokens + self._offset_tokens
      eff_calls = used_calls + self._offset_calls
      if eff_tokens < self.last_tokens or eff_calls < self.last_calls:
        # The native cumulative counters restarted (hermes rolls to a new
        # state.db session mid-turn and its usage restarts low). Fold the
        # pre-restart totals into the offsets: effective counters stay
        # monotonic and the fresh reading is real, attributable activity.
        self._offset_tokens = self.last_tokens
        self._offset_calls = self.last_calls
        eff_tokens = used_tokens + self._offset_tokens
        eff_calls = used_calls + self._offset_calls
      if self.baseline_tokens is None:
        self.baseline_tokens = eff_tokens
        self.baseline_calls = eff_calls
      elif eff_tokens > self.last_tokens or eff_calls > self.last_calls:
        # A recovered poll after a long observability gap proves only that
        # progress happened sometime during the gap, not that it was recent.
        # Require adjacent successful polls before using the newer reading as
        # active-at-deadline evidence.
        if (
            self.last_poll_at is not None
            and observed_at - self.last_poll_at <= 2 * self._poll_interval
        ):
          self.last_progress_at = observed_at
        else:
          self.progress_timing_unavailable = True
      # Counters are cumulative. Ignore a transient regression rather than
      # letting it erase the last trusted observation.
      self.last_tokens = max(self.last_tokens, eff_tokens)
      self.last_calls = max(self.last_calls, eff_calls)
      self.last_poll_at = observed_at
    return eff_tokens, eff_calls

  @property
  def progress_tokens(self) -> int:
    with self._lock:
      if self.baseline_tokens is None:
        return 0
      return max(0, self.last_tokens - self.baseline_tokens)

  @property
  def progress_calls(self) -> int:
    with self._lock:
      if self.baseline_calls is None:
        return 0
      return max(0, self.last_calls - self.baseline_calls)

  def deadline_progress_state(self) -> str:
    """Return the bounded evidence state used for a hard turn deadline."""
    with self._lock:
      if self.baseline_calls is None:
        return "usage_unavailable"
      if self.last_progress_at is None:
        if self.progress_timing_unavailable:
          return "progress_timing_unavailable"
        return "no_progress"
      age = max(0.0, self._clock() - self.last_progress_at)
    # Three polling intervals tolerate ordinary scheduler jitter while making
    # "active" a conservative, directly observed claim.
    if age <= 3 * self._poll_interval:
      return "recent_progress"
    return "stale_progress"

  def raise_for_turn_deadline(self, *, seconds: int, cause=None):
    """Classify a wall deadline from trusted, per-turn progress evidence.

    Observed counter movement proves the model stack was working inside this
    turn, and the deadline is the benchmark's own limit — so both recent and
    stale progress are the scoreable ``turn_deadline`` outcome. Counters only
    move on model-call completion, which made "stale" a coin flip on where
    inside a long in-flight call the deadline landed; the slow 2-hour tasks
    that hit the deadline almost always land mid-call. States with no
    observed progress at all remain deliberately unresolved: elapsed wall
    time alone is not proof of retryable infra.
    """
    state = self.deadline_progress_state()
    if state in ("recent_progress", "stale_progress"):
      activity = (
          "remained active"
          if state == "recent_progress"
          else "had made observed progress (deadline landed mid-call)"
      )
      error = UnscoredExecutionError(
          error_kind="turn_deadline",
          phase="model_call",
          detail=(
              "turn deadline exceeded:"
              f" {self.label} {activity} at {seconds}s"
              f" (observed calls={self.progress_calls},"
              f" tokens={self.progress_tokens})"
          ),
      )
    else:
      error = HarnessInternalError(
          harness=self.label,
          error_kind=f"turn_deadline_{state}",
      )
    if cause is not None:
      raise error from cause
    raise error

  def raise_if_tripped(self, cause=None):
    """Raise the mapped error if the model-call cap tripped.

    `cause` chains the original exception when a budget abort surfaced as a
    transport error (e.g. ConnectionError after the container was killed
    mid-call) so the budget reason wins over a generic infra classification.
    """
    if self.calls_over:
      msg = (
          f"{self.label} model-call budget exceeded (budget:"
          f" {self.max_model_calls}, used: {self.calls_used})"
      )
      print(f"{self.label} model-call-over: {msg}")
      if cause is not None:
        raise RuntimeError(msg) from cause
      raise RuntimeError(msg)


class HarnessToolExecutionContext:
  """Mirrors AdkToolExecutionContext for tracking tool calls from harness."""

  def __init__(self):
    self.tool_calls = []
    self.tool_results = []
    self.tool_call_evidence = []
    self.tool_call_request_args = {}

  def add_call(
      self,
      name: str,
      args: dict,
      tool_id: str,
      evidence: dict | None = None,
      request_args: dict | None = None,
  ):
    self.tool_calls.append({"name": name, "args": args, "id": tool_id})
    self.tool_call_evidence.append(evidence)
    self.tool_call_request_args[tool_id] = (
        request_args if request_args is not None else args
    )

  def add_result(self, name: str, result: Any, tool_id: str):
    self.tool_results.append({
        "function_name": name,
        "response": result,
        "id": tool_id,
        "status": "success",
    })

  def clear(self):
    self.tool_calls.clear()
    self.tool_results.clear()
    self.tool_call_evidence.clear()
    self.tool_call_request_args.clear()
