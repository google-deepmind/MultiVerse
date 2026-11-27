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

"""Durable normal-teardown handoff for OpenClaw Docker resources.

An OpenClaw active-slot flock and an ordinary PID-owned port reservation both
disappear as useful cross-process evidence when their runner exits. Before
normal teardown mutates Docker, this module first replaces the port
reservation with a durable guard that names the active slot and a random
quarantine identity, then records the exact resources owned by that slot
under the same identity. A later runner may release the slot and port only
after every recorded resource is proven absent.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import Any

from multiverse.benchmark.docker import run_docker
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common.docker_create_intent import _inspect_intent
from multiverse.harnesses.common.docker_create_intent import _open_owned_directory as _open_owned_intent_directory
from multiverse.harnesses.common.docker_create_intent import _remaining_reconciliation_seconds
from multiverse.harnesses.common.docker_create_intent import _replace_intent_record
from multiverse.harnesses.common.docker_create_intent import _try_active_slot_lock
from multiverse.harnesses.common.docker_create_intent import _unlink_intent
from multiverse.harnesses.common.docker_create_intent import _write_all_and_fsync
from multiverse.harnesses.common.openclaw_capacity import reconciliation_ceiling
from multiverse.harnesses.common.openclaw_capacity import SLOT_INDEX_LIMIT

_VERSION = 2
_PREFIX = "pending-cleanup-"
_RECORD_LIMIT = 64 * 1024
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,254}$")
_OBJECT_ID = re.compile(r"^[0-9a-f]{64}$")
_QUARANTINE_ID = re.compile(r"^[0-9a-f]{32}$")
_RECORD_FILENAME_RE = re.compile(re.escape(_PREFIX) + r"(\d+)\.json$")

logger = logging.getLogger(__name__)


def pending_cleanup_name(slot_index: int) -> str:
  if (
      not isinstance(slot_index, int)
      or isinstance(slot_index, bool)
      or slot_index < 0
      or slot_index >= SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid OpenClaw cleanup slot index")
  return f"{_PREFIX}{slot_index:02d}.json"


def pending_cleanup_path(
    directory: str | os.PathLike[str], slot_index: int
) -> Path:
  return Path(directory) / pending_cleanup_name(slot_index)


def _error(detail: str, *, phase: str = "harness_teardown"):
  return SetupInfrastructureError(
      error_kind="openclaw_cleanup_quarantine_unavailable",
      phase=phase,
      detail=detail,
  )


def _open_owned_directory(directory: str, *, phase: str) -> int:
  return _open_owned_intent_directory(
      directory,
      error_kind="openclaw_cleanup_quarantine_unavailable",
      phase=phase,
      open_detail="cannot open the private OpenClaw cleanup directory",
      owner_detail="OpenClaw cleanup state is not a caller-owned directory",
  )


def _normalize_resources(resources: object) -> list[dict[str, Any]]:
  if not isinstance(resources, list) or not resources:
    raise ValueError("OpenClaw cleanup quarantine has no resources")
  normalized = []
  seen = set()
  for resource in resources:
    if not isinstance(resource, dict):
      raise ValueError("invalid OpenClaw cleanup resource")
    allowed = {"resource_type", "name", "labels", "identity"}
    if set(resource) - allowed:
      raise ValueError("unknown OpenClaw cleanup resource metadata")
    resource_type = resource.get("resource_type")
    name = resource.get("name")
    labels = resource.get("labels")
    identity = resource.get("identity")
    if resource_type not in {"container", "network", "volume"}:
      raise ValueError("invalid OpenClaw cleanup resource type")
    if not isinstance(name, str) or not _SAFE_NAME.fullmatch(name):
      raise ValueError("invalid OpenClaw cleanup resource name")
    if (
        not isinstance(labels, dict)
        or not labels
        or not all(
            isinstance(key, str) and isinstance(value, str) and key and value
            for key, value in labels.items()
        )
    ):
      raise ValueError("invalid OpenClaw cleanup resource labels")
    if identity is not None and (
        resource_type == "volume"
        or not isinstance(identity, str)
        or not _OBJECT_ID.fullmatch(identity)
    ):
      raise ValueError("invalid OpenClaw cleanup resource identity")
    key = (resource_type, name)
    if key in seen:
      raise ValueError("duplicate OpenClaw cleanup resource")
    seen.add(key)
    item = {
        "resource_type": resource_type,
        "name": name,
        "labels": dict(sorted(labels.items())),
    }
    if identity is not None:
      item["identity"] = identity
    normalized.append(item)
  normalized.sort(key=lambda item: (item["resource_type"], item["name"]))
  return normalized


def _validate_record(payload: object, *, expected_slot: int) -> dict[str, Any]:
  if not isinstance(payload, dict):
    raise ValueError("invalid OpenClaw cleanup quarantine shape")
  if payload.get("version") != _VERSION:
    raise ValueError("unsupported OpenClaw cleanup quarantine version")
  expected_fields = {
      "version",
      "quarantine_id",
      "slot_index",
      "base_port",
      "resources",
      "port_guard_retiring",
  }
  if set(payload) != expected_fields:
    raise ValueError("invalid OpenClaw cleanup quarantine shape")
  if not isinstance(payload["port_guard_retiring"], bool):
    raise ValueError("invalid OpenClaw cleanup port-guard phase")
  quarantine_id = payload.get("quarantine_id")
  if not isinstance(quarantine_id, str) or not _QUARANTINE_ID.fullmatch(
      quarantine_id
  ):
    raise ValueError("invalid OpenClaw cleanup quarantine ID")
  if payload.get("slot_index") != expected_slot:
    raise ValueError("OpenClaw cleanup quarantine is bound to the wrong slot")
  base_port = payload.get("base_port")
  if (
      not isinstance(base_port, int)
      or isinstance(base_port, bool)
      or base_port <= 0
      or base_port > 65535
  ):
    raise ValueError("invalid OpenClaw cleanup port binding")
  return {
      **payload,
      "resources": _normalize_resources(payload.get("resources")),
  }


def _lock_descriptor(
    descriptor: int,
    lock_mode: int,
    *,
    deadline: float | None,
    phase: str,
    detail: str,
) -> None:
  if deadline is None:
    fcntl.flock(descriptor, lock_mode)
    return
  while True:
    try:
      fcntl.flock(descriptor, lock_mode | fcntl.LOCK_NB)
      return
    except BlockingIOError as error:
      remaining = deadline - time.monotonic()
      if remaining <= 0:
        raise TransientInfrastructureError(
            error_kind="openclaw_cleanup_quarantine_timeout",
            phase=phase,
            detail=detail,
        ) from error
      time.sleep(min(0.01, remaining))


def _read_record(
    directory_fd: int,
    filename: str,
    *,
    expected_slot: int,
    phase: str,
    deadline: float | None = None,
) -> tuple[dict[str, Any], os.stat_result]:
  descriptor = None
  try:
    descriptor = os.open(
        filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
    )
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_size <= 0
        or metadata.st_size > _RECORD_LIMIT
    ):
      raise ValueError("unsafe OpenClaw cleanup quarantine file")
    _lock_descriptor(
        descriptor,
        fcntl.LOCK_SH,
        deadline=deadline,
        phase=phase,
        detail="timed out reading an OpenClaw cleanup quarantine",
    )
    chunks = []
    remaining = _RECORD_LIMIT + 1
    while remaining > 0:
      chunk = os.read(descriptor, min(remaining, 8192))
      if not chunk:
        break
      chunks.append(chunk)
      remaining -= len(chunk)
    raw = b"".join(chunks)
    if len(raw) > _RECORD_LIMIT:
      raise ValueError("OpenClaw cleanup quarantine is too large")
    payload = json.loads(raw.decode("utf-8"))
    return _validate_record(payload, expected_slot=expected_slot), metadata
  except FileNotFoundError:
    raise
  except (
      OSError,
      UnicodeDecodeError,
      json.JSONDecodeError,
      ValueError,
  ) as error:
    raise _error(
        "invalid durable OpenClaw cleanup quarantine", phase=phase
    ) from error
  finally:
    if descriptor is not None:
      os.close(descriptor)


def _unlink_unchanged(
    directory_fd: int,
    filename: str,
    expected: os.stat_result,
    *,
    phase: str,
) -> None:
  _unlink_intent(
      directory_fd,
      filename,
      expected,
      unavailable_kind="openclaw_cleanup_quarantine_unavailable",
      changed_kind="openclaw_cleanup_quarantine_unavailable",
      phase=phase,
      inspect_detail="could not revalidate the OpenClaw cleanup quarantine",
      changed_detail="OpenClaw cleanup quarantine changed",
      retire_detail="could not durably retire the OpenClaw cleanup quarantine",
  )


def _replace_record(
    directory_fd: int,
    filename: str,
    expected: os.stat_result,
    record: dict[str, Any],
    *,
    phase: str,
) -> os.stat_result:
  """Atomically persist a cleanup-record phase before external mutation."""
  return _replace_intent_record(
      directory_fd,
      filename,
      expected,
      record,
      limit=_RECORD_LIMIT,
      unavailable_kind="openclaw_cleanup_quarantine_unavailable",
      changed_kind="openclaw_cleanup_quarantine_unavailable",
      invalid_kind="openclaw_cleanup_quarantine_unavailable",
      phase=phase,
      inspect_detail="could not inspect the OpenClaw cleanup phase transition",
      changed_detail="OpenClaw cleanup quarantine changed",
      size_detail="OpenClaw cleanup quarantine is too large",
      transition_detail=(
          "could not durably transition the OpenClaw cleanup phase"
      ),
  )


def _lock_descriptor_exclusive(
    descriptor: int, *, deadline: float | None, phase: str
) -> None:
  """Acquire one record flock without crossing the caller's deadline."""
  _lock_descriptor(
      descriptor,
      fcntl.LOCK_EX,
      deadline=deadline,
      phase=phase,
      detail="timed out locking an OpenClaw cleanup quarantine",
  )


