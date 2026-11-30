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

"""Focused tests for cross-run harness-startup admission."""

from __future__ import annotations

import fcntl
import json
import multiprocessing
import os
from pathlib import Path
import queue
import subprocess
import threading
import time

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common import docker_cleanup_quarantine
from multiverse.harnesses.common import docker_create_intent
from multiverse.harnesses.common import startup_capacity
from multiverse.harnesses.common.startup_admission import _acquire_admission_lease
from multiverse.harnesses.common.startup_admission import _configured_admission_directory
from multiverse.harnesses.common.startup_admission import _configured_openclaw_capacity
from multiverse.harnesses.common.startup_admission import _configured_openclaw_wait_seconds
from multiverse.harnesses.common.startup_admission import _configured_wait_seconds
from multiverse.harnesses.common.startup_admission import _highest_slot_lock_index
from multiverse.harnesses.common.startup_admission import _MAX_OPENCLAW_ACTIVE_SLOTS
from multiverse.harnesses.common.startup_admission import _try_lock_slot
from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease
from multiverse.harnesses.common.startup_admission import admission_policy_metadata
from multiverse.harnesses.common.startup_admission import DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY
from multiverse.harnesses.common.startup_admission import DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS
from multiverse.harnesses.common.startup_admission import DEFAULT_STARTUP_WAIT_SECONDS
from multiverse.harnesses.common.startup_admission import harness_startup_admission
from multiverse.harnesses.common.startup_admission import openclaw_reconciliation_admission

# ``spawn`` must import the test and runtime dependency graph before reporting
# readiness. This is a bootstrap/cleanup bound, not the admission-time policy.
_SPAWN_PROCESS_TIMEOUT_SECONDS = 15


def _acquire_in_child(directory: str, events) -> None:
  events.put("started")
  with harness_startup_admission(
      directory=directory, capacity=1, wait_seconds=5
  ):
    events.put("acquired")


def _hold_active_in_child(directory: str, ready) -> None:
  lease = acquire_openclaw_active_lease(
      directory=directory, capacity=1, wait_seconds=5
  )
  ready.set()
  try:
    time.sleep(30)
  finally:
    lease.release()


def test_second_thread_waits_until_the_first_lease_releases(tmp_path):
  acquired = threading.Event()

  def contender():
    with harness_startup_admission(
        directory=str(tmp_path), capacity=1, wait_seconds=2
    ):
      acquired.set()

  with harness_startup_admission(
      directory=str(tmp_path), capacity=1, wait_seconds=2
  ):
    thread = threading.Thread(target=contender)
    thread.start()
    assert not acquired.wait(timeout=0.15)

  assert acquired.wait(timeout=1)
  thread.join(timeout=1)
  assert not thread.is_alive()


def test_second_process_waits_for_the_same_host_slot(tmp_path):
  # Use a fresh interpreter: a fork made while the parent owns the lease also
  # inherits that exact file description, which is not how independent
  # benchmark runner processes start.
  context = multiprocessing.get_context("spawn")
  events = context.Queue()

  with harness_startup_admission(
      directory=str(tmp_path), capacity=1, wait_seconds=2
  ):
    child = context.Process(
        target=_acquire_in_child, args=(str(tmp_path), events)
    )
    child.start()
    assert events.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS) == "started"
    with pytest.raises(queue.Empty):
      events.get(timeout=0.15)

  assert events.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS) == "acquired"
  child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
  assert child.exitcode == 0


def test_timeout_is_typed_transient_infrastructure(tmp_path):
  with harness_startup_admission(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  ):
    started = time.monotonic()
    with pytest.raises(TransientInfrastructureError) as raised:
      with harness_startup_admission(
          directory=str(tmp_path), capacity=1, wait_seconds=0.1
      ):
        pytest.fail("occupied slot must not be admitted")

  assert time.monotonic() - started < 1
  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "harness_startup_capacity_wait"
  assert raised.value.phase == "harness_setup"


def test_generic_startup_admission_cancels_without_waiting(tmp_path):
  cancelled = threading.Event()
  cancelled.set()

  with pytest.raises(InterruptedError, match="admission cancelled"):
    with harness_startup_admission(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=1800,
        cancel_event=cancelled,
    ):
      pytest.fail("a cancelled startup must not acquire a slot")


def test_openclaw_active_admission_cancels_without_waiting(tmp_path):
  cancelled = threading.Event()
  cancelled.set()

  with pytest.raises(InterruptedError, match="admission cancelled"):
    acquire_openclaw_active_lease(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=1800,
        cancel_event=cancelled,
    )


def test_cancel_racing_successful_flock_releases_slot_before_return(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import startup_admission

  cancelled = threading.Event()
  original_try_lock = startup_admission._try_lock_slot
  raced = False

  def cancel_after_lock(path):
    nonlocal raced
    held = original_try_lock(path)
    if held is not None and not raced:
      raced = True
      cancelled.set()
    return held

  monkeypatch.setattr(startup_admission, "_try_lock_slot", cancel_after_lock)
  with pytest.raises(InterruptedError, match="admission cancelled"):
    with harness_startup_admission(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=2,
        cancel_event=cancelled,
    ):
      pytest.fail("post-flock cancellation must not yield admission")

  assert raced
  cancelled.clear()
  monkeypatch.setattr(startup_admission, "_try_lock_slot", original_try_lock)
  with harness_startup_admission(
      directory=str(tmp_path), capacity=1, wait_seconds=0.1
  ):
    pass


def test_scanned_free_callback_exception_immediately_releases_slot(tmp_path):
  def fail_reconciliation(_index):
    raise RuntimeError("reconciliation failed")

  arguments = {
      "directory": str(tmp_path),
      "capacity": 1,
      "wait_seconds": 0.1,
      "slot_prefix": "callback-slot",
      "timeout_error_kind": "callback_timeout",
      "timeout_detail": "callback slot remained locked",
  }
  with pytest.raises(RuntimeError, match="reconciliation failed") as raised:
    _acquire_admission_lease(
        **arguments, on_slot_scanned_free=fail_reconciliation
    )

  # Keep the exception and its traceback alive while reacquiring. The
  # traceback must not retain the unowned descriptor and its flock.
  assert raised.value.__traceback__ is not None
  replacement = _acquire_admission_lease(**arguments)
  replacement.release()


def test_acquired_callback_exception_immediately_releases_slot(tmp_path):
  def fail_phase_write(_index):
    raise RuntimeError("phase write failed")

  arguments = {
      "directory": str(tmp_path),
      "capacity": 1,
      "wait_seconds": 0.1,
      "slot_prefix": "callback-slot",
      "timeout_error_kind": "callback_timeout",
      "timeout_detail": "callback slot remained locked",
  }
  with pytest.raises(RuntimeError, match="phase write failed") as raised:
    _acquire_admission_lease(**arguments, on_slot_acquired=fail_phase_write)

  # `on_slot_acquired` runs after the candidate is popped from the outer
  # cleanup list. Retaining its traceback must not retain the flock too.
  assert raised.value.__traceback__ is not None
  replacement = _acquire_admission_lease(**arguments)
  replacement.release()


def test_pending_reconciler_receives_only_the_remaining_wait_budget(tmp_path):
  (tmp_path / "pending-create-00.json").write_text("blocked", encoding="utf-8")
  budgets = []

  with pytest.raises(TransientInfrastructureError) as raised:
    _acquire_admission_lease(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=0.05,
        slot_prefix="active-slot",
        timeout_error_kind="bounded_wait",
        timeout_detail="bounded wait expired",
        pending_create_directory=str(tmp_path),
        pending_create_reconciler=budgets.append,
    )

  assert raised.value.error_kind == "bounded_wait"
  assert len(budgets) == 1
  assert 0 < budgets[0] <= 0.05


def test_pending_intent_is_rechecked_after_active_flock_handoff(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import startup_admission

  original_try_lock = startup_admission._try_lock_slot
  published = False

  def publish_between_old_check_and_lock(path):
    nonlocal published
    held = original_try_lock(path)
    if held is not None and not published:
      published = True
      (tmp_path / "pending-create-00.json").write_text(
          "quarantined", encoding="utf-8"
      )
    return held

  monkeypatch.setattr(
      startup_admission, "_try_lock_slot", publish_between_old_check_and_lock
  )
  with pytest.raises(TransientInfrastructureError) as raised:
    _acquire_admission_lease(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=0.05,
        slot_prefix="active-slot",
        timeout_error_kind="bounded_wait",
        timeout_detail="bounded wait expired",
        pending_create_directory=str(tmp_path),
    )

  assert published
  assert raised.value.error_kind == "bounded_wait"


def test_exception_releases_the_slot(tmp_path):
  with pytest.raises(RuntimeError, match="startup failed"):
    with harness_startup_admission(
        directory=str(tmp_path), capacity=1, wait_seconds=1
    ):
      raise RuntimeError("startup failed")

  with harness_startup_admission(
      directory=str(tmp_path), capacity=1, wait_seconds=0.1
  ):
    pass


def test_configuration_is_bounded_and_invalid_values_use_defaults():
  assert _configured_wait_seconds("invalid") == DEFAULT_STARTUP_WAIT_SECONDS
  assert _configured_wait_seconds(float("inf")) == DEFAULT_STARTUP_WAIT_SECONDS
  assert _configured_wait_seconds(-1) == DEFAULT_STARTUP_WAIT_SECONDS
  assert (
      _configured_openclaw_wait_seconds("invalid")
      == DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS
  )
  # _configured_openclaw_capacity is only a test-pin clamp (no operator env
  # override) -- see its docstring.
  assert _MAX_OPENCLAW_ACTIVE_SLOTS == 512
  assert _configured_openclaw_capacity("invalid") == _MAX_OPENCLAW_ACTIVE_SLOTS
  assert _configured_openclaw_capacity(0) == 1
  assert _configured_openclaw_capacity(10_000) == 512


def test_static_openclaw_acquisition_clamps_capacity_to_512(tmp_path):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=10_000, wait_seconds=2
  )
  try:
    assert lease.slot_index == 0
    assert (tmp_path / "active-slot-511.lock").is_file()
    assert not (tmp_path / "active-slot-512.lock").exists()
  finally:
    lease.release()


def test_acquire_admission_lease_requires_one_capacity_source(tmp_path):
  """Neither a fixed `capacity` nor a `live_capacity` source is an ambiguous
  caller error, not a silent default -- there is no reasonable value to
  fall back to."""
  with pytest.raises(ValueError, match="requires either capacity"):
    _acquire_admission_lease(
        directory=str(tmp_path),
        wait_seconds=1,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
    )


def test_acquire_admission_lease_rejects_both_capacity_sources(tmp_path):
  """Passing both is what let a real, computed OpenClaw ceiling silently
  never apply in production: `live_capacity` always won, and the separately
  parsed/clamped `capacity` argument was never read. Reject the ambiguity
  outright instead of re-creating a value nobody can observe."""
  with pytest.raises(ValueError, match="not both"):
    _acquire_admission_lease(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=1,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
        live_capacity=lambda: 5,
    )


def test_pinned_capacity_is_honored_through_live_capacity(tmp_path):
  """`acquire_openclaw_active_lease` always supplies `live_capacity`, and an
  explicit `capacity` reaches admission through it as the pinned value.
  """
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=100, wait_seconds=1
  )
  try:
    assert lease.slot_index == 0
    # A second acquisition against the same pinned capacity=100 must not be
    # rejected as though some lower ceiling applied.
    second = acquire_openclaw_active_lease(
        directory=str(tmp_path), capacity=100, wait_seconds=1
    )
    try:
      assert second.slot_index == 1
    finally:
      second.release()
  finally:
    lease.release()


