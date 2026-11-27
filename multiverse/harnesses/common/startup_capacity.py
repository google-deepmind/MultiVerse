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

"""Dynamic, host-wide capacity tracking for the generic harness-startup gate.

Every external harness (opencode, hermes, openhands, llm, and OpenClaw's own
brief startup phase before it acquires its separate full-lifetime active
lease -- see openclaw_capacity.py) passes through one shared, host-wide
startup admission gate. This module owns that gate's capacity *policy*:
bootstrap, demand-gated growth, epoch-coalesced backoff, growth cooldown,
and stale-state reset. It owns nothing about Docker itself or about any
specific harness's startup mechanics.

This is a deliberately independent implementation from openclaw_capacity.py,
not a shared abstraction: the two domains have materially different evidence
and lifetime semantics (a startup lease is held only for the brief,
risky container-creation window and ends at readiness; OpenClaw's active
lease is held for a whole container stack's lifetime, and its dead-holder
reconciliation treats an abandoned pre-readiness holder as negative evidence,
which this domain deliberately does not -- see `reconcile_abandoned_phase`
below). The two implementations stay separate while their shapes differ; a
shared abstraction is warranted only if a genuinely identical shape emerges.

Policy summary:

- Bootstrap capacity: 8 (a static capacity of 4 is operationally too low;
  8 still limits an unproven Docker daemon while letting a real burst of
  demand ramp quickly from actual completions).
- Positive evidence: a startup completed successfully (not merely acquired
  -- winning the lease race proves nothing about whether Docker could
  actually finish the startup body), reported before its lease releases,
  *and* a fresh authoritative snapshot at that moment proves both
  `live_startup_leases >= capacity` (every slot is genuinely busy, not
  idle slack) and `live_waiters > 0` (someone is actually queued behind
  it). A success with no queued waiter, or one where capacity was not
  saturated, does not grow capacity. There is no OpenClaw-style "ready
  credit": a startup lease is released immediately once it ends, so any
  demand that arrives moments later can simply use that freed slot and
  supply its own evidence -- there is no gap to bridge.
- Negative evidence: only trusted, classified Docker mutation-contention
  (see `classify_backoff_evidence`) halves capacity -- not admission-wait
  timeouts, not auth/model/tool failures, not a SIGKILL'd holder (its OS-
  released flock is reclaimed, but its death alone is not proof concurrent
  Docker mutation startup is too high).
- Failure-storm coalescing: every admitted lease captures the
  `congestion_epoch` current at admission. The first classified failure
  reported under a given epoch halves capacity and advances the epoch;
  failures from leases admitted under an already-superseded epoch are
  stale and do not halve again. A lease admitted after a backoff carries
  the new epoch and may supply fresh negative evidence of its own. Without
  this, N concurrent failures from one underlying event (e.g. every
  worker in a burst hitting the same daemon contention) would each halve
  capacity independently and collapse a healthy pool from one congestion
  event.
- Growth cooldown: 30 seconds (unfrozen host realtime) after any backoff.
  Successful starts during cooldown remain successes but do not grow
  capacity; the first later saturated success with a real waiter resumes
  additive growth.
- Stale-state reset: state is bound to a schema version and the host's
  boot ID, so a stale/corrupt/cross-boot file starts fresh at bootstrap.
  Independently, if no acquisition or evidence has touched state for 6
  hours, capacity resets to bootstrap, the cooldown clears, and the
  congestion epoch advances (so any leases already admitted under the old
  epoch cannot supply further-halving evidence against the reset value).
  The high-water slot index is retained across a stale reset -- physical
  lock files for still-held leases may still exist and must not be
  reused, so resetting capacity policy must never imply resetting slot
  accounting.
- Fixed, non-configurable structural sanity ceiling: 512. Not a target
  capacity and not an operator-tunable policy -- purely a runaway-growth
  backstop, matching openclaw_capacity.py's identical stance: dynamic
  capacity must never need to be raised by an operator to be useful, so
  this ceiling is a fixed structural safety invariant rather than something
  an environment variable should move. Slot lock files remain lazily
  created, so this allocates no 512-file pool up front.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
from pathlib import Path
import re
import secrets
import time
from typing import Optional

from multiverse.benchmark.docker import classify_docker_mutation_contention
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.results.persistence import atomic_write_json

SCHEMA_VERSION = 1

# A static capacity of 4 is operationally too low; see module docstring.
DEFAULT_BOOTSTRAP_CAPACITY = 8
# Absolute floor: forward progress must never be fully blocked by this
# policy itself.
MIN_CAPACITY = 1
# Fixed structural safety backstop, not a target and not operator-tunable --
# see module docstring.
_SANITY_CEILING = 512
# Successful starts during this window (after any backoff) remain
# successes but do not grow capacity.
GROWTH_COOLDOWN_SECONDS = 30.0
# If nothing has touched state for this long, treat it as stale and reset
# to bootstrap rather than trusting a value that may no longer reflect
# reality (e.g. a long-idle host whose learned capacity came from a
# workload that no longer resembles current demand).
STALE_RESET_SECONDS = 6.0 * 3600.0

_STATE_BASENAME = "startup-capacity-state.json"
_STATE_LOCK_BASENAME = "startup-capacity-state.lock"
_PHASE_SUFFIX = ".phase.json"
_WAITER_PREFIX = "waiting-"
_WAITER_SUFFIX = ".marker.json"

# Exclusive upper bound on any generic-startup slot index: valid indices are
# 0 .. SLOT_INDEX_LIMIT - 1. A structural safety backstop against a
# corrupted or runaway index growing without bound -- reconciliation scans
# are bounded by the real high-water mark, never by this constant directly,
# so raising it costs nothing at runtime.
SLOT_INDEX_LIMIT = 4096

# Linux /proc pid stat state codes that mean "not actually usable as a live
# owner": "?" is this module's own unknown/unreadable sentinel, and "Z"
# (zombie) has already exited and dropped every flock it held even though
# its entry has not been reaped yet. Mirrors openclaw_capacity.py exactly.
_DEAD_PROC_STATES = frozenset({"?", "Z"})

_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def _read_boot_id() -> str:
  """Return this host's boot-unique ID, or "" if unavailable (e.g. non-Linux
  or a sandbox without /proc). An empty, consistently-returned value simply
  means this host can never detect a "different boot" and always trusts its
  persisted state at face value for that check -- degraded, not broken.
  """
  try:
    return Path(_BOOT_ID_PATH).read_text(encoding="utf-8").strip()
  except OSError:
    return ""


def _wall_clock() -> float:
  """Return unfrozen host time for state shared between processes and
  containers. Evaluation cells intentionally freeze `time.time()` to the
  task date; using that simulated clock would make an already-expired
  cooldown or stale-reset window look wildly wrong. Mirrors
  provider_capacity.py's identical `_wall_clock`.
  """
  return time.clock_gettime(time.CLOCK_REALTIME)


def _proc_identity(pid: str) -> Optional[tuple[str, str]]:
  """Return ``(state, starttime)`` for one Linux process, or ``None`` if it
  does not exist. Kept separate from the equivalent helpers in lifecycle.py
  and ports.py: a shared helper here would couple this module's
  identity-checking to an unrelated domain's import graph for no real
  benefit.
  """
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


def _proc_is_alive(identity: Optional[tuple[str, str]]) -> bool:
  return identity is not None and identity[0] not in _DEAD_PROC_STATES


def own_process_starttime(*, proc_identity=_proc_identity) -> str:
  """Return this process's own /proc starttime, for phase-record identity."""
  identity = proc_identity(str(os.getpid()))
  if not _proc_is_alive(identity):
    raise SetupInfrastructureError(
        error_kind="runner_process_identity_unavailable",
        phase="harness_setup",
        detail="cannot establish this process's identity for phase tracking",
    )
  return identity[1]


