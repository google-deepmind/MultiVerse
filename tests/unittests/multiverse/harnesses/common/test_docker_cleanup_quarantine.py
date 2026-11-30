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

"""Durable OpenClaw normal-cleanup quarantine tests."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import threading
import time
from unittest import mock

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common import docker_cleanup_quarantine as quarantine
from multiverse.harnesses.common import ports
from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease

_LABELS = {
    "multiverse-run-pid": str(os.getpid()),
    "multiverse-run-owner-version": "1",
    "multiverse-run-starttime": "123",
    "multiverse-run-nonce": "a" * 32,
}


@pytest.fixture(autouse=True)
def _isolated_port_reservations(tmp_path, monkeypatch):
  lock_directory = tmp_path / "port-locks"
  monkeypatch.setattr(ports, "_PORT_LOCK_DIR", str(lock_directory))
  monkeypatch.setattr(
      ports, "_PORT_GLOBAL_LOCK", str(lock_directory / "alloc.lock")
  )
  monkeypatch.setattr(ports, "_RESERVED_PORT_BLOCKS", set())
  monkeypatch.setattr(ports, "_RESERVATION_TOKENS", {})
  monkeypatch.setattr(ports, "_PORT_BLOCK_LOCK", threading.Lock())
  monkeypatch.setattr(ports, "_port_free", lambda _port: True)


def _resources(name="openclaw-cleanup-test"):
  return [{"resource_type": "container", "name": name, "labels": _LABELS}]


def _reservation_content(base_port):
  path = os.path.join(ports._PORT_LOCK_DIR, f"block-{base_port}.pid")
  with open(path, encoding="ascii") as reservation:
    return reservation.read()


def _die_after_guard(active_directory, connection):
  """Die after the port guard but before the exact resource record."""
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  cleanup_name = quarantine.pending_cleanup_name(lease.slot_index)
  original_open = quarantine.os.open

  def die_before_record(path, flags, *args, **kwargs):
    if path == cleanup_name and flags & os.O_CREAT:
      connection.send((dict(state), base_port))
      connection.close()
      os._exit(91)
    return original_open(path, flags, *args, **kwargs)

  with mock.patch.object(quarantine.os, "open", side_effect=die_before_record):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=active_directory,
        slot_index=lease.slot_index,
        base_port=base_port,
        resources=_resources("openclaw-guard-only-test"),
    )
  os._exit(99)


def _die_after_record(active_directory, connection):
  """Die after the exact record fsync, before the final guard proof."""
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  original_proof = ports.port_block_cleanup_guard_is_published

  def die_once_record_is_published(*args, **kwargs):
    if state.get("record_published"):
      connection.send((dict(state), base_port))
      connection.close()
      os._exit(92)
    return original_proof(*args, **kwargs)

  with mock.patch.object(
      ports,
      "port_block_cleanup_guard_is_published",
      side_effect=die_once_record_is_published,
  ):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=active_directory,
        slot_index=lease.slot_index,
        base_port=base_port,
        resources=_resources("openclaw-recorded-test"),
    )
  os._exit(99)


def test_cleanup_record_without_guard_phase_is_rejected():
  with pytest.raises(ValueError, match="cleanup quarantine"):
    quarantine._validate_record(
        {
            "version": quarantine._VERSION,
            "quarantine_id": "a" * 32,
            "slot_index": 2,
            "base_port": 17100,
            "resources": _resources("phaseless-cleanup-record"),
        },
        expected_slot=2,
    )


def test_death_after_guard_blocks_its_port_and_active_slot(tmp_path):
  active_directory = str(tmp_path / "active")
  context = multiprocessing.get_context("fork")
  parent, child = context.Pipe(duplex=False)
  process = context.Process(
      target=_die_after_guard,
      args=(active_directory, child),
  )
  process.start()
  state, base_port = parent.recv()
  process.join(timeout=5)
  assert process.exitcode == 91
  assert state["guard_published"] is True
  assert state["record_published"] is False
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()
  assert _reservation_content(base_port) == (
      f"multiverse-cleanup-quarantine-v1:0:{state['quarantine_id']}"
  )

  replacement_port = ports.allocate_port_block(base_port, max_attempts=2)
  assert replacement_port == base_port + ports.PORT_BLOCK_SIZE
  ports.release_port_block(replacement_port)

  with pytest.raises(TransientInfrastructureError) as raised:
    # This assertion is about the durable guard excluding its active slot,
    # not about sub-second timeout latency. Leave enough budget for the
    # bounded reconciliation and port inventories to finish even on a loaded
    # CI host; otherwise the outer deadline can expire inside that inventory
    # and correctly report its more-specific port-reservation timeout
    # instead of reaching the active-capacity timeout below.
    acquire_openclaw_active_lease(
        directory=active_directory, capacity=1, wait_seconds=1
    )
  assert raised.value.error_kind == "openclaw_active_capacity_wait"
  assert ports.port_block_cleanup_guard_blocks_slot(0)
  assert not ports.port_block_cleanup_guard_blocks_slot(1)

  # No exact resource record exists in this crash phase. Only an operator who
  # independently proves Docker absence may retire the guard, and only with
  # its exact quarantine identity.
  with pytest.raises(TransientInfrastructureError):
    ports.clear_port_block_cleanup_guard(
        base_port, state["slot_index"], "f" * 32
    )
  ports.clear_port_block_cleanup_guard(
      base_port, state["slot_index"], state["quarantine_id"]
  )
  reclaimed = ports.allocate_port_block(base_port, max_attempts=1)
  assert reclaimed == base_port
  ports.release_port_block(reclaimed)
  replacement = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  replacement.release()


def test_death_after_record_is_reconciled_by_a_successor(tmp_path, monkeypatch):
  active_directory = str(tmp_path / "active")
  context = multiprocessing.get_context("fork")
  parent, child = context.Pipe(duplex=False)
  process = context.Process(
      target=_die_after_record,
      args=(active_directory, child),
  )
  process.start()
  state, base_port = parent.recv()
  process.join(timeout=5)
  assert process.exitcode == 92
  assert state["guard_published"] is True
  assert state["record_published"] is True
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()
  assert _reservation_content(base_port) == (
      f"multiverse-cleanup-quarantine-v1:0:{state['quarantine_id']}"
  )

  replacement_port = ports.allocate_port_block(base_port, max_attempts=2)
  assert replacement_port == base_port + ports.PORT_BLOCK_SIZE
  ports.release_port_block(replacement_port)
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 125, "", "Cannot connect to the Docker daemon"
      ),
  )
  with pytest.raises(TransientInfrastructureError) as raised:
    acquire_openclaw_active_lease(
        directory=active_directory, capacity=1, wait_seconds=0.1
    )
  assert raised.value.error_kind == "openclaw_active_capacity_wait"
  assert ports.port_block_cleanup_guard_blocks_slot(0)
  assert not ports.port_block_cleanup_guard_blocks_slot(1)

  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()
  reclaimed = ports.allocate_port_block(base_port, max_attempts=1)
  assert reclaimed == base_port
  ports.release_port_block(reclaimed)
  replacement = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  replacement.release()


def test_live_owner_flock_preserves_cleanup_quarantine(tmp_path, monkeypatch):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=_resources(),
  )
  docker = mock.Mock()
  monkeypatch.setattr(quarantine, "run_docker", docker)

  assert quarantine.reconcile_cleanup_quarantines(
      active_directory, capacity=1
  ) == {0}
  docker.assert_not_called()
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()
  assert ports.port_block_cleanup_guard_blocks_slot(0)

  lease.release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  ports.release_port_block(base_port)


def test_record_disappearing_after_slot_lock_is_benign_and_scan_continues(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  leases = [
      acquire_openclaw_active_lease(
          directory=active_directory, capacity=2, wait_seconds=1
      )
      for _ in range(2)
  ]
  bases = [
      ports.allocate_port_block(17100 + index * 10, max_attempts=1)
      for index in range(2)
  ]
  states = []
  for index in range(2):
    state = {}
    quarantine.begin_cleanup_quarantine(
        state,
        directory=active_directory,
        slot_index=index,
        base_port=bases[index],
        resources=_resources(f"cleanup-race-{index}"),
    )
    states.append(state)
    leases[index].release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", f"Error: No such object: {arguments[-1]}"
      ),
  )
  original_read = quarantine._read_record
  disappeared = False

  def racing_read(
      directory_fd, filename, *, expected_slot, phase, deadline=None
  ):
    nonlocal disappeared
    if expected_slot == 0 and not disappeared:
      disappeared = True
      quarantine.pending_cleanup_path(active_directory, 0).unlink()
      raise FileNotFoundError(filename)
    return original_read(
        directory_fd,
        filename,
        expected_slot=expected_slot,
        phase=phase,
        deadline=deadline,
    )

  monkeypatch.setattr(quarantine, "_read_record", racing_read)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=2)
      == set()
  )
  assert not quarantine.pending_cleanup_path(active_directory, 1).exists()
  monkeypatch.setattr(quarantine, "_read_record", original_read)
  quarantine.complete_cleanup_quarantine(states[0])
  for base in bases:
    ports.release_port_block(base)


def test_record_unlink_fault_is_localized_and_other_slot_reconciles(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  leases = [
      acquire_openclaw_active_lease(
          directory=active_directory, capacity=2, wait_seconds=1
      )
      for _ in range(2)
  ]
  bases = [
      ports.allocate_port_block(17100 + index * 10, max_attempts=1)
      for index in range(2)
  ]
  for index in range(2):
    quarantine.begin_cleanup_quarantine(
        {},
        directory=active_directory,
        slot_index=index,
        base_port=bases[index],
        resources=_resources(f"cleanup-unlink-{index}"),
    )
    leases[index].release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", f"Error: No such object: {arguments[-1]}"
      ),
  )
  original_unlink = quarantine._unlink_unchanged

  def fault_one(directory_fd, filename, expected, *, phase):
    if filename == quarantine.pending_cleanup_name(0):
      raise quarantine._error("injected unlink fault", phase=phase)
    return original_unlink(directory_fd, filename, expected, phase=phase)

  monkeypatch.setattr(quarantine, "_unlink_unchanged", fault_one)
  assert quarantine.reconcile_cleanup_quarantines(
      active_directory, capacity=2
  ) == {0}
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()
  assert not quarantine.pending_cleanup_path(active_directory, 1).exists()
  monkeypatch.setattr(quarantine, "_unlink_unchanged", original_unlink)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=2)
      == set()
  )
  for base in bases:
    ports.release_port_block(base)


def test_cleanup_begin_honors_process_lock_deadline(tmp_path):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  base = ports.allocate_port_block(17100, max_attempts=1)
  ports._PORT_BLOCK_LOCK.acquire()
  started = time.monotonic()
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      quarantine.begin_cleanup_quarantine(
          {},
          directory=str(active_directory),
          slot_index=0,
          base_port=base,
          resources=_resources(),
          deadline=time.monotonic() + 0.04,
      )
    assert raised.value.error_kind == "harness_port_reservation_unavailable"
    assert time.monotonic() - started < 0.2
  finally:
    ports._PORT_BLOCK_LOCK.release()
    ports.release_port_block(base)


def test_active_admission_port_guard_scan_honors_wait_deadline(tmp_path):
  ports._PORT_BLOCK_LOCK.acquire()
  started = time.monotonic()
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      acquire_openclaw_active_lease(
          directory=str(tmp_path / "active"),
          capacity=1,
          wait_seconds=0.04,
      )
    assert raised.value.error_kind == "harness_port_reservation_unavailable"
    assert time.monotonic() - started < 0.2
  finally:
    ports._PORT_BLOCK_LOCK.release()


def test_successor_preserves_new_port_owner_after_local_retire_crash(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=0,
      base_port=base,
      resources=_resources("cleanup-retire-crash"),
  )
  ports.retire_local_port_block_cleanup_guard(
      base,
      state["slot_index"],
      state["quarantine_id"],
      state["owner_capability"],
  )
  # Crash window: the exact record remains, but the old guard/token are gone.
  # Another allocator is now allowed to become the ordinary owner.
  replacement = ports.allocate_port_block(base, max_attempts=1)
  replacement_token = ports._RESERVATION_TOKENS[replacement]
  lease.release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", f"Error: No such object: {arguments[-1]}"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()
  assert ports._RESERVATION_TOKENS[replacement] == replacement_token
  assert os.path.exists(
      os.path.join(ports._PORT_LOCK_DIR, f"block-{replacement}.pid")
  )
  ports.release_port_block(replacement)


def test_reconciliation_finishes_crash_between_guard_and_record_unlinks(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=0,
      base_port=base_port,
      resources=_resources("retiring-cleanup-guard"),
  )
  lease.release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", f"Error: No such object: {arguments[-1]}"
      ),
  )
  original_unlink = quarantine._unlink_unchanged
  monkeypatch.setattr(
      quarantine,
      "_unlink_unchanged",
      mock.Mock(side_effect=KeyboardInterrupt("crash after guard unlink")),
  )
  with pytest.raises(KeyboardInterrupt, match="after guard unlink"):
    quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)

  path = quarantine.pending_cleanup_path(active_directory, 0)
  persisted = json.loads(path.read_text(encoding="utf-8"))
  assert persisted["port_guard_retiring"] is True
  reservation_path = os.path.join(
      ports._PORT_LOCK_DIR, f"block-{base_port}.pid"
  )
  assert not os.path.exists(reservation_path)

  monkeypatch.setattr(quarantine, "_unlink_unchanged", original_unlink)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert not path.exists()
  assert not os.path.exists(reservation_path)
  ports.release_port_block(base_port)


def test_already_absent_resource_retires_guard_without_removal(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=_resources(),
  )
  lease.release()
  calls = []

  def absent(arguments, **_kwargs):
    calls.append(arguments)
    assert arguments[0] == "inspect"
    return subprocess.CompletedProcess(
        arguments,
        1,
        "",
        "Error: No such object: openclaw-cleanup-test",
    )

  monkeypatch.setattr(quarantine, "run_docker", absent)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert calls == [["inspect", "openclaw-cleanup-test"]]
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()
  assert not ports.port_block_cleanup_guard_blocks_slot(0)
  ports.release_port_block(base_port)


def test_wrong_quarantine_id_cannot_clear_guard(tmp_path, monkeypatch):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=_resources(),
  )

  with pytest.raises(TransientInfrastructureError) as raised:
    ports.clear_port_block_cleanup_guard(
        base_port,
        state["slot_index"],
        "f" * 32,
    )
  assert raised.value.error_kind == "harness_port_reservation_unavailable"
  assert quarantine.cleanup_quarantine_is_published(state)
  assert ports.port_block_cleanup_guard_blocks_slot(0)

  lease.release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  ports.release_port_block(base_port)


def test_capacity_reduction_reconciles_higher_cleanup_slot(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  first = acquire_openclaw_active_lease(
      directory=active_directory, capacity=2, wait_seconds=1
  )
  second = acquire_openclaw_active_lease(
      directory=active_directory, capacity=2, wait_seconds=1
  )
  assert (first.slot_index, second.slot_index) == (0, 1)
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=second.slot_index,
      base_port=base_port,
      resources=_resources(),
  )
  first.release()

  live_owner_docker = mock.Mock()
  monkeypatch.setattr(quarantine, "run_docker", live_owner_docker)
  assert quarantine.reconcile_cleanup_quarantines(
      active_directory, capacity=1
  ) == {1}
  live_owner_docker.assert_not_called()
  assert quarantine.pending_cleanup_path(active_directory, 1).is_file()
  assert ports.port_block_cleanup_guard_blocks_slot(1)
  second.release()

  def absent(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        1,
        "",
        "Error: No such object: openclaw-cleanup-test",
    )

  monkeypatch.setattr(quarantine, "run_docker", absent)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert not quarantine.pending_cleanup_path(active_directory, 1).exists()
  assert not ports.port_block_cleanup_guard_blocks_slot(1)
  ports.release_port_block(base_port)


def test_published_quarantine_blocks_only_its_exact_slot(tmp_path, monkeypatch):
  active_directory = str(tmp_path / "active")
  first = acquire_openclaw_active_lease(
      directory=active_directory, capacity=2, wait_seconds=1
  )
  second = acquire_openclaw_active_lease(
      directory=active_directory, capacity=2, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=second.slot_index,
      base_port=base_port,
      resources=_resources(),
  )

  assert not ports.port_block_cleanup_guard_blocks_slot(first.slot_index)
  assert ports.port_block_cleanup_guard_blocks_slot(second.slot_index)

  first.release()
  second.release()
  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  ports.release_port_block(base_port)


def test_begin_preserves_original_control_exception_during_guard_probe(
    tmp_path, monkeypatch
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports,
      "guard_port_block_for_cleanup_quarantine",
      mock.Mock(side_effect=KeyboardInterrupt("stop guard publication")),
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(side_effect=SystemExit("probe interrupted too")),
  )
  state = {}

  with pytest.raises(KeyboardInterrupt, match="stop guard publication"):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  assert state["guard_published"] is False
  assert state["record_published"] is False
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()


@pytest.mark.parametrize("probe_result", [True, False])
def test_begin_records_whether_an_interrupted_guard_call_published(
    tmp_path, monkeypatch, probe_result
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports,
      "guard_port_block_for_cleanup_quarantine",
      mock.Mock(side_effect=KeyboardInterrupt("stop guard publication")),
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(return_value=probe_result),
  )
  state = {}

  with pytest.raises(KeyboardInterrupt, match="stop guard publication"):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  assert state["guard_published"] is probe_result
  assert state["record_published"] is False
  assert not quarantine.pending_cleanup_path(active_directory, 0).exists()


def test_begin_keeps_fsynced_guard_fact_when_readback_fails(
    tmp_path, monkeypatch
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports, "guard_port_block_for_cleanup_quarantine", mock.Mock()
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(side_effect=RuntimeError("readback unavailable")),
  )
  state = {}

  with pytest.raises(RuntimeError, match="readback unavailable"):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  assert state["guard_published"] is True
  assert state["record_published"] is False


def test_begin_keeps_fsynced_guard_fact_when_readback_disagrees(
    tmp_path, monkeypatch
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports, "guard_port_block_for_cleanup_quarantine", mock.Mock()
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(return_value=False),
  )
  state = {}

  with pytest.raises(
      SetupInfrastructureError,
      match="could not prove the OpenClaw cleanup port guard",
  ):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  assert state["guard_published"] is True
  assert state["record_published"] is False


def test_begin_does_not_swallow_control_exception_from_final_guard_proof(
    tmp_path, monkeypatch
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports, "guard_port_block_for_cleanup_quarantine", mock.Mock()
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(side_effect=[True, KeyboardInterrupt("stop guard proof")]),
  )
  state = {}

  with pytest.raises(KeyboardInterrupt, match="stop guard proof"):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  assert state["guard_published"] is True
  assert state["record_published"] is True
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()


def test_begin_fails_when_the_guard_is_missing_beside_its_record(
    tmp_path, monkeypatch
):
  active_directory = tmp_path / "active"
  active_directory.mkdir(mode=0o700)
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_owner_capability",
      mock.Mock(return_value=object()),
  )
  monkeypatch.setattr(
      ports, "guard_port_block_for_cleanup_quarantine", mock.Mock()
  )
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_is_published",
      mock.Mock(side_effect=[True, False]),
  )
  state = {}

  with pytest.raises(
      SetupInfrastructureError, match="not published beside its record"
  ):
    quarantine.begin_cleanup_quarantine(
        state,
        directory=str(active_directory),
        slot_index=0,
        base_port=17100,
        resources=_resources(),
    )
  # The flags keep what was durably published, so teardown still retires or
  # transfers the guard that the record names.
  assert state["guard_published"] is True
  assert state["record_published"] is True
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()


def test_publication_proof_does_not_swallow_control_exception(monkeypatch):
  state = {
      "guard_published": True,
      "record_published": True,
      "directory": "/unused",
      "slot_index": 0,
  }
  monkeypatch.setattr(
      quarantine,
      "_open_owned_directory",
      mock.Mock(side_effect=KeyboardInterrupt("stop publication proof")),
  )

  with pytest.raises(KeyboardInterrupt, match="stop publication proof"):
    quarantine.cleanup_quarantine_is_published(state)


def test_reconciler_removes_exact_resource_then_releases_slot_and_port(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=_resources(),
  )
  path = quarantine.pending_cleanup_path(active_directory, 0)
  assert path.is_file()
  assert quarantine.cleanup_quarantine_is_published(state)
  assert ports.port_block_cleanup_guard_blocks_slot(0)
  lease.release()

  container_id = "c" * 64
  materialized = True
  calls = []

  def docker(arguments, **_kwargs):
    nonlocal materialized
    calls.append(arguments)
    if arguments[0] == "inspect":
      if materialized:
        return subprocess.CompletedProcess(
            arguments,
            0,
            json.dumps([{
                "Id": container_id,
                "Name": "/openclaw-cleanup-test",
                "Config": {"Labels": _LABELS},
            }]),
            "",
        )
      return subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object: openclaw-cleanup-test"
      )
    if arguments[:2] == ["rm", "-f"]:
      assert arguments[-1] == container_id
      materialized = False
      return subprocess.CompletedProcess(arguments, 0, "", "")
    raise AssertionError(arguments)

  monkeypatch.setattr(quarantine, "run_docker", docker)
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  assert not materialized
  assert not path.exists()
  assert not ports.port_block_cleanup_guard_blocks_slot(0)
  assert [call[:2] for call in calls] == [
      ["inspect", "openclaw-cleanup-test"],
      ["rm", "-f"],
      ["inspect", "openclaw-cleanup-test"],
  ]
  ports.release_port_block(base_port)

  replacement = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  replacement.release()


def test_mismatched_resource_cannot_clear_cleanup_guard(tmp_path, monkeypatch):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=_resources(),
  )
  lease.release()

  def wrong_owner(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        0,
        json.dumps([{
            "Id": "d" * 64,
            "Name": "/openclaw-cleanup-test",
            "Config": {"Labels": {**_LABELS, "multiverse-run-nonce": "wrong"}},
        }]),
        "",
    )

  monkeypatch.setattr(quarantine, "run_docker", wrong_owner)
  assert quarantine.reconcile_cleanup_quarantines(
      active_directory, capacity=1
  ) == {0}
  assert quarantine.pending_cleanup_path(active_directory, 0).exists()
  assert ports.port_block_cleanup_guard_blocks_slot(0)

  # Test-owned recovery after proving the injected object absent.
  quarantine.complete_cleanup_quarantine(state)
  ports.release_port_block(base_port)


def test_mismatched_immutable_id_cannot_clear_cleanup_guard(
    tmp_path, monkeypatch
):
  active_directory = str(tmp_path / "active")
  lease = acquire_openclaw_active_lease(
      directory=active_directory, capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  state = {}
  resources = _resources()
  resources[0]["identity"] = "a" * 64
  quarantine.begin_cleanup_quarantine(
      state,
      directory=active_directory,
      slot_index=lease.slot_index,
      base_port=base_port,
      resources=resources,
  )
  lease.release()

  def wrong_identity(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        0,
        json.dumps([{
            "Id": "b" * 64,
            "Name": "/openclaw-cleanup-test",
            "Config": {"Labels": _LABELS},
        }]),
        "",
    )

  monkeypatch.setattr(quarantine, "run_docker", wrong_identity)
  assert quarantine.reconcile_cleanup_quarantines(
      active_directory, capacity=1
  ) == {0}
  assert quarantine.pending_cleanup_path(active_directory, 0).is_file()
  assert ports.port_block_cleanup_guard_blocks_slot(0)

  monkeypatch.setattr(
      quarantine,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", "Error: No such object"
      ),
  )
  assert (
      quarantine.reconcile_cleanup_quarantines(active_directory, capacity=1)
      == set()
  )
  ports.release_port_block(base_port)