def test_blank_admission_directory_never_resolves_to_current_directory(
    monkeypatch,
):
  monkeypatch.setenv("MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR", "   ")
  assert (
      _configured_admission_directory(
          None,
          environment_name="MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR",
          default=DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY,
      )
      == DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY
  )


def test_admission_policy_metadata_reports_effective_non_secret_values(
    tmp_path, monkeypatch
):
  # Isolate both the OpenClaw active-admission and generic-startup
  # directories: there is no env override that can force either
  # `openclaw_max_active` or `startup_max_in_flight` to a fixed value, so
  # this must read genuinely fresh, unpolluted state directories to get
  # deterministic bootstrap capacities rather than whatever other tests
  # left behind in the real default directories.
  monkeypatch.setenv(
      "MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR", str(tmp_path / "openclaw")
  )
  monkeypatch.setenv(
      "MULTIVERSE_HARNESS_STARTUP_ADMISSION_DIR", str(tmp_path / "startup")
  )
  monkeypatch.setenv("MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS", "12.5")
  monkeypatch.setenv("MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS", "45")
  monkeypatch.setenv(
      "MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR", str(tmp_path / "active")
  )

  from multiverse.harnesses.common import openclaw_capacity

  assert admission_policy_metadata() == {
      "startup_max_in_flight": startup_capacity.DEFAULT_BOOTSTRAP_CAPACITY,
      "startup_wait_seconds": 12.5,
      "openclaw_max_active": openclaw_capacity.DEFAULT_START_CAPACITY,
      "openclaw_active_wait_seconds": 45.0,
  }


def test_admission_metadata_reads_evolved_dynamic_capacity(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import openclaw_capacity

  active_directory = str(tmp_path / "active")
  monkeypatch.setenv(
      "MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR", active_directory
  )
  Path(active_directory).mkdir()
  before = openclaw_capacity.current_capacity(active_directory)
  openclaw_capacity.record_ready(
      active_directory, live_leases=2, ready_leases=2, waiting=1
  )

  policy = admission_policy_metadata()

  assert policy["openclaw_max_active"] == before + 1


def test_non_openclaw_metadata_does_not_touch_openclaw_state(
    tmp_path, monkeypatch
):
  invalid_state_path = tmp_path / "not-a-directory"
  invalid_state_path.write_text("ordinary file", encoding="utf-8")
  monkeypatch.setenv(
      "MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR", str(invalid_state_path)
  )
  monkeypatch.setenv(
      "MULTIVERSE_HARNESS_STARTUP_ADMISSION_DIR", str(tmp_path / "startup")
  )

  assert admission_policy_metadata(include_openclaw=False) == {
      "startup_max_in_flight": startup_capacity.DEFAULT_BOOTSTRAP_CAPACITY,
      "startup_wait_seconds": DEFAULT_STARTUP_WAIT_SECONDS,
  }


def test_active_openclaw_lease_covers_full_lifetime_and_releases_idempotently(
    tmp_path,
):
  first = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  acquired = threading.Event()

  def contender():
    lease = acquire_openclaw_active_lease(
        directory=str(tmp_path), capacity=1, wait_seconds=2
    )
    acquired.set()
    lease.release()

  thread = threading.Thread(target=contender)
  thread.start()
  assert not acquired.wait(timeout=0.15)
  first.release()
  first.release()
  assert first.released
  assert acquired.wait(timeout=1)
  thread.join(timeout=1)
  assert not thread.is_alive()


def test_active_openclaw_timeout_is_typed_transient(tmp_path):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=0.1
      )
  finally:
    lease.release()

  assert raised.value.error_kind == "openclaw_active_capacity_wait"
  assert raised.value.phase == "harness_setup"


def test_late_demand_growth_is_usable_without_waiting_for_leases_to_drain(
    tmp_path,
):
  """Both bootstrap leases reach readiness
  while nothing else is waiting (proving capacity 2 is fully healthy), and
  only *then* does a third acquisition begin. Without a late-demand credit,
  capacity could never grow for this waiter: both leases already spent their
  one-shot mark_ready() call, and nothing will call it again on their behalf.

  The third acquisition is admitted without either original lease releasing, and
  to the newly eligible index: a capacity increase is usable immediately,
  instead of waiting for the leases that justified it.
  """
  directory = str(tmp_path)
  first = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  second = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  first.mark_ready()
  second.mark_ready()

  granted = {}
  admitted = threading.Event()

  def contender():
    granted["lease"] = acquire_openclaw_active_lease(
        directory=directory, wait_seconds=5
    )
    admitted.set()

  thread = threading.Thread(target=contender)
  thread.start()
  try:
    assert admitted.wait(timeout=3)
    assert granted["lease"].slot_index == 2
  finally:
    thread.join(timeout=1)
    assert not thread.is_alive()
    if "lease" in granted:
      granted["lease"].release()
    first.release()
    second.release()