@contextlib.contextmanager
def _locked_state_file(
    directory: str, lock_basename: str = _STATE_LOCK_BASENAME
):
  """Hold one exclusive flock across a read-modify-write of the capacity
  state file. Mirrors openclaw_capacity.py's identical pattern.
  """
  lock_path = os.path.join(directory, lock_basename)
  lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
  try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)


def _state_path(directory: str) -> str:
  return os.path.join(directory, _STATE_BASENAME)


def _clamp_int(value: object, default: int, minimum: int, maximum: int) -> int:
  if not isinstance(value, int) or isinstance(value, bool):
    return default
  return max(minimum, min(value, maximum))


def _clamp_capacity(value: object) -> int:
  return _clamp_int(
      value,
      min(DEFAULT_BOOTSTRAP_CAPACITY, _SANITY_CEILING),
      MIN_CAPACITY,
      _SANITY_CEILING,
  )


def _clamp_high_water(value: object) -> int:
  return _clamp_int(value, -1, -1, SLOT_INDEX_LIMIT - 1)


def _clamp_epoch(value: object) -> int:
  if not isinstance(value, int) or isinstance(value, bool) or value < 0:
    return 0
  return value


def _clamp_realtime(value: object) -> float:
  """Reject non-finite values outright: a persisted infinite cooldown would
  suppress growth forever, and an infinite or NaN last-activity value would
  defeat the stale-reset check entirely (NaN comparisons are always False
  in Python, so `now - nan > STALE_RESET_SECONDS` would never trigger).
  """
  if not isinstance(value, (int, float)) or isinstance(value, bool):
    return 0.0
  parsed = float(value)
  return parsed if math.isfinite(parsed) else 0.0


