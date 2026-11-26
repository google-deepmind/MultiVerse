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

"""Dynamic, host-wide OpenClaw active-capacity tracking.

Tracks one live, host-wide capacity value for OpenClaw's active lease,
adjusted from real evidence instead of a fixed operator guess:

- Positive evidence: a lease actually reached OpenClaw readiness (not merely
  admission -- winning the lease race proves nothing about whether Docker
  could actually start the stack), *and* real demand (currently-held leases
  plus processes actively waiting for one) exceeds the current capacity.
  Demand must come from an independent signal, not from how many slots are
  already admitted -- a demand estimate derived from admitted-slot count is
  circular and can never justify raising that same count.
- Negative evidence: a *classified* startup/readiness failure (Docker daemon
  contention, network-capacity exhaustion, or an abandoned mid-startup
  lease). An admission-wait timeout is deliberately NOT negative evidence --
  it can mean a legitimate long-running holder, not excess capacity.

Growth is bounded (additive, one step per ready event) and capped by
observed demand; backoff is immediate and multiplicative (halved) on any
classified failure -- the same asymmetry as network congestion control
(AIMD): fast to back off, slow and evidence-gated to grow.

A readiness event whose demand does not justify growth (no one is waiting
yet) is not necessarily wasted evidence: if it proves every slot at the
current capacity is genuinely healthy (no idle slack), it leaves at most one
"ready credit" behind. A later waiter -- one that shows up only after that
proof, with no readiness event of its own to report -- may consume that
credit for exactly one additive probationary slot. This is the only way
capacity grows for demand that arrives after the proof that would have
justified it; growth is otherwise always tied to a readiness event that
directly observed the demand. The probationary slot must itself reach
readiness while still fully saturating capacity before it leaves a further
credit -- growth by credit can never chain off an unproven slot. Any backoff
clears an outstanding credit, since it is evidence the *current* capacity
may already be too high.

Phase records (`starting` / `ready`) let a crashed holder be reconciled
honestly: dead before reaching readiness is real negative evidence: dead
after is not, since the slot already proved it works. Each phase record is
bound to a per-acquisition token so a delayed callback from one lease can
never mutate or delete a different lease's record at the same slot index --
PID+starttime alone is not a safe identity here, since sequential leases in
one long-running process share both.

This module owns the capacity *policy*, the waiter/phase bookkeeping it
needs, and nothing about Docker itself. `docker_create_intent.py` and
`docker_cleanup_quarantine.py` remain the durable-record owners for actual
Docker resources; they only borrow `SLOT_INDEX_LIMIT` and
`high_water_slot_index()` from here so all three agree on one bound.
"""

from __future__ import annotations

import json
import os
import re

from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.common.startup_capacity import _clamp_epoch
from multiverse.harnesses.common.startup_capacity import _clamp_high_water
from multiverse.harnesses.common.startup_capacity import _clamp_int
from multiverse.harnesses.common.startup_capacity import _locked_state_file as _shared_locked_state_file
from multiverse.harnesses.common.startup_capacity import _phase_path as _shared_phase_path
from multiverse.harnesses.common.startup_capacity import _proc_identity
from multiverse.harnesses.common.startup_capacity import _proc_is_alive
from multiverse.harnesses.common.startup_capacity import _read_phase
from multiverse.harnesses.common.startup_capacity import _waiter_path  # noqa: F401 (tests reach it here)
from multiverse.harnesses.common.startup_capacity import clear_phase as _shared_clear_phase
from multiverse.harnesses.common.startup_capacity import current_waiting_count as _shared_current_waiting_count
from multiverse.harnesses.common.startup_capacity import own_process_starttime as _shared_own_process_starttime
from multiverse.harnesses.common.startup_capacity import register_waiter as _shared_register_waiter
from multiverse.harnesses.common.startup_capacity import unregister_waiter
from multiverse.results.persistence import atomic_write_json