def test_starting_lock_does_not_create_ready_credit(tmp_path):
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  first = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  second = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  try:
    first.mark_ready()
    assert openclaw_capacity._load_state(directory)["ready_credit"] is False
    second.mark_ready()
    assert openclaw_capacity._load_state(directory)["ready_credit"] is True
  finally:
    first.release()
    second.release()


def test_dynamic_admission_creates_lock_files_up_to_capacity_and_high_water(
    tmp_path,
):
  held = [
      _try_lock_slot(tmp_path / f"active-slot-{index:02d}.lock")
      for index in range(64)
  ]
  assert all(slot is not None for slot in held)
  lease = None
  try:
    lease = _acquire_admission_lease(
        directory=str(tmp_path),
        wait_seconds=1,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
        live_capacity=lambda: 65,
        live_high_water=lambda: 64,
        dynamic_slot_limit=_MAX_OPENCLAW_ACTIVE_SLOTS,
    )
    assert lease.slot_index == 64
    # The scan creates lock files only up to the capacity and the high-water
    # mark.
    assert not (tmp_path / "active-slot-65.lock").exists()
  finally:
    if lease is not None:
      lease.release()
    for slot in held:
      if slot is not None:
        fcntl.flock(slot.fileno(), fcntl.LOCK_UN)
        slot.close()


@pytest.mark.parametrize(
    ("capacity", "occupied_indices"),
    (
        (4, (10, 11)),
        (65, tuple(range(64, 71))),
        (100, tuple(range(64, 114))),
    ),
)
def test_high_index_holders_consume_capacity_while_low_slots_admit(
    tmp_path, capacity, occupied_indices
):
  """Occupancy is not prefix-shaped: high-index holders consume capacity while
  low slots sit free. Each new lease takes the lowest free slot, and admission
  stops once the high-index holders plus the new leases reach the capacity.
  """
  occupied = [
      _try_lock_slot(tmp_path / f"active-slot-{index:02d}.lock")
      for index in occupied_indices
  ]
  assert all(slot is not None for slot in occupied)
  arguments = {
      "directory": str(tmp_path),
      "slot_prefix": "active-slot",
      "timeout_error_kind": "openclaw_active_capacity_wait",
      "timeout_detail": "timed out waiting for an active slot",
      "live_capacity": lambda: capacity,
      "live_high_water": lambda: max(occupied_indices),
      "dynamic_slot_limit": _MAX_OPENCLAW_ACTIVE_SLOTS,
  }
  leases = []
  try:
    for expected_index in range(capacity - len(occupied_indices)):
      leases.append(_acquire_admission_lease(**arguments, wait_seconds=1))
      assert leases[-1].slot_index == expected_index
    with pytest.raises(TransientInfrastructureError) as raised:
      _acquire_admission_lease(**arguments, wait_seconds=0.05)
    assert raised.value.error_kind == "openclaw_active_capacity_wait"
  finally:
    for lease in leases:
      lease.release()
    for slot in occupied:
      if slot is not None:
        fcntl.flock(slot.fileno(), fcntl.LOCK_UN)
        slot.close()


def test_concurrent_new_leases_do_not_count_each_other_as_live(
    tmp_path,
):
  """With two true holders and capacity four, two overlapping new leases are
  both admitted. Neither transaction may mistake the other's bookkeeping for
  live occupancy.
  """
  occupied = [
      _try_lock_slot(tmp_path / f"active-slot-{index:02d}.lock")
      for index in (10, 11)
  ]
  assert all(slot is not None for slot in occupied)
  arguments = {
      "directory": str(tmp_path),
      "wait_seconds": 1,
      "slot_prefix": "active-slot",
      "timeout_error_kind": "openclaw_active_capacity_wait",
      "timeout_detail": "timed out waiting for an active slot",
      "live_capacity": lambda: 4,
      "live_high_water": lambda: 11,
      "dynamic_slot_limit": _MAX_OPENCLAW_ACTIVE_SLOTS,
  }
  first = None
  second = None
  try:
    first = _acquire_admission_lease(**arguments)
    second = _acquire_admission_lease(**arguments)
    assert {first.slot_index, second.slot_index} == {0, 1}
  finally:
    if second is not None:
      second.release()
    if first is not None:
      first.release()
    for slot in occupied:
      if slot is not None:
        fcntl.flock(slot.fileno(), fcntl.LOCK_UN)
        slot.close()


@pytest.mark.parametrize(
    ("pending_index", "expected_new_slot"),
    (
        (0, 1),
        # The quarantined slot follows the first clean candidate. This proves
        # the whole free set is classified before slot 0 wins.
        (2, 0),
    ),
)
def test_pending_slot_is_quarantined_and_classified_before_selection(
    tmp_path, pending_index, expected_new_slot
):
  (tmp_path / f"pending-create-{pending_index:02d}.json").write_text(
      "quarantined", encoding="utf-8"
  )
  lease = None
  try:
    lease = _acquire_admission_lease(
        directory=str(tmp_path),
        wait_seconds=1,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
        pending_create_directory=str(tmp_path),
        live_capacity=lambda: 4,
        live_high_water=lambda: 0,
        dynamic_slot_limit=_MAX_OPENCLAW_ACTIVE_SLOTS,
    )
    assert lease.slot_index == expected_new_slot
    # The scan released the quarantined slot: its flock is free again.
    quarantined = _try_lock_slot(
        tmp_path / f"active-slot-{pending_index:02d}.lock"
    )
    assert quarantined is not None
    quarantined.close()
  finally:
    if lease is not None:
      lease.release()


def test_dynamic_admission_rejects_capacity_above_512_before_slot_scan(
    tmp_path,
):
  with pytest.raises(SetupInfrastructureError) as raised:
    _acquire_admission_lease(
        directory=str(tmp_path),
        wait_seconds=1,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
        live_capacity=lambda: _MAX_OPENCLAW_ACTIVE_SLOTS + 1,
        live_high_water=lambda: -1,
        dynamic_slot_limit=_MAX_OPENCLAW_ACTIVE_SLOTS,
    )

  assert raised.value.error_kind == "openclaw_active_capacity_invalid"
  assert not list(tmp_path.glob("active-slot-*.lock"))


def test_lost_capacity_state_does_not_forget_live_high_slots(tmp_path):
  from multiverse.harnesses.common import openclaw_capacity

  capacity = {"value": 4}

  def record_slot(index):
    openclaw_capacity.record_slot_used(str(tmp_path), index)
    openclaw_capacity.record_phase_starting(
        str(tmp_path),
        slot_prefix="active-slot",
        slot_index=index,
        pid=str(os.getpid()),
        starttime=openclaw_capacity.own_process_starttime(),
        token=f"token-{index}",
    )

  arguments = {
      "directory": str(tmp_path),
      "wait_seconds": 1,
      "slot_prefix": "active-slot",
      "timeout_error_kind": "openclaw_active_capacity_wait",
      "timeout_detail": "timed out waiting for an active slot",
      "live_capacity": lambda: capacity["value"],
      "live_high_water": lambda: openclaw_capacity.high_water_slot_index(
          str(tmp_path)
      ),
      "on_slot_acquired": record_slot,
  }
  leases = [_acquire_admission_lease(**arguments) for _ in range(4)]
  try:
    assert {lease.slot_index for lease in leases} == {0, 1, 2, 3}
    # Materialize a policy state file, then remove it to model a real loss.
    openclaw_capacity.record_ready(
        str(tmp_path), live_leases=4, ready_leases=0, waiting=0
    )
    leases[0].release()
    leases[1].release()
    (tmp_path / "openclaw-capacity-state.json").unlink()
    capacity["value"] = openclaw_capacity.current_capacity(str(tmp_path))
    assert capacity["value"] == openclaw_capacity.DEFAULT_START_CAPACITY
    assert openclaw_capacity.high_water_slot_index(str(tmp_path)) >= 3
    with pytest.raises(TransientInfrastructureError):
      _acquire_admission_lease(**{**arguments, "wait_seconds": 0.05})
  finally:
    for lease in leases:
      lease.release()


