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

"""Durable ownership and crash recovery for harness host workspaces.

The benchmark gives several external agents a writable host directory.  A
normal ``finally`` block removes those directories, but it cannot run after
SIGKILL, an OOM kill, or a host crash.  This module records ownership *before*
creating each directory, so the next runner can reclaim an exact dead owner's
directory without globbing through ``/tmp`` or trusting a recyclable PID.

The registry root is private to the current uid.  Every record binds a random
capability-shaped name to the owning runner's PID, Linux birth time, and nonce
and, once allocated, to the directory's device/inode identity.  Deletion is
descriptor-relative and never follows symlinks or crosses a filesystem.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import contextmanager
import errno
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import secrets
import stat
import tempfile
from typing import Any

from multiverse.exceptions import SetupInfrastructureError

logger = logging.getLogger(__name__)

WORKSPACE_ROOT_ENV = "MULTIVERSE_HARNESS_WORKSPACE_ROOT"
_SCHEMA = "multiverse-managed-workspace-v1"
_CAPABILITY_RE = re.compile(r"[0-9a-f]{32}")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}")
_RECORD_RE = re.compile(r"\.owner-([0-9a-f]{32})\.json")
_TEMP_RECORD_RE = re.compile(r"\.owner-tmp-([0-9a-f]{32})")
_LOCK_NAME = ".workspace-ownership.lock"
_LOCAL_OWNER_NONCE = secrets.token_hex(16)

# ``secret`` is fixed here rather than accepted from callers.  A caller must
# not be able to accidentally down-classify private keys or launch credentials.
_KINDS: dict[str, tuple[str, bool]] = {
    "runtime_sample": ("multiverse-runtime-sample-", True),
    "opencode_workspace": ("opencode-harness-", False),
    "openhands_workspace": ("openhands-harness-", False),
    "openclaw_workspace": ("openclaw-harness-", True),
    "openclaw_isolation": ("openclaw-isolation-", True),
    "hermes_profile": ("hermes-harness-", False),
    "hermes_curator_profile": ("hermes-harness-curator-", False),
}


class WorkspaceOwnershipError(SetupInfrastructureError):
  """The workspace registry cannot safely establish an exact owner."""

  def __init__(self, detail: str):
    super().__init__(
        error_kind="harness_workspace_ownership",
        phase="harness_setup",
        detail=detail,
    )


class SecretWorkspaceCleanupError(WorkspaceOwnershipError):
  """Secret-bearing workspace cleanup could not be proven."""


def _process_identity(pid: int) -> tuple[str, str] | None:
  """Return ``(state, starttime)`` without confusing unreadable with dead."""
  try:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
  except (FileNotFoundError, ProcessLookupError):
    return None
  except OSError:
    return ("?", "")
  _head, separator, tail = raw.rpartition(")")
  fields = tail.split() if separator else []
  if len(fields) <= 19 or not re.fullmatch(r"[A-Z]", fields[0]):
    return ("?", "")
  starttime = fields[19]
  if not re.fullmatch(r"[0-9]+", starttime):
    return ("?", "")
  return fields[0], starttime


def _root_path() -> Path:
  configured = os.environ.get(WORKSPACE_ROOT_ENV)
  root = (
      Path(configured)
      if configured
      else Path(tempfile.gettempdir())
      / f"multiverse-harness-workspaces-{os.getuid()}"
  )
  if not root.is_absolute():
    raise WorkspaceOwnershipError("managed workspace root must be absolute")
  # Reject symlinks in every existing component, not just the final one.
  if root.resolve(strict=False) != root:
    raise WorkspaceOwnershipError("managed workspace root is not canonical")
  return root


def managed_workspace_root() -> Path:
  """Return the configured private workspace root (creating nothing)."""
  return _root_path()


def _ensure_root() -> tuple[Path, int]:
  root = _root_path()
  try:
    root.mkdir(mode=0o700)
  except FileExistsError:
    pass
  try:
    root_fd = os.open(
        root,
        os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0),
    )
  except OSError as error:
    raise WorkspaceOwnershipError(
        "managed workspace root is not a private directory"
    ) from error
  metadata = os.fstat(root_fd)
  if (
      not stat.S_ISDIR(metadata.st_mode)
      or metadata.st_uid != os.getuid()
      or stat.S_IMODE(metadata.st_mode) != 0o700
  ):
    os.close(root_fd)
    raise WorkspaceOwnershipError(
        "managed workspace root ownership or mode is unsafe"
    )
  return root, root_fd


@contextmanager
def _locked_root():
  root, root_fd = _ensure_root()
  lock_fd = -1
  try:
    lock_fd = os.open(
        _LOCK_NAME,
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        0o600,
        dir_fd=root_fd,
    )
    lock_metadata = os.fstat(lock_fd)
    if (
        not stat.S_ISREG(lock_metadata.st_mode)
        or lock_metadata.st_uid != os.getuid()
        or stat.S_IMODE(lock_metadata.st_mode) != 0o600
    ):
      raise WorkspaceOwnershipError("workspace registry lock is unsafe")
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    yield root, root_fd
  finally:
    if lock_fd >= 0:
      try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
      finally:
        os.close(lock_fd)
    os.close(root_fd)


def _record_name(capability: str) -> str:
  return f".owner-{capability}.json"


def _write_record(root_fd: int, record: dict[str, Any]) -> None:
  capability = record.get("capability")
  if not isinstance(capability, str) or not _CAPABILITY_RE.fullmatch(
      capability
  ):
    raise WorkspaceOwnershipError("workspace capability is invalid")
  payload = (
      json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
  ).encode("utf-8")
  temporary = f".owner-tmp-{secrets.token_hex(16)}"
  descriptor = os.open(
      temporary,
      os.O_WRONLY
      | os.O_CREAT
      | os.O_EXCL
      | getattr(os, "O_CLOEXEC", 0)
      | getattr(os, "O_NOFOLLOW", 0),
      0o600,
      dir_fd=root_fd,
  )
  try:
    with os.fdopen(descriptor, "wb", closefd=False) as output:
      output.write(payload)
      output.flush()
      os.fsync(output.fileno())
    os.replace(
        temporary,
        _record_name(capability),
        src_dir_fd=root_fd,
        dst_dir_fd=root_fd,
    )
    os.fsync(root_fd)
  finally:
    os.close(descriptor)
    try:
      os.unlink(temporary, dir_fd=root_fd)
    except FileNotFoundError:
      pass


def _read_record(root_fd: int, name: str) -> dict[str, Any]:
  try:
    descriptor = os.open(
        name,
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0),
        dir_fd=root_fd,
    )
  except FileNotFoundError:
    raise
  except OSError as error:
    raise WorkspaceOwnershipError(
        "workspace owner record is unreadable"
    ) from error
  try:
    metadata = os.fstat(descriptor)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.getuid()
        or stat.S_IMODE(metadata.st_mode) != 0o600
        or metadata.st_size > 8192
    ):
      raise WorkspaceOwnershipError("workspace owner record is unsafe")
    raw = os.read(descriptor, 8193)
  finally:
    os.close(descriptor)
  try:
    candidate = json.loads(raw)
  except (UnicodeDecodeError, json.JSONDecodeError) as error:
    raise WorkspaceOwnershipError(
        "workspace owner record is malformed"
    ) from error
  if not isinstance(candidate, dict):
    raise WorkspaceOwnershipError("workspace owner record is malformed")
  return candidate


def _validated_record(
    record: dict[str, Any], *, filename_capability: str
) -> dict[str, Any]:
  expected_fields = {
      "schema",
      "capability",
      "kind",
      "name",
      "owner_pid",
      "owner_starttime",
      "owner_nonce",
      "secret_bearing",
      "state",
      "device",
      "inode",
      "cleanup_image_id",
  }
  if set(record) != expected_fields or record.get("schema") != _SCHEMA:
    raise WorkspaceOwnershipError("workspace owner record has unknown shape")
  capability = record.get("capability")
  kind = record.get("kind")
  if (
      capability != filename_capability
      or not isinstance(kind, str)
      or kind not in _KINDS
  ):
    raise WorkspaceOwnershipError("workspace owner record identity is invalid")
  prefix, secret_bearing = _KINDS[kind]
  if (
      record.get("name") != f"{prefix}{capability}"
      or record.get("secret_bearing") is not secret_bearing
      or record.get("state") not in {"allocating", "active"}
  ):
    raise WorkspaceOwnershipError("workspace owner record binding is invalid")
  owner_pid = record.get("owner_pid")
  owner_starttime = record.get("owner_starttime")
  owner_nonce = record.get("owner_nonce")
  if (
      isinstance(owner_pid, bool)
      or not isinstance(owner_pid, int)
      or owner_pid <= 0
      or not isinstance(owner_starttime, str)
      or not re.fullmatch(r"[0-9]+", owner_starttime)
      or not isinstance(owner_nonce, str)
      or not _CAPABILITY_RE.fullmatch(owner_nonce)
  ):
    raise WorkspaceOwnershipError("workspace process identity is invalid")
  image_id = record.get("cleanup_image_id")
  if image_id is not None and (
      not isinstance(image_id, str) or not _IMAGE_ID_RE.fullmatch(image_id)
  ):
    raise WorkspaceOwnershipError("workspace cleanup image identity is invalid")
  if record["state"] == "active":
    for field in ("device", "inode"):
      value = record.get(field)
      if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise WorkspaceOwnershipError("workspace inode identity is invalid")
  elif record.get("device") is not None or record.get("inode") is not None:
    raise WorkspaceOwnershipError("allocating workspace has an inode identity")
  return record


def _load_record(root_fd: int, capability: str) -> dict[str, Any]:
  if not _CAPABILITY_RE.fullmatch(capability):
    raise WorkspaceOwnershipError("workspace capability is invalid")
  return _validated_record(
      _read_record(root_fd, _record_name(capability)),
      filename_capability=capability,
  )


def _remove_record(root_fd: int, capability: str) -> None:
  os.unlink(_record_name(capability), dir_fd=root_fd)
  os.fsync(root_fd)


def _secure_clear_directory(directory_fd: int, *, device: int) -> None:
  """Unlink a directory tree relative to an already verified descriptor."""
  for name in os.listdir(directory_fd):
    metadata = os.stat(name, dir_fd=directory_fd, follow_symlinks=False)
    if stat.S_ISDIR(metadata.st_mode):
      if metadata.st_dev != device:
        raise WorkspaceOwnershipError(
            "workspace cleanup refused to cross a filesystem boundary"
        )
      child_fd = os.open(
          name,
          os.O_RDONLY
          | os.O_DIRECTORY
          | getattr(os, "O_CLOEXEC", 0)
          | getattr(os, "O_NOFOLLOW", 0),
          dir_fd=directory_fd,
      )
      try:
        opened = os.fstat(child_fd)
        if (opened.st_dev, opened.st_ino) != (
            metadata.st_dev,
            metadata.st_ino,
        ):
          raise WorkspaceOwnershipError(
              "workspace changed identity during cleanup"
          )
        _secure_clear_directory(child_fd, device=device)
      finally:
        os.close(child_fd)
      os.rmdir(name, dir_fd=directory_fd)
    else:
      # This unlinks regular files, fifos, sockets, devices, and symlinks
      # themselves.  It never opens or follows a non-directory entry.
      os.unlink(name, dir_fd=directory_fd)


def _secure_remove_workspace(root_fd: int, record: dict[str, Any]) -> None:
  name = record["name"]
  try:
    metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
  except FileNotFoundError:
    return
  if not stat.S_ISDIR(metadata.st_mode):
    raise WorkspaceOwnershipError("managed workspace is not a directory")
  if record["state"] == "active" and (
      metadata.st_dev,
      metadata.st_ino,
  ) != (record["device"], record["inode"]):
    raise WorkspaceOwnershipError("managed workspace identity changed")
  descriptor = os.open(
      name,
      os.O_RDONLY
      | os.O_DIRECTORY
      | getattr(os, "O_CLOEXEC", 0)
      | getattr(os, "O_NOFOLLOW", 0),
      dir_fd=root_fd,
  )
  try:
    opened = os.fstat(descriptor)
    if (opened.st_dev, opened.st_ino) != (metadata.st_dev, metadata.st_ino):
      raise WorkspaceOwnershipError("managed workspace changed during cleanup")
    _secure_clear_directory(descriptor, device=opened.st_dev)
  finally:
    os.close(descriptor)
  os.rmdir(name, dir_fd=root_fd)
  try:
    os.stat(name, dir_fd=root_fd, follow_symlinks=False)
  except FileNotFoundError:
    return
  raise WorkspaceOwnershipError("managed workspace absence is unproven")


def _remove_with_preparation(
    root: Path,
    root_fd: int,
    record: dict[str, Any],
    prepare_delete: Callable[[dict[str, Any], Path], None] | None,
) -> None:
  try:
    _secure_remove_workspace(root_fd, record)
    return
  except OSError as error:
    if error.errno not in {errno.EACCES, errno.EPERM} or prepare_delete is None:
      raise
  prepare_delete(dict(record), root / record["name"])
  _secure_remove_workspace(root_fd, record)


def _workspace_owner_identity() -> tuple[int, str, str]:
  """Use the durable runner owner when the benchmark exported one.

  Worker processes create the directories, but Docker objects are owned by
  the parent benchmark runner.  Binding both to that same birth identity
  prevents a replacement worker from deleting a dead worker's still-mounted
  directory while the parent-owned container is alive.
  """
  configured = {
      "pid": os.environ.get("MULTIVERSE_RUN_PID"),
      "starttime": os.environ.get("MULTIVERSE_RUN_STARTTIME"),
      "nonce": os.environ.get("MULTIVERSE_RUN_NONCE"),
      "version": os.environ.get("MULTIVERSE_RUN_OWNER_VERSION"),
  }
  # Direct/manual harness launchers may export only MULTIVERSE_RUN_PID.
  # Treat an incomplete bundle as no durable parent owner and bind the
  # workspace to this process instead.  Scored runs always export all fields.
  if all(value is not None for value in configured.values()):
    if (
        configured["version"] != "1"
        or not re.fullmatch(r"[1-9][0-9]*", configured["pid"] or "")
        or not re.fullmatch(r"[0-9]+", configured["starttime"] or "")
        or not _CAPABILITY_RE.fullmatch(configured["nonce"] or "")
    ):
      raise WorkspaceOwnershipError(
          "runner workspace owner identity is incomplete"
      )
    owner_pid = int(configured["pid"])
    identity = _process_identity(owner_pid)
    if (
        identity is None
        or identity[0] in {"?", "Z"}
        or identity[1] != configured["starttime"]
    ):
      raise WorkspaceOwnershipError(
          "runner workspace owner identity is unavailable"
      )
    return owner_pid, identity[1], configured["nonce"]

  owner_pid = os.getpid()
  identity = _process_identity(owner_pid)
  if identity is None or identity[0] in {"?", "Z"}:
    raise WorkspaceOwnershipError("cannot establish workspace owner identity")
  return owner_pid, identity[1], _LOCAL_OWNER_NONCE


def create_managed_workspace(
    kind: str, *, cleanup_image_id: str | None = None
) -> str:
  """Durably claim and create one exact per-sample workspace."""
  if kind not in _KINDS:
    raise ValueError(f"unknown managed workspace kind: {kind!r}")
  if cleanup_image_id is not None and not _IMAGE_ID_RE.fullmatch(
      cleanup_image_id
  ):
    raise ValueError("cleanup image must be an immutable sha256 image ID")
  owner_pid, owner_starttime, owner_nonce = _workspace_owner_identity()
  prefix, secret_bearing = _KINDS[kind]
  capability = secrets.token_hex(16)
  record: dict[str, Any] = {
      "schema": _SCHEMA,
      "capability": capability,
      "kind": kind,
      "name": f"{prefix}{capability}",
      "owner_pid": owner_pid,
      "owner_starttime": owner_starttime,
      "owner_nonce": owner_nonce,
      "secret_bearing": secret_bearing,
      "state": "allocating",
      "device": None,
      "inode": None,
      "cleanup_image_id": cleanup_image_id,
  }
  with _locked_root() as (root, root_fd):
    _write_record(root_fd, record)
    try:
      os.mkdir(record["name"], mode=0o700, dir_fd=root_fd)
      descriptor = os.open(
          record["name"],
          os.O_RDONLY
          | os.O_DIRECTORY
          | getattr(os, "O_CLOEXEC", 0)
          | getattr(os, "O_NOFOLLOW", 0),
          dir_fd=root_fd,
      )
      try:
        metadata = os.fstat(descriptor)
      finally:
        os.close(descriptor)
      record.update({
          "state": "active",
          "device": metadata.st_dev,
          "inode": metadata.st_ino,
      })
      _write_record(root_fd, record)
      return str(root / record["name"])
    except BaseException as creation_error:
      try:
        _secure_remove_workspace(root_fd, record)
      except BaseException as cleanup_error:
        # Keep the durable claim if cleanup cannot be proven.  Reconciliation
        # will retry it later from the durable record alone, independent of
        # whatever propagates here -- so propagate the actual root cause
        # (creation_error), not the secondary cleanup failure. The cleanup
        # failure is still available via __cause__ for diagnosis.
        raise creation_error from cleanup_error
      _remove_record(root_fd, capability)
      raise


def set_cleanup_image_id(path: str, *, image_id: str) -> None:
  """Attach an immutable cleanup image after runtime attestation succeeds."""
  if not _IMAGE_ID_RE.fullmatch(image_id):
    raise ValueError("cleanup image must be an immutable sha256 image ID")
  target = Path(path)
  with _locked_root() as (root, root_fd):
    try:
      relative = target.relative_to(root)
    except ValueError as error:
      raise WorkspaceOwnershipError(
          "workspace is outside the managed root"
      ) from error
    if len(relative.parts) != 1:
      raise WorkspaceOwnershipError("workspace path is not a managed child")
    capability = _capability_from_name(relative.name)
    record = _load_record(root_fd, capability)
    if record["name"] != relative.name:
      raise WorkspaceOwnershipError("workspace record does not match path")
    _validate_active_path(root_fd, record)
    record["cleanup_image_id"] = image_id
    _write_record(root_fd, record)


def _capability_from_name(name: str) -> str:
  for prefix, _secret in _KINDS.values():
    if name.startswith(prefix):
      capability = name[len(prefix) :]
      if _CAPABILITY_RE.fullmatch(capability):
        return capability
  raise WorkspaceOwnershipError("workspace name is not managed")


def _validate_active_path(root_fd: int, record: dict[str, Any]) -> None:
  if record["state"] != "active":
    raise WorkspaceOwnershipError("workspace allocation is incomplete")
  try:
    metadata = os.stat(record["name"], dir_fd=root_fd, follow_symlinks=False)
  except FileNotFoundError as error:
    raise WorkspaceOwnershipError("managed workspace is missing") from error
  if not stat.S_ISDIR(metadata.st_mode) or (
      metadata.st_dev,
      metadata.st_ino,
  ) != (record["device"], record["inode"]):
    raise WorkspaceOwnershipError("managed workspace identity changed")


def managed_workspace_kind(path: str) -> str | None:
  """Return a managed path's kind, or ``None`` outside the managed root."""
  target = Path(path)
  root = _root_path()
  try:
    relative = target.relative_to(root)
  except ValueError:
    return None
  if len(relative.parts) != 1:
    raise WorkspaceOwnershipError("workspace path is not a managed child")
  with _locked_root() as (_root, root_fd):
    capability = _capability_from_name(relative.name)
    record = _load_record(root_fd, capability)
    if record["name"] != relative.name:
      raise WorkspaceOwnershipError("workspace record does not match path")
    _validate_active_path(root_fd, record)
    return record["kind"]


