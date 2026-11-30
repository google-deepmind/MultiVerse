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

"""Durable handoff for Docker creates whose client outcome may be lost.

Docker can continue a create request after its CLI process times out or loses
the daemon connection.  An in-memory flag is not enough: process death drops
the OpenClaw active-slot flock while the daemon request can still materialize.
This module writes one durable intent beside that slot's lock *before* each
create.  A clean/captured result removes it; an ambiguous result leaves it so
future runners skip the slot and reconcile the exact randomized object.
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

from multiverse.benchmark.docker import docker_inspect_proves_absent
from multiverse.benchmark.docker import run_docker
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common.openclaw_capacity import reconciliation_ceiling
from multiverse.harnesses.common.openclaw_capacity import SLOT_INDEX_LIMIT

_INTENT_VERSION = 2
_INTENT_PREFIX = "pending-create-"
_INTENT_LIMIT = 32 * 1024
_SAFE_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_OBJECT_ID = re.compile(r"^[0-9a-f]{64}$")
_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_INTENT_FILENAME_RE = re.compile(re.escape(_INTENT_PREFIX) + r"(\d+)\.json$")
logger = logging.getLogger(__name__)


def pending_create_name(slot_index: int) -> str:
  if (
      not isinstance(slot_index, int)
      or slot_index < 0
      or slot_index >= SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid OpenClaw active-slot index")
  return f"{_INTENT_PREFIX}{slot_index:02d}.json"


def pending_create_path(
    directory: str | os.PathLike[str], slot_index: int
) -> Path:
  return Path(directory) / pending_create_name(slot_index)


def protected_pending_create_resources(
    directory: str | os.PathLike[str],
) -> frozenset[tuple[str, str]]:
  """Return exact Docker names that only intent reconciliation may remove.

  The caller must hold the host-wide OpenClaw reconciliation lock.  A corrupt
  record is deliberately not ignored: without its validated resource name an
  orphan sweep cannot prove that a dead-owner object is unrelated to a delayed
  Docker create.
  """
  directory_fd = _open_owned_directory(os.fspath(directory))
  protected: set[tuple[str, str]] = set()
  try:
    highest = reconciliation_ceiling(
        os.fspath(directory), directory_fd, _INTENT_FILENAME_RE
    )
    for slot_index in range(highest + 1):
      filename = pending_create_name(slot_index)
      try:
        record, _metadata = _read_intent(directory_fd, filename)
      except SetupInfrastructureError as error:
        if isinstance(error.__cause__, FileNotFoundError):
          continue
        raise
      if record.get("slot_index") != slot_index:
        raise SetupInfrastructureError(
            error_kind="openclaw_create_intent_invalid",
            phase="harness_setup",
            detail="OpenClaw Docker create intent is bound to the wrong slot",
        )
      protected.add((record["resource_type"], record["name"]))
  finally:
    os.close(directory_fd)
  return frozenset(protected)


def configure_create_intent_state(
    state: dict,
    lease: object,
    *,
    owner_pid: str,
    owner_starttime: str,
) -> bool:
  """Attach a production active lease to one mutable startup-state mapping."""
  directory = getattr(lease, "directory", None)
  slot_index = getattr(lease, "slot_index", None)
  if not isinstance(directory, str) or not isinstance(slot_index, int):
    # Unit-test/mock leases intentionally do not create host-shared state.
    return False
  if not re.fullmatch(r"[1-9][0-9]*", owner_pid or "") or not re.fullmatch(
      r"[0-9]+", owner_starttime or ""
  ):
    raise SetupInfrastructureError(
        error_kind="runner_process_identity_unavailable",
        phase="harness_setup",
        detail="cannot durably bind Docker creates to the runner process",
    )
  state.update({
      "openclaw_create_intent_directory": directory,
      "openclaw_create_intent_slot": slot_index,
      "openclaw_create_intent_owner_pid": owner_pid,
      "openclaw_create_intent_owner_starttime": owner_starttime,
  })
  return True


def bind_create_intent_port_block(state: dict, base_port: int) -> None:
  """Bind future Docker intents to the already-reserved host port block."""
  if (
      not isinstance(base_port, int)
      or isinstance(base_port, bool)
      or base_port <= 0
      or base_port > 65535
      or not isinstance(state.get("openclaw_create_intent_directory"), str)
  ):
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_unavailable",
        phase="harness_setup",
        detail="cannot bind OpenClaw Docker creates to their host port block",
    )
  state["openclaw_create_intent_base_port"] = base_port


def _open_owned_directory(
    directory: str,
    *,
    error_kind: str = "openclaw_create_intent_unavailable",
    phase: str = "harness_setup",
    open_detail: str = "cannot open the private OpenClaw admission directory",
    owner_detail: str = "OpenClaw admission state is not a caller-owned directory",
) -> int:
  descriptor = None
  try:
    descriptor = os.open(
        directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    )
    metadata = os.fstat(descriptor)
  except OSError as error:
    if descriptor is not None:
      os.close(descriptor)
    raise SetupInfrastructureError(
        error_kind=error_kind,
        phase=phase,
        detail=open_detail,
    ) from error
  if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid():
    os.close(descriptor)
    raise SetupInfrastructureError(
        error_kind=error_kind,
        phase=phase,
        detail=owner_detail,
    )
  return descriptor


def _write_all_and_fsync(
    descriptor_fd: int, payload: bytes, short_write_detail: str
) -> None:
  written = 0
  while written < len(payload):
    count = os.write(descriptor_fd, payload[written:])
    if count <= 0:
      raise OSError(short_write_detail)
    written += count
  os.fsync(descriptor_fd)


def _validate_descriptor(descriptor: dict[str, Any]) -> dict[str, Any]:
  resource_type = descriptor.get("resource_type")
  name = descriptor.get("name")
  labels = descriptor.get("labels")
  if resource_type not in {"container", "network", "volume"}:
    raise ValueError("invalid Docker create intent resource type")
  if not isinstance(name, str) or not _SAFE_NAME.fullmatch(name):
    raise ValueError("invalid Docker create intent resource name")
  if (
      not isinstance(labels, dict)
      or not labels
      or not all(
          isinstance(key, str) and isinstance(value, str) and key and value
          for key, value in labels.items()
      )
  ):
    raise ValueError("invalid Docker create intent owner labels")
  normalized: dict[str, Any] = {
      "resource_type": resource_type,
      "name": name,
      "labels": dict(sorted(labels.items())),
  }
  image_id = descriptor.get("image_id")
  if image_id is not None:
    if resource_type != "container" or not _IMAGE_ID.fullmatch(image_id):
      raise ValueError("invalid Docker create intent image ID")
    normalized["image_id"] = image_id
  driver = descriptor.get("driver")
  if driver is not None:
    if resource_type not in {"network", "volume"} or not isinstance(
        driver, str
    ):
      raise ValueError("invalid Docker create intent driver")
    normalized["driver"] = driver
  if "internal" in descriptor:
    if resource_type != "network" or not isinstance(
        descriptor["internal"], bool
    ):
      raise ValueError("invalid Docker network intent shape")
    normalized["internal"] = descriptor["internal"]
  options = descriptor.get("options")
  if options is not None:
    if resource_type != "volume" or not isinstance(options, dict):
      raise ValueError("invalid Docker volume intent options")
    normalized["options"] = dict(sorted(options.items()))
  return normalized


def begin_docker_create_intent(
    state: dict | None, descriptor: dict[str, Any]
) -> str | None:
  """Durably publish one exact create intent before invoking Docker."""
  if state is None:
    return None
  directory = state.get("openclaw_create_intent_directory")
  slot_index = state.get("openclaw_create_intent_slot")
  if not isinstance(directory, str) or not isinstance(slot_index, int):
    return None
  normalized = _validate_descriptor(descriptor)
  base_port = state.get("openclaw_create_intent_base_port")
  if (
      not isinstance(base_port, int)
      or isinstance(base_port, bool)
      or base_port <= 0
      or base_port > 65535
  ):
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_unavailable",
        phase="harness_setup",
        detail="OpenClaw Docker create is not bound to its reserved ports",
    )
  intent_id = secrets.token_hex(16)
  from multiverse.harnesses.common.ports import verify_port_block_ownership

  verify_port_block_ownership(base_port)
  record = {
      "version": _INTENT_VERSION,
      "intent_id": intent_id,
      "slot_index": slot_index,
      "owner_pid": state.get("openclaw_create_intent_owner_pid"),
      "owner_starttime": state.get("openclaw_create_intent_owner_starttime"),
      "base_port": base_port,
      # A prepared record can be retired without Docker inspection: callers
      # are not allowed to invoke Docker until this is durably transitioned.
      "create_may_have_started": False,
      "port_guard_retiring": False,
      **normalized,
  }
  payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode(
      "utf-8"
  )
  if len(payload) > _INTENT_LIMIT:
    raise ValueError("Docker create intent is unexpectedly large")
  from multiverse.harnesses.common.ports import guard_port_block_for_docker_create
  from multiverse.harnesses.common.ports import restore_port_block_after_docker_create

  # Publish a recoverable prepared record first, then protect its host ports,
  # then durably arm it.  The caller may invoke Docker only after this function
  # returns.  A crash in either earlier gap therefore leaves evidence that can
  # be retired safely instead of a port guard without a record.
  directory_fd = _open_owned_directory(directory)
  filename = pending_create_name(slot_index)
  metadata = None
  guard_attempted = False
  try:
    descriptor_fd = None
    try:
      descriptor_fd = os.open(
          filename,
          os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
          0o600,
          dir_fd=directory_fd,
      )
      metadata = os.fstat(descriptor_fd)
      fcntl.flock(descriptor_fd, fcntl.LOCK_EX)
      _write_all_and_fsync(
          descriptor_fd, payload, "short Docker create intent write"
      )
      os.fsync(directory_fd)
    except FileExistsError as error:
      raise TransientInfrastructureError(
          error_kind="openclaw_pending_docker_create",
          phase="harness_setup",
          detail=(
              "this OpenClaw active slot has an unresolved Docker create intent"
          ),
      ) from error
    except OSError as error:
      raise SetupInfrastructureError(
          error_kind="openclaw_create_intent_unavailable",
          phase="harness_setup",
          detail="could not durably publish a Docker create intent",
      ) from error
    finally:
      if descriptor_fd is not None:
        if metadata is None:
          # Even an interrupt at the first fstat must not strand a prepared
          # record. The descriptor and directory lock still identify the exact
          # O_EXCL-created inode; remove only that unchanged name.
          try:
            opened = os.fstat(descriptor_fd)
            current = os.stat(
                filename, dir_fd=directory_fd, follow_symlinks=False
            )
            if (
                current.st_dev == opened.st_dev
                and current.st_ino == opened.st_ino
                and stat.S_ISREG(current.st_mode)
                and current.st_uid == os.getuid()
            ):
              os.unlink(filename, dir_fd=directory_fd)
              os.fsync(directory_fd)
          except OSError:
            pass
        os.close(descriptor_fd)
    guard_attempted = True
    guard_port_block_for_docker_create(base_port, intent_id, slot_index)
    armed_record = {**record, "create_may_have_started": True}
    metadata = _replace_intent_record(
        directory_fd, filename, metadata, armed_record
    )
  except BaseException:
    # Docker has not started. Restore an installed guard, then remove only this
    # prepared record. Failure of either rollback remains fail-closed and may
    # not replace the causal setup exception.
    if not guard_attempted:
      if metadata is not None:
        try:
          _unlink_intent(directory_fd, filename, metadata)
        except BaseException as cleanup_error:
          logger.error(
              "Could not roll back prepared Docker create intent: %s",
              cleanup_error,
          )
      raise
    guard_restored = False
    try:
      restore_port_block_after_docker_create(base_port, intent_id, slot_index)
      guard_restored = True
    except BaseException:
      # The guard may not have been installed yet. Verify below whether the
      # ordinary publication can nevertheless be removed safely.
      pass
    if metadata is not None and guard_restored:
      try:
        current_record, current_metadata = _read_intent(directory_fd, filename)
        if secrets.compare_digest(current_record["intent_id"], intent_id):
          _unlink_intent(directory_fd, filename, current_metadata)
      except BaseException as cleanup_error:
        logger.error(
            "Could not roll back prepared Docker create intent: %s",
            cleanup_error,
        )
    # If guarding itself failed before changing the reservation, remove the
    # prepared record too. A failed proof leaves it for safe reconciliation.
    if metadata is not None and not guard_restored:
      try:
        from multiverse.harnesses.common.ports import port_block_create_guard_is_absent

        guard_absent = port_block_create_guard_is_absent(
            base_port, intent_id, slot_index
        )
      except BaseException:
        guard_absent = False
      if guard_absent:
        try:
          current_record, current_metadata = _read_intent(
              directory_fd, filename
          )
          if secrets.compare_digest(current_record["intent_id"], intent_id):
            _unlink_intent(directory_fd, filename, current_metadata)
        except BaseException as cleanup_error:
          logger.error(
              "Could not remove unguarded prepared Docker create intent: %s",
              cleanup_error,
          )
    raise
  finally:
    os.close(directory_fd)
  state["openclaw_pending_create_intent_id"] = intent_id
  state["openclaw_pending_create_resource_type"] = normalized["resource_type"]
  state["openclaw_pending_create_resource_name"] = normalized["name"]
  return intent_id


def _read_intent(
    directory_fd: int, filename: str
) -> tuple[dict, os.stat_result]:
  try:
    descriptor = os.open(
        filename, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory_fd
    )
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_unavailable",
        phase="harness_setup",
        detail="could not safely read an OpenClaw Docker create intent",
    ) from error
  try:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or metadata.st_size > _INTENT_LIMIT
    ):
      raise ValueError("unsafe Docker create intent file")
    fcntl.flock(descriptor, fcntl.LOCK_SH)
    chunks = []
    remaining = _INTENT_LIMIT + 1
    while remaining > 0:
      chunk = os.read(descriptor, min(8192, remaining))
      if not chunk:
        break
      chunks.append(chunk)
      remaining -= len(chunk)
    record = json.loads(b"".join(chunks).decode("utf-8"))
  except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as error:
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent is corrupt or unsafe",
    ) from error
  finally:
    os.close(descriptor)
  if (
      not isinstance(record, dict)
      or record.get("version") != _INTENT_VERSION
      or not isinstance(record.get("intent_id"), str)
      or not re.fullmatch(r"[0-9a-f]{32}", record["intent_id"])
      or not isinstance(record.get("base_port"), int)
      or isinstance(record.get("base_port"), bool)
      or record["base_port"] <= 0
      or record["base_port"] > 65535
      or not isinstance(record.get("create_may_have_started"), bool)
  ):
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent has an unsupported shape",
    )
  try:
    _validate_descriptor(record)
  except (TypeError, ValueError) as error:
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent has invalid resource metadata",
    ) from error
  terminal_outcome = record.get("terminal_outcome")
  observed_identity = record.get("observed_resource_identity")
  if not isinstance(record.get("port_guard_retiring"), bool):
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent has an invalid guard phase",
    )
  if terminal_outcome not in {None, "caller_confirmed", "resource_observed"}:
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent has an invalid terminal phase",
    )
  if terminal_outcome == "resource_observed":
    if record["resource_type"] in {"container", "network"}:
      observed_valid = isinstance(observed_identity, str) and bool(
          _OBJECT_ID.fullmatch(observed_identity)
      )
    else:
      observed_valid = observed_identity == record["name"]
    if not observed_valid:
      raise SetupInfrastructureError(
          error_kind="openclaw_create_intent_invalid",
          phase="harness_setup",
          detail="OpenClaw Docker create intent has invalid observed evidence",
      )
  elif observed_identity is not None:
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_invalid",
        phase="harness_setup",
        detail="OpenClaw Docker create intent has unexpected observed evidence",
    )
  return record, metadata


def _unlink_intent(
    directory_fd: int,
    filename: str,
    expected: os.stat_result,
    *,
    unavailable_kind: str = "openclaw_create_intent_unavailable",
    changed_kind: str = "openclaw_create_intent_changed",
    phase: str = "harness_setup",
    inspect_detail: str = (
        "could not inspect an OpenClaw Docker create intent for removal"
    ),
    changed_detail: str = (
        "OpenClaw Docker create intent changed during reconciliation"
    ),
    retire_detail: str = (
        "could not durably retire an OpenClaw Docker create intent"
    ),
) -> None:
  try:
    current = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind=unavailable_kind,
        phase=phase,
        detail=inspect_detail,
    ) from error
  if (
      current.st_dev != expected.st_dev
      or current.st_ino != expected.st_ino
      or not stat.S_ISREG(current.st_mode)
      or current.st_uid != os.getuid()
  ):
    raise SetupInfrastructureError(
        error_kind=changed_kind,
        phase=phase,
        detail=changed_detail,
    )
  try:
    os.unlink(filename, dir_fd=directory_fd)
    os.fsync(directory_fd)
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind=unavailable_kind,
        phase=phase,
        detail=retire_detail,
    ) from error


def _replace_intent_record(
    directory_fd: int,
    filename: str,
    expected: os.stat_result,
    record: dict,
    *,
    limit: int = _INTENT_LIMIT,
    unavailable_kind: str = "openclaw_create_intent_unavailable",
    changed_kind: str = "openclaw_create_intent_changed",
    invalid_kind: str = "openclaw_create_intent_invalid",
    phase: str = "harness_setup",
    inspect_detail: str = (
        "could not inspect an OpenClaw Docker create intent transition"
    ),
    changed_detail: str = (
        "OpenClaw Docker create intent changed before phase transition"
    ),
    size_detail: str = (
        "OpenClaw Docker create intent became unexpectedly large"
    ),
    transition_detail: str = (
        "could not durably transition Docker create intent phase"
    ),
) -> os.stat_result:
  """Atomically persist a phase transition for one unchanged intent inode."""
  try:
    current = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind=unavailable_kind,
        phase=phase,
        detail=inspect_detail,
    ) from error
  if (
      current.st_dev != expected.st_dev
      or current.st_ino != expected.st_ino
      or not stat.S_ISREG(current.st_mode)
      or current.st_uid != os.getuid()
  ):
    raise SetupInfrastructureError(
        error_kind=changed_kind,
        phase=phase,
        detail=changed_detail,
    )
  payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode(
      "utf-8"
  )
  if len(payload) > limit:
    raise SetupInfrastructureError(
        error_kind=invalid_kind,
        phase=phase,
        detail=size_detail,
    )
  temporary_name = f".{filename}.{secrets.token_hex(16)}.tmp"
  temporary_fd = None
  published = False
  try:
    temporary_fd = os.open(
        temporary_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
    _write_all_and_fsync(
        temporary_fd, payload, "short Docker create intent transition write"
    )
    replacement = os.fstat(temporary_fd)
    os.replace(
        temporary_name,
        filename,
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
    )
    published = True
    os.fsync(directory_fd)
    return replacement
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind=unavailable_kind,
        phase=phase,
        detail=transition_detail,
    ) from error
  finally:
    if temporary_fd is not None:
      os.close(temporary_fd)
    if not published:
      try:
        os.unlink(temporary_name, dir_fd=directory_fd)
      except OSError:
        pass


def complete_docker_create_intent(
    state: dict | None, intent_id: str | None
) -> None:
  """Remove only the exact intent published by this startup operation."""
  if state is None or intent_id is None:
    return
  directory = state.get("openclaw_create_intent_directory")
  slot_index = state.get("openclaw_create_intent_slot")
  if not isinstance(directory, str) or not isinstance(slot_index, int):
    return
  directory_fd = _open_owned_directory(directory)
  filename = pending_create_name(slot_index)
  try:
    record, metadata = _read_intent(directory_fd, filename)
    if not secrets.compare_digest(record["intent_id"], intent_id):
      raise SetupInfrastructureError(
          error_kind="openclaw_create_intent_changed",
          phase="harness_setup",
          detail="OpenClaw Docker create intent ownership was lost",
      )
    if record.get("terminal_outcome") is None:
      record = {**record, "terminal_outcome": "caller_confirmed"}
      metadata = _replace_intent_record(
          directory_fd, filename, metadata, record
      )
    from multiverse.harnesses.common.ports import restore_port_block_after_docker_create

    restore_port_block_after_docker_create(
        record["base_port"], intent_id, record["slot_index"]
    )
    _unlink_intent(directory_fd, filename, metadata)
  finally:
    os.close(directory_fd)
  state.pop("openclaw_pending_create_intent_id", None)
  state.pop("openclaw_pending_create_resource_type", None)
  state.pop("openclaw_pending_create_resource_name", None)
  state.pop("openclaw_pending_create_observed", None)


def observe_docker_create_intent(
    state: dict | None,
    resource_type: str,
    name: str,
    *,
    deadline: float | None = None,
) -> str | None:
  """Durably record one exact pending object before cleanup removes it.

  Returning ``None`` means either this is not the state's pending create or
  Docker authoritatively reports that the name is absent. A returned immutable
  ID (or volume name) is the target the caller must remove.
  """
  if state is None or (
      state.get("openclaw_pending_create_resource_type") != resource_type
      or state.get("openclaw_pending_create_resource_name") != name
  ):
    return None
  directory = state.get("openclaw_create_intent_directory")
  slot_index = state.get("openclaw_create_intent_slot")
  intent_id = state.get("openclaw_pending_create_intent_id")
  if (
      not isinstance(directory, str)
      or not isinstance(slot_index, int)
      or not isinstance(intent_id, str)
  ):
    raise SetupInfrastructureError(
        error_kind="openclaw_create_intent_unavailable",
        phase="harness_setup",
        detail="pending Docker create state is incomplete during cleanup",
    )
  directory_fd = _open_owned_directory(directory)
  filename = pending_create_name(slot_index)
  try:
    record, metadata = _read_intent(directory_fd, filename)
    if (
        not secrets.compare_digest(record["intent_id"], intent_id)
        or record["resource_type"] != resource_type
        or record["name"] != name
        or not record["create_may_have_started"]
    ):
      raise SetupInfrastructureError(
          error_kind="openclaw_create_intent_changed",
          phase="harness_setup",
          detail="pending Docker create no longer matches cleanup state",
      )
    item, absent = _inspect_intent(record, deadline=deadline)
    if absent:
      return None
    if not _record_matches_intent(item, record):
      raise SetupInfrastructureError(
          error_kind="openclaw_create_intent_resource_mismatch",
          phase="harness_setup",
          detail="pending Docker name belongs to an unexpected resource",
      )
    observed_identity = (
        item["Id"]
        if resource_type in {"container", "network"}
        else item["Name"]
    )
    terminal_outcome = record.get("terminal_outcome")
    if terminal_outcome == "resource_observed":
      if record.get("observed_resource_identity") != observed_identity:
        raise SetupInfrastructureError(
            error_kind="openclaw_create_intent_resource_mismatch",
            phase="harness_setup",
            detail="pending Docker resource changed after durable observation",
        )
    elif terminal_outcome is None:
      record = {
          **record,
          "terminal_outcome": "resource_observed",
          "observed_resource_identity": observed_identity,
      }
      _replace_intent_record(directory_fd, filename, metadata, record)
    state["openclaw_pending_create_observed"] = True
    return observed_identity
  finally:
    os.close(directory_fd)


def durable_create_quarantine_is_published(state: dict | None) -> bool:
  """Prove an ambiguous create is durably guarded without the active flock."""
  if state is None:
    return False
  directory = state.get("openclaw_create_intent_directory")
  slot_index = state.get("openclaw_create_intent_slot")
  intent_id = state.get("openclaw_pending_create_intent_id")
  if (
      not isinstance(directory, str)
      or not isinstance(slot_index, int)
      or not isinstance(intent_id, str)
  ):
    return False
  directory_fd = None
  try:
    directory_fd = _open_owned_directory(directory)
    record, _metadata = _read_intent(
        directory_fd, pending_create_name(slot_index)
    )
    if (
        not secrets.compare_digest(record["intent_id"], intent_id)
        or record["slot_index"] != slot_index
        or not record["create_may_have_started"]
        or record["resource_type"]
        != state.get("openclaw_pending_create_resource_type")
        or record["name"] != state.get("openclaw_pending_create_resource_name")
    ):
      return False
    from multiverse.harnesses.common.ports import port_block_create_guard_is_published

    return port_block_create_guard_is_published(
        record["base_port"], record["intent_id"], record["slot_index"]
    )
  except BaseException as error:
    logger.error("Could not prove durable Docker create quarantine: %s", error)
    return False
  finally:
    if directory_fd is not None:
      os.close(directory_fd)


def _try_active_slot_lock(
    directory_fd: int,
    slot_index: int,
    *,
    error_kind: str = "openclaw_active_slot_unavailable",
    detail: str = "could not safely lock an OpenClaw intent's active slot",
) -> int | None:
  """Lock an inactive slot before touching its durable create intent."""
  filename = f"active-slot-{slot_index:02d}.lock"
  descriptor = None
  try:
    descriptor = os.open(
        filename,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
    metadata = os.fstat(descriptor)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
      raise OSError("unsafe OpenClaw active-slot lock")
    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    return descriptor
  except BlockingIOError:
    if descriptor is not None:
      try:
        os.close(descriptor)
      except OSError:
        pass
    return None
  except OSError as error:
    if descriptor is not None:
      try:
        os.close(descriptor)
      except OSError:
        pass
    raise SetupInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail=detail,
    ) from error


def _remaining_reconciliation_seconds(
    deadline: float | None,
    *,
    error_kind: str = "openclaw_create_intent_reconciliation_timeout",
    detail: str = "timed out reconciling an unresolved OpenClaw Docker create",
) -> float:
  if deadline is None:
    return 300.0
  remaining = deadline - time.monotonic()
  if remaining <= 0:
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail=detail,
    )
  return remaining


def _inspect_intent(
    record: dict,
    *,
    deadline: float | None = None,
    run_docker_fn=None,
    timeout_error_kind: str = "openclaw_create_intent_reconciliation_timeout",
    timeout_detail: str = (
        "timed out reconciling an unresolved OpenClaw Docker create"
    ),
    error_kind: str = "openclaw_create_intent_inspection_unavailable",
    detail: str = "Docker could not inspect an unresolved OpenClaw create",
    invalid_detail: str = (
        "Docker returned an invalid unresolved-create inspection"
    ),
) -> tuple[dict | None, bool]:
  resource_type = record["resource_type"]
  prefix = [] if resource_type == "container" else [resource_type]
  docker_runner = run_docker if run_docker_fn is None else run_docker_fn
  try:
    inspected = docker_runner(
        [*prefix, "inspect", record["name"]],
        capture_output=True,
        text=True,
        timeout=_remaining_reconciliation_seconds(
            deadline,
            error_kind=timeout_error_kind,
            detail=timeout_detail,
        ),
    )
  except Exception as error:
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail=detail,
    ) from error
  if docker_inspect_proves_absent(inspected, resource_type=resource_type):
    return None, True
  if inspected.returncode != 0:
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail=detail,
    )
  try:
    payload = json.loads(inspected.stdout)
    item = (
        payload[0] if isinstance(payload, list) and len(payload) == 1 else None
    )
  except (json.JSONDecodeError, TypeError):
    item = None
  if not isinstance(item, dict):
    raise TransientInfrastructureError(
        error_kind=error_kind,
        phase="harness_setup",
        detail=invalid_detail,
    )
  return item, False


def _record_matches_intent(item: dict, record: dict) -> bool:
  resource_type = record["resource_type"]
  config = item.get("Config")
  if resource_type == "container":
    labels = config.get("Labels") if isinstance(config, dict) else None
  else:
    labels = item.get("Labels")
  if not isinstance(labels, dict) or any(
      labels.get(key) != value for key, value in record["labels"].items()
  ):
    return False
  actual_name = str(item.get("Name") or "").lstrip("/")
  if actual_name != record["name"]:
    return False
  if resource_type == "container":
    return (
        "image_id" not in record or item.get("Image") == record["image_id"]
    ) and bool(_OBJECT_ID.fullmatch(str(item.get("Id") or "")))
  if item.get("Driver") != record.get("driver"):
    return False
  if resource_type == "network":
    return item.get("Internal") is record.get("internal") and bool(
        _OBJECT_ID.fullmatch(str(item.get("Id") or ""))
    )
  return item.get("Options") == record.get("options")


def _retire_terminal_intent(
    directory_fd: int,
    filename: str,
    metadata: os.stat_result,
    record: dict,
    *,
    deadline: float | None = None,
) -> None:
  from multiverse.harnesses.common.ports import retire_record_backed_port_block_create_guard

  # The record enters its retirement phase before the guard is unlinked, so
  # a crash between the two steps leaves a state that the next pass finishes.
  if not record["port_guard_retiring"]:
    record = {**record, "port_guard_retiring": True}
    metadata = _replace_intent_record(directory_fd, filename, metadata, record)
  retire_record_backed_port_block_create_guard(
      record["base_port"],
      record["intent_id"],
      record["slot_index"],
      deadline=deadline,
  )
  _unlink_intent(directory_fd, filename, metadata)


def reconcile_pending_create_intents(
    directory: str, capacity: int, *, deadline: float | None = None
) -> set[int]:
  """Remove dead-owner intents across every slot that holds durable state.

  ``capacity`` bounds which slots the caller may newly admit; it must not hide
  durable state that a runner wrote while the capacity was larger.
  """
  directory_fd = _open_owned_directory(directory)
  blocked: set[int] = set()
  try:
    highest = max(
        reconciliation_ceiling(directory, directory_fd, _INTENT_FILENAME_RE),
        capacity - 1,
    )
    for slot_index in range(highest + 1):
      filename = pending_create_name(slot_index)
      if slot_index >= capacity:
        # No caller using this capacity can newly write a higher slot. Avoid
        # creating lock files or spending a bounded reconciliation budget on
        # empty slots above the capacity, but never skip durable state that
        # exists there -- the scan is bounded by the real high-water mark,
        # not a fixed structural maximum. A concurrent higher-capacity live
        # runner remains safe: its active-slot flock is checked immediately
        # below.
        try:
          os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
        except FileNotFoundError:
          continue
        except OSError as error:
          raise SetupInfrastructureError(
              error_kind="openclaw_create_intent_unavailable",
              phase="harness_setup",
              detail="could not inspect recorded OpenClaw intent state",
          ) from error
      _remaining_reconciliation_seconds(deadline)
      slot_lock = _try_active_slot_lock(directory_fd, slot_index)
      if slot_lock is None:
        # The current writer still owns this slot. Its flock is stronger and
        # more direct liveness evidence than /proc, so never inspect or remove
        # its millisecond-lived intent.
        blocked.add(slot_index)
        continue
      try:
        try:
          try:
            record, metadata = _read_intent(directory_fd, filename)
          except SetupInfrastructureError as error:
            if isinstance(error.__cause__, FileNotFoundError):
              continue
            raise
          if record.get("slot_index") != slot_index:
            raise SetupInfrastructureError(
                error_kind="openclaw_create_intent_invalid",
                phase="harness_setup",
                detail=(
                    "OpenClaw Docker create intent is bound to the wrong slot"
                ),
            )
          if not record["create_may_have_started"]:
            # The caller is forbidden to invoke Docker until begin() has
            # durably armed this phase. A crash here therefore has no delayed
            # create to reconcile; retire the guard if it was installed.
            _retire_terminal_intent(
                directory_fd,
                filename,
                metadata,
                record,
                deadline=deadline,
            )
            continue
          item, absent = _inspect_intent(record, deadline=deadline)
          if absent:
            if record.get("terminal_outcome") is not None:
              _retire_terminal_intent(
                  directory_fd,
                  filename,
                  metadata,
                  record,
                  deadline=deadline,
              )
              continue
            # Absence is not a terminal outcome: dockerd may already have handed
            # work to containerd or a shim, and a client/daemon process exit does
            # not prove that delegated work cannot materialize later. Preserve
            # the intent until the exact object appears and is removed, or an
            # operator performs controlled Docker+containerd reconciliation.
            blocked.add(slot_index)
            continue
          if not _record_matches_intent(item, record):
            raise SetupInfrastructureError(
                error_kind="openclaw_create_intent_resource_mismatch",
                phase="harness_setup",
                detail=(
                    "an unresolved OpenClaw name belongs to another resource"
                ),
            )
          resource_type = record["resource_type"]
          target = (
              item["Id"]
              if resource_type in {"container", "network"}
              else item["Name"]
          )
          observed_identity = record.get("observed_resource_identity")
          if (
              record.get("terminal_outcome") == "resource_observed"
              and observed_identity != target
          ):
            raise SetupInfrastructureError(
                error_kind="openclaw_create_intent_resource_mismatch",
                phase="harness_setup",
                detail=(
                    "an unresolved OpenClaw resource changed after observation"
                ),
            )
          if record.get("terminal_outcome") is None:
            record = {
                **record,
                "terminal_outcome": "resource_observed",
                "observed_resource_identity": target,
            }
            metadata = _replace_intent_record(
                directory_fd, filename, metadata, record
            )
          prefix = [] if resource_type == "container" else [resource_type]
          try:
            run_docker(
                [*prefix, "rm", "-f", target]
                if resource_type == "container"
                else [*prefix, "rm", target],
                capture_output=True,
                text=True,
                timeout=_remaining_reconciliation_seconds(deadline),
            )
          except Exception as error:
            raise TransientInfrastructureError(
                error_kind="openclaw_create_intent_removal_unavailable",
                phase="harness_setup",
                detail="Docker could not remove an unresolved OpenClaw create",
            ) from error
          _item, now_absent = _inspect_intent(record, deadline=deadline)
          if not now_absent:
            blocked.add(slot_index)
            continue
          _retire_terminal_intent(
              directory_fd,
              filename,
              metadata,
              record,
              deadline=deadline,
          )
        except (
            SetupInfrastructureError,
            TransientInfrastructureError,
        ) as error:
          # Quarantine only the affected slot. One corrupt or temporarily
          # uninspectable tombstone must not consume unrelated healthy slots.
          logger.warning(
              "OpenClaw create intent slot %d remains quarantined: %s",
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
    "begin_docker_create_intent",
    "bind_create_intent_port_block",
    "complete_docker_create_intent",
    "configure_create_intent_state",
    "durable_create_quarantine_is_published",
    "observe_docker_create_intent",
    "pending_create_path",
    "protected_pending_create_resources",
    "reconcile_pending_create_intents",
]