def test_held_slot_locks_count_without_capacity_state_or_phase_records(
    tmp_path, monkeypatch
):
  """A held slot flock consumes capacity when every JSON record is absent.

  With a starting capacity of two, leases stay live at slots 4 and 5. The
  capacity state and all phase records are then removed while the lock files
  stay, so the capacity reads as its starting value and the recorded
  high-water mark reads as unset. The slot lock files still name the highest
  index in use: admission counts the held flocks and grants no slot beyond
  the capacity.
  """
  from multiverse.harnesses.common import openclaw_capacity
  from multiverse.harnesses.common import ports

  port_directory = tmp_path / "ports"
  monkeypatch.setattr(ports, "_PORT_LOCK_DIR", str(port_directory))
  monkeypatch.setattr(
      ports, "_PORT_GLOBAL_LOCK", str(port_directory / "alloc.lock")
  )
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  directory = str(active_directory)
  # As many leases as the starting capacity stay live, all at slots above it.
  start_capacity = openclaw_capacity.DEFAULT_START_CAPACITY
  seeded_capacity = 3 * start_capacity
  state_path = active_directory / "openclaw-capacity-state.json"
  state_path.write_text(
      json.dumps({"capacity": seeded_capacity, "high_water_slot_index": -1}),
      encoding="utf-8",
  )
  leases = [
      acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
      for _ in range(seeded_capacity)
  ]
  granted = []
  try:
    assert [lease.slot_index for lease in leases] == list(
        range(seeded_capacity)
    )
    for lease in leases[: 2 * start_capacity]:
      lease.release()
    live = leases[2 * start_capacity :]

    state_path.unlink()
    for phase_path in active_directory.glob("active-slot-*.phase.json"):
      phase_path.unlink()
    for lease in live:
      assert (
          active_directory / f"active-slot-{lease.slot_index:02d}.lock"
      ).is_file()
    assert openclaw_capacity.current_capacity(directory) == start_capacity
    assert openclaw_capacity.high_water_slot_index(directory) == -1

    with pytest.raises(TransientInfrastructureError) as raised:
      while True:
        granted.append(
            acquire_openclaw_active_lease(directory=directory, wait_seconds=0.2)
        )
    assert raised.value.error_kind == "openclaw_active_capacity_wait"
    assert granted == []
    assert len(live) == openclaw_capacity.current_capacity(directory)
  finally:
    for lease in [*granted, *leases]:
      lease.release()


def test_slot_lock_names_outside_the_slot_bound_do_not_widen_the_scan(
    tmp_path,
):
  """Only a numbered lock file below the slot bound extends the scan."""
  from multiverse.harnesses.common import openclaw_capacity

  assert _highest_slot_lock_index(tmp_path, "active-slot") == -1
  for name in (
      f"active-slot-{openclaw_capacity.SLOT_INDEX_LIMIT}.lock",
      "active-slot-transaction.lock",
      "active-slot-x7.lock",
      "active-slot-07.phase.json",
      "reconcile-slot-09.lock",
  ):
    (tmp_path / name).touch()
  assert _highest_slot_lock_index(tmp_path, "active-slot") == -1
  (tmp_path / "active-slot-03.lock").touch()
  assert _highest_slot_lock_index(tmp_path, "active-slot") == 3

  lease = _acquire_admission_lease(
      directory=str(tmp_path),
      wait_seconds=1,
      slot_prefix="active-slot",
      timeout_error_kind="openclaw_active_capacity_wait",
      timeout_detail="timed out waiting for an active slot",
      live_capacity=lambda: 1,
      live_high_water=lambda: -1,
      dynamic_slot_limit=_MAX_OPENCLAW_ACTIVE_SLOTS,
  )
  try:
    assert lease.slot_index == 0
    # The scan covers slots 0..3 and creates no lock file above them.
    assert not (tmp_path / "active-slot-04.lock").exists()
  finally:
    lease.release()


