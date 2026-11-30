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

"""Tests for multiverse.utils.deadline."""

import time

import pytest

from multiverse.utils.deadline import current_deadline
from multiverse.utils.deadline import current_request_timeout
from multiverse.utils.deadline import deadline_after
from multiverse.utils.deadline import earlier_deadline
from multiverse.utils.deadline import monotonic_now
from multiverse.utils.deadline import remaining_seconds
from multiverse.utils.deadline import scoped_deadline


def test_nested_scopes_never_extend_an_owning_deadline():
  outer = deadline_after(5)
  later = outer + 100
  earlier = outer - 1

  with scoped_deadline(outer):
    assert current_deadline() == outer
    with scoped_deadline(later):
      assert current_deadline() == outer
    with scoped_deadline(earlier):
      assert current_deadline() == earlier
    assert current_deadline() == outer
  assert current_deadline() is None


def test_request_timeout_is_capped_by_active_deadline():
  with scoped_deadline(deadline_after(0.2)):
    timeout = current_request_timeout(240)
  assert 0 < timeout <= 0.2


def test_remaining_time_uses_real_monotonic_clock():
  deadline = deadline_after(0.05)
  before = remaining_seconds(deadline)
  time.sleep(0.01)
  after = remaining_seconds(deadline)
  assert before is not None and after is not None
  assert 0 <= after < before <= 0.05
  assert monotonic_now() <= deadline or after == 0


@pytest.mark.parametrize("bad", [0, -1, float("inf"), float("nan"), True])
def test_invalid_deadline_durations_are_rejected(bad):
  with pytest.raises(ValueError):
    deadline_after(bad)


def test_earlier_deadline_ignores_missing_values():
  assert earlier_deadline(None, 4.0, 7.0) == 4.0
  assert earlier_deadline(None) is None