def remove_managed_workspace(
    path: str,
    *,
    expected_kind: str,
    prepare_delete: Callable[[dict[str, Any], Path], None] | None = None,
) -> bool:
  """Remove one managed workspace.

  Returns ``False`` only when ``path`` lies outside the managed root; callers
  may then apply their own exact-path cleanup policy.
  """
  if expected_kind not in _KINDS:
    raise ValueError(f"unknown managed workspace kind: {expected_kind!r}")
  target = Path(path)
  root = _root_path()
  try:
    relative = target.relative_to(root)
  except ValueError:
    return False
  if len(relative.parts) != 1:
    raise WorkspaceOwnershipError("workspace path is not a managed child")
  with _locked_root() as (locked_root, root_fd):
    capability = _capability_from_name(relative.name)
    record_name = _record_name(capability)
    try:
      record = _load_record(root_fd, capability)
    except FileNotFoundError:
      try:
        os.stat(relative.name, dir_fd=root_fd, follow_symlinks=False)
      except FileNotFoundError:
        return True
      raise WorkspaceOwnershipError(
          "managed workspace exists without its owner record"
      )
    if record["name"] != relative.name or record["kind"] != expected_kind:
      raise WorkspaceOwnershipError("workspace record does not match cleanup")
    _remove_with_preparation(locked_root, root_fd, record, prepare_delete)
    # Re-read before retirement so a corrupted/replaced record can never be
    # silently discarded merely because the data directory is now absent.
    current = _read_record(root_fd, record_name)
    _validated_record(current, filename_capability=capability)
    if current != record:
      raise WorkspaceOwnershipError("workspace owner record changed")
    _remove_record(root_fd, capability)
    return True


