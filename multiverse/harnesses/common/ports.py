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

"""Cross-process port-block reservations for external harness lifecycles."""

from __future__ import annotations

from contextlib import contextmanager
from contextlib import ExitStack
import errno
import fcntl
import os
import re
import secrets
import socket
import stat
import threading
import time
from typing import Optional

from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common.openclaw_capacity import SLOT_INDEX_LIMIT

# One worker uses REST, MCP, agent, evaluator control, and OpenClaw's gate and
# cleanup controls. Ten-port spacing leaves headroom between allocations.
PORT_BLOCK_SIZE = 10
PORT_OFFSETS = (0, 1, 2, 3, 4, 5, 6)
_PORT_BLOCK_LOCK = threading.Lock()
_RESERVED_PORT_BLOCKS = set()
_RESERVATION_TOKENS: dict[int, str] = {}


# A process-shared flock closes the probe-to-Docker-bind race between separate
# `multiverse eval` processes. The default directory is private to this host user, and
# every reservation carries both /proc identity and an unexported owner token.
def _normalize_lock_directory(path: str) -> str:
  """Return one absolute spelling for lock-directory security comparisons."""
  if not isinstance(path, str) or not path.strip():
    raise ValueError("port reservation directory must not be blank")
  return os.path.abspath(os.path.normpath(path))


_DEFAULT_PORT_LOCK_DIR = f"/tmp/multiverse-port-locks-{os.geteuid()}"


def _configured_lock_directory(value: str | None) -> str:
  """Resolve an operator setting without ever interpreting blank as cwd."""
  if value is None or not value.strip():
    value = _DEFAULT_PORT_LOCK_DIR
  return _normalize_lock_directory(value)


_PORT_LOCK_DIR = _configured_lock_directory(
    os.environ.get("MULTIVERSE_PORT_LOCK_DIR")
)
_PORT_GLOBAL_LOCK = os.path.join(_PORT_LOCK_DIR, "alloc.lock")


_PORT_RANGE_START = 7100
_PORT_RANGE_CEILING = 28000


def _port_free(port: int) -> bool:
  """Return whether all-interface binding proves the port is currently free."""
  sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
  try:
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", port))
    return True
  except OSError:
    return False
  finally:
    sock.close()


def _proc_process_identity(pid: int) -> tuple[str, int | None] | None:
  """Return ``(state, starttime)`` for one Linux process.

  ``None`` proves that the process does not exist.  An unreadable or
  malformed proc record returns an explicit unknown state, because inability
  to inspect a live-looking owner is not permission to steal its ports.
  """
  if pid <= 0:
    return None
  try:
    with open(f"/proc/{pid}/stat", "rb") as process_stat:
      process_metadata = process_stat.read().decode("ascii", "replace")
  except (FileNotFoundError, ProcessLookupError):
    return None
  except OSError:
    return ("?", None)
  _head, separator, tail = process_metadata.rpartition(")")
  fields = tail.split() if separator else []
  if len(fields) <= 19 or len(fields[0]) != 1 or not fields[0].isalpha():
    return ("?", None)
  try:
    starttime = int(fields[19])
  except (TypeError, ValueError):
    return ("?", None)
  return fields[0], starttime


def _proc_starttime(pid: int) -> Optional[int]:
  """Return Linux process start ticks, robust to spaces in the comm field."""
  identity = _proc_process_identity(pid)
  if identity is None or identity[0] == "?":
    return None
  return identity[1]


def _reservation_id(*, phase: str = "harness_setup") -> str:
  pid = os.getpid()
  start = _proc_starttime(pid)
  if start is None:
    raise _reservation_error(
        phase=phase,
        detail=(
            "cannot establish process birth identity for reservation owner"
            f" pid {pid}"
        ),
    )
  return f"{pid}:{start}"


def _reservation_error(
    *, phase: str, detail: str
) -> TransientInfrastructureError:
  return TransientInfrastructureError(
      error_kind="harness_port_reservation_unavailable",
      phase=phase,
      detail=detail,
  )


def _open_lock_directory(*, phase: str = "harness_setup") -> int:
  """Open a private, caller-owned reservation directory without symlinks."""
  try:
    lock_directory = _normalize_lock_directory(_PORT_LOCK_DIR)
    os.makedirs(lock_directory, mode=0o700, exist_ok=True)
    directory_fd = os.open(
        lock_directory,
        os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
    )
  except (OSError, ValueError) as error:
    raise _reservation_error(
        phase=phase, detail=f"cannot open reservation directory: {error}"
    ) from error
  metadata = os.fstat(directory_fd)
  if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.geteuid():
    os.close(directory_fd)
    raise _reservation_error(
        phase=phase,
        detail="reservation directory is not a caller-owned directory",
    )
  if stat.S_IMODE(metadata.st_mode) != 0o700:
    try:
      os.fchmod(directory_fd, 0o700)
    except OSError as error:
      os.close(directory_fd)
      raise _reservation_error(
          phase=phase,
          detail=f"cannot make reservation directory private: {error}",
      ) from error
  return directory_fd


