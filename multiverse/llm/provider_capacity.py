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

"""Cross-process provider concurrency admission for MultiVerse LLM requests.

Capacity is adaptive per trusted upstream route, not a strict aggregate quota
reported by the provider and not operator-configurable. Callers must acquire a
lease for one actual provider request, never for a complete agent turn.
"""

from contextlib import AbstractContextManager
from contextlib import contextmanager
from email.utils import parsedate_to_datetime
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Iterator
from typing import Mapping
from typing import Optional

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.utils.deadline import monotonic_now

# Host-side default is UID-scoped: a fixed shared /tmp path lets the first
# user who creates it own it, and every other user's runs then fail with
# EPERM mutating that user's live state files. Deliberate cross-user sharing
# remains available through MULTIVERSE_PROVIDER_CAPACITY_DIR.
DEFAULT_CAPACITY_DIRECTORY = f"/tmp/multiverse-provider-capacity-{os.geteuid()}"
# Containers may run as a different UID than the host runner, so the runner
# mounts the host-resolved directory at this fixed container path.
CONTAINER_CAPACITY_DIRECTORY = "/tmp/multiverse-provider-capacity"


def resolve_capacity_directory(environ=None) -> str:
  """Resolve the effective capacity directory exactly once per caller."""
  source = os.environ if environ is None else environ
  return source.get(
      "MULTIVERSE_PROVIDER_CAPACITY_DIR", DEFAULT_CAPACITY_DIRECTORY
  )


_DEFAULT_SHARED_COOLDOWN_SECONDS = 5.0
_MAX_SHARED_COOLDOWN_SECONDS = 300.0
DEFAULT_PROVIDER_CAPACITY_WAIT_SECONDS = 180.0
_KEY_REPLACEMENT_AVAILABLE_ATTR = "_multiverse_key_replacement_available"
_SHARED_COOLDOWN_STATUS_CODES = frozenset({429, 503, 529})
_SHARED_COOLDOWN_KINDS = frozenset({
    "overload",
    "overloaded",
    "rate_limit",
    "resource_exhausted",
    "usage_quota",
})
# --- Adaptive capacity: AIMD-controlled concurrency per route ---
#
# Concurrency for each route (see `_route_identity`/`_pool_key` below) starts
# conservative and grows only when demonstrably saturated with real queued
# demand, shrinking immediately and only once per congestion event on
# classified overload evidence -- the same policy shape as
# multiverse/harnesses/common/{openclaw,startup}_capacity.py, but
# implemented independently here: this state lives in a directory shared
# across UIDs (root/non-root containers), keyed by a non-secret per-route
# fingerprint rather than a private per-process admission directory, so it
# cannot reuse those domains' private-directory file-safety helpers. There is
# no environment-configured concurrency ceiling; only the authoritative
# Retry-After-driven cooldown above is operator-tunable (see
# `_default_cooldown_seconds`).
DEFAULT_BOOTSTRAP_CAPACITY = 4
MIN_CAPACITY = 1
# Fixed structural safety backstop, not a target and not operator-tunable --
# matches the other dynamic controllers' identical stance (see
# openclaw_capacity.py/startup_capacity.py's module docstrings). Slot lock
# files are lazily created, so this allocates nothing up front.
_CAPACITY_SANITY_CEILING = 512
# Successful calls during this window (after any backoff) remain successes
# but do not grow capacity.
_GROWTH_COOLDOWN_SECONDS = 30.0
# If nothing has touched a route's adaptive state for this long, treat it as
# stale and reset to bootstrap rather than trusting a value that may no
# longer reflect reality.
_CAPACITY_STALE_RESET_SECONDS = 6.0 * 3600.0
_CAPACITY_SCHEMA_VERSION = 1
# Exclusive upper bound on any provider slot index -- a structural safety
# backstop against a corrupted or runaway index growing without bound.
_CAPACITY_SLOT_INDEX_LIMIT = 4096
_BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"


def _wall_clock() -> float:
  """Return unfrozen host time for state shared between processes.

  Evaluation cells intentionally freeze ``time.time()`` to the task date.
  Provider cooldown files are shared with the unfrozen host and other
  containers, so using that simulated clock makes an already-expired host
  cooldown look months long. Freezegun does not replace ``clock_gettime``.
  """
  return time.clock_gettime(time.CLOCK_REALTIME)


def _monotonic_clock() -> float:
  """Return an advancing deadline clock even inside a frozen evaluation."""
  return monotonic_now()


def ensure_capacity_directory(path: str = DEFAULT_CAPACITY_DIRECTORY) -> str:
  """Create stable world-readable slot files before Docker bind mounts them."""
  directory = Path(path)
  directory.mkdir(parents=True, exist_ok=True)
  directory.chmod(0o1777)
  return str(directory)


