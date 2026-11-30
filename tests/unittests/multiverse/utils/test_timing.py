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

"""Unit tests for timing and model-call-cap primitives."""

import pytest

from multiverse.utils.timing import AccumulatedTimer
from multiverse.utils.timing import ModelCallBudget
from multiverse.utils.timing import ModelCallBudgetExceeded


def test_accumulated_timer_elapsed_reflects_tick_time():
  """Only tick-wrapped agent time contributes to the reported duration."""
  timer = AccumulatedTimer("task_execution_loop")
  assert timer.elapsed == 0.0
  with timer.tick():
    pass
  assert timer.elapsed == timer._accumulated
  assert timer.elapsed >= 0.0


def test_model_call_budget_accumulates_and_trips_over_strictly_above_limit():
  """over() is strict (`used > budget`): the limit itself is not yet over."""
  b = ModelCallBudget("action_agent", 3)
  b.add(1)
  b.add(2)
  assert b.used == 3
  assert b.over() is False  # exactly at the limit is allowed
  b.add(1)
  assert b.used == 4
  assert b.over() is True


def test_model_call_budget_check_raises_when_over():
  b = ModelCallBudget("action_agent", 2)
  b.add(2)
  b.check()  # at limit — no raise
  b.add(1)
  with pytest.raises(ModelCallBudgetExceeded) as exc:
    b.check()
  # Message carries phase + numbers and avoids transient-infra phrasing so
  # error_gate records a real agent failure.
  assert "model-call budget exceeded" in str(exc.value)
  assert "budget: 2" in str(exc.value)
  assert "used: 3" in str(exc.value)


def test_model_call_budget_none_is_unlimited():
  """A falsy budget disables enforcement entirely."""
  b = ModelCallBudget("action_agent", None)
  b.add(10_000)
  assert b.over() is False
  b.check()  # does not raise


def test_model_call_budget_add_handles_none_and_zero():
  b = ModelCallBudget("action_agent", 5)
  b.add(None)
  b.add(0)
  assert b.used == 0