def _owner_state(record: dict[str, Any]) -> str:
  identity = _process_identity(record["owner_pid"])
  if identity is None or identity[0] == "Z":
    return "dead"
  if identity[0] == "?":
    return "unknown"
  if identity[1] != record["owner_starttime"]:
    return "dead"  # PID reuse: the recorded process itself is gone.
  return "live"


def reconcile_managed_workspaces(
    *,
    prepare_delete: Callable[[dict[str, Any], Path], None] | None = None,
) -> dict[str, int]:
  """Reclaim exact dead-owner directories and report preserved live ones."""
  removed = 0
  preserved = 0
  with _locked_root() as (root, root_fd):
    entries = set(os.listdir(root_fd))
    for name in sorted(entries):
      if _TEMP_RECORD_RE.fullmatch(name):
        # Record writes are serialized by this same flock.  Therefore a temp
        # record observed while holding it belongs to a crashed writer.
        metadata = os.stat(name, dir_fd=root_fd, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid():
          raise WorkspaceOwnershipError("temporary owner record is unsafe")
        os.unlink(name, dir_fd=root_fd)
        continue
      matched = _RECORD_RE.fullmatch(name)
      if name == _LOCK_NAME or matched is None:
        continue
      capability = matched.group(1)
      record = _load_record(root_fd, capability)
      try:
        os.stat(record["name"], dir_fd=root_fd, follow_symlinks=False)
      except FileNotFoundError:
        # Some callers remove a returned path with their own exact-path
        # cleanup.  Once the captured inode is provably absent, retaining its
        # metadata has no safety value and would let a live-but-finished owner
        # poison later startup reconciliation.
        _remove_record(root_fd, capability)
        removed += 1
        continue
      if record["state"] == "allocating":
        # create_managed_workspace holds this same process/flock lock from the
        # first durable record through publication of the active record.  An
        # allocating record visible while we hold the lock is therefore a
        # crashed allocation, even when its exported parent runner is alive.
        try:
          _remove_with_preparation(root, root_fd, record, prepare_delete)
        except BaseException as error:
          if record["secret_bearing"]:
            raise SecretWorkspaceCleanupError(
                "incomplete secret workspace cleanup could not be proven"
            ) from error
          raise WorkspaceOwnershipError(
              "incomplete workspace cleanup could not be proven"
          ) from error
        _remove_record(root_fd, capability)
        entries.discard(record["name"])
        removed += 1
        continue
      owner_state = _owner_state(record)
      if owner_state == "live":
        _validate_active_path(root_fd, record)
        preserved += 1
        continue
      if owner_state == "unknown":
        if record["secret_bearing"]:
          raise SecretWorkspaceCleanupError(
              "secret workspace owner cannot be safely classified"
          )
        logger.warning(
            "Preserving one non-secret harness workspace because its owner "
            "identity is unreadable"
        )
        preserved += 1
        continue
      try:
        _remove_with_preparation(root, root_fd, record, prepare_delete)
      except BaseException as error:
        if record["secret_bearing"]:
          raise SecretWorkspaceCleanupError(
              "secret workspace cleanup could not be proven"
          ) from error
        raise WorkspaceOwnershipError(
            "dead-owner workspace cleanup could not be proven"
        ) from error
      _remove_record(root_fd, capability)
      entries.discard(record["name"])
      removed += 1

    # Allocation records are published before mkdir, so an unrecorded child
    # can never be safely attributed to MultiVerse.  Never glob-delete it.
    recorded_names = set()
    for name in os.listdir(root_fd):
      matched = _RECORD_RE.fullmatch(name)
      if matched:
        recorded_names.add(_load_record(root_fd, matched.group(1))["name"])
    for name in os.listdir(root_fd):
      if name == _LOCK_NAME or _RECORD_RE.fullmatch(name):
        continue
      if _TEMP_RECORD_RE.fullmatch(name):
        continue
      if name not in recorded_names:
        secret = any(
            name.startswith(prefix) and kind_secret
            for prefix, kind_secret in _KINDS.values()
        )
        error_type = (
            SecretWorkspaceCleanupError if secret else WorkspaceOwnershipError
        )
        raise error_type("unowned entry exists in managed workspace root")
    os.fsync(root_fd)
  return {"removed": removed, "preserved": preserved}


__all__ = [
    "SecretWorkspaceCleanupError",
    "WORKSPACE_ROOT_ENV",
    "WorkspaceOwnershipError",
    "create_managed_workspace",
    "managed_workspace_kind",
    "managed_workspace_root",
    "reconcile_managed_workspaces",
    "remove_managed_workspace",
    "set_cleanup_image_id",
]