def begin_cleanup_quarantine(
    state: dict,
    *,
    directory: str,
    slot_index: int,
    base_port: int,
    resources: list[dict[str, Any]],
    deadline: float | None = None,
) -> None:
  """Durably bind exact cleanup ownership to an active slot and port."""
  if not isinstance(state, dict):
    raise TypeError("cleanup quarantine state must be mutable")
  filename = pending_cleanup_name(slot_index)
  normalized_resources = _normalize_resources(resources)
  if (
      not isinstance(base_port, int)
      or isinstance(base_port, bool)
      or base_port <= 0
      or base_port > 65535
  ):
    raise ValueError("invalid OpenClaw cleanup base port")
  quarantine_id = secrets.token_hex(16)
  from multiverse.harnesses.common.ports import guard_port_block_for_cleanup_quarantine
  from multiverse.harnesses.common.ports import port_block_cleanup_guard_is_published
  from multiverse.harnesses.common.ports import port_block_cleanup_owner_capability

  owner_capability = port_block_cleanup_owner_capability(
      base_port,
      slot_index,
      quarantine_id,
      deadline=deadline,
  )
  state.update({
      "directory": directory,
      "slot_index": slot_index,
      "base_port": base_port,
      "quarantine_id": quarantine_id,
      "guard_published": False,
      "record_published": False,
      "owner_capability": owner_capability,
  })
  directory_fd = _open_owned_directory(directory, phase="harness_teardown")
  try:
    try:
      os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
    except FileNotFoundError:
      pass
    except OSError as error:
      raise _error("could not inspect this OpenClaw cleanup slot") from error
    else:
      raise _error("this OpenClaw slot already has a cleanup quarantine")

    # Publish the port guard before any later step: from then on no allocator
    # reuses the base port, and admission treats the guard as a block on this
    # slot. A death here requires explicit operator recovery because exact
    # resource metadata is not yet durable.
    try:
      guard_port_block_for_cleanup_quarantine(
          base_port,
          slot_index,
          quarantine_id,
          owner_capability=owner_capability,
          deadline=deadline,
      )
    except BaseException:
      # Best-effort evidence capture must never replace the original failure,
      # including KeyboardInterrupt/SystemExit. The guard may already have
      # been durably published before the caller was interrupted.
      try:
        state["guard_published"] = port_block_cleanup_guard_is_published(
            base_port,
            slot_index,
            quarantine_id,
            deadline=deadline,
        )
      except BaseException:
        state["guard_published"] = False
      raise
    # The guard call returns only after the replacement and directory fsync.
    # Keep that durable fact when the additional read-back proof below fails
    # or is interrupted, so teardown never treats this guard as unpublished.
    state["guard_published"] = True
    if not port_block_cleanup_guard_is_published(
        base_port,
        slot_index,
        quarantine_id,
        deadline=deadline,
    ):
      raise _error("could not prove the OpenClaw cleanup port guard")

    # Once the guard is durable, record the exact slot and resources so a
    # successor can reconcile this cleanup automatically.
    record = {
        "version": _VERSION,
        "quarantine_id": quarantine_id,
        "slot_index": slot_index,
        "base_port": base_port,
        "resources": normalized_resources,
        "port_guard_retiring": False,
    }
    payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode(
        "utf-8"
    )
    if len(payload) > _RECORD_LIMIT:
      raise _error("OpenClaw cleanup quarantine is too large")
    descriptor = None
    try:
      descriptor = os.open(
          filename,
          os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
          0o600,
          dir_fd=directory_fd,
      )
      _lock_descriptor_exclusive(
          descriptor, deadline=deadline, phase="harness_teardown"
      )
      _write_all_and_fsync(
          descriptor,
          payload,
          "short OpenClaw cleanup quarantine write",
      )
      os.fsync(directory_fd)
      state["record_published"] = True
    except OSError as error:
      # The port guard intentionally remains. A partial record keeps this
      # slot closed to new OpenClaw admissions until operator recovery.
      raise _error(
          "could not publish the OpenClaw cleanup quarantine"
      ) from error
    finally:
      if descriptor is not None:
        os.close(descriptor)

    # The quarantine is complete only while the record and its guard are both
    # present. A failed proof leaves the published flags as they are, so
    # teardown still retires or transfers the guard that the record names.
    if not port_block_cleanup_guard_is_published(
        base_port,
        slot_index,
        quarantine_id,
        deadline=deadline,
    ):
      raise _error(
          "the OpenClaw cleanup port guard is not published beside its record"
      )
  finally:
    os.close(directory_fd)


