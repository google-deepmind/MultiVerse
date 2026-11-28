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

"""API key rotation pool for LLM providers.

Each provider (Gemini, Claude, OpenAI, ...) can be configured with a
comma-separated list of keys via the `*_API_KEYS` env vars (e.g.
`GEMINI_API_KEYS=key_a,key_b,key_c`). When a key hits a rate-limit or
overload error, it is placed on a short cooldown and subsequent calls
fall through to the next available key in the pool.

Keys flow as data: callers use `resolve_api_keys(env_var_name)` to obtain
a `list[str]` (with one element for a single-key `*_API_KEY` var)
and pass it to a client constructor, which builds its own `KeyRotator`.
With a single-key env var, the resolver returns `[key]`, the rotator has
size 1, and `swap_key()` is a no-op.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from typing import Optional

from multiverse.exceptions import has_terminal_google_403_reason
from multiverse.exceptions import KEY_POOL_EXHAUSTED_ATTR
from multiverse.exceptions import RETRY_BUDGET_EXHAUSTED_ATTR

_DEFAULT_COOLDOWN_SECONDS = 120
KEY_ROTATION_HANDLED_ATTR = "_multiverse_key_rotation_handled"
KEY_REPLACEMENT_AVAILABLE_ATTR = "_multiverse_key_replacement_available"
# Set beside KEY_ROTATION_HANDLED_ATTR when, after attributing this failure,
# every key of a multi-key pool is cooling or disabled. A retry may still run
# on the soonest-to-recover key; the mark tells the disposition classifier that
# the failure that finally propagates was not one lane's isolated pressure.


def _parse_keys(raw: Optional[str]) -> list[str]:
  """Split a comma-separated env value into a clean list of keys."""
  if not raw:
    return []
  return [k.strip() for k in raw.split(",") if k.strip()]


def _read_env(var_name: str) -> Optional[str]:
  """Look up a var via EnvConfig first (the codebase's source of truth, since it
  loads from .env), then fall back to os.environ for vars EnvConfig doesn't track.
  """
  try:
    from multiverse.credentials.views import get_active_credential_snapshot

    snapshot = get_active_credential_snapshot()
    if snapshot is not None:
      return snapshot.environment.get(var_name)
  except ImportError:
    pass
  try:
    from multiverse.credentials.environment import EnvConfig

    value = getattr(EnvConfig, var_name, None)
    if value:
      return value
  except Exception:
    # Tests or callers that don't import EnvConfig still fall back to os.getenv.
    pass
  return os.getenv(var_name)


def _read_cooldown_seconds() -> int:
  raw = _read_env("KEY_ROTATION_COOLDOWN_SECONDS")
  if not raw:
    return _DEFAULT_COOLDOWN_SECONDS
  try:
    value = int(raw)
    return value if value > 0 else _DEFAULT_COOLDOWN_SECONDS
  except ValueError:
    print(
        f"Invalid KEY_ROTATION_COOLDOWN_SECONDS={raw!r}, "
        f"using default {_DEFAULT_COOLDOWN_SECONDS}s"
    )
    return _DEFAULT_COOLDOWN_SECONDS


class KeyRotator:
  """Per-pool rotator with primary-key preference and per-key cooldown.

  Keys are tried in the order they were given. When `mark_rate_limited`
  is called for a key, that key is placed on cooldown for `cooldown_seconds`
  and `get_key()` will skip it until the cooldown elapses. If every key in
  the pool is currently cooled, `get_key()` returns the one with the shortest
  remaining wait so callers can still make progress (and the SDK / tenacity
  layer can apply additional backoff).
  """

  def __init__(
      self, keys: list[str], cooldown_seconds: int = _DEFAULT_COOLDOWN_SECONDS
  ):
    self._keys = list(keys)
    self._cooldown_seconds = cooldown_seconds
    self._cooldowns: dict[str, float] = {}
    self._invalid: set[str] = set()
    self._lock = threading.Lock()

  def __len__(self) -> int:
    return len(self._keys)

  def get_key(self) -> Optional[str]:
    with self._lock:
      if not self._keys:
        return None
      # Skip permanently-invalid keys; they never recover.
      active = [k for k in self._keys if k not in self._invalid]
      if not active:
        return None
      now = time.monotonic()
      for key in active:
        if now >= self._cooldowns.get(key, 0):
          return key
      return min(active, key=lambda k: self._cooldowns.get(k, 0))

  def has_healthy_key(self) -> bool:
    """Whether some non-invalid key is currently off cooldown.

    ``get_key`` never returns ``None`` while a non-invalid key exists: when
    every key is cooling it hands back the soonest to recover so a retry can
    still proceed. Callers that must know whether the pool is genuinely
    exhausted right now (every key rate-limited) ask this instead.
    """
    with self._lock:
      now = time.monotonic()
      return any(
          now >= self._cooldowns.get(key, 0)
          for key in self._keys
          if key not in self._invalid
      )

  def position_of(self, key: str) -> int:
    """Return the 1-indexed position of `key` in the pool, or 0 if not present.

    Used by log lines that need to identify which key we're acting on
    without exposing any of the key material itself.
    """
    try:
      return self._keys.index(key) + 1
    except ValueError:
      return 0

  def mark_rate_limited(self, key: str) -> None:
    if not key:
      return
    with self._lock:
      if key not in self._keys:
        return
      self._cooldowns[key] = time.monotonic() + self._cooldown_seconds
      idx = self._keys.index(key) + 1
      print(
          f"API key #{idx}/{len(self._keys)} "
          f"placed on {self._cooldown_seconds}s cooldown"
      )

  def mark_invalid(self, key: str) -> None:
    """Mark `key` as permanently invalid (e.g. revoked or wrong credential).

    Unlike `mark_rate_limited`, an invalid key never recovers — it is
    excluded from `get_key()` for the lifetime of this rotator. When the
    last viable key flips to invalid, an ERROR is logged so operators can
    diagnose the resulting auth failures.
    """
    if not key:
      return
    with self._lock:
      if key not in self._keys or key in self._invalid:
        return
      self._invalid.add(key)
      idx = self._keys.index(key) + 1
      print(f"API key #{idx}/{len(self._keys)} permanently disabled (invalid)")
      if len(self._invalid) == len(self._keys):
        print(
            f"All {len(self._keys)} API keys in the pool are marked "
            "invalid; subsequent requests will fail until the pool is "
            "reconfigured."
        )


def mark_key_rotation_result(
    exc: BaseException, *, rotator, replacement_available: bool
) -> None:
  """Attach the canonical rotation outcome markers to one provider error."""
  try:
    pool_exhausted = (
        rotator is not None
        and len(rotator) > 1
        and not rotator.has_healthy_key()
    )
  except Exception:
    pool_exhausted = False
  try:
    setattr(exc, KEY_ROTATION_HANDLED_ATTR, True)
    if replacement_available:
      setattr(exc, KEY_REPLACEMENT_AVAILABLE_ATTR, True)
    if pool_exhausted:
      setattr(exc, KEY_POOL_EXHAUSTED_ATTR, True)
  except Exception:
    # Exception implementations may forbid dynamic attributes; rotation
    # bookkeeping must never replace the original provider failure.
    pass


def resolve_api_keys(env_var_name: str) -> list[str]:
  """Resolve API keys for a given single-key env var name.

  Precedence:
    1. `<NAME>S` (plural, comma-separated), derived by appending `S` to
       the single-key name (e.g. `GEMINI_API_KEY` -> `GEMINI_API_KEYS`).
       When set, the single-key var is ignored and a notice is printed
       if both are present.
    2. `<NAME>`, the single-key var, returned as a single-element list.

  Returns `[]` when neither is configured (or when `env_var_name` is empty
  or "not_needed"). Reads via `EnvConfig` first (which loads from `.env`)
  then `os.environ`.
  """
  if not env_var_name or env_var_name == "not_needed":
    return []
  plural_name = env_var_name + "S"
  plural = _parse_keys(_read_env(plural_name))
  single = _parse_keys(_read_env(env_var_name))
  if plural and single:
    print(
        f"Both {plural_name} and {env_var_name} are set; "
        f"{plural_name} takes precedence and {env_var_name} is ignored."
    )
  return plural or single


def credential_pool_fingerprint(api_keys: list[str]) -> str:
  """Return a stable, non-secret fingerprint of a credential pool.

  Hashes the sorted, full key list (not whichever key `swap_key()` has
  currently rotated to) so the fingerprint stays constant for a client's
  whole lifetime regardless of later rotation, while two different pools
  (even a single-key pool vs. a different single key) fingerprint
  differently. Sorting makes the fingerprint independent of the pool's
  configured order. Returns "" for an empty pool -- callers treat that as
  "no credential-pool identity available", not a valid pool of its own.
  """
  if not api_keys:
    return ""
  canonical = "\x1f".join(sorted(api_keys))
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


_ROTATABLE_SUBSTRINGS = (
    "429",
    "RESOURCE_EXHAUSTED",
    "RATE_LIMIT",
    "RATELIMIT",
    "503",
    "529",
    "OVERLOADED",
    "SERVICE UNAVAILABLE",
    "SERVICE_UNAVAILABLE",
)

_ROTATABLE_STATUS_CODES = (429, 503, 529)


def is_rotatable_error(exc: BaseException) -> bool:
  """True if `exc` looks like a rate-limit / overload error worth rotating on.

  Covers:
    - Anthropic/OpenAI: 429 RateLimitError, 503/529 Overloaded, ServiceUnavailable.
    - Google genai: 429 RESOURCE_EXHAUSTED, 503 UNAVAILABLE, "RATE_LIMIT" string.

  Auth errors (401/403) and generic 5xx are intentionally NOT included — those
  fall through to the existing tenacity backoff without a key swap.
  Timeouts are retryable transport/worker failures, but they are not evidence
  that a credential is unhealthy and therefore never rotate the key pool.
  Invalid-key errors are handled separately by `is_invalid_key_error`.
  """
  if exc is None:
    return False
  # Return before inspecting text: a local worker timeout can include a captured
  # stderr tail containing quota-like words such as "429" even though the
  # timeout itself says nothing about credential health.
  if isinstance(exc, TimeoutError):
    return False
  status_code = getattr(exc, "status_code", None)
  if status_code in _ROTATABLE_STATUS_CODES:
    return True
  code = getattr(exc, "code", None)
  if code in _ROTATABLE_STATUS_CODES:
    return True
  text = str(exc).upper()
  return any(token in text for token in _ROTATABLE_SUBSTRINGS)


def is_google_quota_403(exc: BaseException) -> bool:
  """True for a Google 403 that is quota/overload pressure, not a bad key.

  Google intermittently expresses the same shared-key overload as 403 that it
  otherwise reports as 429; only the 429 shape rotated. A 403 carrying an
  explicit invalid-key marker is still a credential fault and never rotates.
  Structural evidence only (module identity + status); no message prose.
  """
  if exc is None or isinstance(exc, TimeoutError):
    return False
  module = type(exc).__module__.lower()
  remote_module = getattr(exc, "remote_module", None)
  is_google_sdk_error = module.startswith("google.")
  is_trusted_worker_error = (
      module == "multiverse.providers.gemini_client"
      and type(exc).__name__
      in {
          "GeminiWorkerRemoteError",
          "GeminiWorkerRemoteConnectionError",
          "GeminiWorkerRemoteTimeout",
      }
      and isinstance(remote_module, str)
      and remote_module.lower().startswith("google.")
  )
  if not is_google_sdk_error and not is_trusted_worker_error:
    return False
  status_code = getattr(exc, "status_code", None)
  if status_code is None:
    status_code = getattr(exc, "code", None)
  if status_code != 403:
    return False
  # A handful of exact Google ErrorInfo reasons share the generic 403 /
  # PERMISSION_DENIED envelope but describe disabled services, suspended
  # consumers, or blocked credentials. Those states cannot recover through
  # backoff or key rotation.
  return not is_invalid_key_error(exc) and not has_terminal_google_403_reason(
      exc
  )


def mark_google_quota_403_retry_exhausted(exc: BaseException) -> bool:
  """Mark a final generic Google 403 after its retry budget is spent.

  OpenHands wraps the final SDK error in ``ConversationRunError``. Traverse
  the same bounded explicit cause channels used by disposition classification
  and stamp both the provider node and outer error.
  """
  pending = [exc]
  seen = set()
  for _ in range(8):
    if not pending:
      break
    current = pending.pop(0)
    if id(current) in seen:
      continue
    seen.add(id(current))
    if is_google_quota_403(current):
      setattr(current, RETRY_BUDGET_EXHAUSTED_ATTR, True)
      if current is not exc:
        setattr(exc, RETRY_BUDGET_EXHAUSTED_ATTR, True)
      return True
    for nested in (
        current.__cause__,
        getattr(current, "original_exception", None),
    ):
      if isinstance(nested, BaseException) and id(nested) not in seen:
        pending.append(nested)
  return False


# --- Invalid-key detection (strict) ---
# Only specific markers — NOT generic 400 — because we don't want a malformed
# request (bad tool schema, oversized prompt) to burn through the whole pool.
_INVALID_KEY_SUBSTRINGS = (
    "API_KEY_INVALID",  # Google genai reason
    "API KEY NOT VALID",  # Google genai message
    "INVALID_API_KEY",  # OpenAI error code
    "INVALID API KEY",  # generic
    "INVALID X-API-KEY",  # Anthropic
    "INCORRECT API KEY",  # OpenAI message variant
)

_INVALID_KEY_STATUS_CODES = (401,)


def is_invalid_key_error(exc: BaseException) -> bool:
  """True if `exc` indicates the API key itself is bad (vs. transient overload).

  Strict by design: a generic 400 will NOT match — only a 400 whose message
  contains one of the explicit key-invalid markers (e.g. Google's
  `API_KEY_INVALID`) qualifies. 401 is a universal auth-failure signal across
  providers and matches unconditionally.

  403 is intentionally excluded: it can mean quota / IP-block / model-permission
  denied, none of which are fixed by rotating to another key.
  """
  if exc is None:
    return False
  status_code = getattr(exc, "status_code", None)
  if status_code in _INVALID_KEY_STATUS_CODES:
    return True
  code = getattr(exc, "code", None)
  if code in _INVALID_KEY_STATUS_CODES:
    return True
  text = str(exc).upper()
  return any(token in text for token in _INVALID_KEY_SUBSTRINGS)
