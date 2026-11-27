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

"""Host-wide admission control for external-harness startup.

Each ``multiverse eval`` process has its own worker pool, so a per-process semaphore
does not stop several concurrent evaluations from asking Docker to initialize
dozens of harness stacks at once.  File locks provide one small, shared slot
pool across all runner processes owned by the host user.

The general lease covers startup only. OpenClaw additionally holds a separate
active lease until its containers, networks, and volumes are removed.
"""

from __future__ import annotations

from contextlib import contextmanager
import fcntl
import math
import os
from pathlib import Path
import random
import secrets
import stat
import tempfile
import time
from typing import Callable
from typing import Iterator

from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common.openclaw_capacity import MAX_CAPACITY as _OPENCLAW_MAX_CAPACITY
from multiverse.harnesses.common.openclaw_capacity import SLOT_INDEX_LIMIT as _SLOT_INDEX_LIMIT

DEFAULT_STARTUP_ADMISSION_DIRECTORY = os.path.join(
    tempfile.gettempdir(), f"multiverse-harness-startup-{os.getuid()}"
)
DEFAULT_STARTUP_WAIT_SECONDS = 1800.0
DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY = os.path.join(
    tempfile.gettempdir(), f"multiverse-openclaw-active-{os.getuid()}"
)
DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS = 1800.0
_MAX_OPENCLAW_ACTIVE_SLOTS = _OPENCLAW_MAX_CAPACITY
# Poll backoff is exponential with jitter, not a fixed interval: there is no
# per-process worker cap, so tens or hundreds of waiters can share one
# admission directory, and a fixed 50ms poll from all of them would hammer
# the capacity-transaction lock.
_POLL_INTERVAL_MIN_SECONDS = 0.05
_POLL_INTERVAL_MAX_SECONDS = 1.0
_POLL_BACKOFF_MULTIPLIER = 2.0
_PENDING_RECONCILIATION_INTERVAL_SECONDS = 1.0
# Reconciliation is optional housekeeping for a waiter, not ownership of that
# waiter's complete admission deadline. A contender gets only this bounded
# interval to become the sole reconciler; losing it leaves durable intents
# fenced and proceeds to scan other clean slots.
_RECONCILIATION_LEADERSHIP_WAIT_SECONDS = 0.1
# A winner likewise receives a bounded maintenance pass. Reconcilers already
# honor the supplied deadline and leave unfinished durable records in place for
# a later pass.
_RECONCILIATION_WORK_SECONDS = 2.0
_RECONCILIATION_PASS_COMPLETE_ERROR_KINDS = frozenset({
    "openclaw_reconciliation_capacity_wait",
    "openclaw_cleanup_reconciliation_timeout",
    "openclaw_create_intent_reconciliation_timeout",
})


def _configured_wait_seconds(value: object | None = None) -> float:
  if value is None:
    value = os.environ.get(
        "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS",
        str(DEFAULT_STARTUP_WAIT_SECONDS),
    )
  try:
    parsed = float(value)
  except (TypeError, ValueError):
    parsed = DEFAULT_STARTUP_WAIT_SECONDS
  if not math.isfinite(parsed) or parsed <= 0:
    return DEFAULT_STARTUP_WAIT_SECONDS
  return parsed


def _configured_openclaw_capacity(value: object) -> int:
  """Bound one caller-supplied test-pin capacity to the same structural
  safety backstop the dynamic policy itself enforces (see
  openclaw_capacity.py's `MAX_CAPACITY`) -- not an operator-configurable
  ceiling. Only ever called with an explicit test-only `capacity=`
  argument, never derived from an environment variable.
  """
  try:
    parsed = int(value)
  except (TypeError, ValueError):
    parsed = _MAX_OPENCLAW_ACTIVE_SLOTS
  return max(1, min(parsed, _MAX_OPENCLAW_ACTIVE_SLOTS))


def _configured_openclaw_wait_seconds(value: object | None = None) -> float:
  if value is None:
    value = os.environ.get(
        "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS",
        str(DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS),
    )
  try:
    parsed = float(value)
  except (TypeError, ValueError):
    parsed = DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS
  if not math.isfinite(parsed) or parsed <= 0:
    return DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS
  return parsed


def admission_policy_metadata(
    *, include_openclaw: bool = True
) -> dict[str, int | float]:
  """Return the effective, non-secret host admission configuration.

  Both `startup_max_in_flight` and `openclaw_max_active` report *live*
  dynamic capacity values (see startup_capacity.py / openclaw_capacity.py)
  -- there is no static/environment-configured value for either to fall
  back to; capacity is determined entirely by observed demand, readiness,
  and classified backoff evidence, bounded only by each domain's fixed,
  non-configurable structural sanity backstop.
  """
  from multiverse.harnesses.common import startup_capacity

  startup_directory = _configured_admission_directory(
      None,
      environment_name="MULTIVERSE_HARNESS_STARTUP_ADMISSION_DIR",
      default=DEFAULT_STARTUP_ADMISSION_DIRECTORY,
  )
  _ensure_admission_directory(startup_directory)
  policy = {
      "startup_max_in_flight": startup_capacity.current_capacity(
          startup_directory
      ),
      "startup_wait_seconds": _configured_wait_seconds(),
  }
  if include_openclaw:
    from multiverse.harnesses.common import openclaw_capacity

    active_directory = openclaw_active_admission_directory()
    _ensure_admission_directory(active_directory)
    policy.update({
        "openclaw_max_active": openclaw_capacity.current_capacity(
            active_directory
        ),
        "openclaw_active_wait_seconds": _configured_openclaw_wait_seconds(),
    })
  return policy


def _ensure_admission_directory(path: str) -> Path:
  """Create and verify the private directory that carries startup slots."""
  directory = Path(path)
  try:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    metadata = directory.lstat()
    if (
        not stat.S_ISDIR(metadata.st_mode)
        or directory.is_symlink()
        or metadata.st_uid != os.getuid()
    ):
      raise OSError("startup admission directory is not an owned directory")
    # A prior process may have created the directory under a permissive umask.
    directory.chmod(0o700)
  except OSError as exc:
    raise SetupInfrastructureError(
        error_kind="harness_startup_admission_directory",
        phase="harness_setup",
        detail="could not create a private harness-startup admission directory",
    ) from exc
  return directory