# Conservative bootstrap: capacity is earned, never assumed. This is not the
# floor -- backoff can still drop below it -- only the starting point for a
# host with no prior evidence.
DEFAULT_START_CAPACITY = 2
# Absolute floor: forward progress must never be fully blocked by this
# policy itself.
MIN_CAPACITY = 1
# A generous runaway-growth backstop, not a target capacity and not an
# operator-tunable policy: dynamic capacity must never need to be raised to
# be useful. This only guards against a pathological bug driving growth
# without bound, so it is a fixed structural safety invariant, not something
# an environment variable should be able to move.
MAX_CAPACITY = 512

_STATE_BASENAME = "openclaw-capacity-state.json"
_STATE_LOCK_BASENAME = "openclaw-capacity-state.lock"
_ACTIVE_EVIDENCE_PATTERNS = (
    re.compile(r"active-slot-(\d+)\.phase\.json$"),
    re.compile(r"pending-create-(\d+)\.json$"),
    re.compile(r"pending-cleanup-(\d+)\.json$"),
)
_PHASE_EVIDENCE_PATTERN = re.compile(r"(.+)-(\d+)\.phase\.json$")
_JOURNALED_PHASE_PREFIX = "active-slot"

# Exclusive upper bound on any OpenClaw active-slot index: valid indices are
# 0 .. SLOT_INDEX_LIMIT - 1. This structural bound is shared by
# docker_create_intent.py, docker_cleanup_quarantine.py, and ports.py.
# Reconciliation scans are bounded by the real high-water mark, never by this
# constant directly, so raising it costs nothing at runtime -- it exists only
# to stop a corrupted or runaway index from growing without bound. It is an
# on-disk recovery limit, not an independently reachable admission ceiling;
# MAX_CAPACITY remains the smaller runtime bound.
SLOT_INDEX_LIMIT = 4096

# Only these error_kinds are capacity backoff evidence. An admission-wait
# timeout (`openclaw_active_capacity_wait`) is deliberately excluded -- see
# module docstring.
BACKOFF_ERROR_KINDS = frozenset({
    "openclaw_network_capacity",
    "openclaw_docker_key_conflict",
    "openclaw_docker_operation_in_progress",
    "openclaw_abandoned_startup",
})

PHASE_STARTING = "starting"
PHASE_READY = "ready"


def own_process_starttime() -> str:
  """Return this process's own /proc starttime, for phase-record identity."""
  return _shared_own_process_starttime(proc_identity=_proc_identity)


def _locked_state_file(directory: str):
  return _shared_locked_state_file(directory, _STATE_LOCK_BASENAME)


def _state_path(directory: str) -> str:
  return os.path.join(directory, _STATE_BASENAME)


def _clamp_capacity(value: object, ceiling: int) -> int:
  return _clamp_int(
      value, min(DEFAULT_START_CAPACITY, ceiling), MIN_CAPACITY, ceiling
  )


def _phase_evidence_id(
    payload: dict, *, slot_prefix: str, slot_index: int
) -> str:
  """Stable journal identity for one exact phase record."""
  token = payload.get("token")
  if isinstance(token, str) and token:
    return token
  # A record without a valid token gets an identity built from its slot and
  # owner fields. JSON preserves field boundaries and types, so for example
  # pid="1:2"/starttime="3" and pid="1"/starttime="2:3" stay distinct, which
  # a colon-joined identity does not guarantee.
  return json.dumps(
      [
          "tokenless-phase-evidence",
          slot_prefix,
          slot_index,
          payload.get("pid"),
          payload.get("starttime"),
      ],
      ensure_ascii=True,
      separators=(",", ":"),
      sort_keys=True,
  )


def _phase_slot_key(slot_prefix: str, slot_index: int) -> str:
  """Collision-free JSON key for one phase slot."""
  return json.dumps([slot_prefix, slot_index], separators=(",", ":"))


def _valid_phase_slot_key(value: object) -> bool:
  if not isinstance(value, str):
    return False
  try:
    payload = json.loads(value)
  except (TypeError, json.JSONDecodeError):
    return False
  return bool(
      isinstance(payload, list)
      and len(payload) == 2
      and payload[0] == _JOURNALED_PHASE_PREFIX
      and isinstance(payload[1], int)
      and not isinstance(payload[1], bool)
      and 0 <= payload[1] < SLOT_INDEX_LIMIT
  )