def test_abandoned_phase_reconciliation_does_not_report_backoff_twice(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  openclaw_capacity.record_phase_starting(
      directory,
      slot_prefix="active-slot",
      slot_index=0,
      pid="999999999",
      starttime="1",
      token="abandoned-once",
  )

  def forbidden_second_report(*_args, **_kwargs):
    raise AssertionError("reconciler already applied the backoff")

  monkeypatch.setattr(
      openclaw_capacity,
      "record_phase_startup_failure",
      forbidden_second_report,
  )
  lease = acquire_openclaw_active_lease(directory=directory, wait_seconds=1)
  try:
    assert openclaw_capacity.current_capacity(directory) == 1
    replacement_phase = json.loads(
        (tmp_path / "active-slot-00.phase.json").read_text(encoding="utf-8")
    )
    assert replacement_phase["phase"] == openclaw_capacity.PHASE_STARTING
    assert replacement_phase["pid"] == str(os.getpid())
    assert (
        replacement_phase["starttime"]
        == openclaw_capacity.own_process_starttime()
    )
    assert replacement_phase["token"]
    assert replacement_phase["token"] != "abandoned-once"
  finally:
    lease.release()
  assert not (tmp_path / "active-slot-00.phase.json").exists()


def test_reported_startup_failure_is_bound_to_the_active_phase(tmp_path):
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  lease = acquire_openclaw_active_lease(directory=directory, wait_seconds=1)
  phase_path = tmp_path / f"active-slot-{lease.slot_index:02d}.phase.json"
  phase = json.loads(phase_path.read_text(encoding="utf-8"))
  try:
    lease.report_startup_failure("openclaw_network_capacity")
    state = openclaw_capacity._load_state(directory)
    assert state["capacity"] == openclaw_capacity.MIN_CAPACITY
    assert state["applied_abandoned_phases"] == {
        openclaw_capacity._phase_slot_key(
            "active-slot", lease.slot_index
        ): phase["token"]
    }
  finally:
    lease.release()


def test_failed_feedback_release_is_reconciled_once_by_next_acquisition(
    tmp_path, monkeypatch
):
  """A failed policy write must not lose the classified STARTING evidence.

  This uses the production lease factory twice: the first holder's feedback
  save fails and it releases; the next acquisition owns the now-free flock,
  persists one backoff from the retained phase, and replaces that evidence
  with its own fresh STARTING record.
  """
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  lease = acquire_openclaw_active_lease(directory=directory, wait_seconds=1)
  phase_path = tmp_path / f"active-slot-{lease.slot_index:02d}.phase.json"
  original_phase = json.loads(phase_path.read_text(encoding="utf-8"))
  state = openclaw_capacity._load_state(directory)
  state["capacity"] = 4
  openclaw_capacity._save_state(directory, state)
  real_save_state = openclaw_capacity._save_state

  def fail_save(*_args, **_kwargs):
    raise OSError("simulated feedback persistence failure")

  monkeypatch.setattr(openclaw_capacity, "_save_state", fail_save)
  with pytest.raises(OSError, match="feedback persistence failure"):
    lease.report_startup_failure("openclaw_network_capacity")
  lease.release()

  assert lease.released
  assert json.loads(phase_path.read_text(encoding="utf-8")) == original_phase
  # Release still relinquishes the real OS resource; only the recovery record
  # remains. A direct probe makes that separate from the next acquire below.
  probe = _try_lock_slot(tmp_path / f"active-slot-{lease.slot_index:02d}.lock")
  assert probe is not None
  fcntl.flock(probe.fileno(), fcntl.LOCK_UN)
  probe.close()

  monkeypatch.setattr(openclaw_capacity, "_save_state", real_save_state)
  replacement = acquire_openclaw_active_lease(
      directory=directory, wait_seconds=1
  )
  try:
    assert replacement.slot_index == lease.slot_index
    assert openclaw_capacity.current_capacity(directory) == 2
    replacement_phase = json.loads(phase_path.read_text(encoding="utf-8"))
    assert replacement_phase["phase"] == openclaw_capacity.PHASE_STARTING
    assert replacement_phase["token"] != original_phase["token"]
    assert (
        openclaw_capacity._load_state(directory)["applied_abandoned_phases"]
        == {}
    )
  finally:
    replacement.release()
  assert not phase_path.exists()


def test_unclassified_failure_does_not_retain_phase_or_back_off(tmp_path):
  """Only the explicit capacity-failure allowlist can defer phase cleanup."""
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  lease = acquire_openclaw_active_lease(directory=directory, wait_seconds=1)
  phase_path = tmp_path / f"active-slot-{lease.slot_index:02d}.phase.json"
  before = openclaw_capacity.current_capacity(directory)

  lease.report_startup_failure("some_other_bug")
  lease.release()

  assert not phase_path.exists()
  assert openclaw_capacity.current_capacity(directory) == before


@pytest.mark.parametrize(
    ("phase", "token", "expected_capacity"),
    (
        ("ready", "valid-ready-token", 4),
        ("ready", None, 2),
        ("starting", "valid-starting-token", 2),
    ),
)
def test_free_slot_phase_shape_governs_replacement_even_with_live_pid(
    tmp_path, phase, token, expected_capacity
):
  """Exercise the production free-slot callback, not only the policy helper."""
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  phase_path = tmp_path / "active-slot-00.phase.json"
  phase_path.write_text(
      json.dumps({
          "phase": phase,
          "pid": str(os.getpid()),
          "starttime": openclaw_capacity.own_process_starttime(),
          "token": token,
      }),
      encoding="utf-8",
  )
  (tmp_path / "openclaw-capacity-state.json").write_text(
      json.dumps({
          "capacity": 4,
          "high_water_slot_index": 0,
          "ready_credit": True,
      }),
      encoding="utf-8",
  )

  replacement = acquire_openclaw_active_lease(
      directory=directory, wait_seconds=1
  )
  try:
    assert replacement.slot_index == 0
    assert openclaw_capacity.current_capacity(directory) == expected_capacity
    if expected_capacity < 4:
      assert openclaw_capacity._load_state(directory)["ready_credit"] is False
    replacement_phase = json.loads(phase_path.read_text(encoding="utf-8"))
    assert replacement_phase["phase"] == openclaw_capacity.PHASE_STARTING
    assert replacement_phase["token"] != token
  finally:
    replacement.release()


def test_repeated_late_demand_credit_attempts_grow_capacity_at_most_once(
    tmp_path,
):
  """A backoff must clear an outstanding credit, and once a credit is spent,
  repeated waiter polls at the same live-lease count must not keep growing
  capacity without a fresh successful readiness event proving the new
  level."""
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  first = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  second = acquire_openclaw_active_lease(directory=directory, wait_seconds=2)
  try:
    first.mark_ready()
    second.mark_ready()
    assert openclaw_capacity._load_state(directory)["ready_credit"] is True

    # A fresh classified failure -- not through either already-ready lease,
    # whose one-shot report_startup_failure() is a no-op --
    # is real backoff evidence that must invalidate the outstanding credit.
    # Bind it to a fresh phase at an unused slot index.
    openclaw_capacity.record_phase_starting(
        directory,
        slot_prefix="active-slot",
        slot_index=2,
        pid=str(os.getpid()),
        starttime=openclaw_capacity.own_process_starttime(),
        token="fresh-failure",
    )
    openclaw_capacity.record_phase_startup_failure(
        directory,
        slot_prefix="active-slot",
        slot_index=2,
        token="fresh-failure",
        error_kind="openclaw_network_capacity",
    )
    assert openclaw_capacity._load_state(directory)["ready_credit"] is False
    assert openclaw_capacity.current_capacity(directory) == 1

    # The credit is cleared; polling with the same evidence must not regrow it.
    for _ in range(3):
      assert (
          openclaw_capacity.consume_ready_credit(directory, live_leases=2)
          is None
      )
    assert openclaw_capacity.current_capacity(directory) == 1
  finally:
    first.release()
    second.release()


def test_busy_capacity_transaction_does_not_consume_late_demand_credit(
    tmp_path,
):
  """Contention on the transaction lock is not evidence of saturation.

  A waiter that cannot perform the occupancy scan must leave an outstanding
  readiness credit untouched for a later authoritative, saturated scan.
  """
  from multiverse.harnesses.common import openclaw_capacity

  directory = str(tmp_path)
  openclaw_capacity.record_ready(
      directory, live_leases=2, ready_leases=2, waiting=0
  )
  assert openclaw_capacity._load_state(directory)["ready_credit"] is True

  lock_path = tmp_path / "active-slot-transaction.lock"
  lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
  fcntl.flock(lock_fd, fcntl.LOCK_EX)
  try:
    with pytest.raises(TransientInfrastructureError):
      _acquire_admission_lease(
          directory=directory,
          wait_seconds=0.1,
          slot_prefix="active-slot",
          timeout_error_kind="openclaw_active_capacity_wait",
          timeout_detail="timed out waiting for an active slot",
          live_capacity=lambda: openclaw_capacity.current_capacity(directory),
          live_high_water=lambda: 1,
          consume_late_demand_credit=lambda live: (
              openclaw_capacity.consume_ready_credit(
                  directory, live_leases=live
              )
              is not None
          ),
      )
  finally:
    fcntl.flock(lock_fd, fcntl.LOCK_UN)
    os.close(lock_fd)

  assert openclaw_capacity.current_capacity(directory) == 2
  assert openclaw_capacity._load_state(directory)["ready_credit"] is True


def test_count_live_slots_blocks_on_a_concurrent_scans_transaction_lock(
    tmp_path,
):
  """`_count_live_slots` must never overlap an in-progress admission scan's
  count-and-acquire transaction, or it can miscount a slot that scan is only
  probing (not yet granted, about to be released in its `finally`) as a
  genuine live lease -- see the function's own docstring."""
  from multiverse.harnesses.common.startup_admission import _count_live_slots

  directory = Path(tmp_path)
  slot_prefix = "probe-slot"
  lock_path = directory / f"{slot_prefix}-transaction.lock"
  lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
  fcntl.flock(lock_fd, fcntl.LOCK_EX)
  try:
    finished = threading.Event()
    result = {}

    def counter():
      result["count"] = _count_live_slots(directory, slot_prefix, 2)
      finished.set()

    thread = threading.Thread(target=counter)
    thread.start()
    try:
      assert not finished.wait(timeout=0.2)
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
    assert finished.wait(timeout=1)
    thread.join(timeout=1)
    assert result["count"] == 0
  finally:
    os.close(lock_fd)


def test_count_live_slots_rejects_symlink_transaction_lock(tmp_path):
  from multiverse.harnesses.common.startup_admission import _count_live_slots

  target = tmp_path / "outside.lock"
  target.write_text("unchanged", encoding="utf-8")
  (tmp_path / "probe-slot-transaction.lock").symlink_to(target)

  with pytest.raises(OSError):
    _count_live_slots(tmp_path, "probe-slot", 2)

  assert target.read_text(encoding="utf-8") == "unchanged"


def test_live_high_water_accounts_for_leases_above_reduced_capacity(
    tmp_path,
):
  """Dynamic capacity accounting (openclaw_capacity.py's high-water mark)
  must count leases held above the current capacity, not just
  `range(capacity)` -- otherwise a shrink while high-index leases are still
  held can overcommit."""
  capacity = {"value": 4}
  leases: list = []
  arguments = {
      "directory": str(tmp_path),
      "wait_seconds": 1,
      "slot_prefix": "active-slot",
      "timeout_error_kind": "openclaw_active_capacity_wait",
      "timeout_detail": "timed out waiting for an active slot",
      "live_capacity": lambda: capacity["value"],
      "live_high_water": lambda: max(
          (lease.slot_index for lease in leases), default=-1
      ),
  }
  for _ in range(4):
    leases.append(_acquire_admission_lease(**arguments))
  try:
    assert {lease.slot_index for lease in leases} == {0, 1, 2, 3}
    leases[0].release()
    leases[1].release()
    capacity["value"] = 2
    with pytest.raises(TransientInfrastructureError):
      _acquire_admission_lease(**{**arguments, "wait_seconds": 0.05})
  finally:
    for lease in leases[2:]:
      lease.release()


def test_two_slots_at_fixed_capacity_then_a_third_is_rejected(tmp_path):
  arguments = {
      "directory": str(tmp_path),
      "capacity": 2,
      "wait_seconds": 1,
      "slot_prefix": "active-slot",
      "timeout_error_kind": "openclaw_active_capacity_wait",
      "timeout_detail": "timed out waiting for an active slot",
  }
  first = _acquire_admission_lease(**arguments)
  second = None
  try:
    second = _acquire_admission_lease(**arguments)
    assert {first.slot_index, second.slot_index} == {0, 1}
    with pytest.raises(TransientInfrastructureError):
      _acquire_admission_lease(**{**arguments, "wait_seconds": 0.05})
  finally:
    first.release()
    if second is not None:
      second.release()


def test_lease_feedback_is_one_terminal_outcome_while_held(tmp_path):
  outcomes = []
  arguments = {
      "directory": str(tmp_path),
      "capacity": 1,
      "wait_seconds": 1,
      "slot_prefix": "feedback-slot",
      "timeout_error_kind": "timeout",
      "timeout_detail": "timeout",
      "on_ready": lambda: outcomes.append("ready"),
      "on_startup_failure": lambda kind: outcomes.append(kind),
  }

  ready_lease = _acquire_admission_lease(**arguments)
  ready_lease.mark_ready()
  ready_lease.report_startup_failure("late-failure")
  ready_lease.release()
  ready_lease.report_startup_failure("after-release")
  assert outcomes == ["ready"]

  failed_lease = _acquire_admission_lease(**arguments)
  failed_lease.report_startup_failure("startup-failure")
  failed_lease.mark_ready()
  failed_lease.release()
  assert outcomes == ["ready", "startup-failure"]


def test_backoff_discovered_mid_scan_governs_that_same_admission_decision(
    tmp_path,
):
  """`on_slot_scanned_free` can itself lower
  persisted capacity (an abandoned-startup reconciliation is real backoff
  evidence) mid-scan. The admission decision for *that same scan* must use
  the post-reconciliation capacity, not the value snapshotted before
  scanning began -- otherwise a scan that starts believing capacity is 4,
  discovers it should actually be 2, can still admit a low replacement on
  top of 2 already-live holders, yielding 3 live leases at capacity 2.
  """
  from multiverse.harnesses.common.startup_admission import _try_lock_slot

  directory = Path(str(tmp_path))
  # Two other leases genuinely held at indices 0 and 1, independent of the
  # acquisition under test below.
  held_0 = _try_lock_slot(directory / "active-slot-00.lock")
  held_1 = _try_lock_slot(directory / "active-slot-01.lock")
  assert held_0 is not None and held_1 is not None

  capacity_state = {"value": 4}

  def live_capacity() -> int:
    return capacity_state["value"]

  def on_slot_scanned_free(index: int) -> None:
    # Simulate discovering an abandoned startup at whichever free index is
    # scanned first -- real backoff evidence, applied immediately.
    capacity_state["value"] = 2

  try:
    with pytest.raises(TransientInfrastructureError):
      _acquire_admission_lease(
          directory=str(tmp_path),
          wait_seconds=0.05,
          slot_prefix="active-slot",
          timeout_error_kind="openclaw_active_capacity_wait",
          timeout_detail="timed out waiting for an active slot",
          live_capacity=live_capacity,
          live_high_water=lambda: 3,
          on_slot_scanned_free=on_slot_scanned_free,
      )
    # The backoff observed mid-scan must have taken effect: capacity ends
    # at 2, matching the 2 leases that were already genuinely live -- not
    # admitting a 3rd on top of them.
    assert capacity_state["value"] == 2
  finally:
    fcntl.flock(held_0.fileno(), fcntl.LOCK_UN)
    held_0.close()
    fcntl.flock(held_1.fileno(), fcntl.LOCK_UN)
    held_1.close()


def test_killed_active_lease_holder_releases_os_lock(tmp_path):
  context = multiprocessing.get_context("spawn")
  ready = context.Event()
  child = context.Process(
      target=_hold_active_in_child, args=(str(tmp_path), ready)
  )
  child.start()
  try:
    assert ready.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    with pytest.raises(TransientInfrastructureError):
      acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=0.1
      )
    child.terminate()
    child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    assert not child.is_alive()

    lease = acquire_openclaw_active_lease(
        directory=str(tmp_path), capacity=1, wait_seconds=1
    )
    lease.release()
  finally:
    if child.is_alive():
      child.terminate()
      child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)