def _open_global_lock(directory_fd: int, *, phase: str = "harness_setup"):
  """Return the process-shared allocator lock anchored to ``directory_fd``."""
  lock_directory = _normalize_lock_directory(_PORT_LOCK_DIR)
  global_lock = _normalize_lock_directory(_PORT_GLOBAL_LOCK)
  lock_name = os.path.basename(global_lock)
  if not lock_name or os.path.dirname(global_lock) != lock_directory:
    raise _reservation_error(
        phase=phase,
        detail="allocator lock is outside the reservation directory",
    )
  try:
    lock_fd = os.open(
        lock_name,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
  except OSError as error:
    raise _reservation_error(
        phase=phase, detail=f"cannot open allocator lock: {error}"
    ) from error
  metadata = os.fstat(lock_fd)
  if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
    os.close(lock_fd)
    raise _reservation_error(
        phase=phase,
        detail="allocator lock is not a caller-owned regular file",
    )
  return os.fdopen(lock_fd, "r+")


def _best_effort_unlock(lock_file) -> None:
  """Close will release flock; never replace the causal exception on unwind."""
  try:
    fcntl.flock(lock_file, fcntl.LOCK_UN)
  except OSError:
    pass


def _reservation_content(identity: str, token: str) -> str:
  """Encode a live reservation: the owner's process identity and token."""
  return f"{identity}:{token}"


# A durable guard names an active slot and a random record identity instead of
# a process. It therefore outlives the process that published it, and it is
# retired only through that exact slot and record identity.
_PENDING_CREATE_MARKER = "multiverse-pending-create-v2"
_CLEANUP_QUARANTINE_MARKER = "multiverse-cleanup-quarantine-v1"


class _CleanupGuardOwnerCapability:
  """Unexported proof that this process initiated one cleanup handoff."""

  __slots__ = ("base", "slot_index", "quarantine_id", "owner_token")

  def __init__(
      self, base: int, slot_index: int, quarantine_id: str, owner_token: str
  ):
    self.base = base
    self.slot_index = slot_index
    self.quarantine_id = quarantine_id
    self.owner_token = owner_token


def _valid_guard_slot_index(slot_index: object) -> bool:
  return (
      isinstance(slot_index, int)
      and not isinstance(slot_index, bool)
      and 0 <= slot_index < SLOT_INDEX_LIMIT
  )


def _pending_create_reservation_content(intent_id: str, slot_index: int) -> str:
  """Encode the durable guard that protects one Docker create intent."""
  if not isinstance(intent_id, str) or not re.fullmatch(
      r"[0-9a-f]{32}", intent_id
  ):
    raise ValueError("invalid Docker create intent ID")
  if not _valid_guard_slot_index(slot_index):
    raise ValueError("invalid Docker create intent slot index")
  return f"{_PENDING_CREATE_MARKER}:{slot_index}:{intent_id}"


def _durable_guard_binding(content: str, marker: str) -> tuple[int, str] | None:
  """Return ``(slot_index, record_id)`` for a durable guard of one kind."""
  parts = content.split(":")
  if (
      len(parts) == 3
      and parts[0] == marker
      and parts[1].isdigit()
      and 0 <= int(parts[1]) < SLOT_INDEX_LIMIT
      and re.fullmatch(r"[0-9a-f]{32}", parts[2])
  ):
    return int(parts[1]), parts[2]
  return None


def _pending_create_binding(content: str) -> tuple[int, str] | None:
  return _durable_guard_binding(content, _PENDING_CREATE_MARKER)


def _pending_create_intent_id(content: str) -> str | None:
  binding = _pending_create_binding(content)
  return binding[1] if binding is not None else None


def _cleanup_quarantine_binding(content: str) -> tuple[int, str] | None:
  return _durable_guard_binding(content, _CLEANUP_QUARANTINE_MARKER)


def _cleanup_quarantine_reservation_content(
    slot_index: int, quarantine_id: str
) -> str:
  """Encode the durable guard that protects one cleanup quarantine."""
  if (
      not _valid_guard_slot_index(slot_index)
      or not isinstance(quarantine_id, str)
      or not re.fullmatch(r"[0-9a-f]{32}", quarantine_id)
  ):
    raise ValueError("invalid cleanup quarantine port binding")
  return f"{_CLEANUP_QUARANTINE_MARKER}:{slot_index}:{quarantine_id}"


@contextmanager
def _allocator_lock(
    *, phase: str, deadline: float | None = None, cancel_event=None
):
  """Hold the allocator lock and yield the anchored directory descriptor."""
  with ExitStack() as stack:
    directory_fd = _open_lock_directory(phase=phase)
    stack.callback(os.close, directory_fd)
    global_lock = stack.enter_context(
        _open_global_lock(directory_fd, phase=phase)
    )
    if deadline is None and cancel_event is None:
      try:
        fcntl.flock(global_lock, fcntl.LOCK_EX)
      except OSError as error:
        raise _reservation_error(
            phase=phase,
            detail="cannot acquire the port allocator lock",
        ) from error
    else:
      while True:
        if cancel_event is not None and cancel_event.is_set():
          raise InterruptedError("harness resource admission cancelled")
        try:
          fcntl.flock(global_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
          break
        except BlockingIOError as error:
          remaining = None if deadline is None else deadline - time.monotonic()
          if remaining is not None and remaining <= 0:
            raise _reservation_error(
                phase=phase,
                detail="timed out waiting for the port allocator lock",
            ) from error
          time.sleep(0.01 if remaining is None else min(0.01, remaining))
        except OSError as error:
          raise _reservation_error(
              phase=phase,
              detail="cannot acquire the port allocator lock",
          ) from error
    stack.callback(_best_effort_unlock, global_lock)
    if cancel_event is not None and cancel_event.is_set():
      raise InterruptedError("harness resource admission cancelled")
    yield directory_fd


@contextmanager
def _port_block_thread_lock(
    *, phase: str, deadline: float | None = None, cancel_event=None
):
  """Bound the process-local allocator lock by deadline and cancellation."""
  acquired = False
  while not acquired:
    if cancel_event is not None and cancel_event.is_set():
      raise InterruptedError("harness resource admission cancelled")
    if deadline is None and cancel_event is None:
      acquired = _PORT_BLOCK_LOCK.acquire()
      break
    remaining = None if deadline is None else deadline - time.monotonic()
    if remaining is not None and remaining <= 0:
      break
    wait_seconds = 0.01 if remaining is None else min(0.01, remaining)
    acquired = _PORT_BLOCK_LOCK.acquire(timeout=wait_seconds)
  if not acquired:
    raise _reservation_error(
        phase=phase,
        detail="timed out waiting for the process-local port allocator lock",
    )
  if cancel_event is not None and cancel_event.is_set():
    _PORT_BLOCK_LOCK.release()
    raise InterruptedError("harness resource admission cancelled")
  try:
    yield
  finally:
    _PORT_BLOCK_LOCK.release()


def verify_port_block_ownership(
    base: int,
    *,
    phase: str = "harness_setup",
    deadline: float | None = None,
) -> None:
  """Prove that this process holds the exact live reservation for a block."""
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    token = _RESERVATION_TOKENS.get(base)
    if token is None or base not in _RESERVED_PORT_BLOCKS:
      raise _reservation_error(
          phase=phase, detail=f"this process does not own port block :{base}"
      )
    identity = _reservation_id(phase=phase)
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      expected = _reservation_content(identity, token)
      if reservation is None or not secrets.compare_digest(
          reservation[0], expected
      ):
        raise _reservation_error(
            phase=phase,
            detail=f"port reservation ownership does not match for :{base}",
        )


def port_block_cleanup_owner_capability(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
) -> _CleanupGuardOwnerCapability:
  """Create an in-process-only capability before publishing a cleanup guard."""
  # Reuse the exact live-reservation proof. The slot index and quarantine ID
  # are validated when the capability is consumed by guard or retire.
  verify_port_block_ownership(base, phase="harness_teardown", deadline=deadline)
  token = _RESERVATION_TOKENS.get(base)
  if token is None:
    raise _reservation_error(
        phase="harness_teardown",
        detail=f"cannot authorize cleanup of unowned port block :{base}",
    )
  return _CleanupGuardOwnerCapability(base, slot_index, quarantine_id, token)


def _validate_cleanup_owner_capability(
    capability: object,
    *,
    base: int,
    slot_index: int,
    quarantine_id: str,
    phase: str,
) -> str:
  token = _RESERVATION_TOKENS.get(base)
  if (
      not isinstance(capability, _CleanupGuardOwnerCapability)
      or capability.base != base
      or capability.slot_index != slot_index
      or not secrets.compare_digest(capability.quarantine_id, quarantine_id)
      or token is None
      or not secrets.compare_digest(capability.owner_token, token)
      or base not in _RESERVED_PORT_BLOCKS
  ):
    raise _reservation_error(
        phase=phase,
        detail=f"cleanup guard owner capability does not match for :{base}",
    )
  return token


def _reservation_name(base: int) -> str:
  return f"block-{base}.pid"


def _read_reservation(
    directory_fd: int, base: int, *, phase: str = "harness_setup"
) -> tuple[str, os.stat_result] | None:
  """Read one regular caller-owned reservation without following links."""
  try:
    reservation_fd = os.open(
        _reservation_name(base),
        os.O_RDONLY | os.O_NOFOLLOW,
        dir_fd=directory_fd,
    )
  except FileNotFoundError:
    return None
  except OSError as error:
    raise _reservation_error(
        phase=phase,
        detail=f"cannot safely read reservation for :{base}: {error}",
    ) from error
  try:
    metadata = os.fstat(reservation_fd)
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.geteuid():
      raise _reservation_error(
          phase=phase,
          detail=f"reservation for :{base} is not a caller-owned regular file",
      )
    with os.fdopen(reservation_fd, "r") as reservation_file:
      return reservation_file.read(4097).strip(), metadata
  except BaseException:
    try:
      os.close(reservation_fd)
    except OSError:
      pass
    raise


def _unlink_unchanged_reservation(
    directory_fd: int,
    base: int,
    expected: os.stat_result,
    *,
    phase: str = "harness_setup",
) -> None:
  """Unlink only the exact reservation inode that was inspected."""
  try:
    current = os.stat(
        _reservation_name(base),
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
  except FileNotFoundError:
    return
  except OSError as error:
    raise _reservation_error(
        phase=phase,
        detail=f"cannot revalidate reservation for :{base}: {error}",
    ) from error
  if (
      current.st_dev != expected.st_dev
      or current.st_ino != expected.st_ino
      or not stat.S_ISREG(current.st_mode)
      or current.st_uid != os.geteuid()
  ):
    raise _reservation_error(
        phase=phase,
        detail=f"reservation for :{base} changed while it was inspected",
    )
  try:
    os.unlink(_reservation_name(base), dir_fd=directory_fd)
  except OSError as error:
    raise _reservation_error(
        phase=phase,
        detail=f"cannot remove reservation for :{base}: {error}",
    ) from error


def _reservation_process_identity(content: str) -> tuple[int, int | None]:
  """Return the owner PID and start time that a live reservation names."""
  parts = content.split(":")
  pid_text = parts[0] if parts else ""
  start_text = parts[1] if len(parts) >= 2 else ""
  try:
    owner = int(pid_text or "0")
  except ValueError:
    owner = 0
  try:
    owner_start = int(start_text) if start_text else None
  except ValueError:
    owner_start = None
  return owner, owner_start


def _block_reserved_by_live_pid(
    base: int, directory_fd: int | None = None
) -> bool:
  """Honor a verified live owner; reclaim every stale reservation."""
  owned_directory_fd = directory_fd is None
  if directory_fd is None:
    directory_fd = _open_lock_directory()
  try:
    reservation = _read_reservation(directory_fd, base)
    if reservation is None:
      return False
    content, metadata = reservation
    if (
        _pending_create_intent_id(content) is not None
        or _cleanup_quarantine_binding(content) is not None
    ):
      # A durable guard covers a Docker create or cleanup whose outcome is not
      # yet proven. It survives the originating PID and is cleared only after
      # exact resource reconciliation or explicit operator recovery.
      return True
    owner, owner_start = _reservation_process_identity(content)
    identity = _proc_process_identity(owner) if owner else None
    if identity is not None:
      state, actual_start = identity
      if state == "?":
        # An unreadable live-looking owner is not proof of staleness.
        raise _reservation_error(
            phase="harness_setup",
            detail=(
                "cannot verify process identity for reservation owner pid"
                f" {owner} on :{base}"
            ),
        )
      if state != "Z" and actual_start == owner_start:
        # The matching start time proves that the recorded owner still runs
        # and is not another process that received the same PID.
        return True
    _unlink_unchanged_reservation(directory_fd, base, metadata)
    return False
  finally:
    if owned_directory_fd:
      os.close(directory_fd)


def _rollback_created_reservation(
    directory_fd: int, base: int, expected: os.stat_result
) -> None:
  """Best-effort rollback without deleting a replacement inode."""
  try:
    current = os.stat(
        _reservation_name(base),
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
    if (
        current.st_dev == expected.st_dev
        and current.st_ino == expected.st_ino
        and stat.S_ISREG(current.st_mode)
        and current.st_uid == os.geteuid()
    ):
      os.unlink(_reservation_name(base), dir_fd=directory_fd)
  except OSError:
    # The original exception must remain visible. A reservation that could not
    # be safely rolled back fails closed by consuming capacity; it never lets a
    # second allocator use a potentially live block.
    pass


def _rollback_open_reservation(
    directory_fd: int, base: int, reservation_fd: int
) -> None:
  """Roll back a just-created name when the initial ``fstat`` failed.

  The directory allocator lock is still held and the original descriptor is
  still open. Compare the directory entry with that descriptor through
  ``/proc/self/fd`` before unlinking, so even this earliest failure window
  cannot remove a replacement inode.
  """
  try:
    current = os.stat(
        _reservation_name(base),
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
    opened = os.stat(f"/proc/self/fd/{reservation_fd}")
    if (
        current.st_dev == opened.st_dev
        and current.st_ino == opened.st_ino
        and stat.S_ISREG(current.st_mode)
        and current.st_uid == os.geteuid()
    ):
      os.unlink(_reservation_name(base), dir_fd=directory_fd)
  except OSError:
    # Preserve the original exception. Failure to prove ownership leaves a
    # fail-closed reservation rather than risking deletion of another owner.
    pass


def _create_reservation(
    directory_fd: int, base: int, content: str
) -> os.stat_result:
  """Atomically publish one durable reservation or fail without admission."""
  name = _reservation_name(base)
  reservation_fd = None
  created_metadata = None
  try:
    reservation_fd = os.open(
        name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
    created_metadata = os.fstat(reservation_fd)
    payload = content.encode("ascii")
    written = 0
    while written < len(payload):
      count = os.write(reservation_fd, payload[written:])
      if count <= 0:
        raise OSError(errno.EIO, "short reservation write")
      written += count
    os.fsync(reservation_fd)
    return created_metadata
  except BaseException as error:
    if created_metadata is not None:
      _rollback_created_reservation(directory_fd, base, created_metadata)
    elif reservation_fd is not None:
      _rollback_open_reservation(directory_fd, base, reservation_fd)
    if isinstance(error, OSError):
      raise _reservation_error(
          phase="harness_setup",
          detail=f"cannot publish reservation for :{base}: {error}",
      ) from error
    raise
  finally:
    if reservation_fd is not None:
      os.close(reservation_fd)


def _replace_reservation_content(
    directory_fd: int,
    base: int,
    expected: os.stat_result,
    content: str,
    *,
    phase: str,
) -> os.stat_result:
  """Atomically replace one inspected reservation and fsync its directory."""
  try:
    current = os.stat(
        _reservation_name(base),
        dir_fd=directory_fd,
        follow_symlinks=False,
    )
  except OSError as error:
    raise _reservation_error(
        phase=phase,
        detail=f"cannot revalidate reservation transition for :{base}: {error}",
    ) from error
  if (
      current.st_dev != expected.st_dev
      or current.st_ino != expected.st_ino
      or not stat.S_ISREG(current.st_mode)
      or current.st_uid != os.geteuid()
  ):
    raise _reservation_error(
        phase=phase,
        detail=f"reservation for :{base} changed before durable transition",
    )
  temporary_name = f".{_reservation_name(base)}.{secrets.token_hex(16)}.tmp"
  temporary_fd = None
  published = False
  try:
    temporary_fd = os.open(
        temporary_name,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=directory_fd,
    )
    payload = content.encode("ascii")
    written = 0
    while written < len(payload):
      count = os.write(temporary_fd, payload[written:])
      if count <= 0:
        raise OSError(errno.EIO, "short reservation transition write")
      written += count
    os.fsync(temporary_fd)
    replacement = os.fstat(temporary_fd)
    os.replace(
        temporary_name,
        _reservation_name(base),
        src_dir_fd=directory_fd,
        dst_dir_fd=directory_fd,
    )
    published = True
    os.fsync(directory_fd)
    return replacement
  except OSError as error:
    raise _reservation_error(
        phase=phase,
        detail=f"cannot durably transition reservation for :{base}: {error}",
    ) from error
  finally:
    if temporary_fd is not None:
      os.close(temporary_fd)
    if not published:
      try:
        os.unlink(temporary_name, dir_fd=directory_fd)
      except OSError:
        pass


def guard_port_block_for_docker_create(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> None:
  """Turn this process's live reservation into a crash-durable guard."""
  token = _RESERVATION_TOKENS.get(base)
  if token is None or base not in _RESERVED_PORT_BLOCKS:
    raise _reservation_error(
        phase="harness_setup",
        detail=f"cannot guard unowned port block :{base}",
    )
  identity = _reservation_id()
  with _port_block_thread_lock(phase="harness_setup", deadline=deadline):
    with _allocator_lock(
        phase="harness_setup", deadline=deadline
    ) as directory_fd:
      reservation = _read_reservation(directory_fd, base)
      if reservation is None:
        raise _reservation_error(
            phase="harness_setup",
            detail=f"port reservation is missing for :{base}",
        )
      content, metadata = reservation
      expected = _reservation_content(identity, token)
      if not secrets.compare_digest(content, expected):
        raise _reservation_error(
            phase="harness_setup",
            detail=f"port reservation ownership does not match for :{base}",
        )
      # Once this replacement lands, no allocator reuses the block even if
      # this process crashes before the Docker create finishes.
      _replace_reservation_content(
          directory_fd,
          base,
          metadata,
          _pending_create_reservation_content(intent_id, slot_index),
          phase="harness_setup",
      )


def restore_port_block_after_docker_create(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> None:
  """Restore this live process's reservation after a terminal create result."""
  token = _RESERVATION_TOKENS.get(base)
  if token is None or base not in _RESERVED_PORT_BLOCKS:
    raise _reservation_error(
        phase="harness_setup",
        detail=f"cannot restore unowned port block :{base}",
    )
  identity = _reservation_id()
  with _port_block_thread_lock(phase="harness_setup", deadline=deadline):
    with _allocator_lock(
        phase="harness_setup", deadline=deadline
    ) as directory_fd:
      reservation = _read_reservation(directory_fd, base)
      if reservation is None:
        raise _reservation_error(
            phase="harness_setup",
            detail=f"durable port guard is missing for :{base}",
        )
      content, metadata = reservation
      expected_guard = _pending_create_reservation_content(
          intent_id, slot_index
      )
      if not secrets.compare_digest(content, expected_guard):
        raise _reservation_error(
            phase="harness_setup",
            detail=f"durable port guard ownership does not match for :{base}",
        )
      _replace_reservation_content(
          directory_fd,
          base,
          metadata,
          _reservation_content(identity, token),
          phase="harness_setup",
      )


def _is_durable_guard(content: str) -> bool:
  return (
      _pending_create_intent_id(content) is not None
      or _cleanup_quarantine_binding(content) is not None
  )


def _unlink_guard_durably(
    directory_fd: int,
    base: int,
    metadata: os.stat_result,
    *,
    phase: str,
    failure_detail: str,
) -> None:
  """Unlink one inspected guard and make its absence durable."""
  _unlink_unchanged_reservation(directory_fd, base, metadata, phase=phase)
  try:
    os.fsync(directory_fd)
  except OSError as error:
    raise _reservation_error(
        phase=phase, detail=f"{failure_detail} for :{base}: {error}"
    ) from error


def _clear_port_block_guard(
    base: int,
    *,
    expected_content: str,
    phase: str,
    ownership_label: str,
    retire_label: str,
    deadline: float | None = None,
) -> None:
  """Remove one exact guard; a block without any reservation is a no-op."""
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      if reservation is None:
        return
      content, metadata = reservation
      if not secrets.compare_digest(content, expected_content):
        if _is_durable_guard(content):
          raise _reservation_error(
              phase=phase,
              detail=f"{ownership_label} ownership does not match for :{base}",
          )
        raise _reservation_error(
            phase=phase,
            detail=f"{ownership_label} is not published for :{base}",
        )
      _unlink_guard_durably(
          directory_fd,
          base,
          metadata,
          phase=phase,
          failure_detail=f"cannot durably retire {retire_label}",
      )


def clear_port_block_create_guard(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> None:
  """Retire the exact guard after the associated create is proven terminal."""
  _clear_port_block_guard(
      base,
      expected_content=_pending_create_reservation_content(
          intent_id, slot_index
      ),
      phase="harness_setup",
      ownership_label="durable port guard",
      retire_label="Docker create guard",
      deadline=deadline,
  )


def _port_block_guard_is_published(
    base: int,
    *,
    expected_content: str,
    phase: str = "harness_setup",
    deadline: float | None = None,
) -> bool:
  """Return whether the block carries one exact guard, under the locks."""
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      return reservation is not None and secrets.compare_digest(
          reservation[0], expected_content
      )


def port_block_create_guard_is_published(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> bool:
  """Prove that the block carries this exact create guard."""
  return _port_block_guard_is_published(
      base,
      expected_content=_pending_create_reservation_content(
          intent_id, slot_index
      ),
      phase="harness_setup",
      deadline=deadline,
  )


def port_block_create_guard_is_absent(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> bool:
  """Prove that the block does not carry this exact create guard."""
  return not port_block_create_guard_is_published(
      base, intent_id, slot_index, deadline=deadline
  )


def _retire_record_backed_port_guard(
    base: int,
    *,
    expected_content: str,
    phase: str,
    deadline: float | None,
) -> None:
  """Finish a guard retirement that a durable record authorizes.

  The record enters its retirement phase before the guard is unlinked, so a
  crash at any point leaves a state that a later call finishes: the exact
  guard is unlinked, and an absent guard is already retired. A live
  reservation in its place is preserved: it belongs to a later owner of the
  block, or to the record's owner when the guard was never published, and
  the allocator reclaims it once that owner is gone.
  """
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      if reservation is None:
        return
      content, metadata = reservation
      if not secrets.compare_digest(content, expected_content):
        if _is_durable_guard(content):
          raise _reservation_error(
              phase=phase,
              detail=f"record-backed port ownership does not match for :{base}",
          )
        return
      _unlink_guard_durably(
          directory_fd,
          base,
          metadata,
          phase=phase,
          failure_detail="cannot durably finish port-guard retirement",
      )


def retire_record_backed_port_block_create_guard(
    base: int,
    intent_id: str,
    slot_index: int,
    *,
    deadline: float | None = None,
) -> None:
  """Finish a record-authorized create-guard retirement after any crash."""
  _retire_record_backed_port_guard(
      base,
      expected_content=_pending_create_reservation_content(
          intent_id, slot_index
      ),
      phase="harness_setup",
      deadline=deadline,
  )


def guard_port_block_for_cleanup_quarantine(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    owner_capability: object | None = None,
    deadline: float | None = None,
) -> _CleanupGuardOwnerCapability:
  """Turn this process's live reservation into a durable teardown guard.

  The guard protects the base port before any cleanup record or Docker
  mutation can occur, and admission treats it as a block on the named slot.
  """
  if owner_capability is None:
    owner_capability = port_block_cleanup_owner_capability(
        base,
        slot_index,
        quarantine_id,
        deadline=deadline,
    )
  identity = _reservation_id(phase="harness_teardown")
  with _port_block_thread_lock(phase="harness_teardown", deadline=deadline):
    token = _validate_cleanup_owner_capability(
        owner_capability,
        base=base,
        slot_index=slot_index,
        quarantine_id=quarantine_id,
        phase="harness_teardown",
    )
    with _allocator_lock(
        phase="harness_teardown", deadline=deadline
    ) as directory_fd:
      reservation = _read_reservation(
          directory_fd, base, phase="harness_teardown"
      )
      if reservation is None:
        raise _reservation_error(
            phase="harness_teardown",
            detail=f"port reservation is missing for :{base}",
        )
      content, metadata = reservation
      expected = _reservation_content(identity, token)
      if not secrets.compare_digest(content, expected):
        raise _reservation_error(
            phase="harness_teardown",
            detail=f"port reservation ownership does not match for :{base}",
        )
      _replace_reservation_content(
          directory_fd,
          base,
          metadata,
          _cleanup_quarantine_reservation_content(slot_index, quarantine_id),
          phase="harness_teardown",
      )
  return owner_capability


def clear_port_block_cleanup_guard(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
    phase: str = "harness_teardown",
) -> None:
  """Retire only the guard owned by one proven cleanup quarantine."""
  if phase not in {"harness_setup", "harness_teardown"}:
    raise ValueError("invalid cleanup guard phase")
  _clear_port_block_guard(
      base,
      expected_content=_cleanup_quarantine_reservation_content(
          slot_index, quarantine_id
      ),
      phase=phase,
      ownership_label="cleanup guard",
      retire_label="cleanup guard",
      deadline=deadline,
  )


def port_block_cleanup_guard_is_published(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
) -> bool:
  """Return whether the block carries this exact cleanup guard."""
  return _port_block_guard_is_published(
      base,
      expected_content=_cleanup_quarantine_reservation_content(
          slot_index, quarantine_id
      ),
      phase="harness_teardown",
      deadline=deadline,
  )


def port_block_cleanup_guard_is_absent(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
    phase: str = "harness_setup",
) -> bool:
  """Prove this exact guard is absent without claiming foreign owners."""
  expected = _cleanup_quarantine_reservation_content(slot_index, quarantine_id)
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      if reservation is None:
        return True
      content = reservation[0]
      if secrets.compare_digest(content, expected):
        return False
      if _is_durable_guard(content):
        raise _reservation_error(
            phase=phase,
            detail=f"cleanup guard ownership does not match for :{base}",
        )
      return True


def retire_record_backed_port_block_cleanup_guard(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
    phase: str = "harness_setup",
) -> None:
  """Finish a record-authorized cleanup-guard retirement after any crash."""
  _retire_record_backed_port_guard(
      base,
      expected_content=_cleanup_quarantine_reservation_content(
          slot_index, quarantine_id
      ),
      phase=phase,
      deadline=deadline,
  )


def retire_local_port_block_cleanup_guard(
    base: int,
    slot_index: int,
    quarantine_id: str,
    owner_capability: object,
    *,
    deadline: float | None = None,
) -> None:
  """Atomically retire this process's guard and local block ownership.

  The reservation name remains protected by the allocator flock until both
  the guard or live reservation is unlinked and the process-local owner token
  is dropped. Another allocator therefore cannot enter between the unlink and
  the later lifecycle release call.
  """
  phase = "harness_teardown"
  with _port_block_thread_lock(phase=phase, deadline=deadline):
    token = _validate_cleanup_owner_capability(
        owner_capability,
        base=base,
        slot_index=slot_index,
        quarantine_id=quarantine_id,
        phase=phase,
    )
    identity = _reservation_id(phase=phase)
    with _allocator_lock(phase=phase, deadline=deadline) as directory_fd:
      reservation = _read_reservation(directory_fd, base, phase=phase)
      # The durable cleanup record enters its retirement phase before this
      # function is called. A missing reservation is therefore a retry after
      # a completed unlink, not evidence of incomplete publication.
      if reservation is not None:
        content, metadata = reservation
        expected_guard = _cleanup_quarantine_reservation_content(
            slot_index, quarantine_id
        )
        expected_owner = _reservation_content(identity, token)
        if not secrets.compare_digest(
            content, expected_guard
        ) and not secrets.compare_digest(content, expected_owner):
          raise _reservation_error(
              phase=phase,
              detail=(
                  f"cleanup reservation ownership does not match for :{base}"
              ),
          )
        _unlink_guard_durably(
            directory_fd,
            base,
            metadata,
            phase=phase,
            failure_detail="cannot durably retire cleanup ownership",
        )
      _RESERVATION_TOKENS.pop(base, None)
      _RESERVED_PORT_BLOCKS.discard(base)


def relinquish_port_block_cleanup_guard(
    base: int,
    slot_index: int,
    quarantine_id: str,
    *,
    deadline: float | None = None,
) -> None:
  """Drop only local ownership after the durable guard is proven exact."""
  with _port_block_thread_lock(phase="harness_teardown", deadline=deadline):
    token = _RESERVATION_TOKENS.get(base)
    if token is None or base not in _RESERVED_PORT_BLOCKS:
      raise _reservation_error(
          phase="harness_teardown",
          detail=f"cannot transfer unowned cleanup guard for :{base}",
      )
    with _allocator_lock(
        phase="harness_teardown", deadline=deadline
    ) as directory_fd:
      reservation = _read_reservation(
          directory_fd, base, phase="harness_teardown"
      )
      expected = _cleanup_quarantine_reservation_content(
          slot_index, quarantine_id
      )
      if reservation is None or not secrets.compare_digest(
          reservation[0], expected
      ):
        raise _reservation_error(
            phase="harness_teardown",
            detail=f"cannot prove cleanup guard transfer for :{base}",
        )
      _RESERVATION_TOKENS.pop(base, None)
      _RESERVED_PORT_BLOCKS.discard(base)


def port_block_cleanup_guard_snapshot(
    *, deadline: float | None = None, cancel_event=None
) -> frozenset[int]:
  """Inventory the active slots that durable port guards name.

  Every durable cleanup or create guard names exactly one slot. The call
  takes the allocator lock once and lists the directory once: a caller that
  needs this answer for many candidate slots in one admission pass calls
  this once and reuses the result, because
  `port_block_cleanup_guard_blocks_slot()` repeats the entire inventory on
  each call.
  """
  with _port_block_thread_lock(
      phase="harness_setup", deadline=deadline, cancel_event=cancel_event
  ):
    with _allocator_lock(
        phase="harness_setup", deadline=deadline, cancel_event=cancel_event
    ) as directory_fd:
      guarded_slots = set()
      try:
        names = os.listdir(directory_fd)
      except OSError as error:
        raise _reservation_error(
            phase="harness_setup",
            detail="cannot inventory durable port guards",
        ) from error
      for name in names:
        match = re.fullmatch(r"block-([0-9]+)\.pid", name)
        if match is None:
          continue
        reservation = _read_reservation(directory_fd, int(match.group(1)))
        if reservation is None:
          continue
        content = reservation[0]
        binding = _cleanup_quarantine_binding(content)
        if binding is None:
          binding = _pending_create_binding(content)
        if binding is not None:
          guarded_slots.add(binding[0])
      if deadline is not None and time.monotonic() >= deadline:
        raise _reservation_error(
            phase="harness_setup",
            detail="timed out inspecting durable port guards",
        )
      return frozenset(guarded_slots)


def port_block_cleanup_guard_blocks_slot(
    slot_index: int, *, deadline: float | None = None, cancel_event=None
) -> bool:
  """Return whether a durable port guard names this slot.

  Single-slot convenience wrapper around `port_block_cleanup_guard_snapshot`.
  A caller that checks many candidate slots in one pass (for example, an
  admission scan) calls the snapshot function once directly, since each call
  here repeats the whole durable-guard inventory.
  """
  if not _valid_guard_slot_index(slot_index):
    raise ValueError("invalid OpenClaw cleanup slot index")
  return slot_index in port_block_cleanup_guard_snapshot(
      deadline=deadline, cancel_event=cancel_event
  )


def allocate_port_block(seed_base: int, max_attempts: int | None = None) -> int:
  """Reserve a free block across threads and concurrent runner processes."""
  # Prove this host exposes trustworthy process-birth identity before reading
  # or reclaiming anybody else's reservation. If procfs itself is unavailable,
  # a missing foreign /proc entry is not evidence that its owner is dead.
  identity = _reservation_id()
  range_blocks = (_PORT_RANGE_CEILING - _PORT_RANGE_START) // PORT_BLOCK_SIZE
  requested_attempts = range_blocks if max_attempts is None else max_attempts
  num_blocks = max(0, min(requested_attempts, range_blocks))
  seed_offset = max(0, (seed_base - _PORT_RANGE_START) // PORT_BLOCK_SIZE)
  skipped_in_process = skipped_live_owner = skipped_os_busy = 0
  with _PORT_BLOCK_LOCK:
    with _allocator_lock(phase="harness_setup") as directory_fd:
      for attempt in range(num_blocks):
        base = (
            _PORT_RANGE_START
            + ((seed_offset + attempt) % range_blocks) * PORT_BLOCK_SIZE
        )
        if base in _RESERVED_PORT_BLOCKS:
          skipped_in_process += 1
          continue
        if _block_reserved_by_live_pid(base, directory_fd):
          skipped_live_owner += 1
          continue
        if all(_port_free(base + offset) for offset in PORT_OFFSETS):
          token = secrets.token_hex(16)
          created_metadata = None
          try:
            created_metadata = _create_reservation(
                directory_fd,
                base,
                _reservation_content(identity, token),
            )
            _RESERVED_PORT_BLOCKS.add(base)
            _RESERVATION_TOKENS[base] = token
            return base
          except BaseException:
            _RESERVATION_TOKENS.pop(base, None)
            _RESERVED_PORT_BLOCKS.discard(base)
            if created_metadata is not None:
              _rollback_created_reservation(
                  directory_fd, base, created_metadata
              )
            raise
        skipped_os_busy += 1
  raise TransientInfrastructureError(
      error_kind="harness_port_capacity",
      phase="harness_setup",
      detail=(
          f"No free port block found in {num_blocks} attempts (seed"
          f" :{seed_base}, configured range :{_PORT_RANGE_START}-:"
          f"{_PORT_RANGE_CEILING - PORT_BLOCK_SIZE}, step"
          f" {PORT_BLOCK_SIZE}) — skipped: {skipped_in_process} reserved by"
          f" this run's workers, {skipped_live_owner} reserved by other live"
          f" runs, {skipped_os_busy} with OS-busy ports"
      ),
  )


def release_port_block(base: int) -> None:
  """Release a block only when this process owns its unexported token."""
  with _PORT_BLOCK_LOCK:
    token = _RESERVATION_TOKENS.get(base)
    if token is None:
      # Idempotent release and foreign-process release are both safe no-ops:
      # without the unexported token this process has no removal authority.
      _RESERVED_PORT_BLOCKS.discard(base)
      return
    with _allocator_lock(phase="harness_teardown") as directory_fd:
      identity = _reservation_id(phase="harness_teardown")
      reservation = _read_reservation(
          directory_fd, base, phase="harness_teardown"
      )
      if reservation is not None:
        content, metadata = reservation
        expected = _reservation_content(identity, token)
        if not secrets.compare_digest(content, expected):
          raise TransientInfrastructureError(
              error_kind="harness_port_reservation_ownership_lost",
              phase="harness_teardown",
              detail=f"reservation ownership does not match for :{base}",
          )
        _unlink_unchanged_reservation(
            directory_fd,
            base,
            metadata,
            phase="harness_teardown",
        )
      _RESERVATION_TOKENS.pop(base, None)
      _RESERVED_PORT_BLOCKS.discard(base)


__all__ = [
    "PORT_BLOCK_SIZE",
    "PORT_OFFSETS",
    "allocate_port_block",
    "clear_port_block_cleanup_guard",
    "clear_port_block_create_guard",
    "guard_port_block_for_cleanup_quarantine",
    "guard_port_block_for_docker_create",
    "port_block_cleanup_guard_blocks_slot",
    "port_block_cleanup_guard_snapshot",
    "port_block_cleanup_guard_is_absent",
    "port_block_cleanup_guard_is_published",
    "port_block_cleanup_owner_capability",
    "release_port_block",
    "retire_record_backed_port_block_cleanup_guard",
    "retire_record_backed_port_block_create_guard",
    "retire_local_port_block_cleanup_guard",
    "relinquish_port_block_cleanup_guard",
    "restore_port_block_after_docker_create",
    "verify_port_block_ownership",
]
