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

"""Deterministic tests for the dynamic OpenClaw capacity policy."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import re

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.common import openclaw_capacity as oc


@pytest.fixture
def directory(tmp_path):
  return str(tmp_path)


class TestCapacityBootstrapAndCeiling(object):

  def test_fresh_directory_starts_at_the_conservative_default(self, directory):
    assert oc.current_capacity(directory) == oc.DEFAULT_START_CAPACITY

  def test_ceiling_has_no_operator_override(self):
    # MAX_CAPACITY is a fixed structural safety backstop, not an operating
    # policy an operator can raise or lower via the environment.
    assert not hasattr(oc, "CEILING_ENV")
    assert not hasattr(oc, "DEFAULT_CEILING")
    assert not hasattr(oc, "configured_ceiling")

  def test_ceiling_is_a_fixed_constant(self):
    # Growth-capped-at-the-ceiling behavior itself is covered by the tests
    # below, which monkeypatch MAX_CAPACITY down to a small value so
    # reaching it doesn't require hundreds of real growth iterations. This
    # just anchors the real, unpatched default.
    assert oc.MAX_CAPACITY == 512

  def test_dynamic_growth_never_exceeds_runaway_backstop(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 30)
    for _ in range(50):
      state = oc.record_ready(
          directory, live_leases=10_000, ready_leases=10_000, waiting=10_000
      )
    assert state["capacity"] == 30


class TestRampUp(object):
  """Demand is `live_leases + waiting`, both explicit and independent of
  the high-water mark -- see the module docstring for why a demand
  estimate derived from admitted-slot count is circular.
  """

  def test_ready_event_ramps_up_by_one_step(self, directory):
    before = oc.current_capacity(directory)
    state = oc.record_ready(directory, live_leases=10, waiting=0)
    assert state["capacity"] == before + 1

  def test_ready_event_does_not_grow_past_observed_demand(self, directory):
    # Demand of 1 is already met or exceeded by the conservative starting
    # capacity, so this must hold, not grow further.
    before = oc.current_capacity(directory)
    state = oc.record_ready(directory, live_leases=1, waiting=0)
    assert state["capacity"] == before

  def test_demand_is_the_sum_of_live_and_waiting(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    state = oc.record_ready(directory, live_leases=3, waiting=4)
    # demand = 7, one step above the start of 2.
    assert state["capacity"] == oc.DEFAULT_START_CAPACITY + 1

  def test_ready_event_does_not_grow_past_the_ceiling(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 2)
    for _ in range(10):
      state = oc.record_ready(directory, live_leases=1000, waiting=1000)
    assert state["capacity"] == 2

  def test_repeated_ready_events_climb_one_step_at_a_time(self, directory):
    seen = [oc.current_capacity(directory)]
    for _ in range(5):
      state = oc.record_ready(directory, live_leases=1000, waiting=0)
      seen.append(state["capacity"])
    # Strictly one step per event until capped by something else.
    for before, after in zip(seen, seen[1:]):
      assert after - before in (0, 1)
    assert seen[-1] > seen[0]

  def test_this_is_the_integrated_growth_case_codex_required(
      self, directory, monkeypatch
  ):
    """Begins at the bootstrap default and admits growth past it once real
    (waiting-based, not high-water-derived) demand is reported -- the exact
    scenario the circular high-water-based demand estimate could never
    satisfy, because admitted indices can never exceed whatever capacity
    already allows.
    """
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    assert oc.current_capacity(directory) == oc.DEFAULT_START_CAPACITY
    # Two leases live (all the bootstrap capacity allows), one more process
    # registered as waiting -- demand (3) now genuinely exceeds capacity (2).
    state = oc.record_ready(directory, live_leases=2, waiting=1)
    assert state["capacity"] == oc.DEFAULT_START_CAPACITY + 1


def _record_phase_failure(directory, *, slot_index=0, token="tok", error_kind):
  """Admit a fresh phase at `slot_index` under the current epoch, then
  report `error_kind` against it through the production phase-bound API."""
  oc.record_phase_starting(
      directory,
      slot_prefix="active-slot",
      slot_index=slot_index,
      pid=str(os.getpid()),
      starttime=oc.own_process_starttime(),
      token=token,
  )
  return oc.record_phase_startup_failure(
      directory,
      slot_prefix="active-slot",
      slot_index=slot_index,
      token=token,
      error_kind=error_kind,
  )


class TestBackoff(object):

  def test_classified_failure_halves_capacity_immediately(self, directory):
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    assert before > oc.MIN_CAPACITY
    state = _record_phase_failure(
        directory, error_kind="openclaw_network_capacity"
    )
    assert state["capacity"] == max(oc.MIN_CAPACITY, before // 2)

  def test_backoff_never_drops_below_the_floor(self, directory):
    state = _record_phase_failure(
        directory, error_kind="openclaw_docker_key_conflict"
    )
    assert state["capacity"] >= oc.MIN_CAPACITY

  def test_admission_wait_timeout_is_not_a_backoff_signal(self, directory):
    """An `openclaw_active_capacity_wait` timeout can mean a waiter was
    starved by unordered admission, not that capacity is too high --
    treating it as backoff evidence would shrink capacity in response to a
    fairness problem, making throughput worse, not better."""
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    state = _record_phase_failure(
        directory, error_kind="openclaw_active_capacity_wait"
    )
    assert state["capacity"] == before

  def test_unrelated_error_kind_is_not_a_backoff_signal(self, directory):
    before = oc.current_capacity(directory)
    state = _record_phase_failure(directory, error_kind="some_other_bug")
    assert state["capacity"] == before

  def test_backoff_then_ramp_recovers_not_stuck_low(self, directory):
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    lowered = _record_phase_failure(
        directory, error_kind="openclaw_network_capacity"
    )["capacity"]
    for _ in range(4):
      state = oc.record_ready(directory, live_leases=1000, waiting=0)
    assert state["capacity"] > lowered

  def test_two_tokens_from_one_epoch_halve_only_once(self, directory):
    """Failure-storm coalescing: two leases admitted under the same
    congestion epoch must not each independently halve capacity -- the
    first classified failure advances the epoch, making the second one
    (admitted under the now-superseded epoch) stale."""
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="storm-a",
    )
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=1,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="storm-b",
    )
    first = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="storm-a",
        error_kind="openclaw_network_capacity",
    )
    assert first["capacity"] == max(oc.MIN_CAPACITY, before // 2)
    second = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=1,
        token="storm-b",
        error_kind="openclaw_network_capacity",
    )
    assert second["capacity"] == first["capacity"]

  def test_a_lease_admitted_after_backoff_can_halve_again(self, directory):
    """A lease admitted under the new epoch (after a prior backoff already
    advanced it) supplies fresh, independent negative evidence."""
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    first = _record_phase_failure(
        directory,
        slot_index=0,
        token="first",
        error_kind="openclaw_network_capacity",
    )
    # Admitted after the epoch already advanced from the failure above.
    second = _record_phase_failure(
        directory,
        slot_index=1,
        token="second",
        error_kind="openclaw_network_capacity",
    )
    assert second["capacity"] == max(oc.MIN_CAPACITY, first["capacity"] // 2)

  def test_immediate_report_then_reconciliation_of_one_token_halves_once(
      self, directory
  ):
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="tok",
    )
    reported = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="tok",
        error_kind="openclaw_network_capacity",
    )
    assert reported["capacity"] == max(oc.MIN_CAPACITY, before // 2)
    # The same phase, still present with the same token (the caller defers
    # clearing it on a failed state write -- see production's
    # `defer_phase_reconciliation`), is later swept by reconciliation. That
    # must not apply a second, independent halving.
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == reported["capacity"]

  def test_missing_phase_epoch_supplies_at_most_one_halving(self, directory):
    """A phase record without a `congestion_epoch` field normalizes to 0 --
    the same value fresh state starts at, so it can supply exactly one
    halving while state is still at epoch 0."""
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    path = Path(directory) / "active-slot-00.phase.json"
    path.write_text(
        json.dumps({
            "phase": oc.PHASE_STARTING,
            "pid": str(os.getpid()),
            "starttime": oc.own_process_starttime(),
            "token": "epochless-tok",
        }),
        encoding="utf-8",
    )
    first = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="epochless-tok",
        error_kind="openclaw_network_capacity",
    )
    assert first["capacity"] == max(oc.MIN_CAPACITY, before // 2)
    path.write_text(
        json.dumps({
            "phase": oc.PHASE_STARTING,
            "pid": str(os.getpid()),
            "starttime": oc.own_process_starttime(),
            "token": "epochless-tok-2",
        }),
        encoding="utf-8",
    )
    second = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="epochless-tok-2",
        error_kind="openclaw_network_capacity",
    )
    assert second["capacity"] == first["capacity"]

  def test_malformed_phase_epoch_normalizes_to_zero(self, directory):
    for _ in range(4):
      oc.record_ready(directory, live_leases=1000, waiting=0)
    before = oc.current_capacity(directory)
    path = Path(directory) / "active-slot-00.phase.json"
    path.write_text(
        json.dumps({
            "phase": oc.PHASE_STARTING,
            "pid": str(os.getpid()),
            "starttime": oc.own_process_starttime(),
            "token": "tok",
            "congestion_epoch": -3,
        }),
        encoding="utf-8",
    )
    state = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="tok",
        error_kind="openclaw_network_capacity",
    )
    assert state["capacity"] == max(oc.MIN_CAPACITY, before // 2)


class TestReadyCredit(object):
  """A readiness event that cannot ramp because no one is waiting yet is not
  necessarily wasted: if it proves every slot at the current capacity is
  genuinely healthy, a later waiter with no readiness event of its own may
  still earn one probationary slot -- see the module docstring."""

  def test_omitting_verified_ready_count_cannot_mint_credit(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is False

  def test_saturating_hold_leaves_a_credit(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is True

  def test_non_saturating_hold_leaves_no_credit(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    # capacity starts at 2; one live lease is slack, not proof of saturation.
    oc.record_ready(directory, live_leases=1, ready_leases=1, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is False

  def test_ramp_up_clears_any_prior_credit(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is True
    # A genuinely demand-justified ramp must not leave the old, now-
    # superseded credit around for a later waiter to double-dip with.
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=5)
    assert oc._load_state(directory)["ready_credit"] is False

  def test_consume_requires_current_saturation(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    # Capacity is 2 and a credit exists, but only 1 lease is live right now
    # -- nothing currently justifies growing further.
    assert (
        oc.consume_ready_credit(directory, live_leases=1, ready_leases=1)
        is None
    )
    assert oc.current_capacity(directory) == 2

  def test_consume_requires_an_outstanding_credit(self, directory):
    assert oc.current_capacity(directory) == oc.DEFAULT_START_CAPACITY
    assert (
        oc.consume_ready_credit(
            directory,
            live_leases=oc.DEFAULT_START_CAPACITY,
            ready_leases=oc.DEFAULT_START_CAPACITY,
        )
        is None
    )
    assert oc.current_capacity(directory) == oc.DEFAULT_START_CAPACITY

  def test_consume_grows_capacity_by_exactly_one(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    state = oc.consume_ready_credit(directory, live_leases=2, ready_leases=2)
    assert state["capacity"] == 3

  def test_consume_respects_the_ceiling(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 2)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is True
    assert (
        oc.consume_ready_credit(directory, live_leases=2, ready_leases=2)
        is None
    )
    assert oc.current_capacity(directory) == 2

  def test_backoff_clears_an_outstanding_credit(self, directory, monkeypatch):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is True
    _record_phase_failure(directory, error_kind="openclaw_network_capacity")
    assert oc._load_state(directory)["ready_credit"] is False
    # The stale credit must not let a later waiter regrow capacity.
    assert (
        oc.consume_ready_credit(directory, live_leases=1, ready_leases=1)
        is None
    )
    assert oc.current_capacity(directory) == 1

  def test_repeated_consumption_at_unchanged_evidence_grows_at_most_once(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    assert (
        oc.consume_ready_credit(directory, live_leases=2, ready_leases=2)[
            "capacity"
        ]
        == 3
    )
    for _ in range(3):
      assert (
          oc.consume_ready_credit(directory, live_leases=2, ready_leases=2)
          is None
      )
    assert oc.current_capacity(directory) == 3

  def test_probationary_slot_must_prove_itself_before_a_further_credit(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 10)
    oc.record_ready(directory, live_leases=2, ready_leases=2, waiting=0)
    grown = oc.consume_ready_credit(directory, live_leases=2, ready_leases=2)
    assert grown["capacity"] == 3
    # The 3rd, probationary slot has not itself reached readiness yet --
    # growth cannot chain off an unproven slot.
    assert (
        oc.consume_ready_credit(directory, live_leases=3, ready_leases=2)
        is None
    )
    oc.record_ready(directory, live_leases=3, ready_leases=3, waiting=0)
    assert oc._load_state(directory)["ready_credit"] is True
    further = oc.consume_ready_credit(directory, live_leases=3, ready_leases=3)
    assert further["capacity"] == 4


class TestStateBoundsValidation(object):
  """Corrupt or stale persisted state, or a ceiling lower than the one in
  effect when the state was written, must never bypass structural bounds or
  the live ceiling.
  """

  def test_corrupt_capacity_falls_back_to_default(self, directory):
    path = os.path.join(directory, "openclaw-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"capacity": "not-an-int"}, file)
    assert oc.current_capacity(directory) == oc.DEFAULT_START_CAPACITY

  def test_fresh_and_corrupt_state_respect_ceiling_below_default(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 1)
    assert oc.current_capacity(directory) == 1
    path = os.path.join(directory, "openclaw-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"capacity": "not-an-int"}, file)
    assert oc.current_capacity(directory) == 1

  def test_capacity_above_a_lowered_ceiling_is_clamped_on_read(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 50)
    oc.record_ready(directory, live_leases=50, waiting=0)
    assert oc.current_capacity(directory) > 2
    monkeypatch.setattr(oc, "MAX_CAPACITY", 2)
    assert oc.current_capacity(directory) == 2

  def test_negative_high_water_mark_is_clamped(self, directory):
    path = os.path.join(directory, "openclaw-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"high_water_slot_index": -999}, file)
    assert oc.high_water_slot_index(directory) == -1

  @pytest.mark.parametrize("malformed", [-5, "not-an-int", True, None])
  def test_malformed_congestion_epoch_normalizes_to_zero(
      self, directory, malformed
  ):
    path = os.path.join(directory, "openclaw-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"congestion_epoch": malformed}, file)
    assert oc._load_state(directory)["congestion_epoch"] == 0

  def test_high_water_mark_above_the_structural_limit_is_clamped(
      self, directory
  ):
    path = os.path.join(directory, "openclaw-capacity-state.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump({"high_water_slot_index": 10**9}, file)
    assert oc.high_water_slot_index(directory) == oc.SLOT_INDEX_LIMIT - 1

  @pytest.mark.parametrize("replacement", [None, "{not-json"])
  def test_missing_or_corrupt_state_recovers_high_water_from_durable_evidence(
      self, directory, replacement
  ):
    oc.record_slot_used(directory, 7)
    Path(directory, "pending-create-07.json").write_text("{}", encoding="utf-8")
    state_path = Path(directory, "openclaw-capacity-state.json")
    if replacement is None:
      state_path.unlink()
    else:
      state_path.write_text(replacement, encoding="utf-8")
    assert oc.high_water_slot_index(directory) == 7

  @pytest.mark.parametrize("replacement", [None, "{not-json"])
  def test_missing_or_corrupt_state_with_unavailable_inventory_fails_closed(
      self, directory, replacement, monkeypatch
  ):
    """A hidden durable high slot must not be mistaken for an empty host."""
    hidden = Path(directory, "pending-create-17.json")
    hidden.write_text("{}", encoding="utf-8")
    state_path = Path(directory, "openclaw-capacity-state.json")
    if replacement is not None:
      state_path.write_text(replacement, encoding="utf-8")
    original_listdir = os.listdir

    def fail_only_scheduler_inventory(target):
      if target == directory:
        raise PermissionError("simulated durable-state inventory failure")
      return original_listdir(target)

    monkeypatch.setattr(os, "listdir", fail_only_scheduler_inventory)
    with pytest.raises(SetupInfrastructureError) as raised:
      oc.high_water_slot_index(directory)
    assert raised.value.error_kind == "openclaw_state_inventory_unavailable"
    assert isinstance(raised.value.__cause__, PermissionError)
    assert hidden.exists()


class TestHighWaterMark(object):

  def test_fresh_directory_has_no_high_water_mark(self, directory):
    assert oc.high_water_slot_index(directory) == -1

  def test_record_slot_used_extends_the_mark(self, directory):
    oc.record_slot_used(directory, 5)
    assert oc.high_water_slot_index(directory) == 5

  def test_record_slot_used_never_lowers_the_mark(self, directory):
    oc.record_slot_used(directory, 5)
    oc.record_slot_used(directory, 2)
    assert oc.high_water_slot_index(directory) == 5

  @pytest.mark.parametrize("slot_index", [-1, True, oc.SLOT_INDEX_LIMIT])
  def test_record_slot_used_rejects_invalid_indices(
      self, directory, slot_index
  ):
    with pytest.raises(ValueError, match="invalid OpenClaw active-slot index"):
      oc.record_slot_used(directory, slot_index)

  def test_dynamic_ceiling_sits_below_the_structural_limit(self):
    # The dynamic ceiling must sit comfortably below the structural bound, or
    # a fully-earned capacity could butt against SLOT_INDEX_LIMIT itself.
    assert oc.MAX_CAPACITY < oc.SLOT_INDEX_LIMIT

  def test_high_water_mark_supports_recovery_above_dynamic_ceiling(
      self, directory
  ):
    """The bounded recovery namespace remains larger than admission."""
    high_index = oc.MAX_CAPACITY + 1
    oc.record_slot_used(directory, high_index)
    assert oc.high_water_slot_index(directory) == high_index
    assert high_index < oc.SLOT_INDEX_LIMIT


class TestReconciliationCeiling(object):
  """Discovered indices from disk must be validated,
  and the shared helper must self-heal from real evidence when the
  persisted high-water mark is absent or stale.
  """

  def test_unions_persisted_mark_with_disk_evidence(self, directory):
    oc.record_slot_used(directory, 3)
    Path(directory, "pending-create-07.json").write_text("{}")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
      pattern = re.compile(r"pending-create-(\d+)\.json$")
      assert oc.reconciliation_ceiling(directory, directory_fd, pattern) == 7
    finally:
      os.close(directory_fd)

  def test_rejects_a_filename_index_outside_the_valid_range(self, directory):
    Path(directory, "pending-create-999999999.json").write_text("{}")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
      pattern = re.compile(r"pending-create-(\d+)\.json$")
      with pytest.raises(SetupInfrastructureError) as raised:
        oc.reconciliation_ceiling(directory, directory_fd, pattern)
      assert raised.value.error_kind == "openclaw_slot_index_invalid"
    finally:
      os.close(directory_fd)

  def test_state_loss_is_recovered_from_disk_alone(self, directory):
    # No record_slot_used() call at all -- the persisted mark is absent,
    # exactly as if the state file had been lost or never written.
    Path(directory, "pending-cleanup-42.json").write_text("{}")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
      pattern = re.compile(r"pending-cleanup-(\d+)\.json$")
      assert oc.reconciliation_ceiling(directory, directory_fd, pattern) == 42
    finally:
      os.close(directory_fd)

  def test_directory_fd_inventory_failure_fails_closed(
      self, directory, monkeypatch
  ):
    Path(directory, "pending-cleanup-42.json").write_text("{}")
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    original_listdir = os.listdir

    def fail_only_fd_inventory(target):
      if target == directory_fd:
        raise OSError("simulated fd inventory failure")
      return original_listdir(target)

    monkeypatch.setattr(os, "listdir", fail_only_fd_inventory)
    try:
      pattern = re.compile(r"pending-cleanup-(\d+)\.json$")
      with pytest.raises(SetupInfrastructureError) as raised:
        oc.reconciliation_ceiling(directory, directory_fd, pattern)
      assert raised.value.error_kind == "openclaw_state_inventory_unavailable"
      assert isinstance(raised.value.__cause__, OSError)
    finally:
      os.close(directory_fd)


class TestAdmissionFailClosedIntegration(object):

  @pytest.mark.parametrize("replacement", [None, "{not-json"])
  def test_unavailable_inventory_cannot_admit_below_hidden_pending_slot(
      self, directory, replacement, monkeypatch
  ):
    """No policy state plus an unlistable high durable record."""
    from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease

    pending_path = Path(directory, "pending-create-02.json")
    pending_path.write_text("{}", encoding="utf-8")
    state_path = Path(directory, "openclaw-capacity-state.json")
    if replacement is not None:
      state_path.write_text(replacement, encoding="utf-8")
    original_listdir = os.listdir
    failed_inventory_calls = 0

    def fail_only_active_directory_inventory(target):
      nonlocal failed_inventory_calls
      if target == directory:
        failed_inventory_calls += 1
        raise PermissionError("simulated active-state inventory failure")
      return original_listdir(target)

    monkeypatch.setattr(os, "listdir", fail_only_active_directory_inventory)
    with pytest.raises(SetupInfrastructureError) as raised:
      acquire_openclaw_active_lease(directory=directory, wait_seconds=1)
    assert raised.value.error_kind == "openclaw_state_inventory_unavailable"
    assert failed_inventory_calls >= 1
    assert pending_path.exists()
    assert not list(Path(directory).glob("active-slot-*.phase.json"))
    assert not list(Path(directory).glob("waiting-*.marker.json"))

    # Retaining the exception keeps its traceback and every frame alive. Each
    # active admission flock must nevertheless be immediately obtainable.
    for filename in (
        "active-slot-transaction.lock",
        "active-slot-00.lock",
        "active-slot-01.lock",
        "active-slot-02.lock",
    ):
      descriptor = os.open(
          Path(directory, filename), os.O_RDWR | os.O_CREAT, 0o600
      )
      try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(descriptor, fcntl.LOCK_UN)
      finally:
        os.close(descriptor)


class TestWaiterTracking(object):
  """The real, capacity-independent demand signal record_ready() needs."""

  def test_no_waiters_by_default(self, directory):
    assert oc.current_waiting_count(directory) == 0

  def test_register_then_count_then_unregister(self, directory):
    waiter_id = oc.register_waiter(directory)
    assert oc.current_waiting_count(directory) == 1
    oc.unregister_waiter(directory, waiter_id)
    assert oc.current_waiting_count(directory) == 0

  def test_multiple_live_waiters_all_count(self, directory):
    ids = [oc.register_waiter(directory) for _ in range(3)]
    assert oc.current_waiting_count(directory) == 3
    for waiter_id in ids:
      oc.unregister_waiter(directory, waiter_id)
    assert oc.current_waiting_count(directory) == 0

  def test_unregistering_an_absent_waiter_is_a_silent_no_op(self, directory):
    oc.unregister_waiter(directory, "never-registered")

  def test_dead_waiter_is_reconciled_away(self, directory):
    dead_pid = _spawn_and_reap_pid()
    oc._waiter_path(directory, "dead")  # sanity: path helper works
    from multiverse.results.persistence import atomic_write_json

    atomic_write_json(
        oc._waiter_path(directory, "dead"),
        {"pid": str(dead_pid), "starttime": "1"},
        indent=2,
    )
    assert oc.current_waiting_count(directory) == 0

  def test_live_waiter_with_wrong_starttime_is_reconciled_away(self, directory):
    # Same live PID (this process), wrong starttime -- models a dead owner
    # whose PID has been recycled by the OS.
    from multiverse.results.persistence import atomic_write_json

    atomic_write_json(
        oc._waiter_path(directory, "stale"),
        {"pid": str(os.getpid()), "starttime": "0"},
        indent=2,
    )
    assert oc.current_waiting_count(directory) == 0


class TestPhaseTracking(object):
  """Every phase mutation is token-bound compare-and-act: a
  stale token from a superseded lease must never mutate or delete a
  different, later lease's record at the same slot index.
  """

  def test_starting_phase_is_recorded_and_cleared(self, directory):
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="tok-a",
    )
    path = Path(directory) / "active-slot-00.phase.json"
    payload = json.loads(path.read_text())
    assert payload["phase"] == oc.PHASE_STARTING
    assert payload["token"] == "tok-a"
    oc.clear_phase(
        directory, slot_prefix="active-slot", slot_index=0, token="tok-a"
    )
    assert not path.exists()

  def test_clearing_an_absent_phase_is_a_silent_no_op(self, directory):
    oc.clear_phase(
        directory, slot_prefix="active-slot", slot_index=3, token="anything"
    )

  def test_ready_phase_overwrites_starting(self, directory):
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=1,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="tok-b",
    )
    oc.record_phase_ready(
        directory, slot_prefix="active-slot", slot_index=1, token="tok-b"
    )
    path = Path(directory) / "active-slot-01.phase.json"
    assert json.loads(path.read_text())["phase"] == oc.PHASE_READY

  def test_starting_phase_is_not_valid_ready_evidence(self, directory):
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=1,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="tok-starting",
    )
    assert not oc.phase_is_live_and_ready(
        directory, slot_prefix="active-slot", slot_index=1
    )

  def test_ready_evidence_requires_a_nonempty_token(self, directory):
    path = Path(directory) / "active-slot-01.phase.json"
    path.write_text(
        json.dumps({
            "phase": oc.PHASE_READY,
            "pid": str(os.getpid()),
            "starttime": oc.own_process_starttime(),
            "token": "",
        }),
        encoding="utf-8",
    )
    assert not oc.phase_is_live_and_ready(
        directory, slot_prefix="active-slot", slot_index=1
    )

  def test_ready_with_a_stale_token_is_a_no_op(self, directory):
    """A delayed ready callback from a superseded lease must not upgrade a
    different, later lease's record."""
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=2,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="new-holder-token",
    )
    oc.record_phase_ready(
        directory,
        slot_prefix="active-slot",
        slot_index=2,
        token="old-holder-token",
    )
    path = Path(directory) / "active-slot-02.phase.json"
    # Still `starting`, still owned by the new holder's token -- the stale
    # call from the old holder had no effect.
    payload = json.loads(path.read_text())
    assert payload["phase"] == oc.PHASE_STARTING
    assert payload["token"] == "new-holder-token"

  def test_clear_with_a_stale_token_does_not_delete_the_new_holders_record(
      self, directory
  ):
    """The exact ABA sequence: holder A releases slot 3, holder B
    immediately acquires slot 3 and writes its own record, and only then
    does A's delayed release-time cleanup run. Without the token check,
    that cleanup would delete B's fresh record for a slot B still holds.
    """
    # A's record (already logically gone from A's perspective).
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=3,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="holder-a-token",
    )
    # B acquires the same index and writes its own record before A's
    # delayed cleanup callback runs.
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=3,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="holder-b-token",
    )
    # A's delayed cleanup, still carrying its own (now stale) token.
    oc.clear_phase(
        directory,
        slot_prefix="active-slot",
        slot_index=3,
        token="holder-a-token",
    )
    path = Path(directory) / "active-slot-03.phase.json"
    assert path.exists()
    assert json.loads(path.read_text())["token"] == "holder-b-token"