def is_capacity_policy_name(name: str) -> bool:
  """Return whether ``name`` is a reviewed, non-secret capacity setting.

  Provider/harness-startup/OpenClaw-active concurrency is all adaptive
  (see the module's adaptive-capacity section and
  openclaw_capacity.py/startup_capacity.py) and has no environment-
  configured ceiling to forward -- only admission-wait bounds and the
  default cooldown duration are operator-configurable. This is a public
  predicate (not inlined into `capacity_policy_environment`) because
  credentials/views.py also needs to recognize these names when building a
  redacted environment snapshot.
  """
  return (
      name
      in {
          "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS",
          "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS",
          "MULTIVERSE_PROVIDER_CAPACITY_WAIT",
          "MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS",
      }
      or re.fullmatch(
          r"MULTIVERSE_[A-Z0-9_]+_DEFAULT_COOLDOWN_SECONDS",
          name,
      )
      is not None
  )


def capacity_policy_environment(
    environ: Mapping[str, str] | None = None,
) -> dict[str, str]:
  """Return the narrow, non-secret capacity policy safe to pass to workers."""
  source = os.environ if environ is None else environ
  selected = {}
  for name, value in source.items():
    if is_capacity_policy_name(name):
      selected[name] = value
  return dict(sorted(selected.items()))


def provider_for_client(client) -> str:
  """Derive a stable capacity namespace from a first-party client object."""
  logical_provider = str(getattr(client, "logical_provider", "")).lower()
  if logical_provider:
    return logical_provider
  module = type(client).__module__.lower()
  if "openrouter" in module:
    return "openrouter"
  if "anthropic" in module:
    return "anthropic"
  if "gemini" in module:
    return "google"
  if "openai" in module:
    return "openai"
  model_name = str(getattr(client, "model_name", ""))
  if "/" in model_name:
    return model_name.split("/", 1)[0].lower()
  return "unknown"


def _route_fingerprint_suffix(client) -> str:
  """Non-secret hash distinguishing quota pools that share one bare
  provider name -- different API endpoints, GCP projects/regions, or
  credential pools often have independent upstream rate limits, and
  collapsing them onto one bare provider name would let one route's
  failures throttle or back off an unrelated route's capacity. Every field
  folded in here is already non-secret (an endpoint URL, a cloud
  project/region identifier, or a `credential_pool_id` fingerprint set by
  `RotatingKeyMixin._init_rotation` -- see key_rotation.py) -- the raw API
  key itself is never read.

  Deliberately excludes `model_name`: many providers rate-limit at the
  account/key level shared across every model. Including it would split
  cooldown evidence for requests that use the same account and endpoint.
  """
  parts = (
      str(getattr(client, "api_base", "") or ""),
      str(getattr(client, "_base_url", "") or ""),
      str(getattr(client, "_vertex_project", "") or ""),
      str(getattr(client, "_vertex_location", "") or ""),
      str(getattr(client, "credential_pool_id", "") or ""),
  )
  canonical = "\x1f".join(parts)
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _route_identity(provider: str, client) -> str:
  """Return a non-secret identity for one upstream quota route."""
  safe_provider = re.sub(r"[^a-z0-9]", "_", provider.lower())
  return f"{safe_provider}_{_route_fingerprint_suffix(client)}"


_pool_key = _route_identity


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
  seen: set[int] = set()
  current: BaseException | None = exc
  while current is not None and id(current) not in seen:
    seen.add(id(current))
    yield current
    current = current.__cause__ or current.__context__


def _structured_http_status(exc: BaseException) -> int | None:
  """Read numeric status fields only; provider prose has no authority."""
  for current in _exception_chain(exc):
    for candidate in (
        getattr(current, "http_status", None),
        getattr(current, "status_code", None),
        getattr(getattr(current, "response", None), "status_code", None),
    ):
      if type(candidate) is int and 100 <= candidate <= 599:
        return candidate
  return None


def _parse_retry_after(value: object) -> float | None:
  if type(value) in {int, float}:
    seconds = float(value)
  elif isinstance(value, str):
    stripped = value.strip()
    try:
      seconds = float(stripped)
    except ValueError:
      try:
        retry_at = parsedate_to_datetime(stripped)
        seconds = retry_at.timestamp() - _wall_clock()
      except (TypeError, ValueError, OverflowError):
        return None
  else:
    return None
  if not math.isfinite(seconds) or seconds < 0:
    return None
  return min(seconds, _MAX_SHARED_COOLDOWN_SECONDS)


def _structured_retry_after(exc: BaseException) -> float | None:
  """Read Retry-After from SDK response headers without retaining headers."""
  for current in _exception_chain(exc):
    response = getattr(current, "response", None)
    headers = getattr(response, "headers", None)
    get_header = getattr(headers, "get", None)
    if callable(get_header):
      for name in ("Retry-After", "retry-after"):
        try:
          parsed = _parse_retry_after(get_header(name))
        except Exception:  # A third-party header container may reject access.
          parsed = None
        if parsed is not None:
          return parsed
    parsed = _parse_retry_after(getattr(current, "retry_after", None))
    if parsed is not None:
      return parsed
  return None