def cleanup_quarantine_is_published(
    state: dict, *, deadline: float | None = None
) -> bool:
  """Prove both the exact durable record and its port guard are present."""
  try:
    if not state.get("guard_published") or not state.get("record_published"):
      return False
    directory_fd = _open_owned_directory(
        state["directory"], phase="harness_teardown"
    )
    try:
      record, _metadata = _read_record(
          directory_fd,
          pending_cleanup_name(state["slot_index"]),
          expected_slot=state["slot_index"],
          phase="harness_teardown",
          deadline=deadline,
      )
    finally:
      os.close(directory_fd)
    if not secrets.compare_digest(
        record["quarantine_id"], state["quarantine_id"]
    ):
      return False
    from multiverse.harnesses.common.ports import port_block_cleanup_guard_is_published

    return port_block_cleanup_guard_is_published(
        state["base_port"],
        state["slot_index"],
        state["quarantine_id"],
        deadline=deadline,
    )
  except Exception:
    return False


def complete_cleanup_quarantine(
    state: dict, *, deadline: float | None = None
) -> None:
  """Retire one quarantine after the caller proves every resource absent."""
  from multiverse.harnesses.common.ports import clear_port_block_cleanup_guard
  from multiverse.harnesses.common.ports import retire_local_port_block_cleanup_guard
  from multiverse.harnesses.common.ports import retire_record_backed_port_block_cleanup_guard

  directory_fd = _open_owned_directory(
      state["directory"], phase="harness_teardown"
  )
  try:
    filename = pending_cleanup_name(state["slot_index"])
    try:
      record, metadata = _read_record(
          directory_fd,
          filename,
          expected_slot=state["slot_index"],
          phase="harness_teardown",
          deadline=deadline,
      )
    except FileNotFoundError:
      record = None
      metadata = None
    if record is not None and not secrets.compare_digest(
        record["quarantine_id"], state["quarantine_id"]
    ):
      raise _error("cleanup quarantine ownership changed")
    if record is not None and not record["port_guard_retiring"]:
      record = {**record, "port_guard_retiring": True}
      metadata = _replace_record(
          directory_fd,
          filename,
          metadata,
          record,
          phase="harness_teardown",
      )
    # Validate the durable record before weakening its paired port guard. A
    # missing record is the intentional guard-before-record crash state; the
    # caller may retire that guard only after independently proving absence.
    owner_capability = state.get("owner_capability")
    if owner_capability is not None:
      retire_local_port_block_cleanup_guard(
          state["base_port"],
          state["slot_index"],
          state["quarantine_id"],
          owner_capability,
          deadline=deadline,
      )
    else:
      # A state without an owner capability retires its guard through the
      # durable record. The durable retirement phase permits a retry after
      # a completed unlink while preserving an unrelated later owner.
      if record is None:
        clear_port_block_cleanup_guard(
            state["base_port"],
            state["slot_index"],
            state["quarantine_id"],
            deadline=deadline,
        )
      else:
        retire_record_backed_port_block_cleanup_guard(
            state["base_port"],
            state["slot_index"],
            state["quarantine_id"],
            deadline=deadline,
            phase="harness_teardown",
        )
    state["guard_published"] = False
    if record is not None and metadata is not None:
      _unlink_unchanged(
          directory_fd, filename, metadata, phase="harness_teardown"
      )
    state["record_published"] = False
  finally:
    os.close(directory_fd)