def _phase_evidence_snapshot(
    directory: str,
) -> tuple[dict[str, str], set[str], bool]:
  """Return readable phase identities and independently unreadable slots.

  The final boolean says whether directory enumeration itself succeeded. A
  corrupt phase makes only its own canonical slot non-authoritative; it must
  never prevent stale journal entries for every other slot from being
  collected.
  """
  try:
    names = os.listdir(directory)
  except OSError:
    return {}, set(), False
  readable: dict[str, str] = {}
  unreadable: set[str] = set()
  for name in names:
    match = _PHASE_EVIDENCE_PATTERN.fullmatch(name)
    if match is None:
      continue
    try:
      slot_index = int(match.group(2))
    except ValueError:
      continue
    if not 0 <= slot_index < SLOT_INDEX_LIMIT:
      continue
    slot_prefix = match.group(1)
    slot_key = _phase_slot_key(slot_prefix, slot_index)
    if not _valid_phase_slot_key(slot_key):
      continue
    try:
      with open(os.path.join(directory, name), encoding="utf-8") as file:
        payload = json.load(file)
    except FileNotFoundError:
      continue
    except (json.JSONDecodeError, OSError):
      unreadable.add(slot_key)
      continue
    if not isinstance(payload, dict):
      unreadable.add(slot_key)
      continue
    readable[slot_key] = _phase_evidence_id(
        payload, slot_prefix=slot_prefix, slot_index=slot_index
    )
  return readable, unreadable, True


def _discovered_high_water(directory: str) -> int:
  """Recover the used slot range from durable filenames.

  Token-bound phase records and pending create/cleanup records are durable
  evidence that an index has existed. (Lock filenames are excluded: an
  admission scan creates a lock file for every index it probes, whether or
  not a lease ever held it.) This makes losing or corrupting JSON policy
  state conservative instead of forgetting live high slots and admitting
  replacements below them.
  """
  try:
    names = os.listdir(directory)
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind="openclaw_state_inventory_unavailable",
        phase="harness_setup",
        detail="cannot inventory durable OpenClaw scheduler state",
    ) from error
  highest = -1
  for name in names:
    for pattern in _ACTIVE_EVIDENCE_PATTERNS:
      match = pattern.fullmatch(name)
      if match is None:
        continue
      index = int(match.group(1))
      if not 0 <= index < SLOT_INDEX_LIMIT:
        raise SetupInfrastructureError(
            error_kind="openclaw_slot_index_invalid",
            phase="harness_setup",
            detail="durable OpenClaw state names an out-of-range slot",
        )
      highest = max(highest, index)
      break
  return highest


def _load_state(directory: str) -> dict:
  """Load capacity state, always re-clamped to current structural bounds --
  corrupt or stale persisted values must never bypass either limit, and
  must never make a scan or a decision unbounded.
  """
  state = _read_phase(_state_path(directory)) or {}
  ceiling = MAX_CAPACITY
  state["capacity"] = _clamp_capacity(state.get("capacity"), ceiling)
  state["high_water_slot_index"] = _clamp_high_water(
      state.get("high_water_slot_index")
  )
  state["high_water_slot_index"] = max(
      state["high_water_slot_index"], _discovered_high_water(directory)
  )
  if not isinstance(state.get("ready_credit"), bool):
    state["ready_credit"] = False
  state["congestion_epoch"] = _clamp_epoch(state.get("congestion_epoch"))
  raw_journal = state.get("applied_abandoned_phases")
  if not isinstance(raw_journal, dict):
    raw_journal = {}
  journal = {
      key: value
      for key, value in raw_journal.items()
      if _valid_phase_slot_key(key) and isinstance(value, str) and value
  }
  readable_phases, unreadable_slots, directory_authoritative = (
      _phase_evidence_snapshot(directory)
  )
  if directory_authoritative:
    journal = {
        key: value
        for key, value in journal.items()
        if key in unreadable_slots or readable_phases.get(key) == value
    }

  state["applied_abandoned_phases"] = journal
  return state


def _save_state(directory: str, state: dict) -> None:
  atomic_write_json(_state_path(directory), state, indent=2)


def current_capacity(directory: str) -> int:
  """Live-read the current capacity value. Safe to call every poll
  iteration -- one flock + one small file read, not a scan of any range.
  """
  with _locked_state_file(directory):
    return _load_state(directory)["capacity"]