def _default_cooldown_seconds(provider: str) -> float:
  safe = re.sub(r"[^A-Z0-9]", "_", provider.upper())
  raw = os.environ.get(
      f"MULTIVERSE_{safe}_DEFAULT_COOLDOWN_SECONDS",
      os.environ.get(
          "MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS",
          str(_DEFAULT_SHARED_COOLDOWN_SECONDS),
      ),
  )
  try:
    seconds = float(raw)
  except (TypeError, ValueError):
    seconds = _DEFAULT_SHARED_COOLDOWN_SECONDS
  return max(0.0, min(seconds, _MAX_SHARED_COOLDOWN_SECONDS))


def _cooldown_seconds_for_exception(
    exc: BaseException, provider: str
) -> float | None:
  # A first-party client has already attributed this failure to the exact key
  # used by the request and successfully selected a different key.  Cooling the
  # route here would block that healthy replacement because route identity is
  # intentionally stable across a rotating pool.  If the replacement shares
  # the same exhausted upstream quota it will fail in turn, at which point no
  # further replacement is available and the normal route-wide cooldown and
  # AIMD backoff apply.
  if any(
      getattr(current, _KEY_REPLACEMENT_AVAILABLE_ATTR, False) is True
      for current in _exception_chain(exc)
  ):
    return None
  status = _structured_http_status(exc)
  trusted_kind = None
  for current in _exception_chain(exc):
    if isinstance(current, EvaluationDispositionError):
      if current.disposition != "transient_infra":
        continue
      trusted_kind = current.error_kind
      break
  if status not in _SHARED_COOLDOWN_STATUS_CODES and (
      trusted_kind not in _SHARED_COOLDOWN_KINDS
  ):
    return None
  retry_after = _structured_retry_after(exc)
  if retry_after is not None:
    return retry_after
  return _default_cooldown_seconds(provider)


def _cooldown_path(directory: str, provider: str) -> str:
  safe_provider = re.sub(r"[^a-z0-9]", "_", provider.lower())
  return os.path.join(directory, f"{safe_provider}-cooldown.lock")


def _open_shared_regular_file(path: str, access_flags: int) -> int:
  """Open or atomically create one file in the shared sticky directory.

  Linux ``fs.protected_regular`` rejects ``O_CREAT`` when a process opens an
  existing file owned by another uid in a mode-1777 directory.  The host runner
  and rootful/non-root evaluator containers intentionally share this directory,
  so creation and ordinary opening must be separate operations.
  """
  common_flags = access_flags | getattr(os, "O_CLOEXEC", 0)
  if hasattr(os, "O_NOFOLLOW"):
    common_flags |= os.O_NOFOLLOW
  # Avoid blocking if an unexpected FIFO is planted in the shared directory;
  # the fstat check below accepts regular files only.
  common_flags |= getattr(os, "O_NONBLOCK", 0)
  permission_deadline = _monotonic_clock() + 1.0

  while True:
    created = False
    try:
      descriptor = os.open(path, common_flags)
    except PermissionError as permission_error:
      # A creator may have published the file just before it widens the mode.
      # Retry only that regular-file race, never symlinks or special files.
      try:
        planted_mode = os.lstat(path).st_mode
      except FileNotFoundError:
        if _monotonic_clock() >= permission_deadline:
          raise permission_error
        continue
      except OSError:
        raise
      if (
          not stat.S_ISREG(planted_mode)
          or _monotonic_clock() >= permission_deadline
      ):
        raise
      time.sleep(0.01)
      continue
    except FileNotFoundError:
      try:
        descriptor = os.open(
            path,
            common_flags | os.O_CREAT | os.O_EXCL,
            0o666,
        )
        created = True
      except FileExistsError:
        # Another process won the create race. Retry the ordinary open so
        # ``O_CREAT`` is never applied to its now-existing file.
        continue

    try:
      descriptor_stat = os.fstat(descriptor)
      if not stat.S_ISREG(descriptor_stat.st_mode):
        raise OSError(f"shared capacity path is not a regular file: {path}")
      # A newly created file must become cross-uid usable. An already-existing
      # foreign file may deny chmod even though this descriptor is usable.
      try:
        os.fchmod(descriptor, 0o666)
      except PermissionError:
        if created or descriptor_stat.st_uid == os.geteuid():
          raise
      return descriptor
    except BaseException:
      try:
        if created:
          try:
            os.unlink(path)
          except FileNotFoundError:
            pass
      finally:
        os.close(descriptor)
      raise


def _open_cooldown_file(directory: str, provider: str):
  descriptor = _open_shared_regular_file(
      _cooldown_path(directory, provider), os.O_RDWR
  )
  return os.fdopen(descriptor, "r+b", buffering=0)


def _read_expiry(file) -> float:
  file.seek(0)
  try:
    return float(file.read(64).decode("ascii"))
  except (UnicodeDecodeError, ValueError):
    return 0.0