def test_openclaw_reconciliation_is_serialized_across_waiters(tmp_path):
  acquired = threading.Event()

  def contender():
    with openclaw_reconciliation_admission(
        directory=str(tmp_path), wait_seconds=2
    ):
      acquired.set()

  with openclaw_reconciliation_admission(
      directory=str(tmp_path), wait_seconds=2
  ):
    thread = threading.Thread(target=contender)
    thread.start()
    assert not acquired.wait(timeout=0.15)

  assert acquired.wait(timeout=1)
  thread.join(timeout=1)
  assert not thread.is_alive()


def test_reconciliation_contender_does_not_donate_admission_deadline(
    tmp_path,
):
  # Slot zero is durably ambiguous and must remain fenced. Another process is
  # represented by the held reconciliation lease. A new waiter must abandon
  # housekeeping promptly and admit the independent clean slot instead of
  # spending its five-second admission budget waiting to become reconciler.
  (tmp_path / "pending-create-00.json").write_text(
      "still ambiguous", encoding="utf-8"
  )
  with openclaw_reconciliation_admission(
      directory=str(tmp_path), wait_seconds=1
  ):
    started = time.monotonic()
    lease = acquire_openclaw_active_lease(
        directory=str(tmp_path), capacity=2, wait_seconds=5
    )
    elapsed = time.monotonic() - started

  try:
    assert lease.slot_index == 1
    assert elapsed < 1.0
  finally:
    lease.release()


@pytest.mark.parametrize(
    ("module", "function_name", "error_kind"),
    [
        (
            docker_cleanup_quarantine,
            "reconcile_cleanup_quarantines",
            "openclaw_cleanup_reconciliation_timeout",
        ),
        (
            docker_create_intent,
            "reconcile_pending_create_intents",
            "openclaw_create_intent_reconciliation_timeout",
        ),
    ],
)
def test_bounded_reconciliation_timeout_ends_only_the_maintenance_pass(
    tmp_path, monkeypatch, module, function_name, error_kind
):
  def exhaust_maintenance_budget(*_args, **_kwargs):
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail="bounded reconciliation pass expired",
    )

  monkeypatch.setattr(module, function_name, exhaust_maintenance_budget)
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=2
  )
  try:
    assert lease.slot_index == 0
  finally:
    lease.release()


