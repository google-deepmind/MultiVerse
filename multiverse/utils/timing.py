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

"""Lightweight timing instrumentation for the evaluation pipeline."""

from collections import defaultdict
from contextlib import contextmanager
import threading
import time as _time

from multiverse.utils import watchdog as _watchdog


def _make_clock():
  """Capture perf_counter in a closure to hide it from freezegun's module scanner."""
  _real = _time.perf_counter

  def clock():
    return _real()

  return clock


_clock = _make_clock()

# Public alias for deadline arithmetic that must stay on real elapsed time
# while a task's freezegun clock is active.
real_clock = _clock


class TimingCollector:
  """Collects timing data across the evaluation pipeline."""

  _instance = None
  _lock = threading.Lock()

  def __new__(cls):
    if cls._instance is None:
      with cls._lock:
        if cls._instance is None:
          cls._instance = super().__new__(cls)
          cls._instance._entries = []
          cls._instance._phases = {}
          cls._instance._data_lock = threading.Lock()
    return cls._instance

  def record(self, label: str, duration: float):
    with self._data_lock:
      self._entries.append((label, duration))

  def record_phase(self, phase: str, duration: float):
    with self._data_lock:
      self._phases[phase] = self._phases.get(phase, 0.0) + duration

  @contextmanager
  def time_phase(self, phase: str):
    # Heartbeat on entry and exit so the watchdog sees progress at every
    # phase boundary. A no-op when the watchdog is not running.
    _watchdog.heartbeat()
    start = _clock()
    try:
      yield
    finally:
      self.record_phase(phase, _clock() - start)
      _watchdog.heartbeat()

  @contextmanager
  def time_call(self, label: str):
    # Same heartbeat hooks as time_phase. Every llm:* and tool:* call
    # transition is therefore observed by the watchdog.
    _watchdog.heartbeat()
    start = _clock()
    try:
      yield
    finally:
      self.record(label, _clock() - start)
      _watchdog.heartbeat()

  def summary(self) -> str:
    with self._data_lock:
      phases = dict(self._phases)
      entries = list(self._entries)

    lines = ["\n===== TIMING SUMMARY ====="]
    if phases:
      lines.append("\n-- Phases --")
      for phase, dur in phases.items():
        lines.append(f"  {phase}: {dur:.1f}s")
    if entries:
      lines.append(f"\n-- LLM & Tool Calls ({len(entries)} total) --")
      groups = defaultdict(list)
      for label, dur in entries:
        groups[label].append(dur)
      for label, durs in sorted(groups.items()):
        total = sum(durs)
        avg = total / len(durs)
        lines.append(
            f"  {label}: {len(durs)} calls, total={total:.1f}s, avg={avg:.1f}s,"
            f" max={max(durs):.1f}s"
        )
    lines.append("==========================\n")
    return "\n".join(lines)

  def reset(self):
    with self._data_lock:
      self._entries.clear()
      self._phases.clear()


timing = TimingCollector()


class AccumulatedTimer:
  """Cumulative wall-clock measurement for agent task execution.

  Unlike time_phase (which times one block) this accumulates time across
  many `tick()` blocks scattered through a loop, so the metric covers only
  the agent's work — not surrounding evaluation/assertion logic that
  shares the same loop body.

  This records timing only. It does not impose a benchmark deadline or affect
  scoring.
  """

  def __init__(self, phase: str):
    self.phase = phase
    self._accumulated = 0.0

  @property
  def elapsed(self) -> float:
    """Seconds of agent work accumulated so far.

    This includes only `tick()`-wrapped agent work and excludes surrounding
    evaluation/assertion logic.
    """
    return self._accumulated

  @contextmanager
  def tick(self, phase: str = None):
    """Time the block; add elapsed to this metric and the timing summary.

    Pass an explicit `phase` when the same timer wraps blocks of
    different kinds — e.g. in the MT loop the timer spans both the
    user-sim and action-agent calls, but each must be recorded under its
    own label so the timing summary stays accurate.
    """
    start = _clock()
    try:
      yield
    finally:
      elapsed = _clock() - start
      self._accumulated += elapsed
      timing.record_phase(phase or self.phase, elapsed)


class ModelCallBudgetExceeded(Exception):
  """Raised when a task's cumulative model invocations exceed the budget.

  Caught in the ST/MT loops and recorded as `model_execution_error`. The
  message intentionally avoids any transient-infra phrase so error_gate
  classifies the sample as a real agent failure (not a re-runnable skip).
  """


class ModelCallBudget:
  """Cumulative model-invocation budget for agent task execution.

  The unit is "one model invocation" — one LLM generation, regardless of how
  many tool calls it emitted (a parallel
  batch is still one step) and regardless of whether it called a tool at all
  (a text-only / final-answer generation still counts). This is the only
  agent-neutral unit available: every agent, to do anything, must call the
  model, and one call is one step. It deliberately differs from the
  `ai`-message count derived from history, which over-counts ADK (one message
  per tool call) and under-counts harnesses (text-only turns dropped).

  Agents call `add(n)` after each model call with the number of invocations
  that call represents (1 for the LLM agent; the per-step total for ADK /
  harness step() calls that run many invocations internally); the ST/MT loops
  call `check()` to abort early when the limit is exceeded. For agents that
  run the whole task inside one step() (ADK, harness), an in-agent check on
  the same limit is wired up (ADK event loop, OpenHands/OpenCode/OpenClaw
  watchdogs) so mid-task termination is possible rather than only post-hoc.
  """

  def __init__(self, phase: str, budget_model_calls):
    self.phase = phase
    # None / falsy budget → unlimited (no enforcement). Keeps callers that
    # never set a budget from crashing.
    self.budget_model_calls = (
        int(budget_model_calls) if budget_model_calls else None
    )
    self.used = 0

  def add(self, steps: int) -> None:
    """Add this call's model invocations to the running total."""
    self.used += int(steps or 0)

  def over(self) -> bool:
    if self.budget_model_calls is None:
      return False
    return self.used > self.budget_model_calls

  def reason(self) -> str:
    return (
        f"{self.phase} model-call budget exceeded (budget:"
        f" {self.budget_model_calls}, used: {self.used})"
    )

  def check(self) -> None:
    """Raise ModelCallBudgetExceeded if cumulative steps exceed the budget."""
    if self.over():
      raise ModelCallBudgetExceeded(self.reason())