def _fresh_state(boot_id: str, *, now: float) -> dict:
  return {
      "schema_version": SCHEMA_VERSION,
      "boot_id": boot_id,
      "capacity": min(DEFAULT_BOOTSTRAP_CAPACITY, _SANITY_CEILING),
      "high_water_slot_index": -1,
      "congestion_epoch": 0,
      "cooldown_until_realtime": 0.0,
      # Freshly-initialized state must not immediately look 6-hours-stale
      # to whatever reads it next.
      "last_activity_realtime": now,
  }


def _load_state(directory: str) -> dict:
  """Load capacity state, always re-clamped and re-validated.

  A missing file, a corrupt file, a schema-version mismatch, or a
  different boot ID (this state was written by a previous boot of the
  host, whose Docker daemon/network state no longer exists) all start a
  fresh state at bootstrap rather than trusting stale values. Independent
  of that check: state untouched by any acquisition or evidence for 6
  hours is treated as stale and reset the same way, except the high-water
  slot index is retained (see module docstring).
  """
  state = _read_phase(_state_path(directory)) or {}
  now = _wall_clock()
  boot_id = _read_boot_id()
  if (
      state.get("schema_version") != SCHEMA_VERSION
      or state.get("boot_id") != boot_id
  ):
    state = _fresh_state(boot_id, now=now)
  else:
    state["capacity"] = _clamp_capacity(state.get("capacity"))
    state["high_water_slot_index"] = _clamp_high_water(
        state.get("high_water_slot_index")
    )
    state["congestion_epoch"] = _clamp_epoch(state.get("congestion_epoch"))
    state["cooldown_until_realtime"] = _clamp_realtime(
        state.get("cooldown_until_realtime")
    )
    state["last_activity_realtime"] = _clamp_realtime(
        state.get("last_activity_realtime")
    )
  if now - state["last_activity_realtime"] > STALE_RESET_SECONDS:
    state["capacity"] = min(DEFAULT_BOOTSTRAP_CAPACITY, _SANITY_CEILING)
    state["cooldown_until_realtime"] = 0.0
    state["congestion_epoch"] = state["congestion_epoch"] + 1
    state["last_activity_realtime"] = now
    # high_water_slot_index intentionally retained -- see module docstring.
  return state