def _acquire_once_then_wait_for_release_signal(
    directory: str, start_barrier, release_event, results_queue
) -> None:
  """Real OS process: wait at the barrier, attempt exactly one acquisition,
  report the outcome, then hold whatever was acquired until told to
  release. Reporting before releasing (rather than looping over several
  attempts) is what makes a snapshot of *concurrent* holders observable --
  a process that finishes and releases before a sibling even starts would
  let cumulative acquisitions exceed capacity without any concurrent
  overcommit, which is a test-design artifact, not the invariant this test
  checks.
  """
  from multiverse.harnesses.common.startup_admission import _acquire_admission_lease

  start_barrier.wait(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
  lease = None
  try:
    lease = _acquire_admission_lease(
        directory=directory,
        wait_seconds=2,
        slot_prefix="active-slot",
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for an active slot",
        live_capacity=lambda: 3,
    )
    results_queue.put(("acquired", lease.slot_index))
  except TransientInfrastructureError:
    results_queue.put(("rejected", None))
  release_event.wait(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
  if lease is not None:
    lease.release()


def test_capacity_is_shared_across_real_processes_not_multiplied(tmp_path):
  """Test category (c): concurrent shrink/acquire under real processes.
  Four independent OS processes race for one lease each against a shared
  capacity of 3 at the same admission directory. If capacity were
  per-process instead of host-wide-shared, all four could succeed. This
  proves the number of *simultaneously held* leases across all four
  processes never exceeds the single shared capacity, and that no two
  processes are ever handed the same index.
  """
  context = multiprocessing.get_context("spawn")
  start_barrier = context.Barrier(4)
  release_event = context.Event()
  results_queue = context.Queue()
  children = [
      context.Process(
          target=_acquire_once_then_wait_for_release_signal,
          args=(str(tmp_path), start_barrier, release_event, results_queue),
      )
      for _ in range(4)
  ]
  for child in children:
    child.start()
  try:
    outcomes = [
        results_queue.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
        for _ in children
    ]
    # All four outcomes are collected -- and none of them can release until
    # release_event is set below -- so this is a genuine snapshot of
    # concurrently-held leases, not a cumulative count over time.
    acquired = [index for outcome, index in outcomes if outcome == "acquired"]
    rejected_count = sum(1 for outcome, _ in outcomes if outcome == "rejected")
    release_event.set()
    for child in children:
      child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
      assert not child.is_alive()
      assert child.exitcode == 0
  finally:
    release_event.set()
    for child in children:
      if child.is_alive():
        child.terminate()
        child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)

  assert len(acquired) == 3
  assert rejected_count == 1
  assert len(acquired) == len(set(acquired))
  assert set(acquired) == {0, 1, 2}


# --- Generic harness-startup dynamic capacity: integration tests ---
#
# The pure policy arithmetic (growth/backoff/epoch-coalescing/cooldown/
# stale-reset) is exhaustively covered directly against startup_capacity.py
# in test_startup_capacity.py. These tests instead exercise the full
# harness_startup_admission() context manager end-to-end -- real file
# locks, real waiter/phase markers, real success/failure reporting wired
# through HostAdmissionLease -- to prove the wiring itself is correct, not
# just the policy it calls into.


def test_success_grows_capacity_only_with_saturation_and_a_waiter(tmp_path):
  directory = str(tmp_path)
  before = startup_capacity.current_capacity(directory)

  # Saturate every existing slot with a real, currently-held lease so the
  # next success is evaluated against genuine saturation, not idle slack.
  held = []
  for _ in range(before):
    ctx = harness_startup_admission(directory=directory, wait_seconds=5)
    ctx.__enter__()
    held.append(ctx)
  try:
    acquired = threading.Event()
    admitted = threading.Event()

    def waiter():
      admitted.set()
      with harness_startup_admission(directory=directory, wait_seconds=5):
        acquired.set()

    thread = threading.Thread(target=waiter)
    thread.start()
    assert admitted.wait(timeout=1)
    time.sleep(0.1)  # let the waiter genuinely register before releasing

    # Release exactly one held lease -- its success is now saturated
    # (before its release, every other slot was still held) with a real
    # waiter queued behind it, so this success should grow capacity.
    held.pop().__exit__(None, None, None)

    assert acquired.wait(timeout=2)
    thread.join(timeout=2)
    assert not thread.is_alive()
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)

  assert startup_capacity.current_capacity(directory) == before + 1


def test_success_with_idle_capacity_does_not_grow(tmp_path):
  directory = str(tmp_path)
  before = startup_capacity.current_capacity(directory)
  with harness_startup_admission(directory=directory, wait_seconds=5):
    pass
  assert startup_capacity.current_capacity(directory) == before


def test_static_capacity_failure_does_not_mutate_adaptive_capacity(tmp_path):
  """A static-capacity admission (the test-only `capacity=` pin) must have
  zero adaptive-policy side effects: a classified Docker failure inside a
  `capacity=3` block must not halve the real *adaptive* capacity through
  on_startup_failure/record_backoff.
  """
  directory = str(tmp_path)
  before = startup_capacity.current_capacity(directory)

  with pytest.raises(subprocess.CalledProcessError):
    with harness_startup_admission(
        directory=directory, capacity=3, wait_seconds=5
    ):
      raise subprocess.CalledProcessError(
          1, ["docker", "network", "create", "x"], stderr="key modified"
      )

  assert startup_capacity.current_capacity(directory) == before


def test_static_capacity_success_creates_no_adaptive_state(tmp_path):
  """Companion to the failure test above: a successful static-capacity
  admission must not create or touch any adaptive state/waiter/phase file
  at all -- not even a fresh bootstrap state file."""
  directory = str(tmp_path)

  with harness_startup_admission(
      directory=directory, capacity=3, wait_seconds=5
  ):
    pass

  state_path = Path(directory) / "startup-capacity-state.json"
  assert not state_path.exists()
  leftover = [
      entry.name
      for entry in Path(directory).iterdir()
      if "waiting" in entry.name or "phase" in entry.name
  ]
  assert leftover == []


def test_backoff_processing_is_serialized_against_the_capacity_transaction_lock(
    tmp_path,
):
  """on_startup_failure's record_backoff call must hold the same
  capacity-transaction lock a concurrent admission's on_slot_acquired runs
  under, establishing one documented lock order (capacity transaction, then
  state lock) everywhere the congestion epoch is touched. Proven by
  manually holding the transaction lock and observing that a concurrent
  lease's failure processing blocks until it is released.
  """
  directory = str(tmp_path)
  ctx = harness_startup_admission(directory=directory, wait_seconds=5)
  ctx.__enter__()

  from multiverse.harnesses.common import startup_admission as module

  lock_path = module._transaction_lock_path(
      Path(directory), module._STARTUP_SLOT_PREFIX
  )
  lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
  fcntl.flock(lock_fd, fcntl.LOCK_EX)
  try:
    finished = threading.Event()
    outcomes = []

    def fail_it():
      # Calling __exit__ directly (not through a real `with` statement)
      # does not itself re-raise on a falsy return -- that re-raising is
      # the `with` statement's own machinery. Check the return value
      # instead: False/None means the generator did not suppress the
      # error, i.e. it propagated exactly as a real `with` block would see.
      suppressed = ctx.__exit__(
          subprocess.CalledProcessError,
          subprocess.CalledProcessError(
              1,
              ["docker", "network", "create", "x"],
              stderr="key modified",
          ),
          None,
      )
      if not suppressed:
        outcomes.append("failed")
      finished.set()

    thread = threading.Thread(target=fail_it)
    thread.start()
    try:
      assert not finished.wait(timeout=0.3)
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
    assert finished.wait(timeout=2)
    thread.join(timeout=2)
  finally:
    os.close(lock_fd)

  assert outcomes == ["failed"]


def test_ready_evidence_and_decision_is_one_atomic_transaction(
    tmp_path, monkeypatch
):
  """on_ready's live-slot count, waiter count, and record_success decision
  must run as one atomic transaction under the capacity-transaction lock,
  not three separate critical sections a concurrent admission or release
  could interleave between.

  Deterministic, single-threaded proof: patch `current_waiting_count` (the
  middle sub-step) to probe, with a non-blocking attempt, whether the
  transaction lock is still held at that exact point. If the live-slot
  count took and released the lock internally *before*
  `current_waiting_count` ran, the probe would find it free. One
  `_capacity_transaction_lock` wraps the whole sequence, so the probe must
  find it still held.
  """
  directory = str(tmp_path)
  ctx = harness_startup_admission(directory=directory, wait_seconds=5)
  ctx.__enter__()

  from multiverse.harnesses.common import startup_admission as module

  lock_path = module._transaction_lock_path(
      Path(directory), module._STARTUP_SLOT_PREFIX
  )
  probe_results = []
  original_waiting_count = startup_capacity.current_waiting_count

  def probing_waiting_count(probed_directory):
    probe_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
      fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
      probe_results.append("lock_was_free")
      fcntl.flock(probe_fd, fcntl.LOCK_UN)
    except (BlockingIOError, OSError):
      probe_results.append("lock_was_held")
    finally:
      os.close(probe_fd)
    return original_waiting_count(probed_directory)

  monkeypatch.setattr(
      startup_capacity, "current_waiting_count", probing_waiting_count
  )
  ctx.__exit__(None, None, None)

  assert probe_results == ["lock_was_held"]


def _fail_once_with_key_conflict(directory, epoch_barrier, results_queue):
  """One worker: wait for every sibling to be ready to fail, then all fail
  "simultaneously" (barrier-released) under the same admitted epoch."""
  try:
    with harness_startup_admission(directory=directory, wait_seconds=10):
      epoch_barrier.wait(timeout=30)
      raise subprocess.CalledProcessError(
          1, ["docker", "network", "create", "x"], stderr="key modified"
      )
  except subprocess.CalledProcessError:
    results_queue.put("failed")
  except Exception as error:  # pragma: no cover - diagnostic path only
    results_queue.put(f"unexpected:{error!r}")


