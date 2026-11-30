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

"""Deterministic tests for the generic harness-startup dynamic capacity
policy. Mirrors test_openclaw_capacity.py's structure and rigor for the
independent generic-startup domain (see startup_capacity.py's module
docstring for why this is a separate implementation, not a shared one).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import time

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common import startup_capacity as sc


@pytest.fixture
def directory(tmp_path):
  return str(tmp_path)


class TestFreshAndStaleState(object):

  def test_fresh_directory_starts_at_bootstrap(self, directory):
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY

  def test_corrupt_state_falls_back_to_bootstrap(self, directory):
    path = os.path.join(directory, "startup-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      file.write("not json")
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY

  def test_non_dict_state_falls_back_to_bootstrap(self, directory):
    path = os.path.join(directory, "startup-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump([1, 2, 3], file)
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY

  def test_wrong_schema_version_resets_to_bootstrap(self, directory):
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert sc.current_capacity(directory) > sc.DEFAULT_BOOTSTRAP_CAPACITY
    path = os.path.join(directory, "startup-capacity-state.json")
    with open(path, encoding="utf-8") as file:
      state = json.load(file)
    state["schema_version"] = 999
    with open(path, "w", encoding="utf-8") as file:
      json.dump(state, file)
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY

  def test_wrong_boot_id_resets_to_bootstrap(self, directory, monkeypatch):
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert sc.current_capacity(directory) > sc.DEFAULT_BOOTSTRAP_CAPACITY
    monkeypatch.setattr(sc, "_read_boot_id", lambda: "a-different-boot")
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY

  def test_stale_state_resets_capacity_but_keeps_high_water(
      self, directory, monkeypatch
  ):
    sc.record_slot_used(directory, 50)
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    grown = sc.current_capacity(directory)
    assert grown > sc.DEFAULT_BOOTSTRAP_CAPACITY

    clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
    monkeypatch.setattr(sc, "_wall_clock", lambda: clock["value"])
    clock["value"] += sc.STALE_RESET_SECONDS + 1

    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY
    assert sc.high_water_slot_index(directory) == 50

  def test_stale_reset_advances_the_congestion_epoch(
      self, directory, monkeypatch
  ):
    before = sc.current_congestion_epoch(directory)
    clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
    monkeypatch.setattr(sc, "_wall_clock", lambda: clock["value"])
    sc.record_slot_used(directory, 0)  # establish last_activity_realtime
    clock["value"] += sc.STALE_RESET_SECONDS + 1
    sc.current_capacity(directory)  # triggers the stale check
    assert sc.current_congestion_epoch(directory) == before + 1

  def test_fresh_state_is_not_immediately_stale(self, directory):
    # A brand-new state's last_activity_realtime is initialized to the
    # current time, not 0, or every fresh directory would immediately trip
    # the 6-hour stale check.
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY
    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY


class TestRecordSuccess(object):

  def test_grows_by_one_when_saturated_with_a_waiter(self, directory):
    before = sc.current_capacity(directory)
    state = sc.record_success(directory, live_startup_leases=1000, waiting=1)
    assert state["capacity"] == before + 1

  def test_does_not_grow_when_not_saturated(self, directory):
    before = sc.current_capacity(directory)
    state = sc.record_success(directory, live_startup_leases=1, waiting=1000)
    assert state["capacity"] == before

  def test_does_not_grow_with_no_waiter(self, directory):
    before = sc.current_capacity(directory)
    state = sc.record_success(directory, live_startup_leases=1000, waiting=0)
    assert state["capacity"] == before

  def test_negative_inputs_are_treated_as_zero(self, directory):
    before = sc.current_capacity(directory)
    state = sc.record_success(directory, live_startup_leases=-5, waiting=-5)
    assert state["capacity"] == before

  def test_does_not_grow_past_the_sanity_ceiling(self, directory, monkeypatch):
    monkeypatch.setattr(sc, "_SANITY_CEILING", 2)
    for _ in range(20):
      state = sc.record_success(
          directory, live_startup_leases=1000, waiting=1000
      )
    assert state["capacity"] == 2

  def test_repeated_successes_climb_one_step_at_a_time(self, directory):
    seen = [sc.current_capacity(directory)]
    for _ in range(5):
      state = sc.record_success(
          directory, live_startup_leases=1000, waiting=1000
      )
      seen.append(state["capacity"])
    for before, after in zip(seen, seen[1:]):
      assert after - before == 1


class TestRecordBackoff(object):

  def test_halves_capacity(self, directory):
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    before = sc.current_capacity(directory)
    epoch = sc.current_congestion_epoch(directory)
    state = sc.record_backoff(directory, admitted_epoch=epoch)
    assert state["capacity"] == max(sc.MIN_CAPACITY, before // 2)

  def test_never_drops_below_the_floor(self, directory):
    epoch = sc.current_congestion_epoch(directory)
    for _ in range(20):
      state = sc.record_backoff(directory, admitted_epoch=epoch)
      epoch = state["congestion_epoch"]
    assert state["capacity"] == sc.MIN_CAPACITY

  def test_advances_the_congestion_epoch(self, directory):
    epoch = sc.current_congestion_epoch(directory)
    state = sc.record_backoff(directory, admitted_epoch=epoch)
    assert state["congestion_epoch"] == epoch + 1

  def test_storm_of_failures_from_one_epoch_halves_only_once(self, directory):
    """Failure-storm coalescing: a barrier-released burst of failures all
    admitted under the same epoch must halve capacity exactly once, not
    once per failure."""
    for _ in range(10):
      sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    before = sc.current_capacity(directory)
    epoch = sc.current_congestion_epoch(directory)

    # All ten "failures" were admitted under the same epoch (captured
    # before any of them reported evidence), matching a real barrier
    # release where every worker started under identical conditions.
    for _ in range(10):
      sc.record_backoff(directory, admitted_epoch=epoch)

    assert sc.current_capacity(directory) == max(sc.MIN_CAPACITY, before // 2)

  def test_a_new_epoch_failure_may_halve_again(self, directory):
    for _ in range(10):
      sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    before = sc.current_capacity(directory)
    epoch = sc.current_congestion_epoch(directory)

    sc.record_backoff(directory, admitted_epoch=epoch)
    once_halved = sc.current_capacity(directory)
    assert once_halved == max(sc.MIN_CAPACITY, before // 2)

    new_epoch = sc.current_congestion_epoch(directory)
    assert new_epoch == epoch + 1
    sc.record_backoff(directory, admitted_epoch=new_epoch)
    assert sc.current_capacity(directory) == max(
        sc.MIN_CAPACITY, once_halved // 2
    )


class TestGrowthCooldown(object):

  def test_cooldown_blocks_regrowth_after_backoff(self, directory):
    for _ in range(10):
      sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    epoch = sc.current_congestion_epoch(directory)
    sc.record_backoff(directory, admitted_epoch=epoch)
    after_backoff = sc.current_capacity(directory)

    state = sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert state["capacity"] == after_backoff

  def test_post_cooldown_saturated_success_resumes_growth(
      self, directory, monkeypatch
  ):
    epoch = sc.current_congestion_epoch(directory)
    sc.record_backoff(directory, admitted_epoch=epoch)
    after_backoff = sc.current_capacity(directory)

    clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
    monkeypatch.setattr(sc, "_wall_clock", lambda: clock["value"])
    clock["value"] += sc.GROWTH_COOLDOWN_SECONDS + 1

    state = sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert state["capacity"] == after_backoff + 1

  def test_success_during_cooldown_still_counts_as_activity(
      self, directory, monkeypatch
  ):
    epoch = sc.current_congestion_epoch(directory)
    sc.record_backoff(directory, admitted_epoch=epoch)

    clock = {"value": time.clock_gettime(time.CLOCK_REALTIME)}
    monkeypatch.setattr(sc, "_wall_clock", lambda: clock["value"])
    clock["value"] += sc.STALE_RESET_SECONDS - 1
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    clock["value"] += 2  # still within 6h of the success above
    # If the success above hadn't refreshed last_activity_realtime, this
    # read would now trip the stale-reset path.
    assert sc.current_congestion_epoch(directory) == epoch + 1


class TestClampRealtime(object):

  @pytest.mark.parametrize(
      "value",
      [float("nan"), float("inf"), float("-inf")],
      ids=["nan", "positive_infinity", "negative_infinity"],
  )
  def test_non_finite_values_are_rejected(self, value):
    assert sc._clamp_realtime(value) == 0.0

  def test_persisted_infinite_cooldown_does_not_block_growth_forever(
      self, directory
  ):
    """A persisted cooldown_until_realtime of +inf would otherwise suppress
    growth forever, since `now < inf` is always True."""
    for _ in range(10):
      sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    before = sc.current_capacity(directory)

    path = os.path.join(directory, "startup-capacity-state.json")
    with open(path, encoding="utf-8") as file:
      state = json.load(file)
    state["cooldown_until_realtime"] = float("inf")
    with open(path, "w", encoding="utf-8") as file:
      json.dump(state, file)

    grown = sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert grown["capacity"] == before + 1

  def test_persisted_nan_last_activity_does_not_defeat_stale_reset(
      self, directory
  ):
    """NaN comparisons are always False in Python, so a persisted NaN
    last_activity_realtime would silently defeat
    `now - last_activity_realtime > STALE_RESET_SECONDS` forever if it
    survived clamping -- the stale-reset check would simply never trip."""
    sc.record_slot_used(directory, 50)
    sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    assert sc.current_capacity(directory) > sc.DEFAULT_BOOTSTRAP_CAPACITY

    path = os.path.join(directory, "startup-capacity-state.json")
    with open(path, encoding="utf-8") as file:
      state = json.load(file)
    state["last_activity_realtime"] = float("nan")
    with open(path, "w", encoding="utf-8") as file:
      json.dump(state, file)

    assert sc.current_capacity(directory) == sc.DEFAULT_BOOTSTRAP_CAPACITY
    assert sc.high_water_slot_index(directory) == 50


class TestHighWaterMark(object):

  def test_fresh_directory_has_no_high_water_mark(self, directory):
    assert sc.high_water_slot_index(directory) == -1

  def test_record_slot_used_extends_the_mark(self, directory):
    sc.record_slot_used(directory, 5)
    assert sc.high_water_slot_index(directory) == 5

  def test_record_slot_used_never_lowers_the_mark(self, directory):
    sc.record_slot_used(directory, 5)
    sc.record_slot_used(directory, 2)
    assert sc.high_water_slot_index(directory) == 5

  @pytest.mark.parametrize("slot_index", [-1, True, sc.SLOT_INDEX_LIMIT])
  def test_record_slot_used_rejects_invalid_indices(
      self, directory, slot_index
  ):
    with pytest.raises(ValueError, match="invalid generic-startup slot index"):
      sc.record_slot_used(directory, slot_index)

  def test_high_water_mark_supports_an_index_at_or_above_64(self, directory):
    sc.record_slot_used(directory, 100)
    assert sc.high_water_slot_index(directory) == 100


class TestWaiterTracking(object):

  def test_registered_waiter_is_counted(self, directory):
    waiter_id = sc.register_waiter(directory)
    try:
      assert sc.current_waiting_count(directory) == 1
    finally:
      sc.unregister_waiter(directory, waiter_id)

  def test_unregistered_waiter_is_not_counted(self, directory):
    waiter_id = sc.register_waiter(directory)
    sc.unregister_waiter(directory, waiter_id)
    assert sc.current_waiting_count(directory) == 0

  def test_dead_registering_process_is_reconciled(self, directory):
    path = sc._waiter_path(directory, "fake")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"pid": "999999999", "starttime": "1"}, file)
    assert sc.current_waiting_count(directory) == 0
    assert not os.path.exists(path)

  def test_pid_reuse_with_different_starttime_is_not_counted(self, directory):
    real_identity = sc._proc_identity(str(os.getpid()))
    path = sc._waiter_path(directory, "fake")
    with open(path, "w", encoding="utf-8") as file:
      json.dump(
          {"pid": str(os.getpid()), "starttime": "not-" + real_identity[1]},
          file,
      )
    assert sc.current_waiting_count(directory) == 0

  def test_corrupt_marker_is_ignored_not_counted(self, directory):
    path = sc._waiter_path(directory, "fake")
    with open(path, "w", encoding="utf-8") as file:
      file.write("not json")
    assert sc.current_waiting_count(directory) == 0

  def test_unregister_of_unknown_waiter_is_a_no_op(self, directory):
    sc.unregister_waiter(directory, "never-registered")  # must not raise


class TestPhaseReconciliation(object):

  def test_clear_phase_removes_a_matching_record(self, directory):
    sc.record_phase_starting(
        directory,
        slot_index=0,
        pid="1",
        starttime="1",
        token="tok",
        congestion_epoch=0,
    )
    sc.clear_phase(directory, slot_index=0, token="tok")
    assert sc._read_phase(sc._phase_path(directory, 0)) is None

  def test_clear_phase_with_wrong_token_is_a_no_op(self, directory):
    sc.record_phase_starting(
        directory,
        slot_index=0,
        pid="1",
        starttime="1",
        token="tok",
        congestion_epoch=0,
    )
    sc.clear_phase(directory, slot_index=0, token="wrong-token")
    assert sc._read_phase(sc._phase_path(directory, 0)) is not None

  def test_reconcile_of_a_dead_holder_removes_the_marker(self, directory):
    sc.record_phase_starting(
        directory,
        slot_index=0,
        pid="999999999",
        starttime="1",
        token="tok",
        congestion_epoch=0,
    )
    sc.reconcile_abandoned_phase(directory, slot_index=0)
    assert sc._read_phase(sc._phase_path(directory, 0)) is None

  def test_reconcile_of_a_dead_holder_is_never_backoff_evidence(
      self, directory
  ):
    """The key behavioral difference from openclaw_capacity.py: a dead
    startup holder is never negative evidence for this domain."""
    for _ in range(10):
      sc.record_success(directory, live_startup_leases=1000, waiting=1000)
    before = sc.current_capacity(directory)
    sc.record_phase_starting(
        directory,
        slot_index=0,
        pid="999999999",
        starttime="1",
        token="tok",
        congestion_epoch=sc.current_congestion_epoch(directory),
    )
    sc.reconcile_abandoned_phase(directory, slot_index=0)
    assert sc.current_capacity(directory) == before

  def test_reconcile_of_a_live_holder_is_a_no_op(self, directory):
    sc.record_phase_starting(
        directory,
        slot_index=0,
        pid=str(os.getpid()),
        starttime=sc.own_process_starttime(),
        token="tok",
        congestion_epoch=0,
    )
    sc.reconcile_abandoned_phase(directory, slot_index=0)
    assert sc._read_phase(sc._phase_path(directory, 0)) is not None

  def test_reconcile_of_a_missing_marker_is_a_no_op(self, directory):
    sc.reconcile_abandoned_phase(directory, slot_index=0)  # must not raise


class TestClassifyBackoffEvidence(object):

  def _docker_error(self, stderr, cmd=None):
    return subprocess.CalledProcessError(
        1,
        cmd if cmd is not None else ["docker", "network", "create", "x"],
        stderr=stderr,
    )

  def test_recognizes_a_raw_docker_key_conflict(self):
    exc = self._docker_error("key modified")
    assert sc.classify_backoff_evidence(exc) == "docker_key_conflict"

  def test_recognizes_a_raw_docker_operation_in_progress(self):
    exc = self._docker_error("already in progress")
    assert sc.classify_backoff_evidence(exc) == "docker_operation_in_progress"

  def test_recognizes_openclaw_typed_key_conflict(self):
    exc = TransientInfrastructureError(
        error_kind="openclaw_docker_key_conflict",
        phase="harness_setup",
        detail="x",
    )
    assert sc.classify_backoff_evidence(exc) == "docker_key_conflict"

  def test_recognizes_openclaw_typed_operation_in_progress(self):
    exc = TransientInfrastructureError(
        error_kind="openclaw_docker_operation_in_progress",
        phase="harness_setup",
        detail="x",
    )
    assert sc.classify_backoff_evidence(exc) == "docker_operation_in_progress"

  # Exact matrix of explicitly-excluded cases: none of these are capacity
  # evidence for this domain.
  @pytest.mark.parametrize(
      "exc",
      [
          RuntimeError("auth failed"),
          ValueError("bad model name"),
          SetupInfrastructureError(
              error_kind="harness_server_startup",
              phase="harness_setup",
              detail="x",
          ),
          TransientInfrastructureError(
              error_kind="harness_startup_capacity_wait",
              phase="harness_setup",
              detail="x",
          ),
          TransientInfrastructureError(
              error_kind="openclaw_network_capacity",
              phase="harness_setup",
              detail="x",
          ),
          TransientInfrastructureError(
              error_kind="openclaw_abandoned_startup",
              phase="harness_setup",
              detail="x",
          ),
          InterruptedError("harness resource admission cancelled"),
      ],
      ids=[
          "unclassified_runtime_error",
          "bad_model_name",
          "harness_server_startup",
          "admission_wait_timeout",
          "openclaw_network_capacity",
          "openclaw_abandoned_startup",
          "cancellation",
      ],
  )
  def test_explicitly_excluded_errors_are_not_evidence(self, exc):
    assert sc.classify_backoff_evidence(exc) is None

  def test_walks_the_cause_chain_for_openclaw_typed_errors(self):
    inner = TransientInfrastructureError(
        error_kind="openclaw_docker_key_conflict",
        phase="harness_setup",
        detail="x",
    )
    outer = RuntimeError("wrapped")
    outer.__cause__ = inner
    assert sc.classify_backoff_evidence(outer) == "docker_key_conflict"