def _extend_shared_cooldown(
    directory: str, provider: str, seconds: float
) -> None:
  if seconds <= 0:
    return
  with _open_cooldown_file(directory, provider) as file:
    fcntl.flock(file.fileno(), fcntl.LOCK_EX)
    try:
      expiry = max(_read_expiry(file), _wall_clock() + seconds)
      file.seek(0)
      file.truncate()
      file.write(f"{expiry:.6f}\n".encode("ascii"))
      os.fsync(file.fileno())
    finally:
      fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _wait_for_shared_cooldown(
    directory: str, provider: str, deadline: float
) -> None:
  while True:
    remaining = _shared_cooldown_remaining(directory, provider)
    if remaining <= 0:
      return
    monotonic_remaining = deadline - _monotonic_clock()
    if monotonic_remaining <= 0 or remaining > monotonic_remaining:
      raise TransientInfrastructureError(
          error_kind="provider_cooldown_wait",
          phase="model_call",
          detail=f"timed out waiting for the {provider} provider cooldown",
      )
    time.sleep(min(remaining, 0.25))


def _shared_cooldown_remaining(directory: str, provider: str) -> float:
  with _open_cooldown_file(directory, provider) as file:
    fcntl.flock(file.fileno(), fcntl.LOCK_SH)
    try:
      return max(0.0, _read_expiry(file) - _wall_clock())
    finally:
      fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _read_boot_id() -> str:
  """Return this host's boot-unique ID, or "" if unavailable. Duplicated
  from multiverse/harnesses/common/{openclaw,startup}_capacity.py."""
  try:
    return Path(_BOOT_ID_PATH).read_text(encoding="utf-8").strip()
  except OSError:
    return ""


def _clamp_int(value: object, default: int, minimum: int, maximum: int) -> int:
  if not isinstance(value, int) or isinstance(value, bool):
    return default
  return max(minimum, min(value, maximum))


def _clamp_capacity(value: object) -> int:
  return _clamp_int(
      value,
      min(DEFAULT_BOOTSTRAP_CAPACITY, _CAPACITY_SANITY_CEILING),
      MIN_CAPACITY,
      _CAPACITY_SANITY_CEILING,
  )


def _clamp_high_water(value: object) -> int:
  return _clamp_int(value, -1, -1, _CAPACITY_SLOT_INDEX_LIMIT - 1)


def _clamp_epoch(value: object) -> int:
  if not isinstance(value, int) or isinstance(value, bool) or value < 0:
    return 0
  return value


def _clamp_realtime(value: object) -> float:
  """Reject non-finite values outright: a persisted infinite cooldown would
  suppress growth forever, and an infinite or NaN last-activity value would
  defeat the stale-reset check entirely."""
  if not isinstance(value, (int, float)) or isinstance(value, bool):
    return 0.0
  parsed = float(value)
  return parsed if math.isfinite(parsed) else 0.0


def _fresh_capacity_state(boot_id: str, *, now: float) -> dict:
  return {
      "schema_version": _CAPACITY_SCHEMA_VERSION,
      "boot_id": boot_id,
      "capacity": min(DEFAULT_BOOTSTRAP_CAPACITY, _CAPACITY_SANITY_CEILING),
      "congestion_epoch": 0,
      "cooldown_until_realtime": 0.0,
      "last_activity_realtime": now,
  }


def _validated_capacity_state(state: dict) -> dict:
  now = _wall_clock()
  boot_id = _read_boot_id()
  if (
      not isinstance(state, dict)
      or state.get("schema_version") != _CAPACITY_SCHEMA_VERSION
      or state.get("boot_id") != boot_id
  ):
    state = _fresh_capacity_state(boot_id, now=now)
  else:
    state["capacity"] = _clamp_capacity(state.get("capacity"))
    state["congestion_epoch"] = _clamp_epoch(state.get("congestion_epoch"))
    state["cooldown_until_realtime"] = _clamp_realtime(
        state.get("cooldown_until_realtime")
    )
    state["last_activity_realtime"] = _clamp_realtime(
        state.get("last_activity_realtime")
    )
  if now - state["last_activity_realtime"] > _CAPACITY_STALE_RESET_SECONDS:
    state["capacity"] = min(
        DEFAULT_BOOTSTRAP_CAPACITY, _CAPACITY_SANITY_CEILING
    )
    state["cooldown_until_realtime"] = 0.0
    state["congestion_epoch"] = state["congestion_epoch"] + 1
    state["last_activity_realtime"] = now
  return state


def _capacity_state_path(directory: str, route_identity: str) -> str:
  return os.path.join(directory, f"{route_identity}-capacity-state.json")


def _read_json_state(file) -> dict:
  file.seek(0)
  try:
    raw = file.read()
    if not raw:
      return {}
    state = json.loads(raw.decode("utf-8"))
    return state if isinstance(state, dict) else {}
  except (UnicodeDecodeError, ValueError):
    return {}


def _write_json_state(file, state: dict) -> None:
  payload = json.dumps(state).encode("utf-8")
  file.seek(0)
  file.truncate()
  file.write(payload)
  os.fsync(file.fileno())


@contextmanager
def _locked_json_state(path: str, validate) -> Iterator[dict]:
  descriptor = _open_shared_regular_file(path, os.O_RDWR)
  with os.fdopen(descriptor, "r+b", buffering=0) as file:
    fcntl.flock(file.fileno(), fcntl.LOCK_EX)
    try:
      state = validate(_read_json_state(file))
      yield state
      _write_json_state(file, state)
    finally:
      fcntl.flock(file.fileno(), fcntl.LOCK_UN)