def _spawn_and_reap_pid() -> int:
  context = multiprocessing.get_context("fork")
  process = context.Process(target=lambda: None)
  process.start()
  process.join()
  return process.pid


def _write_dead_phase_record(directory, slot_index, *, phase, dead_pid, token):
  oc.record_phase_starting(
      directory,
      slot_prefix="active-slot",
      slot_index=slot_index,
      pid=str(dead_pid),
      starttime="1",
      token=token,
  )
  if phase == oc.PHASE_READY:
    oc.record_phase_ready(
        directory, slot_prefix="active-slot", slot_index=slot_index, token=token
    )


class TestAbandonedPhaseReconciliation(object):
  """Test category (d): stale high-water/phase-record crash recovery."""

  def test_dead_owner_before_ready_is_reported_as_abandoned_startup(
      self, directory
  ):
    dead_pid = _spawn_and_reap_pid()
    _write_dead_phase_record(
        directory, 0, phase=oc.PHASE_STARTING, dead_pid=dead_pid, token="t"
    )
    was_abandoned = oc.reconcile_abandoned_phase(
        directory, slot_prefix="active-slot", slot_index=0
    )
    assert was_abandoned is True
    # Reconciliation cleans up what it classified.
    assert not (Path(directory) / "active-slot-00.phase.json").exists()

  def test_explicit_failure_and_retained_phase_apply_one_backoff(
      self, directory
  ):
    """The immediate report and later stale phase describe one incident."""
    dead_pid = _spawn_and_reap_pid()
    token = "reported-before-owner-exit"
    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=dead_pid,
        token=token,
    )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 0,
            "ready_credit": True,
        }),
        encoding="utf-8",
    )

    reported = oc.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token=token,
        error_kind="openclaw_network_capacity",
    )
    assert reported["capacity"] == 2
    assert reported["ready_credit"] is False
    assert reported["applied_abandoned_phases"] == {
        oc._phase_slot_key("active-slot", 0): token
    }

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == 2
    assert not (Path(directory) / "active-slot-00.phase.json").exists()
    assert oc._load_state(directory)["applied_abandoned_phases"] == {}

  def test_phase_bound_failure_rejects_mismatched_evidence(self, directory):
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="actual-token",
    )
    before = oc.current_capacity(directory)

    with pytest.raises(SetupInfrastructureError) as raised:
      oc.record_phase_startup_failure(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          token="wrong-token",
          error_kind="openclaw_network_capacity",
      )

    assert raised.value.error_kind == "openclaw_startup_phase_evidence_mismatch"
    assert oc.current_capacity(directory) == before

  def test_fresh_token_in_same_slot_is_a_new_failure(self, directory):
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 0,
            "ready_credit": False,
        }),
        encoding="utf-8",
    )
    for token, expected_capacity in (("first-token", 2), ("second-token", 1)):
      oc.record_phase_starting(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          pid=str(os.getpid()),
          starttime=oc.own_process_starttime(),
          token=token,
      )
      state = oc.record_phase_startup_failure(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          token=token,
          error_kind="openclaw_network_capacity",
      )
      assert state["capacity"] == expected_capacity
      oc.clear_phase(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          token=token,
      )

  def test_failed_phase_bound_state_write_falls_back_to_reconciliation(
      self, directory, monkeypatch
  ):
    dead_pid = _spawn_and_reap_pid()
    token = "retry-after-state-write-failure"
    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=dead_pid,
        token=token,
    )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 0,
            "ready_credit": False,
        }),
        encoding="utf-8",
    )
    real_save_state = oc._save_state

    def fail_save(*_args, **_kwargs):
      raise OSError("simulated state write failure")

    monkeypatch.setattr(oc, "_save_state", fail_save)
    with pytest.raises(OSError, match="simulated state write failure"):
      oc.record_phase_startup_failure(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          token=token,
          error_kind="openclaw_network_capacity",
      )
    assert json.loads(state_path.read_text(encoding="utf-8"))["capacity"] == 4
    assert (Path(directory) / "active-slot-00.phase.json").exists()

    monkeypatch.setattr(oc, "_save_state", real_save_state)
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == 2

  def test_dead_owner_after_ready_is_not_a_capacity_failure(self, directory):
    """A dead owner that already reached readiness proved the slot works --
    treating its death as a capacity failure would be wrong: the slot is
    fine, the *process* just ended (normally or otherwise)."""
    dead_pid = _spawn_and_reap_pid()
    _write_dead_phase_record(
        directory, 0, phase=oc.PHASE_READY, dead_pid=dead_pid, token="t"
    )
    before = oc.current_capacity(directory)
    was_abandoned = oc.reconcile_abandoned_phase(
        directory, slot_prefix="active-slot", slot_index=0
    )
    assert was_abandoned is False
    assert oc.current_capacity(directory) == before
    assert not (Path(directory) / "active-slot-00.phase.json").exists()

  def test_live_pid_on_free_valid_ready_is_cleaned_without_backoff(
      self, directory
  ):
    """The caller's free-slot flock makes the record stale, but a valid
    READY phase still proves that this acquisition once started successfully.
    """
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="live-ready-token",
    )
    oc.record_phase_ready(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        token="live-ready-token",
    )
    before = oc.current_capacity(directory)

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is False
    )
    assert oc.current_capacity(directory) == before
    assert not (Path(directory) / "active-slot-00.phase.json").exists()

  @pytest.mark.parametrize("token", [None, "", 7])
  def test_live_pid_malformed_ready_record_backs_off(self, directory, token):
    """A live PID cannot make tokenless/corrupt READY into valid evidence.

    Reconciliation's caller already owns the free slot flock, which is the
    authoritative proof that this payload no longer belongs to a holder.
    """
    phase_path = Path(directory) / "active-slot-00.phase.json"
    phase_path.write_text(
        json.dumps({
            "phase": oc.PHASE_READY,
            "pid": str(os.getpid()),
            "starttime": oc.own_process_starttime(),
            "token": token,
        }),
        encoding="utf-8",
    )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 0,
            "ready_credit": True,
        }),
        encoding="utf-8",
    )

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == 2
    assert not phase_path.exists()

  def test_tokenless_phase_evidence_identity_is_collision_free(self):
    first = {"pid": "1:2", "starttime": "3"}
    second = {"pid": "1", "starttime": "2:3"}

    def colon_joined_identity(payload):
      return ":".join((
          "active-slot",
          "0",
          str(payload["pid"]),
          str(payload["starttime"]),
      ))

    # A colon-joined identity collides for these two records.
    assert colon_joined_identity(first) == colon_joined_identity(second)
    assert oc._phase_evidence_id(
        first, slot_prefix="active-slot", slot_index=0
    ) != oc._phase_evidence_id(second, slot_prefix="active-slot", slot_index=0)

  def test_mismatched_tokenless_journal_value_cannot_suppress_backoff(
      self, directory
  ):
    """A journal value that differs from the phase identity is not trusted."""
    phase_path = Path(directory) / "active-slot-00.phase.json"
    phase_path.write_text(
        json.dumps({
            "phase": oc.PHASE_STARTING,
            "pid": "1",
            "starttime": "2:3",
        }),
        encoding="utf-8",
    )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 0,
            "ready_credit": False,
            "applied_abandoned_phases": {
                oc._phase_slot_key("active-slot", 0): "active-slot:0:1:2:3"
            },
        }),
        encoding="utf-8",
    )

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == 2
    assert not phase_path.exists()

  def test_live_pid_starting_record_on_free_slot_backs_off(self, directory):
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid=str(os.getpid()),
        starttime=oc.own_process_starttime(),
        token="t",
    )
    was_abandoned = oc.reconcile_abandoned_phase(
        directory, slot_prefix="active-slot", slot_index=0
    )
    assert was_abandoned is True
    # PID liveness is not ownership. The caller's free-slot flock proves that
    # the STARTING phase was abandoned and makes it safe to retire.
    assert not (Path(directory) / "active-slot-00.phase.json").exists()

  def test_zombie_owner_is_not_live_ready_evidence(
      self, directory, monkeypatch
  ):
    """A zombie cannot contribute positive evidence to dynamic growth."""

    def fake_identity(pid):
      return ("Z", "123")

    monkeypatch.setattr(oc, "_proc_identity", fake_identity)
    oc.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=0,
        pid="99999999",
        starttime="123",
        token="t",
    )
    oc.record_phase_ready(
        directory, slot_prefix="active-slot", slot_index=0, token="t"
    )
    assert not oc.phase_is_live_and_ready(
        directory, slot_prefix="active-slot", slot_index=0
    )

  def test_no_phase_record_reconciles_to_nothing(self, directory):
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=7
        )
        is False
    )

  @pytest.mark.parametrize(
      ("slot_prefix", "slot_index"),
      (("other-slot", 0), ("active-slot", -1), ("active-slot", 4096)),
  )
  def test_reconciliation_rejects_unjournaled_slot_identity(
      self, directory, slot_prefix, slot_index
  ):
    with pytest.raises(ValueError, match="valid active-slot index"):
      oc.reconcile_abandoned_phase(
          directory, slot_prefix=slot_prefix, slot_index=slot_index
      )

  def test_backoff_is_durable_before_abandoned_phase_is_deleted(
      self, directory, monkeypatch
  ):
    dead_pid = _spawn_and_reap_pid()
    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=dead_pid,
        token="durable-token",
    )
    phase_path = Path(directory) / "active-slot-00.phase.json"
    original_save = oc._save_state

    def fail_save(*_args, **_kwargs):
      raise OSError("simulated policy-state write failure")

    monkeypatch.setattr(oc, "_save_state", fail_save)
    with pytest.raises(OSError, match="policy-state write failure"):
      oc.reconcile_abandoned_phase(
          directory, slot_prefix="active-slot", slot_index=0
      )
    assert phase_path.exists()

    monkeypatch.setattr(oc, "_save_state", original_save)
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert not phase_path.exists()
    assert oc.current_capacity(directory) == oc.MIN_CAPACITY

  def test_retry_after_phase_delete_failure_does_not_backoff_twice(
      self, directory, monkeypatch
  ):
    monkeypatch.setattr(oc, "MAX_CAPACITY", 8)
    for _ in range(4):
      oc.record_ready(directory, live_leases=100, waiting=100)
    before = oc.current_capacity(directory)
    dead_pid = _spawn_and_reap_pid()
    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=dead_pid,
        token="once-token",
    )
    phase_path = Path(directory) / "active-slot-00.phase.json"
    original_remove = os.remove

    def fail_phase_remove(path):
      if Path(path) == phase_path:
        raise OSError("simulated phase delete failure")
      return original_remove(path)

    monkeypatch.setattr(os, "remove", fail_phase_remove)
    with pytest.raises(OSError, match="phase delete failure"):
      oc.reconcile_abandoned_phase(
          directory, slot_prefix="active-slot", slot_index=0
      )
    after_first = oc.current_capacity(directory)
    assert after_first == max(oc.MIN_CAPACITY, before // 2)
    assert phase_path.exists()

    monkeypatch.setattr(os, "remove", original_remove)
    oc.reconcile_abandoned_phase(
        directory, slot_prefix="active-slot", slot_index=0
    )
    assert oc.current_capacity(directory) == after_first
    assert not phase_path.exists()

  def test_same_token_in_two_slots_does_not_skip_second_backoff(
      self, directory, monkeypatch
  ):
    """Journal identity is slot plus token, never a raw token globally."""
    monkeypatch.setattr(oc, "MAX_CAPACITY", 8)
    for _ in range(2):
      oc.record_ready(directory, live_leases=100, ready_leases=100, waiting=100)
    assert oc.current_capacity(directory) == 4

    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=999999999,
        token="same-token",
    )
    phase_zero = Path(directory) / "active-slot-00.phase.json"
    original_remove = os.remove

    def fail_slot_zero_remove(path):
      if Path(path) == phase_zero:
        raise OSError("retain slot-zero phase journal")
      return original_remove(path)

    monkeypatch.setattr(os, "remove", fail_slot_zero_remove)
    with pytest.raises(OSError, match="retain slot-zero"):
      oc.reconcile_abandoned_phase(
          directory, slot_prefix="active-slot", slot_index=0
      )
    assert oc.current_capacity(directory) == 2

    # Simulate external cleanup after the journaled delete failure. The
    # slot-zero journal entry remains in persisted state.
    original_remove(phase_zero)
    monkeypatch.setattr(os, "remove", original_remove)
    _write_dead_phase_record(
        directory,
        1,
        phase=oc.PHASE_STARTING,
        dead_pid=999999999,
        token="same-token",
    )
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=1
        )
        is True
    )
    assert oc.current_capacity(directory) == 1

  def test_same_token_on_two_slots_cannot_suppress_either_slot(self, directory):
    """Each exact current phase is reconciled independently by the
    per-(slot,token) idempotence journal -- a token shared across two
    different slots does not let one slot's applied entry suppress the
    other's. But both were admitted under the same congestion epoch (0), so
    failure-storm coalescing means only the first actually halves; the
    second is correctly stale, not a second independent halving."""
    for slot_index in (0, 1):
      _write_dead_phase_record(
          directory,
          slot_index,
          phase=oc.PHASE_STARTING,
          dead_pid=999999999,
          token="shared-token",
      )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 1,
            "ready_credit": False,
        }),
        encoding="utf-8",
    )
    assert oc._load_state(directory)["applied_abandoned_phases"] == {}

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=1
        )
        is True
    )
    assert oc.current_capacity(directory) == 2
    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=0
        )
        is True
    )
    assert oc.current_capacity(directory) == 2

  def test_unreadable_other_phase_does_not_block_slot_reconciliation(
      self, directory
  ):
    """A corrupt phase at one slot leaves another slot's backoff intact."""
    corrupt_phase = Path(directory) / "active-slot-00.phase.json"
    corrupt_phase.write_text("{", encoding="utf-8")
    _write_dead_phase_record(
        directory,
        1,
        phase=oc.PHASE_STARTING,
        dead_pid=999999999,
        token="slot-one-token",
    )
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_path.write_text(
        json.dumps({
            "capacity": 4,
            "high_water_slot_index": 1,
            "ready_credit": False,
        }),
        encoding="utf-8",
    )
    loaded = oc._load_state(directory)
    assert loaded["applied_abandoned_phases"] == {}

    assert (
        oc.reconcile_abandoned_phase(
            directory, slot_prefix="active-slot", slot_index=1
        )
        is True
    )
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["capacity"] == 2
    assert corrupt_phase.exists()

  def test_directory_scan_failure_stops_abandoned_phase_reconciliation(
      self, directory, monkeypatch
  ):
    """No policy decision is safe while durable inventory is unavailable."""
    _write_dead_phase_record(
        directory,
        0,
        phase=oc.PHASE_STARTING,
        dead_pid=999999999,
        token="token-during-scan-error",
    )
    phase_path = Path(directory) / "active-slot-00.phase.json"
    state_path = Path(directory) / "openclaw-capacity-state.json"
    state_text = json.dumps({
        "capacity": 4,
        "high_water_slot_index": 0,
        "ready_credit": False,
    })
    state_path.write_text(state_text, encoding="utf-8")

    def fail_listdir(_directory):
      raise OSError("simulated directory scan failure")

    monkeypatch.setattr(os, "listdir", fail_listdir)
    with pytest.raises(SetupInfrastructureError) as raised:
      oc.reconcile_abandoned_phase(
          directory, slot_prefix="active-slot", slot_index=0
      )
    assert raised.value.error_kind == "openclaw_state_inventory_unavailable"
    assert state_path.read_text(encoding="utf-8") == state_text
    assert phase_path.exists()

  def test_failed_best_effort_prunes_do_not_grow_journal_without_phases(
      self, directory, monkeypatch
  ):
    """The essential backoff save succeeds and each phase delete succeeds,
    but every following best-effort prune save fails. A later authoritative
    per-slot phase scan must discard those stale journal entries before the
    next essential write, even while an unrelated slot is corrupt.
    """
    original_save = oc._save_state
    save_calls = 0

    def fail_every_prune(target_directory, state):
      nonlocal save_calls
      save_calls += 1
      if save_calls % 2 == 0:
        raise OSError("simulated best-effort prune failure")
      return original_save(target_directory, state)

    monkeypatch.setattr(oc, "_save_state", fail_every_prune)
    state_path = Path(directory) / "openclaw-capacity-state.json"
    phase_path = Path(directory) / "active-slot-00.phase.json"
    corrupt_phase_path = Path(directory) / "active-slot-63.phase.json"
    corrupt_phase_path.write_text("{", encoding="utf-8")
    for ordinal in range(25):
      oc.record_phase_starting(
          directory,
          slot_prefix="active-slot",
          slot_index=0,
          pid="999999999",
          starttime="1",
          token=f"abandoned-{ordinal}",
      )
      assert (
          oc.reconcile_abandoned_phase(
              directory, slot_prefix="active-slot", slot_index=0
          )
          is True
      )
      assert not phase_path.exists()
      persisted = json.loads(state_path.read_text(encoding="utf-8"))
      assert len(persisted["applied_abandoned_phases"]) <= 1

    assert save_calls == 50
    # Slot 63's corrupt evidence makes only slot 63 non-authoritative. It
    # cannot preserve any stale slot-zero entry or disable global pruning.
    assert oc._load_state(directory)["applied_abandoned_phases"] == {}
    oc.record_ready(directory, live_leases=0, ready_leases=0, waiting=0)
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["applied_abandoned_phases"] == {}
    assert corrupt_phase_path.exists()
