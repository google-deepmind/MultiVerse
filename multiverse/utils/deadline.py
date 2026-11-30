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

"""Monotonic absolute-deadline helpers for bounded runtime operations."""

from contextlib import contextmanager
from contextvars import ContextVar
import math
import time
from typing import Iterator

_CURRENT_DEADLINE: ContextVar[float | None] = ContextVar(
    "multiverse_absolute_deadline", default=None
)


def monotonic_now() -> float:
  """Return an advancing clock even while task wall time is frozen."""
  return time.clock_gettime(time.CLOCK_MONOTONIC)


def deadline_after(seconds: float) -> float:
  """Return an absolute monotonic deadline ``seconds`` from now."""
  if (
      isinstance(seconds, bool)
      or not isinstance(seconds, (int, float))
      or not math.isfinite(seconds)
      or seconds <= 0
  ):
    raise ValueError("deadline duration must be a positive finite number")
  return monotonic_now() + float(seconds)


def earlier_deadline(*deadlines: float | None) -> float | None:
  """Return the earliest supplied deadline, ignoring ``None`` values."""
  concrete = [float(value) for value in deadlines if value is not None]
  if not concrete:
    return None
  if not all(math.isfinite(value) for value in concrete):
    raise ValueError("absolute deadlines must be finite")
  return min(concrete)


def remaining_seconds(deadline: float | None) -> float | None:
  """Return non-negative time remaining until ``deadline``."""
  if deadline is None:
    return None
  if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
    raise ValueError("absolute deadline must be finite")
  return max(0.0, float(deadline) - monotonic_now())


def current_deadline() -> float | None:
  """Return the innermost active operation deadline, if any."""
  return _CURRENT_DEADLINE.get()


def current_request_timeout(default_seconds: float) -> float:
  """Cap a provider request timeout by the active absolute deadline."""
  if (
      isinstance(default_seconds, bool)
      or not isinstance(default_seconds, (int, float))
      or not math.isfinite(default_seconds)
      or default_seconds <= 0
  ):
    raise ValueError("default request timeout must be a positive finite number")
  remaining = remaining_seconds(current_deadline())
  if remaining is None:
    return float(default_seconds)
  # SDKs reject zero timeouts. The owner checks expiry immediately before
  # admission; this floor handles only the tiny race between that check and
  # request construction without granting a fresh timeout window.
  return max(0.001, min(float(default_seconds), remaining))


@contextmanager
def scoped_deadline(deadline: float | None) -> Iterator[float | None]:
  """Expose the earliest nested deadline to provider client adapters."""
  effective = earlier_deadline(current_deadline(), deadline)
  token = _CURRENT_DEADLINE.set(effective)
  try:
    yield effective
  finally:
    _CURRENT_DEADLINE.reset(token)