def _remaining(deadline: float | None) -> float:
  return _remaining_reconciliation_seconds(
      deadline,
      error_kind="openclaw_cleanup_reconciliation_timeout",
      detail="timed out reconciling an OpenClaw cleanup quarantine",
  )


def _try_slot_lock(directory_fd: int, slot_index: int) -> int | None:
  return _try_active_slot_lock(
      directory_fd,
      slot_index,
      error_kind="openclaw_cleanup_quarantine_unavailable",
      detail="could not safely lock an OpenClaw cleanup slot",
  )


def _inspect_resource(
    resource: dict[str, Any], *, deadline: float | None
) -> tuple[dict[str, Any] | None, bool]:
  return _inspect_intent(
      resource,
      deadline=deadline,
      run_docker_fn=run_docker,
      timeout_error_kind="openclaw_cleanup_reconciliation_timeout",
      timeout_detail="timed out reconciling an OpenClaw cleanup quarantine",
      error_kind="openclaw_cleanup_inspection_unavailable",
      detail="Docker could not inspect a quarantined OpenClaw resource",
      invalid_detail="Docker returned invalid cleanup inspection evidence",
  )


def _validated_removal_target(
    resource: dict[str, Any], item: dict[str, Any]
) -> str:
  resource_type = resource["resource_type"]
  config = item.get("Config")
  labels = (
      config.get("Labels")
      if resource_type == "container" and isinstance(config, dict)
      else item.get("Labels")
  )
  actual_name = str(item.get("Name") or "").lstrip("/")
  actual_id = item.get("Id")
  if (
      actual_name != resource["name"]
      or not isinstance(labels, dict)
      or any(
          labels.get(key) != value for key, value in resource["labels"].items()
      )
      or (
          resource.get("identity") is not None
          and actual_id != resource["identity"]
      )
  ):
    raise SetupInfrastructureError(
        error_kind="openclaw_cleanup_resource_mismatch",
        phase="harness_setup",
        detail="a quarantined OpenClaw name belongs to another resource",
    )
  if resource_type in {"container", "network"}:
    if not isinstance(actual_id, str) or not _OBJECT_ID.fullmatch(actual_id):
      raise SetupInfrastructureError(
          error_kind="openclaw_cleanup_resource_mismatch",
          phase="harness_setup",
          detail="Docker did not provide an immutable cleanup target",
      )
    return actual_id
  return resource["name"]


