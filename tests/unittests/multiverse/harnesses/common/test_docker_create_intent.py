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

"""Durable OpenClaw Docker-create handoff tests."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import threading
import time
from unittest import mock

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common import docker_create_intent as intents
from multiverse.harnesses.common import ports
from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease

_LABELS = {
    "multiverse-run-pid": str(os.getpid()),
    "multiverse-run-owner-version": "1",
    "multiverse-run-starttime": "123",
    "multiverse-run-nonce": "a" * 32,
}
_IMAGE = "sha256:" + "b" * 64


@pytest.fixture(autouse=True)
def _isolated_port_reservations(tmp_path, monkeypatch):
  lock_directory = tmp_path / "port-locks"
  monkeypatch.setattr(ports, "_PORT_LOCK_DIR", str(lock_directory))
  monkeypatch.setattr(
      ports, "_PORT_GLOBAL_LOCK", str(lock_directory / "alloc.lock")
  )
  monkeypatch.setattr(ports, "_RESERVED_PORT_BLOCKS", set())
  monkeypatch.setattr(ports, "_RESERVATION_TOKENS", {})
  monkeypatch.setattr(ports, "_port_free", lambda _port: True)


def _state_for(lease) -> dict:
  state = {}
  starttime = ports._proc_starttime(os.getpid())  # noqa: SLF001
  assert starttime is not None
  assert intents.configure_create_intent_state(
      state,
      lease,
      owner_pid=str(os.getpid()),
      owner_starttime=str(starttime),
  )
  base_port = ports.allocate_port_block(7100)
  intents.bind_create_intent_port_block(state, base_port)
  return state


def _descriptor(name: str = "openclaw-pending-test") -> dict:
  return {
      "resource_type": "container",
      "name": name,
      "labels": _LABELS,
      "image_id": _IMAGE,
  }


def _prepared_record(intent_id: str) -> dict:
  """Return a slot-0 record whose Docker create has not been armed."""
  return {
      "version": 2,
      "intent_id": intent_id,
      "slot_index": 0,
      "owner_pid": str(os.getpid()),
      "owner_starttime": str(ports._proc_starttime(os.getpid())),  # noqa: SLF001
      "base_port": 7100,
      "create_may_have_started": False,
      "port_guard_retiring": False,
      **_descriptor(),
  }


def _make_owner_dead(path: Path) -> dict:
  record = json.loads(path.read_text(encoding="utf-8"))
  # Same live numeric PID with the wrong birth time models a dead owner whose
  # PID has been recycled; reconciliation must not mistake it for the writer.
  record["owner_starttime"] = "0"
  path.write_text(
      json.dumps(record, sort_keys=True, separators=(",", ":")),
      encoding="utf-8",
  )
  return record


def test_clean_create_intent_is_durable_then_removed(tmp_path):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  try:
    state = _state_for(lease)
    intent_id = intents.begin_docker_create_intent(state, _descriptor())
    path = intents.pending_create_path(tmp_path, 0)
    assert path.is_file()
    with path.open("rb") as intent_file:
      os.fsync(intent_file.fileno())
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["base_port"] == 7100
    assert record["create_may_have_started"] is True
    assert intents.protected_pending_create_resources(tmp_path) == frozenset(
        {("container", "openclaw-pending-test")}
    )
    reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
    assert (
        ports._pending_create_intent_id(  # noqa: SLF001
            reservation.read_text(encoding="ascii")
        )
        == intent_id
    )

    intents.complete_docker_create_intent(state, intent_id)
    assert not os.path.lexists(path)
    assert (
        ports._pending_create_intent_id(  # noqa: SLF001
            reservation.read_text(encoding="ascii")
        )
        is None
    )
  finally:
    lease.release()


def test_guard_failure_does_not_publish_an_unprotected_intent(tmp_path):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  try:
    state = _state_for(lease)
    ports.release_port_block(7100)
    with pytest.raises(TransientInfrastructureError):
      intents.begin_docker_create_intent(state, _descriptor())
    assert not os.path.lexists(intents.pending_create_path(tmp_path, 0))
  finally:
    lease.release()


def test_intent_publication_failure_restores_normal_port_reservation(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  try:
    state = _state_for(lease)
    failure = SetupInfrastructureError(
        error_kind="openclaw_create_intent_unavailable",
        phase="harness_setup",
        detail="injected directory failure",
    )
    monkeypatch.setattr(
        intents, "_open_owned_directory", mock.Mock(side_effect=failure)
    )
    with pytest.raises(SetupInfrastructureError) as raised:
      intents.begin_docker_create_intent(state, _descriptor())
    assert raised.value is failure
    reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
    assert (
        ports._pending_create_intent_id(  # noqa: SLF001
            reservation.read_text(encoding="ascii")
        )
        is None
    )
    assert not os.path.lexists(intents.pending_create_path(tmp_path, 0))
    ports.release_port_block(7100)
  finally:
    lease.release()


def test_live_owner_pending_intent_blocks_slot_reuse(tmp_path, monkeypatch):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intent_id = intents.begin_docker_create_intent(state, _descriptor())
  lease.release()
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=0.1
      )
    assert raised.value.error_kind == "openclaw_active_capacity_wait"
  finally:
    intents.complete_docker_create_intent(state, intent_id)


def test_slot_becomes_eligible_when_live_owner_clears_intent_and_lease(
    tmp_path,
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intent_id = intents.begin_docker_create_intent(state, _descriptor())
  acquired = threading.Event()
  failures = []

  def contender():
    try:
      replacement = acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=1
      )
      acquired.set()
      replacement.release()
    except BaseException as error:  # pragma: no cover - assertion reports it
      failures.append(error)

  thread = threading.Thread(target=contender)
  thread.start()
  time.sleep(0.1)
  assert not acquired.is_set()
  intents.complete_docker_create_intent(state, intent_id)
  lease.release()
  thread.join(timeout=2)

  assert not thread.is_alive()
  assert failures == []
  assert acquired.is_set()


def test_dead_owner_delayed_exact_create_is_removed_before_slot_reuse(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  record = _make_owner_dead(path)
  lease.release()

  container_id = "c" * 64
  inspect_record = {
      "Id": container_id,
      "Name": f"/{record['name']}",
      "Image": record["image_id"],
      "Config": {"Labels": record["labels"]},
  }
  calls = []

  def fake_run_docker(arguments, **_kwargs):
    calls.append(arguments)
    if arguments[0] == "inspect" and len(calls) == 1:
      return subprocess.CompletedProcess(
          arguments, 0, json.dumps([inspect_record]), ""
      )
    if arguments[:2] == ["rm", "-f"]:
      return subprocess.CompletedProcess(arguments, 0, "", "")
    if arguments[0] == "inspect":
      return subprocess.CompletedProcess(
          arguments,
          1,
          "",
          f"Error: No such object: {record['name']}",
      )
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", fake_run_docker)
  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()

  assert ["rm", "-f", container_id] in calls
  assert not os.path.lexists(path)


def test_crash_after_remove_uses_durable_observed_phase_on_retry(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  record = _make_owner_dead(path)
  lease.release()
  container_id = "8" * 64
  inspect_record = {
      "Id": container_id,
      "Name": f"/{record['name']}",
      "Image": record["image_id"],
      "Config": {"Labels": record["labels"]},
  }
  removed = False

  def interrupt_after_remove(arguments, **_kwargs):
    nonlocal removed
    if arguments[0] == "inspect":
      if removed:
        return subprocess.CompletedProcess(
            arguments,
            1,
            "",
            f"Error: No such object: {record['name']}",
        )
      return subprocess.CompletedProcess(
          arguments, 0, json.dumps([inspect_record]), ""
      )
    if arguments[:2] == ["rm", "-f"]:
      removed = True
      raise KeyboardInterrupt
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", interrupt_after_remove)
  with pytest.raises(KeyboardInterrupt):
    intents.reconcile_pending_create_intents(str(tmp_path), 1)
  persisted = json.loads(path.read_text(encoding="utf-8"))
  assert persisted["terminal_outcome"] == "resource_observed"
  assert persisted["observed_resource_identity"] == container_id

  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()
  assert not os.path.lexists(path)


def test_prepared_intent_and_guard_retire_without_docker(tmp_path, monkeypatch):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  _state_for(lease)
  intent_id = "7" * 32
  ports.guard_port_block_for_docker_create(7100, intent_id, 0)
  path = intents.pending_create_path(tmp_path, 0)
  path.write_text(
      json.dumps(
          _prepared_record(intent_id), sort_keys=True, separators=(",", ":")
      ),
      encoding="utf-8",
  )
  lease.release()
  monkeypatch.setattr(
      intents,
      "run_docker",
      mock.Mock(side_effect=AssertionError("prepared intent inspected Docker")),
  )

  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()

  assert not path.exists()
  reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
  assert not reservation.exists()
  # The guard file is gone; drop the in-memory ownership that the modelled
  # dead startup would have taken with it.
  ports._RESERVED_PORT_BLOCKS.discard(7100)  # noqa: SLF001
  ports._RESERVATION_TOKENS.pop(7100, None)  # noqa: SLF001


def test_prepared_intent_without_guard_retires_and_keeps_the_reservation(
    tmp_path, monkeypatch
):
  """A crash between record and guard publication leaves no guard to remove.

  The live reservation that occupies the block is preserved: it belongs to
  whichever process currently owns the block.
  """
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  _state_for(lease)
  path = intents.pending_create_path(tmp_path, 0)
  path.write_text(
      json.dumps(
          _prepared_record("6" * 32), sort_keys=True, separators=(",", ":")
      ),
      encoding="utf-8",
  )
  lease.release()
  monkeypatch.setattr(
      intents,
      "run_docker",
      mock.Mock(side_effect=AssertionError("prepared intent inspected Docker")),
  )

  assert intents.reconcile_pending_create_intents(str(tmp_path), 1) == set()

  assert not path.exists()
  reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
  assert (
      ports._pending_create_intent_id(  # noqa: SLF001
          reservation.read_text(encoding="ascii")
      )
      is None
  )
  ports.release_port_block(7100)
  assert not reservation.exists()


def test_observation_is_durable_before_external_cleanup(tmp_path, monkeypatch):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  container_id = "6" * 64
  inspect_record = {
      "Id": container_id,
      "Name": "/openclaw-pending-test",
      "Image": _IMAGE,
      "Config": {"Labels": _LABELS},
  }
  monkeypatch.setattr(
      intents,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 0, json.dumps([inspect_record]), ""
      ),
  )

  assert (
      intents.observe_docker_create_intent(
          state, "container", "openclaw-pending-test"
      )
      == container_id
  )
  persisted = json.loads(
      intents.pending_create_path(tmp_path, 0).read_text(encoding="utf-8")
  )
  assert persisted["terminal_outcome"] == "resource_observed"
  assert persisted["observed_resource_identity"] == container_id

  intents.complete_docker_create_intent(
      state, state["openclaw_pending_create_intent_id"]
  )
  lease.release()


def test_crash_after_live_guard_restore_is_idempotently_reconciled(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intent_id = intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  original_unlink = intents._unlink_intent  # noqa: SLF001
  monkeypatch.setattr(
      intents, "_unlink_intent", mock.Mock(side_effect=KeyboardInterrupt)
  )
  with pytest.raises(KeyboardInterrupt):
    intents.complete_docker_create_intent(state, intent_id)
  persisted = json.loads(path.read_text(encoding="utf-8"))
  assert persisted["terminal_outcome"] == "caller_confirmed"
  reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
  assert (
      ports._pending_create_intent_id(  # noqa: SLF001
          reservation.read_text(encoding="ascii")
      )
      is None
  )
  lease.release()

  monkeypatch.setattr(intents, "_unlink_intent", original_unlink)

  def absent(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        1,
        "",
        f"Error: No such object: {arguments[-1]}",
    )

  monkeypatch.setattr(intents, "run_docker", absent)
  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()
  assert not os.path.lexists(path)
  ports.release_port_block(7100)


def test_delayed_create_materializing_while_waiting_is_reconciled(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import startup_admission

  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  record = _make_owner_dead(path)
  lease.release()
  monkeypatch.setattr(
      startup_admission,
      "_PENDING_RECONCILIATION_INTERVAL_SECONDS",
      0.02,
  )

  container_id = "9" * 64
  inspect_record = {
      "Id": container_id,
      "Name": f"/{record['name']}",
      "Image": record["image_id"],
      "Config": {"Labels": record["labels"]},
  }
  inspect_calls = 0

  def delayed(arguments, **_kwargs):
    nonlocal inspect_calls
    if arguments[0] == "inspect":
      inspect_calls += 1
      if inspect_calls == 1 or inspect_calls >= 3:
        return subprocess.CompletedProcess(
            arguments,
            1,
            "",
            f"Error: No such object: {record['name']}",
        )
      return subprocess.CompletedProcess(
          arguments, 0, json.dumps([inspect_record]), ""
      )
    if arguments[:2] == ["rm", "-f"]:
      return subprocess.CompletedProcess(arguments, 0, "", "")
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", delayed)
  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()

  assert inspect_calls >= 3
  assert not os.path.lexists(path)


def test_reconciliation_docker_call_cannot_escape_active_wait_deadline(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intent_id = intents.begin_docker_create_intent(state, _descriptor())
  lease.release()
  observed_timeouts = []

  def consume_budget(arguments, *, timeout, **_kwargs):
    observed_timeouts.append(timeout)
    time.sleep(timeout + 0.005)
    return subprocess.CompletedProcess(
        arguments, 124, "", "injected Docker timeout"
    )

  monkeypatch.setattr(intents, "run_docker", consume_budget)
  started = time.monotonic()
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=0.05
      )
    elapsed = time.monotonic() - started
    assert raised.value.error_kind == "openclaw_active_capacity_wait"
    assert observed_timeouts
    assert 0 < observed_timeouts[0] <= 0.05
    assert elapsed < 0.2
  finally:
    intents.complete_docker_create_intent(state, intent_id)


def test_dead_owner_absent_create_stays_blocked_and_persists(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  _make_owner_dead(path)
  lease.release()

  def absent(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        1,
        "",
        f"Error: No such object: {arguments[-1]}",
    )

  monkeypatch.setattr(intents, "run_docker", absent)
  with pytest.raises(TransientInfrastructureError) as raised:
    acquire_openclaw_active_lease(
        directory=str(tmp_path), capacity=1, wait_seconds=0.1
    )

  assert raised.value.error_kind == "openclaw_active_capacity_wait"
  assert path.is_file()


def test_capacity_reduction_still_reconciles_higher_recorded_slot(
    tmp_path, monkeypatch
):
  lease0 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  lease1 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  assert (lease0.slot_index, lease1.slot_index) == (0, 1)
  state = _state_for(lease1)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 1)

  docker_calls = []
  materialized = True
  container_id = "5" * 64
  record = json.loads(path.read_text(encoding="utf-8"))
  inspect_record = {
      "Id": container_id,
      "Name": f"/{record['name']}",
      "Image": record["image_id"],
      "Config": {"Labels": record["labels"]},
  }

  def reconcile_docker(arguments, **_kwargs):
    nonlocal materialized
    docker_calls.append(arguments)
    if arguments[0] == "inspect":
      if materialized:
        return subprocess.CompletedProcess(
            arguments, 0, json.dumps([inspect_record]), ""
        )
      return subprocess.CompletedProcess(
          arguments,
          1,
          "",
          f"Error: No such object: {record['name']}",
      )
    if arguments[:2] == ["rm", "-f"]:
      assert arguments[-1] == container_id
      materialized = False
      return subprocess.CompletedProcess(arguments, 0, "", "")
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", reconcile_docker)
  try:
    lease0.release()
    # A live higher-capacity runner still owns slot 1; scanning all supported
    # slots observes the flock and leaves its intent untouched.
    assert intents.reconcile_pending_create_intents(str(tmp_path), 1) == {1}
    assert docker_calls == []
    assert path.is_file()

    lease1.release()
    # Capacity controls admission only. Slot 1 above the capacity is
    # reconciled even though an admission at this capacity takes only slot 0.
    assert intents.reconcile_pending_create_intents(str(tmp_path), 1) == set()
    assert not materialized
    assert not path.exists()
  finally:
    lease1.release()
    lease0.release()
    ports.release_port_block(7100)


def test_capacity_reduction_counts_live_higher_slot_before_admission(tmp_path):
  lease0 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  lease1 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  assert (lease0.slot_index, lease1.slot_index) == (0, 1)
  lease0.release()
  started = time.monotonic()
  try:
    with pytest.raises(TransientInfrastructureError) as raised:
      acquire_openclaw_active_lease(
          directory=str(tmp_path), capacity=1, wait_seconds=0.08
      )
    assert raised.value.error_kind == "openclaw_active_capacity_wait"
    assert time.monotonic() - started < 0.25
  finally:
    lease1.release()

  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  assert replacement.slot_index == 0
  replacement.release()


def test_slot_index_at_the_512_dynamic_ceiling_works_end_to_end(
    tmp_path, monkeypatch
):
  """Every slot-bound resource owner must accept the highest dynamic index.

  docker_create_intent.py, docker_cleanup_quarantine.py, and ports.py share
  one index bound: create intent, cleanup quarantine, the port guard, and
  reconciliation must all support slot 511.
  """
  from types import SimpleNamespace

  from multiverse.harnesses.common import docker_cleanup_quarantine as quarantine
  from multiverse.harnesses.common import openclaw_capacity as oc

  high_index = oc.MAX_CAPACITY - 1
  assert high_index == 511
  fake_lease = SimpleNamespace(directory=str(tmp_path), slot_index=high_index)
  state = _state_for(fake_lease)
  intents.begin_docker_create_intent(state, _descriptor())

  path = intents.pending_create_path(tmp_path, high_index)
  assert path.is_file()
  record = json.loads(path.read_text(encoding="utf-8"))
  assert record["slot_index"] == high_index

  # The port guard must accept the same high index without raising -- it
  # correctly reports True here because the create-intent bound above
  # really does have a pending reservation at this slot.
  assert ports.port_block_cleanup_guard_blocks_slot(high_index) is True

  # A cleanup-quarantine record at the same high index must also validate.
  quarantine_record = {
      "version": 2,
      "quarantine_id": "c" * 32,
      "slot_index": high_index,
      "resources": [{
          "resource_type": "container",
          "name": "openclaw-high-slot-test",
          "labels": _LABELS,
      }],
      "port_guard_retiring": False,
      "base_port": 7100,
  }
  assert (
      quarantine._validate_record(  # noqa: SLF001
          quarantine_record, expected_slot=high_index
      )["slot_index"]
      == high_index
  )
  quarantine_path = Path(quarantine.pending_cleanup_path(tmp_path, high_index))
  quarantine_path.write_text(json.dumps(quarantine_record), encoding="utf-8")

  # Reconciliation must discover both records without external help: the
  # high-water mark advances from the real acquisition path in production,
  # but here we simulate that a record already exists at a high index with
  # no persisted mark (state loss) -- self-healing directory-listing
  # discovery must still find it (see _reconciliation_ceiling).
  # Policy-state loss is repaired immediately from the same durable
  # filenames, not only inside the individual reconcilers.
  assert oc.high_water_slot_index(str(tmp_path)) == high_index
  protected = intents.protected_pending_create_resources(tmp_path)
  assert (_descriptor()["resource_type"], _descriptor()["name"]) in protected

  def deny_docker(arguments, **_kwargs):
    return subprocess.CompletedProcess(arguments, 1, "", "Error: no daemon")

  monkeypatch.setattr(intents, "run_docker", deny_docker)
  # The key assertion: reconciliation reaches the highest index. It inspects
  # the record and preserves it fail-closed, because it cannot prove that the
  # Docker object is safe to remove.
  blocked = intents.reconcile_pending_create_intents(str(tmp_path), 1)
  assert path.is_file()
  assert high_index in blocked  # ambiguous record correctly kept quarantined


def test_cancellation_after_port_guard_inventory_releases_candidate(
    tmp_path, monkeypatch
):
  cancel_event = threading.Event()

  def cancel_during_inventory(*, deadline=None, cancel_event=None):
    assert deadline is not None
    assert cancel_event is not None
    cancel_event.set()
    return frozenset()

  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_snapshot",
      cancel_during_inventory,
  )
  with pytest.raises(InterruptedError, match="admission cancelled"):
    acquire_openclaw_active_lease(
        directory=str(tmp_path),
        capacity=1,
        wait_seconds=1,
        cancel_event=cancel_event,
    )
  cancel_event.clear()
  monkeypatch.setattr(
      ports,
      "port_block_cleanup_guard_snapshot",
      lambda *, deadline=None, cancel_event=None: frozenset(),
  )
  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()


def test_orphan_sweep_defers_late_create_then_next_admission_reconciles_it(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.common import lifecycle

  monkeypatch.setenv(
      "MULTIVERSE_HARNESS_WORKSPACE_ROOT", str(tmp_path / "workspaces")
  )
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(state, _descriptor())
  path = intents.pending_create_path(tmp_path, 0)
  record = _make_owner_dead(path)
  lease.release()

  def absent(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments,
        1,
        "",
        f"Error: No such object: {record['name']}",
    )

  monkeypatch.setattr(intents, "run_docker", absent)
  assert intents.reconcile_pending_create_intents(str(tmp_path), 1) == {0}

  # The daemon-side request materializes only after the first reconciliation.
  # The global dead-owner sweep must leave this exact name to the durable intent
  # reconciler instead of deleting it without first stamping observation.
  sweep_removals = []

  def sweep_docker(arguments, **_kwargs):
    if arguments[:2] == ["ps", "-a"]:
      return subprocess.CompletedProcess(
          arguments, 0, f"{record['name']}\n", ""
      )
    if arguments[:2] in (["network", "ls"], ["volume", "ls"]):
      return subprocess.CompletedProcess(arguments, 0, "", "")
    if arguments[:2] == ["rm", "-f"]:
      sweep_removals.append(arguments[-1])
      return subprocess.CompletedProcess(arguments, 0, "", "")
    raise AssertionError(arguments)

  monkeypatch.setattr(lifecycle, "run_docker", sweep_docker)
  monkeypatch.setattr(
      lifecycle, "openclaw_active_admission_directory", lambda: str(tmp_path)
  )
  monkeypatch.setattr(
      lifecycle, "_resource_owner_label", lambda *_args: "999999999"
  )
  monkeypatch.setattr(lifecycle, "_dead_resource_owner", lambda *_args: True)
  lifecycle._cleanup_orphan_containers_locked()  # noqa: SLF001
  assert sweep_removals == []
  assert path.is_file()

  container_id = "5" * 64
  inspect_record = {
      "Id": container_id,
      "Name": f"/{record['name']}",
      "Image": record["image_id"],
      "Config": {"Labels": record["labels"]},
  }
  materialized = True

  def reconcile_docker(arguments, **_kwargs):
    nonlocal materialized
    if arguments[0] == "inspect":
      if materialized:
        return subprocess.CompletedProcess(
            arguments, 0, json.dumps([inspect_record]), ""
        )
      return subprocess.CompletedProcess(
          arguments,
          1,
          "",
          f"Error: No such object: {record['name']}",
      )
    if arguments[:2] == ["rm", "-f"]:
      assert arguments[-1] == container_id
      materialized = False
      return subprocess.CompletedProcess(arguments, 0, "", "")
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", reconcile_docker)
  replacement = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  replacement.release()

  assert not materialized
  assert not path.exists()


def test_corrupt_intent_quarantines_only_its_own_slot(tmp_path):
  intents.pending_create_path(tmp_path, 0).write_text(
      "not-json", encoding="utf-8"
  )

  with pytest.raises(SetupInfrastructureError) as invalid:
    intents.protected_pending_create_resources(tmp_path)
  assert invalid.value.error_kind == "openclaw_create_intent_invalid"

  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  try:
    assert lease.slot_index == 1
    assert intents.pending_create_path(tmp_path, 0).is_file()
  finally:
    lease.release()


def test_wrong_typed_intent_quarantines_only_its_own_slot(tmp_path):
  intents.pending_create_path(tmp_path, 0).write_text(
      json.dumps({"version": 2, "intent_id": 7}), encoding="utf-8"
  )

  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  try:
    assert lease.slot_index == 1
    assert intents.pending_create_path(tmp_path, 0).is_file()
  finally:
    lease.release()


@pytest.mark.parametrize("failure_phase", ["inspect", "remove"])
def test_docker_exception_quarantines_one_intent_and_scan_continues(
    tmp_path, monkeypatch, failure_phase
):
  lease0 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  lease1 = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=2, wait_seconds=1
  )
  state0 = _state_for(lease0)
  state1 = _state_for(lease1)
  intents.begin_docker_create_intent(state0, _descriptor("intent-fault-0"))
  intents.begin_docker_create_intent(state1, _descriptor("intent-healthy-1"))
  path0 = intents.pending_create_path(tmp_path, 0)
  path1 = intents.pending_create_path(tmp_path, 1)
  record0 = json.loads(path0.read_text(encoding="utf-8"))
  record1 = json.loads(path1.read_text(encoding="utf-8"))
  record1["create_may_have_started"] = False
  path1.write_text(
      json.dumps(record1, sort_keys=True, separators=(",", ":")),
      encoding="utf-8",
  )
  lease0.release()
  lease1.release()
  container_id = "9" * 64

  def docker(arguments, **_kwargs):
    if arguments[0] == "inspect":
      if failure_phase == "inspect":
        raise OSError("docker transport disappeared")
      return subprocess.CompletedProcess(
          arguments,
          0,
          json.dumps([{
              "Id": container_id,
              "Name": f"/{record0['name']}",
              "Image": record0["image_id"],
              "Config": {"Labels": record0["labels"]},
          }]),
          "",
      )
    if arguments[:2] == ["rm", "-f"]:
      raise OSError("docker removal transport disappeared")
    raise AssertionError(arguments)

  monkeypatch.setattr(intents, "run_docker", docker)
  assert intents.reconcile_pending_create_intents(str(tmp_path), 2) == {0}
  assert path0.is_file()
  assert not path1.exists()

  terminal = json.loads(path0.read_text(encoding="utf-8"))
  if terminal.get("terminal_outcome") is None:
    terminal["terminal_outcome"] = "caller_confirmed"
  path0.write_text(
      json.dumps(terminal, sort_keys=True, separators=(",", ":")),
      encoding="utf-8",
  )
  monkeypatch.setattr(
      intents,
      "run_docker",
      lambda arguments, **_kwargs: subprocess.CompletedProcess(
          arguments, 1, "", f"Error: No such object: {arguments[-1]}"
      ),
  )
  assert intents.reconcile_pending_create_intents(str(tmp_path), 2) == set()
  ports.release_port_block(state0["openclaw_create_intent_base_port"])
  ports.release_port_block(state1["openclaw_create_intent_base_port"])


def test_failed_guard_publication_removes_the_prepared_intent(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  fault = TransientInfrastructureError(
      error_kind="harness_port_reservation_unavailable",
      phase="harness_setup",
      detail="injected guard publication failure",
  )
  with monkeypatch.context() as guard_patch:
    guard_patch.setattr(
        ports, "_replace_reservation_content", mock.Mock(side_effect=fault)
    )
    with pytest.raises(TransientInfrastructureError) as raised:
      intents.begin_docker_create_intent(state, _descriptor("unguarded-create"))
  assert raised.value is fault
  # Docker was never invoked, so neither a record nor a guard may remain.
  assert not os.path.lexists(intents.pending_create_path(tmp_path, 0))
  reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
  assert (
      ports._pending_create_intent_id(  # noqa: SLF001
          reservation.read_text(encoding="ascii")
      )
      is None
  )
  assert "openclaw_pending_create_intent_id" not in state
  lease.release()
  ports.release_port_block(7100)


def test_reconciliation_finishes_crash_between_guard_and_intent_unlinks(
    tmp_path, monkeypatch
):
  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  intents.begin_docker_create_intent(
      state, _descriptor("retiring-create-guard")
  )
  filename = intents.pending_create_name(0)
  directory_fd = intents._open_owned_directory(str(tmp_path))
  try:
    record, metadata = intents._read_intent(directory_fd, filename)
    record = {**record, "create_may_have_started": False}
    intents._replace_intent_record(directory_fd, filename, metadata, record)
  finally:
    os.close(directory_fd)
  lease.release()

  original_unlink = intents._unlink_intent
  monkeypatch.setattr(
      intents,
      "_unlink_intent",
      mock.Mock(side_effect=KeyboardInterrupt("crash after guard unlink")),
  )
  with pytest.raises(KeyboardInterrupt, match="after guard unlink"):
    intents.reconcile_pending_create_intents(str(tmp_path), 1)

  path = intents.pending_create_path(tmp_path, 0)
  persisted = json.loads(path.read_text(encoding="utf-8"))
  assert persisted["port_guard_retiring"] is True
  reservation = Path(ports._PORT_LOCK_DIR) / "block-7100.pid"  # noqa: SLF001
  assert not reservation.exists()

  monkeypatch.setattr(intents, "_unlink_intent", original_unlink)
  assert intents.reconcile_pending_create_intents(str(tmp_path), 1) == set()
  assert not path.exists()
  assert not reservation.exists()
  ports.release_port_block(7100)


def test_ambiguous_container_create_writes_intent_before_docker(
    tmp_path, monkeypatch
):
  from multiverse.harnesses.openclaw.isolation import OpenClawIsolation

  lease = acquire_openclaw_active_lease(
      directory=str(tmp_path), capacity=1, wait_seconds=1
  )
  state = _state_for(lease)
  runtime_dir = tmp_path / "runtime"
  runtime_dir.mkdir()
  isolation = OpenClawIsolation(
      suffix="0-test",
      runtime_dir=str(runtime_dir),
      gateway_keys_dir=str(runtime_dir / "gateway"),
      server_keys_dir=str(runtime_dir / "server"),
      gate_config_dir=str(runtime_dir / "gate"),
      trusted_network="multiverse-trusted-test",
      sandbox_network="multiverse-sandbox-test",
      rest_gate_container="openclaw-gate-test",
      ssh_forwarder_container="openclaw-ssh-test",
      cleanup_forwarder_container="openclaw-cleanup-test",
      sandbox_container="openclaw-sandbox-test",
      client_identity_file="unused",
      client_public_key_file="unused",
      known_hosts_file="unused",
      gate_control_key_file="unused",
      cleanup_key_file="unused",
      allowlist_file="unused",
      agent_file_volume="multiverse-volume-test",
      agent_file_volume_owner="f" * 32,
      cleanup_secret=b"secret",
      run_label="multiverse-run-pid",
      run_pid=_LABELS["multiverse-run-pid"],
      run_starttime=_LABELS["multiverse-run-starttime"],
      run_nonce=_LABELS["multiverse-run-nonce"],
      boundary_image_id=_IMAGE,
      sandbox_image_id="sha256:" + "d" * 64,
      lifecycle_state=state,
  )
  intent_path = intents.pending_create_path(tmp_path, 0)

  def timeout_after_intent(_arguments, **_kwargs):
    assert intent_path.is_file()
    raise subprocess.TimeoutExpired(["docker", "run"], 300)

  monkeypatch.setattr(
      "multiverse.harnesses.openclaw.isolation.run_docker",
      timeout_after_intent,
  )
  try:
    with pytest.raises(subprocess.TimeoutExpired):
      isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", isolation.rest_gate_container, _IMAGE],
      )
    assert intent_path.is_file()
    assert isolation.creation_outcome_uncertain
  finally:
    # This test owns the live intent and can clear it explicitly.
    intents.complete_docker_create_intent(
        state, state["openclaw_pending_create_intent_id"]
    )
    lease.release()