def high_water_slot_index(directory: str) -> int:
  """Return the highest slot index ever validly used, or -1 if none yet.

  Reconciliation loops in docker_create_intent.py, docker_cleanup_quarantine.py,
  and ports.py scan `range(high_water_slot_index(directory) + 1)` instead of
  `range(SLOT_INDEX_LIMIT)` -- cost proportional to the highest index
  actually used, not to the generous structural bound.
  """
  with _locked_state_file(directory):
    return _load_state(directory)["high_water_slot_index"]


def record_slot_used(directory: str, slot_index: int) -> None:
  """Extend the high-water mark if `slot_index` is newly the highest used.

  Called once per newly-acquired slot (not on every poll iteration) by
  whichever slot-owning code first uses that index. Idempotent: calling it
  with an index at or below the current mark is a no-op.
  """
  if (
      not isinstance(slot_index, int)
      or isinstance(slot_index, bool)
      or not 0 <= slot_index < SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid OpenClaw active-slot index")
  with _locked_state_file(directory):
    state = _load_state(directory)
    if slot_index > state["high_water_slot_index"]:
      state["high_water_slot_index"] = slot_index
      _save_state(directory, state)


def reconciliation_ceiling(
    directory: str, directory_fd: int, filename_pattern: re.Pattern
) -> int:
  """Highest slot index one reconciliation pass must consider: the
  persisted high-water mark unioned with whatever `filename_pattern`
  (exactly one capturing group: the slot index) actually finds on disk in
  `directory_fd`, so reconciliation is self-healing from real evidence
  rather than dependent on the state file surviving (a corrupt-intent
  record written straight to disk, bypassing the path that would have
  advanced the high-water mark, would otherwise be invisible). A discovered
  index outside the valid slot range fails closed: a filename in the durable
  record namespace is evidence of state this process cannot safely reconcile,
  so silently ignoring it could let cleanup miss protected Docker resources.

  Shared by docker_create_intent.py and docker_cleanup_quarantine.py so
  both apply the same self-healing and the same index validation from one
  place.
  """
  highest = high_water_slot_index(directory)
  try:
    names = os.listdir(directory_fd)
  except OSError as error:
    raise SetupInfrastructureError(
        error_kind="openclaw_state_inventory_unavailable",
        phase="harness_setup",
        detail="cannot complete durable OpenClaw reconciliation inventory",
    ) from error
  for name in names:
    match = filename_pattern.fullmatch(name)
    if match is None:
      continue
    try:
      index = int(match.group(1))
    except ValueError:
      continue
    if not 0 <= index < SLOT_INDEX_LIMIT:
      raise SetupInfrastructureError(
          error_kind="openclaw_slot_index_invalid",
          phase="harness_setup",
          detail="durable OpenClaw state names an out-of-range slot",
      )
    highest = max(highest, index)
  return highest


# --- Waiter tracking: the real, capacity-independent demand signal ---
#
# The high-water mark cannot serve as a demand estimate: it can only ever
# reach as high as the current capacity has already permitted, so using it
# to decide whether to *raise* that capacity is circular (capacity 2 admits
# at most indices 0-1, so "demand" derived from them never exceeds 2, so
# capacity never grows past 2). A waiter that has not yet been admitted is
# not bounded by capacity at all, so counting waiters is a genuine signal.


def register_waiter(directory: str) -> str:
  """Record this process as actively waiting for (not yet holding) a lease.
  Returns a waiter_id to pass to `unregister_waiter()`. Callers must
  unregister in a `finally` covering every exit path (success, timeout,
  cancellation, exception) or the waiter is only reclaimed once dead-owner
  reconciliation notices the registering process is gone.
  """
  return _shared_register_waiter(directory, proc_identity=_proc_identity)


def current_waiting_count(directory: str) -> int:
  """Live count of processes actively waiting for a lease right now,
  reconciling (removing) any whose registering process is no longer alive.
  """
  return _shared_current_waiting_count(directory, proc_identity=_proc_identity)


def record_ready(
    directory: str,
    *,
    live_leases: int,
    ready_leases: int | None = None,
    waiting: int,
) -> dict:
  """One lease reached real OpenClaw readiness. Possibly ramp up.

  `live_leases` (currently-held leases), `ready_leases` (the subset with a
  live, token-valid ready phase), and `waiting` (currently-registered
  waiters, see `current_waiting_count`) are independently observable counts.
  Capacity never grows past `live_leases + waiting`: there is no point
  admitting more concurrency than anything is currently asking for. A late
  demand credit is stricter: every slot at the current capacity must have
  actually reached readiness; a merely flock-held `starting` slot is not
  positive evidence.

  `ready_leases=None` is conservative: it means no independently verified
  ready phases were supplied. Production admission always passes the verified
  count explicitly; merely omitting it can never mint a credit.
  """
  with _locked_state_file(directory):
    state = _load_state(directory)
    ceiling = MAX_CAPACITY
    capacity = state["capacity"]
    live_leases = max(0, live_leases)
    if ready_leases is None:
      ready_leases = 0
    ready_leases = max(0, min(ready_leases, live_leases))
    demand = live_leases + max(0, waiting)
    target = min(ceiling, max(MIN_CAPACITY, demand))
    if capacity < target:
      capacity += 1
      state["capacity"] = capacity
      # This event's own demand already justified growth; any credit from an
      # earlier, now-superseded proof would let a later waiter double-dip
      # past what this event actually observed.
      state["ready_credit"] = False
    else:
      # Demand didn't justify growth, but if every slot at this capacity is
      # genuinely healthy (none idle), that is proof worth keeping for a
      # waiter that arrives later with no readiness event of its own -- see
      # consume_ready_credit() and the module docstring. At most one credit
      # is ever live; this always overwrites, never accumulates.
      state["ready_credit"] = ready_leases >= capacity
    _save_state(directory, state)
    return state


def consume_ready_credit(
    directory: str,
    *,
    live_leases: int,
    ready_leases: int | None = None,
) -> dict | None:
  """Spend an outstanding ready credit for one probationary capacity step.

  Only meaningful when capacity is fully saturated by already-proven-ready
  holders (`live_leases >= capacity`) and a credit is outstanding -- see
  `record_ready` and the module docstring. Returns the updated state if
  capacity grew, or ``None`` if there was nothing to consume (no credit, not
  saturated, or already at the ceiling). The credit is spent -- cleared --
  whenever this observes saturation, even if the ceiling blocks growth,
  since a repeat call under unchanged conditions would not learn anything
  new by holding onto it.
  """
  with _locked_state_file(directory):
    state = _load_state(directory)
    capacity = state["capacity"]
    live_leases = max(0, live_leases)
    if ready_leases is None:
      ready_leases = 0
    ready_leases = max(0, min(ready_leases, live_leases))
    if (
        not state["ready_credit"]
        or live_leases < capacity
        or ready_leases < capacity
    ):
      return None
    ceiling = MAX_CAPACITY
    grown = min(ceiling, capacity + 1)
    state["ready_credit"] = False
    if grown <= capacity:
      _save_state(directory, state)
      return None
    state["capacity"] = grown
    _save_state(directory, state)
    return state


def _apply_phase_backoff_transition(
    directory: str,
    *,
    slot_prefix: str,
    slot_index: int,
    token: str,
    admitted_epoch: object,
) -> dict:
  """Apply one phase-bound backoff exactly once, gated by congestion epoch.

  Callers must already hold `_locked_state_file(directory)` -- this helper
  does not lock itself, since both call sites (an immediate in-process
  report and a later, possibly different-process reconciliation) already
  read phase evidence and load state within their own single transaction,
  and the epoch comparison must be atomic with that same read.

  `token` is the journal identity for this exact phase attempt (a fresh
  per-acquisition token for an immediate report, or the phase's own
  token/pid+starttime identity for a stale reconciliation). Journals it as
  applied whether or not this call actually halves, so neither an immediate
  report nor a later reconciliation of the same phase can apply it twice.

  Only actually halves when `admitted_epoch` (normalized the same way as
  state's own epoch, so a missing/malformed value reads as epoch 0) still
  matches the current congestion epoch. A failure whose lease was admitted
  under an already-superseded epoch is stale: some other concurrent failure
  from the same congestion event already halved capacity and advanced the
  epoch since this lease started, so halving again would overreact to one
  underlying event counted twice (or many times, for a whole storm that
  failed together). On a match, the epoch advances even if capacity is
  already at MIN_CAPACITY and does not itself change, since the point is to
  make the rest of that storm stale, not to guarantee a numeric decrease.
  """
  slot_key = _phase_slot_key(slot_prefix, slot_index)
  state = _load_state(directory)
  applied = state["applied_abandoned_phases"]
  if applied.get(slot_key) == token:
    return state
  if _clamp_epoch(admitted_epoch) == state["congestion_epoch"]:
    state["capacity"] = max(MIN_CAPACITY, state["capacity"] // 2)
    # A classified failure is evidence the *current* capacity may already be
    # too high; an outstanding credit proving otherwise is now stale.
    state["ready_credit"] = False
    state["congestion_epoch"] = state["congestion_epoch"] + 1
  applied[slot_key] = token
  state["applied_abandoned_phases"] = applied
  _save_state(directory, state)
  return state


def record_phase_startup_failure(
    directory: str,
    *,
    slot_prefix: str,
    slot_index: int,
    token: str,
    error_kind: str,
) -> dict:
  """Back off once and bind that decision to the lease's phase evidence and
  the congestion epoch it was admitted under (see module docstring on
  failure-storm coalescing).

  A startup exception is reported while its lease owner is still alive. If
  cleanup later remains ambiguous, that same ``starting`` phase deliberately
  survives process exit for reconciliation. Persisting the exact slot/token
  with the first backoff lets reconciliation retire the stale phase without
  treating one startup exception as a second independent failure.

  The phase check and policy update share the state transaction. The caller
  still owns the slot flock, so another lease cannot replace this phase while
  the operation runs. An `error_kind` outside BACKOFF_ERROR_KINDS is not
  capacity evidence at all -- most exceptions during harness setup are not
  (a bad model name is not a host-capacity problem), and admission-wait
  timeouts must never reach this function (see module docstring) -- so it
  returns the current state unchanged without touching phase evidence.
  """
  slot_key = _phase_slot_key(slot_prefix, slot_index)
  if not _valid_phase_slot_key(slot_key):
    raise ValueError(
        "phase-bound startup failure requires a valid active-slot index"
    )
  if not isinstance(token, str) or not token:
    raise ValueError("phase-bound startup failure requires a nonempty token")

  path = _phase_path(directory, slot_prefix, slot_index)
  with _locked_state_file(directory):
    if error_kind not in BACKOFF_ERROR_KINDS:
      return _load_state(directory)

    phase = _read_phase(path)
    if (
        phase is None
        or phase.get("phase") != PHASE_STARTING
        or phase.get("token") != token
    ):
      raise SetupInfrastructureError(
          error_kind="openclaw_startup_phase_evidence_mismatch",
          phase="harness_setup",
          detail="cannot bind OpenClaw startup failure to its active lease",
      )
    return _apply_phase_backoff_transition(
        directory,
        slot_prefix=slot_prefix,
        slot_index=slot_index,
        token=token,
        admitted_epoch=phase.get("congestion_epoch"),
    )


# --- Phase records: honest crash reconciliation, token-bound ---
#
# Each phase record is stamped with a per-acquisition token generated fresh
# by the caller at grant time. Every mutation (ready/clear) is
# compare-and-act: it only touches a record whose token still matches. This
# is what makes phase tracking safe against the ABA sequence a delayed
# release callback could otherwise cause: holder A releases slot 3, holder B
# immediately acquires slot 3 and writes its own `starting` record, and only
# then does A's delayed release-time cleanup run -- without a token check
# that cleanup would delete B's fresh record for a slot B still legitimately
# holds. PID+starttime alone cannot distinguish this case: sequential leases
# in one long-running process share both.


def _phase_path(directory: str, slot_prefix: str, slot_index: int) -> str:
  return _shared_phase_path(directory, slot_index, slot_prefix)


def _is_well_formed_ready_phase(payload: dict) -> bool:
  """Whether ``payload`` is well-formed ready evidence.

  Owner liveness is intentionally checked by the caller: dead, valid ready
  evidence still proves that startup once succeeded. This shared structural
  predicate prevents reconciliation from trusting tokenless or malformed
  ``ready`` records that live ready counting already rejects.
  """
  token = payload.get("token")
  pid = payload.get("pid")
  starttime = payload.get("starttime")
  return bool(
      payload.get("phase") == PHASE_READY
      and isinstance(token, str)
      and token
      and isinstance(pid, str)
      and re.fullmatch(r"[1-9][0-9]*", pid)
      and isinstance(starttime, str)
      and re.fullmatch(r"[0-9]+", starttime)
  )


def phase_is_live_and_ready(
    directory: str, *, slot_prefix: str, slot_index: int
) -> bool:
  """Whether one occupied slot has trustworthy readiness evidence.

  The phase must carry a non-empty acquisition token and name the same
  still-live process identity that wrote it. Callers also probe
  the slot flock and only ask this for an occupied slot, so a stale phase file
  by itself can never count as readiness.
  """
  payload = _read_phase(_phase_path(directory, slot_prefix, slot_index))
  if payload is None or not _is_well_formed_ready_phase(payload):
    return False
  identity = _proc_identity(payload["pid"])
  return bool(_proc_is_alive(identity) and identity[1] == payload["starttime"])


def record_phase_starting(
    directory: str,
    *,
    slot_prefix: str,
    slot_index: int,
    pid: str,
    starttime: str,
    token: str,
) -> int:
  """Mark one just-acquired slot as pre-readiness, capturing the congestion
  epoch current at admission (see module docstring on failure-storm
  coalescing) into the phase record. Written by the holder immediately
  after acquiring the slot's flock, before any Docker work.

  Also extends the high-water mark if this index is newly the highest used,
  in the same transaction as the epoch capture and phase write (rather than
  a separate record_slot_used() call): the persisted phase is the
  authoritative source a *different* process's dead-holder reconciliation
  later reads back, so its admitted epoch must be linearized against state
  by one lock, not raced across two.

  Returns the captured epoch.
  """
  if (
      not isinstance(slot_index, int)
      or isinstance(slot_index, bool)
      or not 0 <= slot_index < SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid OpenClaw active-slot index")
  with _locked_state_file(directory):
    state = _load_state(directory)
    if slot_index > state["high_water_slot_index"]:
      state["high_water_slot_index"] = slot_index
      _save_state(directory, state)
    epoch = state["congestion_epoch"]
    atomic_write_json(
        _phase_path(directory, slot_prefix, slot_index),
        {
            "phase": PHASE_STARTING,
            "pid": pid,
            "starttime": starttime,
            "token": token,
            "congestion_epoch": epoch,
        },
        indent=2,
    )
  return epoch


def record_phase_ready(
    directory: str, *, slot_prefix: str, slot_index: int, token: str
) -> None:
  """Mark one slot as having reached real OpenClaw readiness.

  Compare-and-update: a no-op if the on-disk record's token no longer
  matches (a different, later lease already owns this index).
  """
  path = _phase_path(directory, slot_prefix, slot_index)
  payload = _read_phase(path)
  if payload is None or payload.get("token") != token:
    return
  payload["phase"] = PHASE_READY
  atomic_write_json(path, payload, indent=2)


def clear_phase(
    directory: str, *, slot_prefix: str, slot_index: int, token: str
) -> None:
  """Remove one slot's phase record on release (compare-and-delete on token)."""
  _shared_clear_phase(
      directory, slot_index=slot_index, token=token, slot_prefix=slot_prefix
  )


def reconcile_abandoned_phase(
    directory: str, *, slot_prefix: str, slot_index: int
) -> bool:
  """Reconcile stale phase evidence while the caller owns a free slot flock.

  The exclusive flock, not the PID written in a phase payload, is the
  ownership authority. Production calls this function only after it has
  acquired that slot's flock. A readable phase left behind at that point is
  stale even if it names a process which is still alive (for example, a
  failure-feedback write can fail and the same long-running runner can then
  release the slot deliberately for recovery).

  A well-formed ``ready`` record proved that startup succeeded, so it is
  removed without backoff. ``starting`` and malformed/tokenless ``ready``
  records are negative evidence: this function durably applies an idempotent
  capacity backoff before deleting the phase and returns ``True``. Callers
  must not report a second failure. It returns ``False`` when there was no
  phase or the stale record was valid ``ready`` evidence.

  Only the production ``active-slot`` namespace is accepted. The durable
  idempotence journal is deliberately bounded to that finite namespace;
  silently accepting another prefix or an out-of-range index would make a
  successful backoff disappear on the next state load and be applied twice.
  """
  slot_key = _phase_slot_key(slot_prefix, slot_index)
  if not _valid_phase_slot_key(slot_key):
    raise ValueError(
        "abandoned-phase reconciliation requires a valid active-slot index"
    )
  path = _phase_path(directory, slot_prefix, slot_index)
  payload = _read_phase(path)
  if payload is None:
    return False
  abandoned_before_ready = not _is_well_formed_ready_phase(payload)
  # A phase record without a valid token receives an identity scoped to the
  # exact slot and owner fields, so retries remain idempotent without
  # conflating distinct records.
  token = _phase_evidence_id(
      payload, slot_prefix=slot_prefix, slot_index=slot_index
  )

  if abandoned_before_ready:
    # Apply the negative evidence and its idempotence token in one atomic
    # policy-state write *before* deleting the only phase evidence. If that
    # write fails, the phase file remains and a later reconciler retries. If
    # deletion fails after the write, the persisted token prevents a second
    # backoff on retry.
    with _locked_state_file(directory):
      latest = _read_phase(path)
      if latest is None:
        return False
      latest_token = latest.get("token")
      if isinstance(latest_token, str) and latest_token:
        if latest_token != payload.get("token"):
          return False
      elif latest.get("pid") != payload.get("pid") or latest.get(
          "starttime"
      ) != payload.get("starttime"):
        return False
      _apply_phase_backoff_transition(
          directory,
          slot_prefix=slot_prefix,
          slot_index=slot_index,
          token=token,
          admitted_epoch=payload.get("congestion_epoch"),
      )

  # A ready holder's death is not a capacity failure, but its dead phase is
  # still stale. For starting holders this occurs only after the durable
  # backoff above has succeeded.
  latest = _read_phase(path)
  removed = latest is None
  if latest is not None:
    latest_token = latest.get("token")
    same_record = (
        latest_token == payload.get("token")
        if isinstance(payload.get("token"), str) and payload.get("token")
        else latest.get("pid") == payload.get("pid")
        and latest.get("starttime") == payload.get("starttime")
    )
    if same_record:
      try:
        os.remove(path)
        removed = True
      except FileNotFoundError:
        removed = True
  if abandoned_before_ready and removed:
    # The journal entry is needed only across the state-write/phase-delete
    # boundary. Once the phase is gone, prune it best-effort. If this cleanup
    # write fails, retaining an already-applied token is harmless and still
    # safer than making reconciliation fail after its essential work is done.
    try:
      with _locked_state_file(directory):
        state = _load_state(directory)
        applied = state["applied_abandoned_phases"]
        if applied.get(slot_key) == token:
          applied.pop(slot_key, None)
          state["applied_abandoned_phases"] = applied
        # _load_state() already filters entries without extant phase evidence,
        # so persist its authoritative filtered view even when this entry is
        # no longer present in the returned mapping.
        _save_state(directory, state)
    except OSError:
      pass
  return abandoned_before_ready


__all__ = [
    "BACKOFF_ERROR_KINDS",
    "DEFAULT_START_CAPACITY",
    "MAX_CAPACITY",
    "MIN_CAPACITY",
    "PHASE_READY",
    "PHASE_STARTING",
    "SLOT_INDEX_LIMIT",
    "clear_phase",
    "consume_ready_credit",
    "current_capacity",
    "current_waiting_count",
    "high_water_slot_index",
    "own_process_starttime",
    "phase_is_live_and_ready",
    "record_phase_ready",
    "record_phase_starting",
    "record_phase_startup_failure",
    "record_ready",
    "record_slot_used",
    "reconcile_abandoned_phase",
    "reconciliation_ceiling",
    "register_waiter",
    "unregister_waiter",
]