def _configured_admission_directory(
    directory: str | None, *, environment_name: str, default: str
) -> str:
  configured = directory
  if configured is None:
    configured = os.environ.get(environment_name)
  if not isinstance(configured, str) or not configured.strip():
    configured = default
  return configured


def openclaw_active_admission_directory(directory: str | None = None) -> str:
  """Return the configured active-state path without treating blank as cwd."""
  return _configured_admission_directory(
      directory,
      environment_name="MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR",
      default=DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY,
  )


def _open_safe_slot(path: Path):
  """Open an owned regular lock file without following a final symlink."""
  flags = os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NONBLOCK
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  descriptor = os.open(path, flags, 0o600)
  candidate = os.fdopen(descriptor, "rb", buffering=0)
  try:
    metadata = os.fstat(candidate.fileno())
    if not stat.S_ISREG(metadata.st_mode):
      raise OSError("startup admission lock is not a regular file")
  except BaseException:
    candidate.close()
    raise
  return candidate


def _try_lock_slot(path: Path):
  """Open one safe slot and take an exclusive non-blocking flock, or
  return ``None`` when this slot is occupied.
  """
  try:
    candidate = _open_safe_slot(path)
  except OSError:
    return None
  try:
    fcntl.flock(candidate.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
  except (BlockingIOError, OSError):
    candidate.close()
    return None
  return candidate


def _transaction_lock_path(lock_directory: Path, slot_prefix: str) -> Path:
  """Serializes this module's count-and-acquire passes against each other.

  Every such pass -- admission scans and read-only counting alike -- must use
  this one file, or a count could overlap an in-progress scan and miscount a
  slot that is only being probed as a live lease.
  """
  return lock_directory / f"{slot_prefix}-transaction.lock"


def _highest_slot_lock_index(lock_directory: Path, slot_prefix: str) -> int:
  """Return the highest slot index that has a lock file, or -1 for none.

  A lease holds the flock on the lock file of its slot. A scan creates that
  file before any lease can hold it, and nothing removes it. The lock files
  therefore name every index that a live lease can occupy, independently of
  the capacity state and of the phase records that carry the high-water mark.
  An index at or above the structural slot bound belongs to no slot and is
  not counted, which keeps the scan bounded.
  """
  head = f"{slot_prefix}-"
  tail = ".lock"
  try:
    names = os.listdir(lock_directory)
  except OSError as exc:
    raise SetupInfrastructureError(
        error_kind="harness_startup_admission_directory",
        phase="harness_setup",
        detail="could not list the slot locks of a harness admission directory",
    ) from exc
  highest = -1
  for name in names:
    if not name.startswith(head) or not name.endswith(tail):
      continue
    digits = name[len(head) : -len(tail)]
    if not digits.isascii() or not digits.isdigit():
      continue
    index = int(digits)
    if index < _SLOT_INDEX_LIMIT:
      highest = max(highest, index)
  return highest


class HostAdmissionLease:
  """One idempotently releasable cross-process file-lock slot.

  `on_release`/`on_ready`/`on_startup_failure`, when given, are bound at
  construction time -- the narrow factory contract for the optional
  dynamic-capacity feedback hooks (see openclaw_capacity.py). Passing them
  here rather than mutating a lease's private attributes after construction
  keeps the wiring one-shot by design: `mark_ready()` and
  `report_startup_failure()` each fire at most once, and never after
  release, so a caller cannot double-ramp capacity or report readiness for
  a lease it no longer holds.
  """

  def __init__(
      self,
      held,
      *,
      slot_index: int,
      waited_seconds: float,
      directory: str,
      on_release: Callable[[], None] | None = None,
      on_ready: Callable[[], None] | None = None,
      on_startup_failure: Callable[[str], None] | None = None,
  ):
    self._held = held
    self.slot_index = slot_index
    self.waited_seconds = waited_seconds
    self.directory = directory
    self._on_release = on_release
    self._on_ready = on_ready
    self._on_startup_failure = on_startup_failure
    self._ready_reported = False
    self._failure_reported = False

  @property
  def released(self) -> bool:
    return self._held is None

  def mark_ready(self) -> None:
    """Report that this lease's harness stack reached real readiness.

    Only meaningful for leases that carry the optional dynamic-capacity
    feedback hooks (e.g. the OpenClaw active lease); a no-op otherwise. One
    shot: a second call, or a call after this lease has been released, does
    nothing -- it must not ramp capacity twice for one lease's lifetime.
    """
    if (
        self._on_ready is None
        or self._ready_reported
        or self._failure_reported
        or self._held is None
    ):
      return
    self._ready_reported = True
    self._on_ready()

  def report_startup_failure(self, error_kind: str) -> None:
    """Report a classified startup/readiness failure for this lease.

    Only meaningful for leases that carry the optional dynamic-capacity
    feedback hooks; a no-op otherwise. One shot, matching `mark_ready()`.
    """
    if (
        self._on_startup_failure is None
        or self._failure_reported
        or self._ready_reported
        or self._held is None
    ):
      return
    self._failure_reported = True
    self._on_startup_failure(error_kind)

  def release(self) -> None:
    held = self._held
    if held is None:
      return
    self._held = None
    on_release = self._on_release
    self._on_release = None
    # Run the release callback (clears this lease's phase record) *before*
    # unlocking the flock, not after: unlocking first would let a waiting
    # process acquire this same slot index and publish its own phase record
    # before this callback runs, and a callback that fires afterward could
    # then delete the new holder's record instead of this lease's own
    # (openclaw_capacity.py's token check also guards against this, but
    # ordering removes the race window entirely rather than relying solely
    # on detecting it after the fact).
    try:
      if on_release is not None:
        on_release()
    finally:
      try:
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
      finally:
        held.close()

  def __del__(self):
    # CPython normally releases the descriptor when the object becomes
    # unreachable; make that behavior explicit for callers that fail before
    # transferring the lease into normal harness teardown.
    try:
      self.release()
    except Exception:
      pass


def _acquire_admission_lease(
    *,
    directory: str,
    capacity: int | None = None,
    wait_seconds: float,
    slot_prefix: str,
    timeout_error_kind: str,
    timeout_detail: str,
    pending_create_directory: str | None = None,
    pending_create_reconciler: Callable[[float], None] | None = None,
    live_capacity: Callable[[], int] | None = None,
    live_high_water: Callable[[], int] | None = None,
    on_slot_acquired: Callable[[int], None] | None = None,
    on_slot_scanned_free: Callable[[int], None] | None = None,
    on_release: Callable[[], None] | None = None,
    on_ready: Callable[[], None] | None = None,
    on_startup_failure: Callable[[str], None] | None = None,
    consume_late_demand_credit: Callable[[int], bool] | None = None,
    dynamic_slot_limit: int | None = None,
    cancel_event=None,
) -> HostAdmissionLease:
  """Acquire one numbered slot under `capacity` (or a live capacity source).

  Exactly one capacity source is authoritative, never both: pass a fixed
  `capacity` int with `live_capacity=None` for a static slot pool (e.g. the
  generic harness-startup gate), or pass `live_capacity` (with `capacity`
  left `None`) for a source whose value can change between iterations (e.g.
  OpenClaw's dynamic active-lease capacity). Whenever `live_capacity` is
  given it is re-read every iteration instead of the `capacity` argument,
  which is then never consulted -- passing both is a caller error, not a
  silently-ignored one. This prevents an explicit capacity from being
  discarded in favor of a different source.
  `live_capacity` also makes admission account for every currently-live slot
  up to the highest index ever used -- not just `range(capacity)` -- so a
  capacity reduction while higher-index leases are still held never
  overcommits (a capacity-100-then-50 shrink with leases still held at
  indices 50-99 must not admit 50 more at indices 0-49 on top of them).
  That highest index is the larger of `live_high_water()` and the highest
  existing slot lock file, so a held slot flock is counted even when the
  records behind the high-water mark are absent.
  `on_slot_acquired(index)`, when given, runs once a lease
  is actually granted, before returning. `on_slot_scanned_free(index)`, when
  given, runs for every index found free during a scan (whether or not it
  becomes the granted lease), so a caller can reconcile a dead holder's
  abandoned state at that index -- because this can itself change live
  capacity mid-scan (a reconciled abandonment is a backoff signal), capacity
  is re-read once more after scanning and before the final admission
  decision, not only at the top of the loop. `on_release`/`on_ready`/
  `on_startup_failure`, when given, are forwarded straight into the granted
  lease's constructor (see HostAdmissionLease). `consume_late_demand_credit`,
  when given, is called with this scan's observed live-slot count whenever a
  full iteration finds no free candidate to admit *and* this iteration's
  scan was authoritative (it actually held the capacity-transaction lock and
  counted live slots itself, not a synthetic placeholder left by losing that
  lock to a concurrent scanner) and that count shows saturation -- the only
  way capacity can grow for a waiter whose demand arrived after the
  readiness event that would have justified it (see openclaw_capacity.py's
  `consume_ready_credit` and module docstring). Mere contention for the
  transaction lock is not evidence of saturation and must never consume a
  credit. A successful consumption retries immediately instead of sleeping,
  since capacity just grew. `dynamic_slot_limit`, when supplied, rejects a
  buggy live-capacity source before it can scan or create an unbounded slot
  range.
  """
  if live_capacity is None and capacity is None:
    raise ValueError(
        "_acquire_admission_lease requires either capacity or live_capacity"
    )
  if live_capacity is not None and capacity is not None:
    raise ValueError(
        "_acquire_admission_lease takes capacity or live_capacity, not both"
        " -- live_capacity would silently win and the capacity argument"
        " would never be read"
    )
  if dynamic_slot_limit is not None and (
      not isinstance(dynamic_slot_limit, int)
      or isinstance(dynamic_slot_limit, bool)
      or dynamic_slot_limit < 1
  ):
    raise ValueError("dynamic slot limit must be a positive integer")

  def effective_capacity_now() -> int:
    effective = live_capacity() if live_capacity is not None else capacity
    if dynamic_slot_limit is not None and (
        not isinstance(effective, int)
        or isinstance(effective, bool)
        or not 1 <= effective <= dynamic_slot_limit
    ):
      raise SetupInfrastructureError(
          error_kind="openclaw_active_capacity_invalid",
          phase="harness_setup",
          detail="dynamic OpenClaw capacity exceeds its slot bound",
      )
    return effective

  def slot_resources_block_admission(
      index: int,
      *,
      port_snapshot: Callable[[], frozenset[int]],
  ) -> bool:
    if pending_create_directory is None:
      return False
    from multiverse.harnesses.common.docker_cleanup_quarantine import pending_cleanup_path
    from multiverse.harnesses.common.docker_create_intent import pending_create_path

    if os.path.lexists(pending_create_path(pending_create_directory, index)):
      return True
    if os.path.lexists(pending_cleanup_path(pending_create_directory, index)):
      return True
    return index in port_snapshot()

  lock_directory = _ensure_admission_directory(directory)
  started = time.monotonic()
  deadline = started + wait_seconds
  next_reconciliation = started
  poll_interval = _POLL_INTERVAL_MIN_SECONDS
  while True:
    if cancel_event is not None and cancel_event.is_set():
      raise InterruptedError("harness resource admission cancelled")
    now = time.monotonic()
    remaining = deadline - now
    if remaining <= 0:
      raise TransientInfrastructureError(
          error_kind=timeout_error_kind,
          phase="harness_setup",
          detail=timeout_detail,
      )
    if pending_create_reconciler is not None and now >= next_reconciliation:
      pending_create_reconciler(remaining)
      if cancel_event is not None and cancel_event.is_set():
        raise InterruptedError("harness resource admission cancelled")
      next_reconciliation = (
          time.monotonic() + _PENDING_RECONCILIATION_INTERVAL_SECONDS
      )
      if time.monotonic() >= deadline:
        raise TransientInfrastructureError(
            error_kind=timeout_error_kind,
            phase="harness_setup",
            detail=timeout_detail,
        )
    effective_capacity = effective_capacity_now()
    needs_transaction = live_high_water is not None
    authoritative_scan = False
    observed_saturation = False
    capacity_guard = None
    free_candidates: list[tuple[int, object]] = []
    # Memoized for this scan pass only: one durable port-guard inventory
    # covers every candidate slot below, instead of repeating the whole
    # inventory (and the allocator-lock acquisition it requires) per
    # candidate. Must not survive into the next iteration -- guard state can
    # change between passes.
    port_snapshot: frozenset[int] | None = None

    def get_port_snapshot() -> frozenset[int]:
      nonlocal port_snapshot
      if port_snapshot is None:
        from multiverse.harnesses.common.ports import port_block_cleanup_guard_snapshot

        port_snapshot = port_block_cleanup_guard_snapshot(
            deadline=deadline, cancel_event=cancel_event
        )
      return port_snapshot

    try:
      if needs_transaction:
        # Count-and-acquire must be one transaction, otherwise two processes
        # can both observe capacity and take different free slots while also
        # double-counting occupancy above the capacity. This flock is bounded
        # by the same outer deadline because acquisition is always
        # non-blocking and retried by this loop. Not needed when there is no
        # high-water range to account for: each slot's own flock is already
        # the atomic admission signal for a plain `range(capacity)` scan.
        capacity_guard = _try_lock_slot(
            _transaction_lock_path(lock_directory, slot_prefix)
        )
        if capacity_guard is None:
          # Let the common bounded poll below sleep before retrying; do not
          # busy-spin on another process's count-and-acquire transaction.
          live_count = effective_capacity
          accounting_range = ()
        else:
          authoritative_scan = True
          live_count = 0
          # The recorded high-water mark lives in the capacity state and the
          # phase records. The slot lock files bound the live leases without
          # either, so a held flock above the capacity is counted even when
          # those records are absent. The listing runs inside this
          # transaction: a scan grants a lease only while it holds this lock,
          # after it has created the lock file of that lease.
          accounting_range = range(
              max(
                  effective_capacity,
                  live_high_water() + 1,
                  _highest_slot_lock_index(lock_directory, slot_prefix) + 1,
              )
          )
      else:
        authoritative_scan = True
        live_count = 0
        accounting_range = range(effective_capacity)
      for index in accounting_range:
        slot_path = lock_directory / f"{slot_prefix}-{index:02d}.lock"
        held = _try_lock_slot(slot_path)
        if held is None:
          live_count += 1
          continue
        if on_slot_scanned_free is not None:
          try:
            on_slot_scanned_free(index)
          except BaseException:
            # `held` has not yet been transferred to free_candidates, so the
            # outer finally cannot release it. Unwind it synchronously even
            # when the callback exception (and therefore this frame) is kept
            # alive by a traceback owner.
            try:
              fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            finally:
              held.close()
            raise
        if index < effective_capacity:
          free_candidates.append((index, held))
        else:
          # Free but above the capacity snapshotted before this scan: a
          # high-water index, not eligible for new admission under that
          # snapshot. Release immediately -- it was only probed to count
          # toward live_count and to run reconciliation above. (If capacity
          # has since risen, the next loop iteration's fresh snapshot will
          # consider it.)
          fcntl.flock(held.fileno(), fcntl.LOCK_UN)
          held.close()
      if live_capacity is not None:
        # on_slot_scanned_free above can itself change persisted capacity
        # (an abandoned-startup reconciliation is real backoff evidence).
        # Re-read before the final admission decision: deciding against the
        # capacity snapshotted before the scan started could admit against
        # a value that no longer applies.
        effective_capacity = effective_capacity_now()
        still_eligible: list[tuple[int, object]] = []
        for index, held in free_candidates:
          if index < effective_capacity:
            still_eligible.append((index, held))
          else:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            held.close()
        free_candidates = still_eligible
      if live_count >= effective_capacity:
        for _index, held in free_candidates:
          try:
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
          finally:
            held.close()
        free_candidates.clear()
      observed_saturation = (
          authoritative_scan and live_count >= effective_capacity
      )

      prechecked_resource_slots: set[int] = set()
      if (
          pending_create_directory is not None
          and capacity_guard is not None
          and free_candidates
      ):
        # Classify the whole free set under the capacity transaction, while
        # every descriptor is still tracked in `free_candidates`: a failed
        # resource inspection then releases each candidate through `finally`.
        for position in range(len(free_candidates) - 1, -1, -1):
          candidate_index, _candidate = free_candidates[position]
          prechecked_resource_slots.add(candidate_index)
          if slot_resources_block_admission(
              candidate_index, port_snapshot=get_port_snapshot
          ):
            _index, quarantined = free_candidates.pop(position)
            fcntl.flock(quarantined.fileno(), fcntl.LOCK_UN)
            quarantined.close()

      while free_candidates:
        index, held = free_candidates.pop(0)
        # Cancellation can race the successful non-blocking flock. Recheck
        # only after the descriptor is ours and synchronously unwind it.
        if cancel_event is not None and cancel_event.is_set():
          fcntl.flock(held.fileno(), fcntl.LOCK_UN)
          held.close()
          raise InterruptedError("harness resource admission cancelled")
        if (
            pending_create_directory is not None
            and index not in prechecked_resource_slots
        ):
          # Check only after acquiring the active flock. The previous owner can
          # publish an intent immediately before releasing that flock; checking
          # first would let a waiter observe absence, then acquire a quarantined
          # slot. The lock makes this check and admission one ordered handoff.
          if slot_resources_block_admission(
              index, port_snapshot=get_port_snapshot
          ):
            fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            held.close()
            continue
        if cancel_event is not None and cancel_event.is_set():
          fcntl.flock(held.fileno(), fcntl.LOCK_UN)
          held.close()
          raise InterruptedError("harness resource admission cancelled")
        if time.monotonic() >= deadline:
          fcntl.flock(held.fileno(), fcntl.LOCK_UN)
          held.close()
          raise TransientInfrastructureError(
              error_kind=timeout_error_kind,
              phase="harness_setup",
              detail=timeout_detail,
          )
        if on_slot_acquired is not None:
          try:
            on_slot_acquired(index)
          except BaseException:
            # This candidate was popped from free_candidates but has not yet
            # been transferred into a HostAdmissionLease. Keep descriptor
            # ownership explicit across the callback boundary so any callback
            # failure immediately makes the slot available again.
            try:
              fcntl.flock(held.fileno(), fcntl.LOCK_UN)
            finally:
              held.close()
            raise
        return HostAdmissionLease(
            held,
            slot_index=index,
            waited_seconds=max(0.0, time.monotonic() - started),
            directory=str(lock_directory),
            on_release=on_release,
            on_ready=on_ready,
            on_startup_failure=on_startup_failure,
        )
    finally:
      for _index, held in free_candidates:
        try:
          fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        finally:
          held.close()
      if capacity_guard is not None:
        try:
          fcntl.flock(capacity_guard.fileno(), fcntl.LOCK_UN)
        finally:
          capacity_guard.close()
    # Reaching here means no candidate was admitted this iteration. This is
    # the only place a waiter whose demand arrived after the readiness event
    # that would have justified it can still grow capacity (see
    # consume_late_demand_credit's docstring above).
    if (
        observed_saturation
        and consume_late_demand_credit is not None
        and consume_late_demand_credit(live_count)
    ):
      continue
    remaining = deadline - time.monotonic()
    if remaining <= 0:
      raise TransientInfrastructureError(
          error_kind=timeout_error_kind,
          phase="harness_setup",
          detail=timeout_detail,
      )
    # Full jitter: sleep a random fraction of the current backoff ceiling,
    # then grow the ceiling for next time. Avoids every waiter retrying in
    # lockstep (thundering herd on the capacity-transaction lock) while
    # still bounding worst-case latency once a slot frees up.
    sleep_seconds = min(random.uniform(0, poll_interval), remaining)
    if cancel_event is not None:
      cancel_event.wait(sleep_seconds)
    else:
      time.sleep(sleep_seconds)
    poll_interval = min(
        poll_interval * _POLL_BACKOFF_MULTIPLIER, _POLL_INTERVAL_MAX_SECONDS
    )


@contextmanager
def harness_startup_admission(
    *,
    directory: str | None = None,
    capacity: int | None = None,
    wait_seconds: float | None = None,
    cancel_event=None,
) -> Iterator[None]:
  """Hold one host-wide slot while an external harness stack starts.

  Capacity is dynamic by default: it starts conservative and adapts to
  observed startup evidence (see startup_capacity.py). Passing an explicit
  `capacity` pins it to that exact static value instead -- a test-only
  hook for deterministic admission behavior, with zero adaptive-policy
  side effects (no waiter/phase markers, no success/backoff evaluation, no
  state mutation at all): production never does this.
  ``MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS`` bounds acquisition time;
  invalid values fall back to a conservative default.
  """
  timeout = _configured_wait_seconds(wait_seconds)
  admission_directory = _configured_admission_directory(
      directory,
      environment_name="MULTIVERSE_HARNESS_STARTUP_ADMISSION_DIR",
      default=DEFAULT_STARTUP_ADMISSION_DIRECTORY,
  )
  _ensure_admission_directory(admission_directory)

  if capacity is not None:
    # Static test hook: plain fixed-capacity admission, structurally
    # identical to openclaw_reconciliation_admission's fixed-capacity
    # pattern. No live_capacity, no on_slot_acquired/on_ready/
    # on_startup_failure/on_release hooks are passed at all, so nothing in
    # startup_capacity.py is ever read or mutated by this branch.
    lease = _acquire_admission_lease(
        directory=admission_directory,
        capacity=capacity,
        wait_seconds=timeout,
        slot_prefix=_STARTUP_SLOT_PREFIX,
        timeout_error_kind="harness_startup_capacity_wait",
        timeout_detail="timed out waiting for a host-wide harness-startup slot",
        cancel_event=cancel_event,
    )
    if cancel_event is not None and cancel_event.is_set():
      lease.release()
      raise InterruptedError("harness resource admission cancelled")
    try:
      yield
    finally:
      lease.release()
    return

  from multiverse.harnesses.common import startup_capacity

  def live_capacity() -> int:
    return startup_capacity.current_capacity(admission_directory)

  # Populated by on_slot_acquired() once a lease is actually granted, then
  # read by on_ready/on_startup_failure/on_release below. All of these run
  # within one harness_startup_admission() call, in this order, so this
  # plain variable (not a class attribute mutated post-construction) is
  # enough -- no lease exists yet when on_slot_acquired runs. Mirrors
  # acquire_openclaw_active_lease's identical pattern.
  granted = {"index": None, "token": None, "epoch": None}

  def on_slot_acquired(index: int) -> None:
    token = secrets.token_hex(8)
    epoch = startup_capacity.current_congestion_epoch(admission_directory)
    granted["index"] = index
    granted["token"] = token
    granted["epoch"] = epoch
    startup_capacity.record_slot_used(admission_directory, index)
    startup_capacity.record_phase_starting(
        admission_directory,
        slot_index=index,
        pid=str(os.getpid()),
        starttime=startup_capacity.own_process_starttime(),
        token=token,
        congestion_epoch=epoch,
    )

  def on_slot_scanned_free(index: int) -> None:
    # Unlike OpenClaw's equivalent, a dead startup holder is never backoff
    # evidence for this domain -- see startup_capacity.reconcile_abandoned_phase.
    startup_capacity.reconcile_abandoned_phase(
        admission_directory, slot_index=index
    )

  def on_ready() -> None:
    # Demand is measured fresh here, not carried from acquisition time:
    # this can run well after the lease was granted (once the startup body
    # finishes), and must reflect current waiters/holders, not a stale
    # snapshot. Deliberately not derived from the high-water mark, which
    # is itself bounded by whatever capacity already allows -- see
    # startup_capacity.py's module docstring.
    #
    # The live-slot count, waiter count, and success decision run as one
    # atomic transaction under the capacity-transaction lock (outer),
    # nested with startup_capacity's own state lock (inner) -- not as three
    # separate critical sections -- so a concurrent admission or release
    # cannot interleave between gathering this evidence and acting on it.
    with _capacity_transaction_lock(
        Path(admission_directory), _STARTUP_SLOT_PREFIX
    ):
      live_leases = _count_live_slots_locked(
          Path(admission_directory),
          _STARTUP_SLOT_PREFIX,
          max(
              live_capacity(),
              startup_capacity.high_water_slot_index(admission_directory) + 1,
          ),
      )
      waiting = startup_capacity.current_waiting_count(admission_directory)
      startup_capacity.record_success(
          admission_directory, live_startup_leases=live_leases, waiting=waiting
      )

  def on_startup_failure(_error_kind: str) -> None:
    # _error_kind is already-classified evidence by the time this fires
    # (see the except-block below); record_backoff only needs the epoch
    # this lease was admitted under, for failure-storm coalescing. Held
    # under the same capacity-transaction lock `on_slot_acquired` runs
    # under (via _acquire_admission_lease's own capacity_guard) so a
    # concurrent admission's epoch capture can never interleave with this
    # backoff's epoch comparison-and-increment.
    with _capacity_transaction_lock(
        Path(admission_directory), _STARTUP_SLOT_PREFIX
    ):
      startup_capacity.record_backoff(
          admission_directory, admitted_epoch=granted["epoch"]
      )

  def on_release() -> None:
    index, token = granted["index"], granted["token"]
    if index is None:
      return
    startup_capacity.clear_phase(
        admission_directory, slot_index=index, token=token
    )

  waiter_id = startup_capacity.register_waiter(admission_directory)
  try:
    lease = _acquire_admission_lease(
        directory=admission_directory,
        wait_seconds=timeout,
        slot_prefix=_STARTUP_SLOT_PREFIX,
        timeout_error_kind="harness_startup_capacity_wait",
        timeout_detail="timed out waiting for a host-wide harness-startup slot",
        live_capacity=live_capacity,
        live_high_water=lambda: startup_capacity.high_water_slot_index(
            admission_directory
        ),
        on_slot_acquired=on_slot_acquired,
        on_slot_scanned_free=on_slot_scanned_free,
        on_release=on_release,
        on_ready=on_ready,
        on_startup_failure=on_startup_failure,
        cancel_event=cancel_event,
    )
  finally:
    startup_capacity.unregister_waiter(admission_directory, waiter_id)

  if cancel_event is not None and cancel_event.is_set():
    lease.release()
    raise InterruptedError("harness resource admission cancelled")
  try:
    yield
  except BaseException as error:
    error_kind = startup_capacity.classify_backoff_evidence(error)
    if error_kind is not None:
      lease.report_startup_failure(error_kind)
    raise
  else:
    lease.mark_ready()
  finally:
    lease.release()


_STARTUP_SLOT_PREFIX = "startup-slot"
_ACTIVE_SLOT_PREFIX = "active-slot"


@contextmanager
def _capacity_transaction_lock(
    lock_directory: Path, slot_prefix: str
) -> Iterator[None]:
  """Hold the same capacity-transaction lock `_acquire_admission_lease`
  takes for its own count-and-acquire pass (blocking here, unlike the
  non-blocking attempt admission makes).

  Lets a caller run a whole evidence-gathering-plus-decision sequence (e.g.
  counting live slots, reading waiter count, and recording a success/backoff
  policy decision) as one atomic transaction against this same lock, instead
  of taking and releasing it once per sub-step -- which would let a
  concurrent admission or release interleave between those sub-steps and
  invalidate the evidence the decision is based on. The documented lock
  order everywhere both locks are needed is this transaction lock first,
  then each domain's own state-file lock (e.g. startup_capacity's
  `_locked_state_file`) nested inside -- never the reverse.
  """
  lock_path = _transaction_lock_path(lock_directory, slot_prefix)
  lock_file = _open_safe_slot(lock_path)
  try:
    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
  finally:
    lock_file.close()


def _count_live_slots_locked(
    lock_directory: Path, slot_prefix: str, upper_bound: int
) -> int:
  """Count currently-held slots in `range(upper_bound)`, assuming the
  caller already holds `_capacity_transaction_lock` for this same
  `(lock_directory, slot_prefix)`.

  Probes each slot with a non-blocking exclusive flock attempt; a slot
  found free is released immediately since this is read-only counting, not
  admission.
  """
  count = 0
  for index in range(upper_bound):
    held = _try_lock_slot(lock_directory / f"{slot_prefix}-{index:02d}.lock")
    if held is None:
      count += 1
    else:
      fcntl.flock(held.fileno(), fcntl.LOCK_UN)
      held.close()
  return count


def _count_live_slots(
    lock_directory: Path, slot_prefix: str, upper_bound: int
) -> int:
  """Count currently-held slots, taking `_capacity_transaction_lock` for
  the duration so this snapshot can never overlap with an in-progress scan
  in `_acquire_admission_lease` -- otherwise a slot another acquirer is only
  probing to evaluate (not yet granted, released in that scan's `finally`)
  would be miscounted here as a genuine live lease.

  A thin, self-contained wrapper for callers that only need this one count
  and no other evidence gathered atomically alongside it; callers that need
  more should take `_capacity_transaction_lock` themselves and call
  `_count_live_slots_locked` (or `_count_live_and_ready_slots_locked`)
  inside it instead of nesting through here.
  """
  with _capacity_transaction_lock(lock_directory, slot_prefix):
    return _count_live_slots_locked(lock_directory, slot_prefix, upper_bound)


def _count_live_and_ready_slots_locked(
    lock_directory: Path, slot_prefix: str, upper_bound: int
) -> tuple[int, int]:
  """Count live slots and their token-valid ready subset in
  `range(upper_bound)`, assuming the caller already holds
  `_capacity_transaction_lock` for this same `(lock_directory, slot_prefix)`.

  Probes each slot with a non-blocking exclusive flock attempt; a slot
  found free is released immediately since this is read-only counting, not
  admission.
  """
  from multiverse.harnesses.common import openclaw_capacity

  live_count = 0
  ready_count = 0
  for index in range(upper_bound):
    slot_path = lock_directory / f"{slot_prefix}-{index:02d}.lock"
    held = _try_lock_slot(slot_path)
    if held is None:
      live_count += 1
      if openclaw_capacity.phase_is_live_and_ready(
          str(lock_directory), slot_prefix=slot_prefix, slot_index=index
      ):
        ready_count += 1
    else:
      fcntl.flock(held.fileno(), fcntl.LOCK_UN)
      held.close()
  return live_count, ready_count


def _count_live_and_ready_slots(
    lock_directory: Path, slot_prefix: str, upper_bound: int
) -> tuple[int, int]:
  """Count live slots and their token-valid ready subset, taking
  `_capacity_transaction_lock` for the duration -- see `_count_live_slots`'s
  identical rationale. A thin, self-contained wrapper; callers that need
  more evidence gathered atomically alongside this should take
  `_capacity_transaction_lock` themselves and call
  `_count_live_and_ready_slots_locked` inside it instead of nesting through
  here.
  """
  with _capacity_transaction_lock(lock_directory, slot_prefix):
    return _count_live_and_ready_slots_locked(
        lock_directory, slot_prefix, upper_bound
    )


def acquire_openclaw_active_lease(
    *,
    directory: str | None = None,
    capacity: int | None = None,
    wait_seconds: float | None = None,
    cancel_event=None,
) -> HostAdmissionLease:
  """Acquire one slot for the complete lifetime of an OpenClaw stack.

  Capacity is dynamic by default: it starts conservative and adapts to
  observed OpenClaw startup evidence (see openclaw_capacity.py). Passing an
  explicit `capacity` pins it to the corresponding bounded static value
  instead -- used by tests that need deterministic admission behavior.
  """
  from multiverse.harnesses.common import openclaw_capacity
  from multiverse.harnesses.common.docker_cleanup_quarantine import reconcile_cleanup_quarantines
  from multiverse.harnesses.common.docker_create_intent import reconcile_pending_create_intents

  timeout = _configured_openclaw_wait_seconds(wait_seconds)
  active_directory = openclaw_active_admission_directory(directory)
  intent_directory = str(_ensure_admission_directory(active_directory))
  static_capacity = (
      _configured_openclaw_capacity(capacity) if capacity is not None else None
  )

  def live_capacity() -> int:
    if static_capacity is not None:
      return static_capacity
    return openclaw_capacity.current_capacity(active_directory)

  # A dead runner can release its flock while Docker still owns an in-flight
  # create request. Reconcile durable per-slot intents first, then make any
  # still-ambiguous slots ineligible rather than reusing them optimistically.
  def reconcile_pending(remaining_seconds: float) -> None:
    caller_deadline = time.monotonic() + remaining_seconds
    leadership_wait = min(
        remaining_seconds, _RECONCILIATION_LEADERSHIP_WAIT_SECONDS
    )
    if leadership_wait <= 0:
      return
    current = live_capacity()
    try:
      with openclaw_reconciliation_admission(
          directory=active_directory,
          wait_seconds=leadership_wait,
          cancel_event=cancel_event,
      ):
        work_seconds = min(
            max(0.0, caller_deadline - time.monotonic()),
            _RECONCILIATION_WORK_SECONDS,
        )
        if work_seconds <= 0:
          return
        reconciliation_deadline = time.monotonic() + work_seconds
        reconcile_cleanup_quarantines(
            intent_directory,
            current,
            deadline=reconciliation_deadline,
        )
        reconcile_pending_create_intents(
            intent_directory,
            current,
            deadline=reconciliation_deadline,
        )
    except TransientInfrastructureError as error:
      if error.error_kind not in _RECONCILIATION_PASS_COMPLETE_ERROR_KINDS:
        raise
      # Either another process owns maintenance or this bounded pass exhausted
      # its own budget. Durable create/cleanup records still fence their exact
      # slots in the admission scan below, while unrelated clean slots remain
      # usable and a later pass can resume housekeeping.
      return

  def on_slot_scanned_free(index: int) -> None:
    # Reconciliation applies any abandoned-startup backoff durably before it
    # retires the phase record; there must not be a second, non-atomic policy
    # update here.
    openclaw_capacity.reconcile_abandoned_phase(
        active_directory, slot_prefix=_ACTIVE_SLOT_PREFIX, slot_index=index
    )

  # Populated by on_slot_acquired() once a lease is actually granted, then
  # read by on_ready/on_release below. All three run within one
  # acquire_openclaw_active_lease() call, in this order, so this plain
  # variable (not a class attribute mutated post-construction) is enough --
  # no lease exists yet when on_slot_acquired runs.
  granted = {
      "index": None,
      "token": None,
      # A classified failure whose policy-state write is unsuccessful must
      # leave its STARTING phase behind.  Releasing the flock then lets the
      # next authoritative free-slot scan apply the same evidence exactly
      # once.  Clearing the phase during release would make that backoff
      # permanently unrecoverable.
      "defer_phase_reconciliation": False,
  }

  def on_slot_acquired(index: int) -> None:
    token = secrets.token_hex(8)
    granted["index"] = index
    granted["token"] = token
    # record_phase_starting() folds in the high-water mark update and the
    # congestion-epoch capture (see its docstring) -- no separate
    # record_slot_used() call.
    openclaw_capacity.record_phase_starting(
        active_directory,
        slot_prefix=_ACTIVE_SLOT_PREFIX,
        slot_index=index,
        pid=str(os.getpid()),
        starttime=openclaw_capacity.own_process_starttime(),
        token=token,
    )

  def on_ready() -> None:
    index, token = granted["index"], granted["token"]
    openclaw_capacity.record_phase_ready(
        active_directory,
        slot_prefix=_ACTIVE_SLOT_PREFIX,
        slot_index=index,
        token=token,
    )
    # Demand is measured fresh here, not carried from acquisition time: this
    # can run long after the lease was granted (once the harness stack
    # finishes starting), and must reflect current waiters/holders, not a
    # stale snapshot. It is deliberately NOT derived from the high-water
    # mark, which is itself bounded by whatever capacity already allows --
    # see openclaw_capacity.py's module docstring.
    live_leases, ready_leases = _count_live_and_ready_slots(
        Path(active_directory),
        _ACTIVE_SLOT_PREFIX,
        max(
            live_capacity(),
            openclaw_capacity.high_water_slot_index(active_directory) + 1,
        ),
    )
    waiting = openclaw_capacity.current_waiting_count(active_directory)
    openclaw_capacity.record_ready(
        active_directory,
        live_leases=live_leases,
        ready_leases=ready_leases,
        waiting=waiting,
    )

  def on_startup_failure(error_kind: str) -> None:
    if error_kind not in openclaw_capacity.BACKOFF_ERROR_KINDS:
      return
    index, token = granted["index"], granted["token"]
    try:
      openclaw_capacity.record_phase_startup_failure(
          active_directory,
          slot_prefix=_ACTIVE_SLOT_PREFIX,
          slot_index=index,
          token=token,
          error_kind=error_kind,
      )
    except BaseException:
      # The state write may have failed before or after becoming durable. In
      # either case the phase is the recovery record: reconciliation either
      # applies the missing backoff or observes its slot/token journal entry
      # and avoids applying it twice.
      granted["defer_phase_reconciliation"] = True
      raise

  def consume_late_demand_credit(live_leases: int) -> bool:
    # The admission scan's live count proves saturation, but a credit may be
    # consumed only if every one of those holders has token-valid `ready`
    # evidence. Recount under the same transaction lock protocol rather than
    # treating a starting flock as positive evidence.
    verified_live, verified_ready = _count_live_and_ready_slots(
        Path(active_directory),
        _ACTIVE_SLOT_PREFIX,
        max(
            live_capacity(),
            openclaw_capacity.high_water_slot_index(active_directory) + 1,
        ),
    )
    return (
        openclaw_capacity.consume_ready_credit(
            active_directory,
            live_leases=min(live_leases, verified_live),
            ready_leases=verified_ready,
        )
        is not None
    )

  def on_release() -> None:
    index, token = granted["index"], granted["token"]
    if index is None:
      return
    if granted["defer_phase_reconciliation"]:
      return
    openclaw_capacity.clear_phase(
        active_directory,
        slot_prefix=_ACTIVE_SLOT_PREFIX,
        slot_index=index,
        token=token,
    )

  waiter_id = openclaw_capacity.register_waiter(active_directory)
  try:
    return _acquire_admission_lease(
        directory=active_directory,
        # capacity is deliberately not passed here: live_capacity (below) is
        # always supplied for this lease, including when a test pins an
        # explicit `capacity` argument to this function -- that pinned value
        # flows through the `static_capacity` closure inside live_capacity(),
        # not through this argument. Passing capacity and live_capacity
        # together is a caller error in _acquire_admission_lease.
        wait_seconds=timeout,
        slot_prefix=_ACTIVE_SLOT_PREFIX,
        timeout_error_kind="openclaw_active_capacity_wait",
        timeout_detail="timed out waiting for a host-wide active OpenClaw slot",
        pending_create_directory=intent_directory,
        pending_create_reconciler=reconcile_pending,
        live_capacity=live_capacity,
        live_high_water=lambda: openclaw_capacity.high_water_slot_index(
            active_directory
        ),
        on_slot_acquired=on_slot_acquired,
        on_slot_scanned_free=on_slot_scanned_free,
        on_release=on_release,
        on_ready=on_ready,
        on_startup_failure=on_startup_failure,
        # Only meaningful for the dynamic policy; a pinned bounded
        # static_capacity (test-only) must stay fixed.
        consume_late_demand_credit=(
            consume_late_demand_credit if static_capacity is None else None
        ),
        # Explicit `capacity` is a bounded deterministic unit-test hook, not a
        # production scheduler mode. The structural guard applies to both
        # modes.
        dynamic_slot_limit=_MAX_OPENCLAW_ACTIVE_SLOTS,
        cancel_event=cancel_event,
    )
  finally:
    openclaw_capacity.unregister_waiter(active_directory, waiter_id)


@contextmanager
def openclaw_reconciliation_admission(
    *,
    directory: str | None = None,
    wait_seconds: float | None = None,
    cancel_event=None,
) -> Iterator[None]:
  """Serialize dead-owner reconciliation after an active slot is acquired.

  A process death releases its active-slot flock before Docker necessarily
  removes the process's labeled resources. Every replacement holder passes
  through this one-slot handoff lock before creating anything, so concurrent
  waiters cannot race while reclaiming the same orphan objects.
  """
  timeout = _configured_openclaw_wait_seconds(wait_seconds)
  lease = _acquire_admission_lease(
      directory=openclaw_active_admission_directory(directory),
      capacity=1,
      wait_seconds=timeout,
      slot_prefix="reconcile-slot",
      timeout_error_kind="openclaw_reconciliation_capacity_wait",
      timeout_detail="timed out waiting to reconcile dead OpenClaw owners",
      cancel_event=cancel_event,
  )
  try:
    yield
  finally:
    lease.release()


__all__ = [
    "acquire_openclaw_active_lease",
    "admission_policy_metadata",
    "DEFAULT_OPENCLAW_ACTIVE_ADMISSION_DIRECTORY",
    "DEFAULT_OPENCLAW_ACTIVE_WAIT_SECONDS",
    "DEFAULT_STARTUP_ADMISSION_DIRECTORY",
    "DEFAULT_STARTUP_WAIT_SECONDS",
    "HostAdmissionLease",
    "harness_startup_admission",
    "openclaw_active_admission_directory",
    "openclaw_reconciliation_admission",
]