def _remove_recorded_resources(
    record: dict[str, Any], *, deadline: float | None
) -> None:
  for resource in record["resources"]:
    item, absent = _inspect_resource(resource, deadline=deadline)
    if absent:
      continue
    target = _validated_removal_target(resource, item)
    resource_type = resource["resource_type"]
    prefix = [] if resource_type == "container" else [resource_type]
    try:
      run_docker(
          [*prefix, "rm", "-f", target]
          if resource_type == "container"
          else [*prefix, "rm", target],
          capture_output=True,
          text=True,
          timeout=_remaining(deadline),
      )
    except Exception as error:
      raise TransientInfrastructureError(
          error_kind="openclaw_cleanup_removal_unavailable",
          phase="harness_setup",
          detail="Docker could not remove a quarantined OpenClaw resource",
      ) from error
    _item, now_absent = _inspect_resource(resource, deadline=deadline)
    if not now_absent:
      raise TransientInfrastructureError(
          error_kind="openclaw_cleanup_resource_retained",
          phase="harness_setup",
          detail="Docker retained a quarantined OpenClaw resource",
      )


def _retire_record_port_guard(
    record: dict[str, Any], *, deadline: float | None
) -> None:
  """Finish the record-authorized retirement after any unlink crash."""
  from multiverse.harnesses.common.ports import retire_record_backed_port_block_cleanup_guard

  retire_record_backed_port_block_cleanup_guard(
      record["base_port"],
      record["slot_index"],
      record["quarantine_id"],
      deadline=deadline,
      phase="harness_setup",
  )