def _save_state(directory: str, state: dict) -> None:
  atomic_write_json(_state_path(directory), state, indent=2)


def current_capacity(directory: str) -> int:
  """Live-read the current capacity value. Safe to call every poll
  iteration -- one flock + one small file read, not a scan of any range.
  """
  with _locked_state_file(directory):
    return _load_state(directory)["capacity"]


def current_congestion_epoch(directory: str) -> int:
  """Live-read the current congestion epoch, to capture at admission time
  (see module docstring on failure-storm coalescing)."""
  with _locked_state_file(directory):
    return _load_state(directory)["congestion_epoch"]


def high_water_slot_index(directory: str) -> int:
  """Return the highest slot index ever validly used, or -1 if none yet."""
  with _locked_state_file(directory):
    return _load_state(directory)["high_water_slot_index"]


def record_slot_used(directory: str, slot_index: int) -> None:
  """Extend the high-water mark if `slot_index` is newly the highest used,
  and record this acquisition as activity (see module docstring's
  stale-reset policy: "no acquisition or evidence" -- an acquisition
  counts even when it does not itself move the high-water mark).
  """
  if (
      not isinstance(slot_index, int)
      or isinstance(slot_index, bool)
      or not 0 <= slot_index < SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid generic-startup slot index")
  with _locked_state_file(directory):
    state = _load_state(directory)
    state["last_activity_realtime"] = _wall_clock()
    if slot_index > state["high_water_slot_index"]:
      state["high_water_slot_index"] = slot_index
    _save_state(directory, state)


def record_success(
    directory: str, *, live_startup_leases: int, waiting: int
) -> dict:
  """One startup completed successfully. Possibly grow capacity by exactly
  one step.

  `live_startup_leases` and `waiting` must both come from a fresh,
  independently-observed snapshot taken at this moment -- never derived
  from how many slots are already admitted, which would be circular (a
  capacity of 8 can never observe demand above 8 via its own admitted-slot
  count, so it could never justify growing past 8). Growth requires both
  saturation (every current slot genuinely busy) and a real queued waiter;
  a success with idle capacity or no one waiting behind it is not evidence
  more concurrency is needed. Growth is suppressed during the post-backoff
  cooldown even when both conditions hold, but the success still counts as
  activity for the stale-reset clock.
  """
  with _locked_state_file(directory):
    state = _load_state(directory)
    now = _wall_clock()
    state["last_activity_realtime"] = now
    live_startup_leases = max(0, live_startup_leases)
    waiting = max(0, waiting)
    in_cooldown = now < state["cooldown_until_realtime"]
    if (
        not in_cooldown
        and live_startup_leases >= state["capacity"]
        and waiting > 0
    ):
      state["capacity"] = min(_SANITY_CEILING, state["capacity"] + 1)
    _save_state(directory, state)
    return state


def record_backoff(directory: str, *, admitted_epoch: int) -> dict:
  """One classified Docker mutation-contention failure. Back off immediately
  -- but only if `admitted_epoch` (captured when this lease was admitted,
  see module docstring) still matches the current epoch. A failure from a
  lease admitted under an already-superseded epoch is stale: some other
  concurrent failure already halved capacity and advanced the epoch since
  this lease started, so applying a second halving here would be
  overreacting to one underlying congestion event counted twice (or many
  times, for a whole burst that failed together).
  """
  with _locked_state_file(directory):
    state = _load_state(directory)
    now = _wall_clock()
    state["last_activity_realtime"] = now
    if admitted_epoch == state["congestion_epoch"]:
      state["capacity"] = max(MIN_CAPACITY, state["capacity"] // 2)
      state["congestion_epoch"] = state["congestion_epoch"] + 1
      state["cooldown_until_realtime"] = now + GROWTH_COOLDOWN_SECONDS
    _save_state(directory, state)
    return state


# --- Backoff evidence classification ---
#
# Only trusted, classified Docker mutation-contention counts -- never an
# admission-wait timeout, auth/model/tool failure, port exhaustion,
# cleanup error, OpenClaw network-address-pool exhaustion, cancellation, or
# a SIGKILL'd/abandoned holder (its death alone is not proof concurrent
# Docker mutation startup is too high; see reconcile_abandoned_phase).

_OPENCLAW_TYPED_EQUIVALENTS = {
    "openclaw_docker_key_conflict": "docker_key_conflict",
    "openclaw_docker_operation_in_progress": "docker_operation_in_progress",
}


def classify_backoff_evidence(exc: BaseException) -> Optional[str]:
  """Return this domain's internal evidence kind if `exc` represents
  classified Docker mutation-contention, or `None` if it is not capacity
  evidence for this domain.

  Recognizes two independent sources of the same underlying evidence: (1)
  OpenClaw's own already-typed `TransientInfrastructureError` equivalents
  (OpenClaw's startup also passes through this same generic gate before it
  ever reaches its own separate active-lease phase), and (2) a raw,
  unclassified Docker CLI exception, via the shared, typed classifier in
  `multiverse.benchmark.docker` (never from exception prose alone -- only a
  `CalledProcessError` whose command is verified to actually be `docker
  ...`).
  """
  seen: set[int] = set()
  current: Optional[BaseException] = exc
  while current is not None and id(current) not in seen:
    seen.add(id(current))
    if (
        isinstance(current, EvaluationDispositionError)
        and current.disposition == "transient_infra"
        and current.error_kind in _OPENCLAW_TYPED_EQUIVALENTS
    ):
      return _OPENCLAW_TYPED_EQUIVALENTS[current.error_kind]
    current = current.__cause__ or current.__context__
  return classify_docker_mutation_contention(exc)


# --- Waiter tracking: the real, capacity-independent demand signal ---
#
# Mirrors openclaw_capacity.py's identical rationale: the high-water mark
# cannot serve as a demand estimate, since it can only ever reach as high
# as the current capacity has already permitted. A waiter that has not yet
# been admitted is not bounded by capacity at all, so counting waiters is
# a genuine, independent signal.


def _waiter_path(directory: str, waiter_id: str) -> str:
  return os.path.join(directory, f"{_WAITER_PREFIX}{waiter_id}{_WAITER_SUFFIX}")


def register_waiter(directory: str, *, proc_identity=_proc_identity) -> str:
  """Record this process as actively waiting for (not yet holding) a
  startup slot. Returns a waiter_id to pass to `unregister_waiter()`.
  Callers must unregister in a `finally` covering every exit path
  (acquisition, cancellation, timeout) -- register/unregister covers only
  the acquisition wait itself, not the held-lease duration that follows.
  """
  waiter_id = secrets.token_hex(8)
  atomic_write_json(
      _waiter_path(directory, waiter_id),
      {
          "pid": str(os.getpid()),
          "starttime": own_process_starttime(proc_identity=proc_identity),
      },
      indent=2,
  )
  return waiter_id


def unregister_waiter(directory: str, waiter_id: str) -> None:
  try:
    os.remove(_waiter_path(directory, waiter_id))
  except FileNotFoundError:
    pass


def current_waiting_count(
    directory: str, *, proc_identity=_proc_identity
) -> int:
  """Live count of processes actively waiting for a startup slot right
  now, reconciling (removing) any whose registering process is no longer
  alive -- including a dead process whose PID has since been reused by an
  unrelated process (checked via matched `starttime`, not PID alone).
  """
  try:
    names = os.listdir(directory)
  except OSError:
    return 0
  waiting = 0
  for name in names:
    if not (name.startswith(_WAITER_PREFIX) and name.endswith(_WAITER_SUFFIX)):
      continue
    path = os.path.join(directory, name)
    payload = _read_phase(path)
    if payload is None:
      continue
    identity = proc_identity(str(payload.get("pid")))
    if _proc_is_alive(identity) and identity[1] == payload.get("starttime"):
      waiting += 1
    else:
      try:
        os.remove(path)
      except FileNotFoundError:
        pass
  return waiting


# --- Phase records: honest crash reconciliation, token-bound ---
#
# Mirrors openclaw_capacity.py's identical rationale for the token-binding:
# a delayed callback from one lease must never mutate or delete a
# different, later lease's record at the same slot index. PID+starttime
# alone is not a safe identity here, since sequential leases in one
# long-running process share both.


def _phase_path(
    directory: str, slot_index: int, slot_prefix: str = "startup-slot"
) -> str:
  return os.path.join(
      directory, f"{slot_prefix}-{slot_index:02d}{_PHASE_SUFFIX}"
  )


def _read_phase(path: str) -> Optional[dict]:
  try:
    with open(path, encoding="utf-8") as file:
      payload = json.load(file)
  except (FileNotFoundError, json.JSONDecodeError, OSError):
    return None
  return payload if isinstance(payload, dict) else None


def record_phase_starting(
    directory: str,
    *,
    slot_index: int,
    pid: str,
    starttime: str,
    token: str,
    congestion_epoch: int,
) -> None:
  """Mark one just-acquired slot as pre-completion, capturing the
  congestion epoch current at admission (see module docstring on
  failure-storm coalescing). Written by the holder immediately after
  acquiring the slot's flock, before the startup body runs.
  """
  atomic_write_json(
      _phase_path(directory, slot_index),
      {
          "pid": pid,
          "starttime": starttime,
          "token": token,
          "congestion_epoch": congestion_epoch,
      },
      indent=2,
  )


def clear_phase(
    directory: str,
    *,
    slot_index: int,
    token: str,
    slot_prefix: str = "startup-slot",
) -> None:
  """Remove one slot's phase record on release. Compare-and-delete: a
  no-op if the on-disk record's token no longer matches, so a delayed
  release callback can never delete a different, later lease's record for
  the same slot index.
  """
  path = _phase_path(directory, slot_index, slot_prefix)
  payload = _read_phase(path)
  if payload is None or payload.get("token") != token:
    return
  try:
    os.remove(path)
  except FileNotFoundError:
    pass


def reconcile_abandoned_phase(directory: str, *, slot_index: int) -> None:
  """If `slot_index`'s flock is free but its phase record is stale (owner
  dead), clean it up.

  Unlike openclaw_capacity.py's equivalent, this never returns backoff
  evidence: a SIGKILL'd or otherwise abandoned startup holder is not proof
  that concurrent Docker mutation startup is too high (see module
  docstring) -- only a classified Docker daemon contention failure counts.
  """
  path = _phase_path(directory, slot_index)
  payload = _read_phase(path)
  if payload is None:
    return
  identity = _proc_identity(str(payload.get("pid")))
  if _proc_is_alive(identity) and identity[1] == payload.get("starttime"):
    # Owner is still alive; the flock being free right now is a transient
    # scan artifact (e.g. release in progress), not an abandonment.
    return
  try:
    os.remove(path)
  except FileNotFoundError:
    pass


__all__ = [
    "DEFAULT_BOOTSTRAP_CAPACITY",
    "GROWTH_COOLDOWN_SECONDS",
    "MIN_CAPACITY",
    "SCHEMA_VERSION",
    "SLOT_INDEX_LIMIT",
    "STALE_RESET_SECONDS",
    "classify_backoff_evidence",
    "clear_phase",
    "current_capacity",
    "current_congestion_epoch",
    "current_waiting_count",
    "high_water_slot_index",
    "own_process_starttime",
    "record_backoff",
    "record_phase_starting",
    "record_slot_used",
    "record_success",
    "reconcile_abandoned_phase",
    "register_waiter",
    "unregister_waiter",
]