def test_barrier_released_failure_storm_halves_capacity_once(tmp_path):
  """Failure-storm coalescing, through the real context manager: N workers
  admitted under the same congestion epoch, all reporting classified
  failures at effectively the same moment, must halve capacity exactly
  once -- not once per failure.
  """
  directory = str(tmp_path)
  worker_count = 6
  # Grow capacity well past the default bootstrap first so a single halving
  # is unambiguous (avoids clamping at the floor from masking a double-halve).
  for _ in range(6):
    startup_capacity.record_success(
        directory, live_startup_leases=1000, waiting=1000
    )
  before = startup_capacity.current_capacity(directory)
  assert before >= worker_count

  context = multiprocessing.get_context("spawn")
  epoch_barrier = context.Barrier(worker_count)
  results_queue = context.Queue()
  children = [
      context.Process(
          target=_fail_once_with_key_conflict,
          args=(directory, epoch_barrier, results_queue),
      )
      for _ in range(worker_count)
  ]
  for child in children:
    child.start()
  try:
    outcomes = [
        results_queue.get(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
        for _ in children
    ]
    assert outcomes == ["failed"] * worker_count
    for child in children:
      child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)
      assert not child.is_alive()
  finally:
    for child in children:
      if child.is_alive():
        child.terminate()
        child.join(timeout=_SPAWN_PROCESS_TIMEOUT_SECONDS)

  assert startup_capacity.current_capacity(directory) == max(
      startup_capacity.MIN_CAPACITY, before // 2
  )


def test_capacity_shrink_with_occupied_high_indices_never_overcommits(
    tmp_path,
):
  directory = str(tmp_path)
  # Grow capacity so several slots at high indices can be genuinely held.
  for _ in range(6):
    startup_capacity.record_success(
        directory, live_startup_leases=1000, waiting=1000
    )
  capacity_before_shrink = startup_capacity.current_capacity(directory)
  assert capacity_before_shrink >= 4

  held = []
  for _ in range(capacity_before_shrink):
    ctx = harness_startup_admission(directory=directory, wait_seconds=5)
    ctx.__enter__()
    held.append(ctx)
  try:
    held_indices = {
        idx
        for idx in range(capacity_before_shrink)
        if os.path.exists(
            os.path.join(directory, f"startup-slot-{idx:02d}.lock")
        )
    }
    assert len(held_indices) == capacity_before_shrink

    # Shrink capacity directly (simulating a backoff) while every one of
    # those high-index leases is still held.
    epoch = startup_capacity.current_congestion_epoch(directory)
    startup_capacity.record_backoff(directory, admitted_epoch=epoch)
    shrunk = startup_capacity.current_capacity(directory)
    assert shrunk < capacity_before_shrink

    # A new acquisition must not admit into 0..shrunk-1 on top of the
    # still-held high-index leases -- it must time out, not overcommit.
    with pytest.raises(TransientInfrastructureError) as raised:
      with harness_startup_admission(directory=directory, wait_seconds=0.2):
        pytest.fail("must not overcommit past the held high-index leases")
    assert raised.value.error_kind == "harness_startup_capacity_wait"
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)


def _hold_startup_slot_in_child(directory: str, ready) -> None:
  with harness_startup_admission(directory=directory, wait_seconds=10):
    ready.set()
    time.sleep(30)


def test_sigkilled_startup_holder_is_reclaimed_without_backoff_evidence(
    tmp_path,
):
  directory = str(tmp_path)
  for _ in range(6):
    startup_capacity.record_success(
        directory, live_startup_leases=1000, waiting=1000
    )
  before = startup_capacity.current_capacity(directory)

  context = multiprocessing.get_context("spawn")
  ready = context.Event()
  child = context.Process(
      target=_hold_startup_slot_in_child, args=(str(tmp_path), ready)
  )
  child.start()
  try:
    assert ready.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    child.kill()
    child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    assert not child.is_alive()

    # The reclaimed slot must be usable by another waiter...
    with harness_startup_admission(directory=directory, wait_seconds=5):
      pass
    # ...and the SIGKILL itself must not have been treated as backoff
    # evidence: capacity is unchanged (a real success above may have grown
    # it by one, so allow that, but it must never have *halved*).
    assert startup_capacity.current_capacity(directory) >= before
  finally:
    if child.is_alive():
      child.terminate()
      child.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)


def test_cancellation_removes_waiter_and_leaks_no_locks(tmp_path):
  directory = str(tmp_path)
  # Occupy every slot so a second acquisition attempt must genuinely wait
  # (and can then be cancelled while waiting), exercising the waiter
  # register/unregister path around a real wait, not just the immediate
  # already-cancelled short-circuit covered elsewhere.
  capacity = startup_capacity.current_capacity(directory)
  held = []
  for _ in range(capacity):
    ctx = harness_startup_admission(directory=directory, wait_seconds=5)
    ctx.__enter__()
    held.append(ctx)
  try:
    cancelled = threading.Event()

    def canceller():
      time.sleep(0.1)
      cancelled.set()

    threading.Thread(target=canceller, daemon=True).start()
    with pytest.raises(InterruptedError, match="admission cancelled"):
      with harness_startup_admission(
          directory=directory, wait_seconds=5, cancel_event=cancelled
      ):
        pytest.fail("a cancelled waiter must not acquire a slot")

    assert startup_capacity.current_waiting_count(directory) == 0
  finally:
    for ctx in held:
      ctx.__exit__(None, None, None)

  # After every held lease releases, a fresh acquisition must succeed
  # immediately -- proving the cancelled waiter left no lock behind.
  with harness_startup_admission(directory=directory, wait_seconds=1):
    pass


def _startup_burst_worker(
    directory: str, worker_id: int, barrier, results_queue
) -> None:
  """One of 55 threads within one of 3 processes: wait for every sibling
  across all processes to be ready, then race for admission with a short,
  deterministic, always-succeeding fake startup body.
  """
  try:
    barrier.wait(timeout=120)
  except Exception:
    results_queue.put(("barrier_timeout", worker_id))
    return
  try:
    with harness_startup_admission(directory=directory, wait_seconds=90):
      # Keep the synthetic startup live long enough for all three spawned
      # processes to publish demand and for a saturated completion to observe
      # it. Ten milliseconds was shorter than process scheduling jitter and
      # made the growth assertion machine-speed dependent.
      time.sleep(0.1)
    results_queue.put(("acquired", worker_id))
  except TransientInfrastructureError:
    results_queue.put(("timed_out", worker_id))
  except Exception as error:  # pragma: no cover - diagnostic path only
    results_queue.put((f"unexpected:{error!r}", worker_id))


def _startup_process_entry(
    directory, barrier, results_queue, threads_per_process
):
  workers = [
      threading.Thread(
          target=_startup_burst_worker,
          args=(directory, index, barrier, results_queue),
      )
      for index in range(threads_per_process)
  ]
  for worker in workers:
    worker.start()
  for worker in workers:
    worker.join(timeout=115)


def test_multiprocess_3x55_burst_all_acquire_and_capacity_grows_from_demand(
    tmp_path,
):
  """Acceptance test replaying a pattern that once collapsed OpenClaw's
  scheduler under load (3 concurrent eval processes x 55 workers each): all
  165 must eventually acquire and finish, with no starvation/timeout, and
  capacity must have grown from the bootstrap default purely because real
  queued demand justified it.
  """
  directory = str(tmp_path)
  process_count = 3
  threads_per_process = 55
  total_workers = process_count * threads_per_process
  before = startup_capacity.current_capacity(directory)

  context = multiprocessing.get_context("spawn")
  barrier = context.Barrier(total_workers)
  results_queue = context.Queue()
  children = [
      context.Process(
          target=_startup_process_entry,
          args=(directory, barrier, results_queue, threads_per_process),
      )
      for _ in range(process_count)
  ]
  for child in children:
    child.start()
  try:
    outcomes = [results_queue.get(timeout=150) for _ in range(total_workers)]
    for child in children:
      child.join(timeout=30)
      assert not child.is_alive()
      assert child.exitcode == 0
  finally:
    for child in children:
      if child.is_alive():
        child.terminate()
        child.join(timeout=30)

  acquired = [
      worker_id for status, worker_id in outcomes if status == "acquired"
  ]
  assert (
      len(acquired) == total_workers
  ), f"expected all {total_workers} to acquire; outcomes: {outcomes}"
  assert startup_capacity.current_capacity(directory) > before