def reconcile_cleanup_quarantines(
    directory: str, capacity: int, *, deadline: float | None = None
) -> set[int]:
  """Reconcile every existing supported slot; capacity only bounds admission."""
  directory_fd = _open_owned_directory(directory, phase="harness_setup")
  blocked: set[int] = set()
  try:
    highest = max(
        reconciliation_ceiling(directory, directory_fd, _RECORD_FILENAME_RE),
        capacity - 1,
    )
    for slot_index in range(highest + 1):
      filename = pending_cleanup_name(slot_index)
      try:
        os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
      except FileNotFoundError:
        continue
      except OSError as error:
        raise _error(
            "could not inspect recorded OpenClaw cleanup state",
            phase="harness_setup",
        ) from error
      _remaining(deadline)
      slot_lock = _try_slot_lock(directory_fd, slot_index)
      if slot_lock is None:
        blocked.add(slot_index)
        continue
      try:
        try:
          record, metadata = _read_record(
              directory_fd,
              filename,
              expected_slot=slot_index,
              phase="harness_setup",
              deadline=deadline,
          )
          _remove_recorded_resources(record, deadline=deadline)
          if not record["port_guard_retiring"]:
            record = {**record, "port_guard_retiring": True}
            metadata = _replace_record(
                directory_fd,
                filename,
                metadata,
                record,
                phase="harness_setup",
            )
          _retire_record_port_guard(record, deadline=deadline)
          _unlink_unchanged(
              directory_fd, filename, metadata, phase="harness_setup"
          )
        except FileNotFoundError:
          # Another reconciler may have completed this exact slot after our
          # preliminary stat but before we obtained its active-slot flock.
          continue
        except (
            SetupInfrastructureError,
            TransientInfrastructureError,
        ) as error:
          logger.warning(
              "OpenClaw cleanup quarantine slot %d remains blocked: %s",
              slot_index,
              error,
          )
          blocked.add(slot_index)
      finally:
        fcntl.flock(slot_lock, fcntl.LOCK_UN)
        os.close(slot_lock)
  finally:
    os.close(directory_fd)
  return blocked


__all__ = [
    "begin_cleanup_quarantine",
    "cleanup_quarantine_is_published",
    "complete_cleanup_quarantine",
    "pending_cleanup_path",
    "reconcile_cleanup_quarantines",
]