def _locked_capacity_state(
    directory: str, route_identity: str
) -> AbstractContextManager[dict]:
  """Hold one exclusive flock across a read-modify-write of one route's
  adaptive-capacity state (capacity/congestion epoch/cooldown activity --
  NOT the physical slot-pool bookkeeping, see `_locked_pool_state`),
  locking the state file's own descriptor directly -- mirroring
  `_extend_shared_cooldown`'s identical pattern -- rather than a separate
  companion lock file.

  Keyed by `route_identity` so the congestion epoch, capacity, and
  backoff/growth evidence remain atomic for one upstream quota route.
  """
  return _locked_json_state(
      _capacity_state_path(directory, route_identity),
      _validated_capacity_state,
  )


def current_capacity(directory: str, route_identity: str) -> int:
  """Live-read the current capacity value shared by this route's pools."""
  with _locked_capacity_state(directory, route_identity) as state:
    return state["capacity"]


def current_congestion_epoch(directory: str, route_identity: str) -> int:
  """Live-read the current congestion epoch, to capture at admission time
  (see `record_backoff`'s docstring on failure-storm coalescing)."""
  with _locked_capacity_state(directory, route_identity) as state:
    return state["congestion_epoch"]


def record_success(
    directory: str, route_identity: str, *, live_in_flight: int, waiting: int
) -> dict:
  """One provider call completed successfully. Possibly grow this route's
  shared capacity by exactly one step.

  `live_in_flight` and `waiting` must both come from a fresh,
  independently-observed snapshot of the *calling pool* taken at this
  moment -- never derived from how many slots are already admitted, which
  would be circular. Growth requires both saturation (every current slot
  genuinely busy) and a real queued waiter; a success with idle capacity
  or no one waiting behind it is not evidence more concurrency is needed.
  Growth is suppressed during the post-backoff cooldown even when both
  conditions hold, but the success still counts as activity for the
  stale-reset clock.
  """
  with _locked_capacity_state(directory, route_identity) as state:
    now = _wall_clock()
    state["last_activity_realtime"] = now
    live_in_flight = max(0, live_in_flight)
    waiting = max(0, waiting)
    in_cooldown = now < state["cooldown_until_realtime"]
    if not in_cooldown and live_in_flight >= state["capacity"] and waiting > 0:
      state["capacity"] = min(_CAPACITY_SANITY_CEILING, state["capacity"] + 1)
  return state


def record_backoff(
    directory: str, route_identity: str, *, admitted_epoch: int
) -> dict:
  """One classified overload failure. Back off this route's shared capacity
  immediately -- but only if `admitted_epoch` (captured when this lease was
  admitted) still matches the current epoch. A failure from a lease
  admitted under an already-superseded epoch is stale: some other
  concurrent failure already halved capacity and advanced the epoch since
  this lease started, so applying a second halving here would overreact to
  one underlying congestion event counted twice (or many times, for a
  whole burst that failed together).

  Keyed by `route_identity`: concurrent failures admitted under the same
  epoch represent one congestion event and therefore halve capacity once.
  """
  with _locked_capacity_state(directory, route_identity) as state:
    now = _wall_clock()
    state["last_activity_realtime"] = now
    if admitted_epoch == state["congestion_epoch"]:
      state["capacity"] = max(MIN_CAPACITY, state["capacity"] // 2)
      state["congestion_epoch"] = state["congestion_epoch"] + 1
      state["cooldown_until_realtime"] = now + _GROWTH_COOLDOWN_SECONDS
  return state


# --- Per-pool physical-slot bookkeeping ---
#
# The high-water mark tracks which physical slot-lock-file indices have
# actually been used for one route. This bookkeeping remains separate from
# the route-scoped adaptive-capacity state above.


def _fresh_pool_state(boot_id: str, *, now: float) -> dict:
  return {
      "schema_version": _CAPACITY_SCHEMA_VERSION,
      "boot_id": boot_id,
      "high_water_slot_index": -1,
      "last_activity_realtime": now,
  }


def _validated_pool_state(state: dict) -> dict:
  boot_id = _read_boot_id()
  if (
      not isinstance(state, dict)
      or state.get("schema_version") != _CAPACITY_SCHEMA_VERSION
      or state.get("boot_id") != boot_id
  ):
    return _fresh_pool_state(boot_id, now=_wall_clock())
  state["high_water_slot_index"] = _clamp_high_water(
      state.get("high_water_slot_index")
  )
  state["last_activity_realtime"] = _clamp_realtime(
      state.get("last_activity_realtime")
  )
  return state


def _pool_state_path(directory: str, pool_key: str) -> str:
  return os.path.join(directory, f"{pool_key}-pool-state.json")


def _locked_pool_state(
    directory: str, pool_key: str
) -> AbstractContextManager[dict]:
  """Hold one exclusive flock across a read-modify-write of one physical
  slot pool's high-water bookkeeping. See module note above on why this is
  pool-scoped, not route-scoped."""
  return _locked_json_state(
      _pool_state_path(directory, pool_key),
      _validated_pool_state,
  )


def high_water_slot_index(directory: str, pool_key: str) -> int:
  with _locked_pool_state(directory, pool_key) as state:
    return state["high_water_slot_index"]


def record_slot_used(directory: str, pool_key: str, slot_index: int) -> None:
  if (
      not isinstance(slot_index, int)
      or isinstance(slot_index, bool)
      or not 0 <= slot_index < _CAPACITY_SLOT_INDEX_LIMIT
  ):
    raise ValueError("invalid provider capacity slot index")
  with _locked_pool_state(directory, pool_key) as state:
    state["last_activity_realtime"] = _wall_clock()
    if slot_index > state["high_water_slot_index"]:
      state["high_water_slot_index"] = slot_index


# --- Waiter tracking: independent evidence a growth decision needs demand
# actually queued right now, not merely inferred from the high-water mark
# (which can only ever reach as high as capacity has already permitted). ---

_WAITER_PREFIX = "waiting-"
_WAITER_SUFFIX = ".marker.json"


def _waiter_path(directory: str, pool_key: str, waiter_id: str) -> str:
  return os.path.join(
      directory, f"{pool_key}-{_WAITER_PREFIX}{waiter_id}{_WAITER_SUFFIX}"
  )


_WAITER_REGISTRATION_ATTEMPTS = 8
_WAITER_COLLISION_ERRORS = (BlockingIOError, FileExistsError, FileNotFoundError)


def _fresh_waiter_id() -> str:
  """Draw a waiter id from entropy the simulated-API content cannot patch.

  The dataset's ``common_utils`` eagerly installs a seeded ``random.Random``
  as ``sys.modules["secrets"]`` (and patches ``uuid4``) for reproducible
  fixture ids. In LLM mode that content shares the evaluator process with this
  module, so seeded ``secrets.token_hex`` values can collide across concurrent
  containers. ``os.urandom`` is a kernel read and is not patched.
  """
  return os.urandom(8).hex()


def register_waiter(directory: str, pool_key: str) -> tuple[str, int]:
  """Publish a lock-backed lease while this caller waits for a provider slot.

  Container PIDs are namespace-local (evaluator workers are commonly PID 1),
  so a PID/start-time marker cannot establish liveness across containers. A
  held flock is shared through the mounted capacity directory and is released
  by the kernel if the waiting process exits.

  A colliding id (another registrant already owns the same ``.registering``
  file or marker) is re-drawn a bounded number of times. The marker is
  published with ``os.link`` so a duplicate id can never silently replace a
  live waiter's marker the way ``os.rename`` would.
  """
  for _ in range(_WAITER_REGISTRATION_ATTEMPTS):
    waiter_id = _fresh_waiter_id()
    path = _waiter_path(directory, pool_key, waiter_id)
    unpublished_path = f"{path}.registering"
    descriptor = _open_shared_regular_file(unpublished_path, os.O_RDWR)
    try:
      fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
      os.write(descriptor, b'{"schema_version": 1}\n')
      os.link(unpublished_path, path)
    except _WAITER_COLLISION_ERRORS as collision:
      # Another registrant holds this ``.registering`` file (flock busy), has
      # already published it (ENOENT), or already owns the marker (EEXIST).
      # Only on EEXIST do we hold the exclusive flock -- a live registrant on
      # the same temp file would have failed LOCK_NB first -- so only then is
      # it safe to remove our temp file. Otherwise leave it: it may be the
      # winner's. Either way release our descriptor and draw a fresh id.
      if isinstance(collision, FileExistsError):
        try:
          os.remove(unpublished_path)
        except FileNotFoundError:
          pass
      os.close(descriptor)
      continue
    except BaseException:
      try:
        os.remove(unpublished_path)
      except FileNotFoundError:
        pass
      os.close(descriptor)
      raise
    try:
      os.unlink(unpublished_path)
    except FileNotFoundError:
      pass
    return waiter_id, descriptor
  raise TransientInfrastructureError(
      error_kind="provider_capacity_waiter_registration",
      phase="model_call",
      detail=(
          "could not register a provider-capacity waiter after"
          f" {_WAITER_REGISTRATION_ATTEMPTS} colliding ids"
      ),
  )


def unregister_waiter(
    directory: str, pool_key: str, waiter: tuple[str, int]
) -> None:
  waiter_id, descriptor = waiter
  try:
    os.remove(_waiter_path(directory, pool_key, waiter_id))
  except FileNotFoundError:
    pass
  finally:
    fcntl.flock(descriptor, fcntl.LOCK_UN)
    os.close(descriptor)


def current_waiting_count(directory: str, pool_key: str) -> int:
  """Count live lock-backed waiters and remove unlocked crash remnants."""
  prefix = f"{pool_key}-{_WAITER_PREFIX}"
  try:
    names = os.listdir(directory)
  except OSError:
    return 0
  waiting = 0
  for name in names:
    if not (name.startswith(prefix) and name.endswith(_WAITER_SUFFIX)):
      continue
    path = os.path.join(directory, name)
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    if hasattr(os, "O_NOFOLLOW"):
      flags |= os.O_NOFOLLOW
    try:
      descriptor = os.open(path, flags)
    except OSError:
      continue
    try:
      if not stat.S_ISREG(os.fstat(descriptor).st_mode):
        continue
      try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
      except BlockingIOError:
        waiting += 1
        continue
      try:
        os.remove(path)
      except FileNotFoundError:
        pass
      finally:
        fcntl.flock(descriptor, fcntl.LOCK_UN)
    finally:
      os.close(descriptor)
  return waiting


def _count_live_provider_slots(
    directory: str, pool_key: str, upper_bound: int
) -> int:
  """Count currently-held provider slots in `range(upper_bound)` by probing
  each with a non-blocking exclusive flock attempt; a slot found free is
  released immediately since this is read-only counting, not admission."""
  count = 0
  for index in range(upper_bound):
    slot_path = os.path.join(directory, f"{pool_key}-slot-{index:02d}.lock")
    descriptor = _open_shared_regular_file(slot_path, os.O_RDONLY)
    candidate = os.fdopen(descriptor, "rb")
    try:
      fcntl.flock(candidate.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
      count += 1
      candidate.close()
      continue
    fcntl.flock(candidate.fileno(), fcntl.LOCK_UN)
    candidate.close()
  return count


class ProviderCapacityLease:
  """Handle yielded by `with provider_capacity(...) as lease:` for callers
  that observe overload evidence out-of-band -- after the provider call
  already returned a response, rather than through a raised exception --
  while this lease is still held (see provider_proxy.py, which forwards a
  raw HTTP status instead of raising). A lease with no route/epoch identity
  (the `capacity=` test pin's lease) makes `report_overload_evidence` a
  no-op, matching that path's zero-adaptive-side-effect contract.
  """

  def __init__(
      self,
      *,
      directory: Optional[str] = None,
      route_identity: Optional[str] = None,
      admitted_epoch: Optional[int] = None,
  ):
    self._directory = directory
    self._route_identity = route_identity
    self._admitted_epoch = admitted_epoch

  def report_overload_evidence(self) -> None:
    """Apply the same epoch-coalesced backoff a classified in-band failure
    would, using the epoch captured when this lease was admitted."""
    if self._directory is None:
      return
    record_backoff(
        self._directory,
        self._route_identity,
        admitted_epoch=self._admitted_epoch,
    )


def publish_provider_http_cooldown(
    client,
    *,
    status_code: int,
    retry_after: object = None,
    lease: Optional["ProviderCapacityLease"] = None,
) -> bool:
  """Publish a trusted HTTP overload response before releasing its slot.

  Native MultiVerse clients report overload through structured exceptions, so
  :func:`provider_capacity` can publish the cooldown while unwinding.  The
  harness attempt proxy instead observes a real upstream HTTP response and
  must forward that response to the harness SDK.  This helper gives that
  trusted transport boundary the equivalent structured path without parsing
  provider or model prose. Pass the `lease` yielded by the still-open
  `provider_capacity()` call this response belongs to so the same
  epoch-coalesced adaptive-capacity backoff applies as it would for an
  in-band classified failure -- not just the cooldown extension.

  Returns whether ``status_code`` selected a shared-cooldown policy.
  """
  if (
      type(status_code) is not int
      or status_code not in _SHARED_COOLDOWN_STATUS_CODES
  ):
    return False
  provider = provider_for_client(client)
  route_identity = _route_identity(provider, client)
  seconds = _parse_retry_after(retry_after)
  if seconds is None:
    seconds = _default_cooldown_seconds(provider)
  directory = resolve_capacity_directory()
  ensure_capacity_directory(directory)
  _extend_shared_cooldown(directory, route_identity, seconds)
  if lease is not None:
    lease.report_overload_evidence()
  return True


@contextmanager
def provider_capacity(
    client, *, deadline: float | None = None, capacity: int | None = None
):
  """Hold one provider slot for one attempt within an optional deadline.

  ``deadline`` uses :func:`_monotonic_clock`'s clock. It lets an owning
  request budget ensure admission cannot consume the time reserved for the
  actual provider transport. The environment wait remains a secondary cap.

  Concurrency is adaptive by default: it starts conservative (see
  `DEFAULT_BOOTSTRAP_CAPACITY`) and adapts to observed saturation/overload
  evidence per route (see the module's adaptive-capacity section). Passing
  an explicit `capacity` pins it to that exact static value instead -- a
  test-only hook for deterministic admission behavior, with zero
  adaptive-policy side effects (no waiter markers, no growth/backoff
  evaluation, no adaptive state file touched at all): production never does
  this. The authoritative Retry-After-driven cooldown still applies in
  either case -- it predates and is independent of adaptive capacity.

  Yields a `ProviderCapacityLease` that a caller observing overload
  out-of-band (e.g. a raw HTTP status, not a raised exception) can pass to
  `publish_provider_http_cooldown` so that evidence also feeds adaptive
  backoff, not just the cooldown.
  """
  provider = provider_for_client(client)
  route_identity = _route_identity(provider, client)
  directory = resolve_capacity_directory()
  ensure_capacity_directory(directory)
  raw_timeout = os.environ.get(
      "MULTIVERSE_PROVIDER_CAPACITY_WAIT",
      str(DEFAULT_PROVIDER_CAPACITY_WAIT_SECONDS),
  )
  try:
    timeout = float(raw_timeout)
  except (TypeError, ValueError):
    timeout = DEFAULT_PROVIDER_CAPACITY_WAIT_SECONDS
  if not math.isfinite(timeout) or timeout <= 0:
    timeout = DEFAULT_PROVIDER_CAPACITY_WAIT_SECONDS
  configured_deadline = _monotonic_clock() + timeout
  if deadline is None:
    effective_deadline = configured_deadline
  else:
    if not isinstance(deadline, (int, float)) or not math.isfinite(deadline):
      raise ValueError("provider capacity deadline must be finite")
    effective_deadline = min(configured_deadline, float(deadline))
  if effective_deadline <= _monotonic_clock():
    raise TransientInfrastructureError(
        error_kind="provider_capacity_wait",
        phase="model_call",
        detail=f"the {provider} provider deadline expired before admission",
    )
  _wait_for_shared_cooldown(directory, route_identity, effective_deadline)

  # When `capacity` is provided, run as a static test hook: fixed-capacity
  # admission with zero adaptive-policy side effects, mirroring
  # harness_startup_admission's identical pattern (see
  # multiverse/harnesses/common/startup_admission.py) -- no waiter
  # registration, no growth/backoff evaluation, no adaptive state file
  # touched. Production never pins capacity. Slot naming still uses the
  # route-fingerprinted pool key (not the bare namespace) so a pinned test
  # contends on the exact same physical slots production would use.
  adaptive = capacity is None
  pool_key = _pool_key(provider, client)
  waiter = register_waiter(directory, pool_key) if adaptive else None
  held = None
  index = None
  admitted_epoch = None
  try:
    while held is None:
      live_capacity = (
          current_capacity(directory, route_identity) if adaptive else capacity
      )
      for candidate_index in range(live_capacity):
        slot_path = os.path.join(
            directory, f"{pool_key}-slot-{candidate_index:02d}.lock"
        )
        descriptor = _open_shared_regular_file(slot_path, os.O_RDONLY)
        candidate = os.fdopen(descriptor, "rb")
        try:
          fcntl.flock(candidate.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
          candidate.close()
          continue
        held = candidate
        index = candidate_index
        break
      if held is not None:
        # A process may have checked the cooldown before blocking on the
        # last slot, while its owner then received a 429 and published a
        # cooldown. Recheck after admission -- the failing owner writes
        # before releasing its slot, so a waiter cannot slip through that
        # hand-off boundary.
        if _shared_cooldown_remaining(directory, route_identity) <= 0:
          if adaptive:
            admitted_epoch = current_congestion_epoch(directory, route_identity)
            record_slot_used(directory, pool_key, index)
          break
        fcntl.flock(held.fileno(), fcntl.LOCK_UN)
        held.close()
        held = None
        index = None
        _wait_for_shared_cooldown(directory, route_identity, effective_deadline)
        continue
      if _monotonic_clock() >= effective_deadline:
        raise TransientInfrastructureError(
            error_kind="provider_capacity_wait",
            phase="model_call",
            detail=f"timed out waiting for a {provider} provider slot",
        )
      time.sleep(0.05)
  finally:
    if waiter is not None:
      unregister_waiter(directory, pool_key, waiter)

  lease = (
      ProviderCapacityLease(
          directory=directory,
          route_identity=route_identity,
          admitted_epoch=admitted_epoch,
      )
      if adaptive
      else ProviderCapacityLease()
  )
  try:
    yield lease
  except BaseException as error:
    cooldown = _cooldown_seconds_for_exception(error, provider)
    if cooldown is not None:
      _extend_shared_cooldown(directory, route_identity, cooldown)
      if adaptive:
        record_backoff(directory, route_identity, admitted_epoch=admitted_epoch)
    raise
  else:
    if adaptive:
      upper_bound = max(
          current_capacity(directory, route_identity),
          high_water_slot_index(directory, pool_key) + 1,
      )
      live_in_flight = _count_live_provider_slots(
          directory, pool_key, upper_bound
      )
      waiting = current_waiting_count(directory, pool_key)
      record_success(
          directory,
          route_identity,
          live_in_flight=live_in_flight,
          waiting=waiting,
      )
  finally:
    fcntl.flock(held.fileno(), fcntl.LOCK_UN)
    held.close()


__all__ = [
    "DEFAULT_BOOTSTRAP_CAPACITY",
    "DEFAULT_PROVIDER_CAPACITY_WAIT_SECONDS",
    "CONTAINER_CAPACITY_DIRECTORY",
    "DEFAULT_CAPACITY_DIRECTORY",
    "MIN_CAPACITY",
    "ProviderCapacityLease",
    "capacity_policy_environment",
    "current_capacity",
    "ensure_capacity_directory",
    "is_capacity_policy_name",
    "publish_provider_http_cooldown",
    "provider_capacity",
    "provider_for_client",
    "resolve_capacity_directory",
]
