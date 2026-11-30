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

"""Mixin that adds API-key rotation to provider client wrappers.

A client mixes in `RotatingKeyMixin` and calls `self._init_rotation(api_keys)`
in its `__init__`. The mixin builds a `KeyRotator` from the list and tracks
the current key. On a rate-limit / overload error, `invoke_with_retry` calls
`swap_key()`, which:
  1. Marks the currently-used key as rate-limited.
  2. Picks the next available key from the rotator.
  3. Calls `_rebuild_client(new_key)` so the underlying SDK client picks up
     the new credential.

A single-element list (`api_keys=["k1"]`) is the natural "no rotation"
case — the rotator has size 1 and `swap_key()` is a no-op. An empty list
disables rotation entirely.
"""

from __future__ import annotations

import threading
import traceback
from typing import Optional

from multiverse.credentials.rotation import _read_cooldown_seconds
from multiverse.credentials.rotation import credential_pool_fingerprint
from multiverse.credentials.rotation import is_google_quota_403
from multiverse.credentials.rotation import is_invalid_key_error
from multiverse.credentials.rotation import is_rotatable_error
from multiverse.credentials.rotation import KeyRotator
from multiverse.credentials.rotation import mark_key_rotation_result


class RotatingKeyMixin:
  """Adds key-rotation hooks to a client that builds an SDK client from an api_key."""

  _rotator: Optional[KeyRotator] = None
  _current_key: Optional[str] = None
  credential_pool_id: str = ""

  def _init_rotation(self, api_keys) -> None:
    """Initialize rotation state from a list of API keys.

    With an empty list, rotation is disabled entirely. With one or more
    keys, builds a `KeyRotator` and caches the primary (first) key as
    the current credential.

    Also accepts a bare string: a single key is treated as a one-element
    pool, i.e. rotation disabled.

    Also sets `self.credential_pool_id`, a non-secret fingerprint of the
    whole resolved key pool (see `credential_pool_fingerprint`) -- fixed
    for this client's lifetime even as `swap_key()` later rotates which
    key is current. provider_capacity.py folds it into the route
    fingerprint so two independent credential pools never share adaptive-
    capacity/cooldown state, without ever reading or persisting raw keys.
    """
    # Protect the pair (underlying SDK client, _current_key) as one state.
    # A provider failure is handled outside the SDK worker, while another
    # evaluator thread may already be preparing its next request; without this
    # lock a call can snapshot client k1 and then label itself as using k2.
    self._client_state_lock = threading.RLock()
    if isinstance(api_keys, str):
      api_keys = [api_keys] if api_keys else []
    self.credential_pool_id = credential_pool_fingerprint(api_keys)
    if not api_keys:
      self._rotator = None
      self._current_key = None
      return
    self._rotator = KeyRotator(
        keys=api_keys, cooldown_seconds=_read_cooldown_seconds()
    )
    self._current_key = self._rotator.get_key()

  def _get_client_state_lock(self) -> threading.RLock:
    """Return the per-client state lock.

    The lock is created on demand for an instance that was built with
    ``__new__`` and never ran ``_init_rotation``.
    """
    lock = getattr(self, "_client_state_lock", None)
    if lock is None:
      lock = threading.RLock()
      self._client_state_lock = lock
    return lock

  def _snapshot_client_and_key(self, attribute: str = "client"):
    """Atomically bind one SDK client/value to the key that constructed it."""
    with self._get_client_state_lock():
      return getattr(self, attribute), self._current_key

  def _handle_key_failure(
      self, exc: Exception, failed_key: Optional[str]
  ) -> None:
    """Attribute a provider failure to the exact key used by that request."""
    if is_invalid_key_error(exc):
      reason = "invalid"
    elif is_rotatable_error(exc) or is_google_quota_403(exc):
      reason = "rate_limit"
    else:
      return
    try:
      replacement_available = self.swap_key(
          reason=reason, failed_key=failed_key
      )
    except Exception:
      # Key bookkeeping must never replace the provider exception.
      return
    if not replacement_available and failed_key:
      # Another in-flight request may already have moved the shared client
      # away from the failed key. `swap_key` correctly returns False in that
      # case because this handler did not rebuild anything, but this request
      # should still retry on the already-selected healthy replacement.
      with self._get_client_state_lock():
        rotator = self._rotator
        current_key = self._current_key
        replacement_available = bool(
            rotator is not None
            and current_key
            and current_key != failed_key
            and rotator.get_key() == current_key
        )
    with self._get_client_state_lock():
      rotator = self._rotator
    # Every-key exhaustion is stamped with the other rotation outcome facts
    # by one shared owner, so outer retry and provider wrappers cannot drift.
    mark_key_rotation_result(
        exc, rotator=rotator, replacement_available=replacement_available
    )

  def swap_key(
      self,
      reason: str = "rate_limit",
      failed_key: Optional[str] = None,
  ) -> bool:
    """Rotate to a different key from the pool.

    Args:
        reason: "rate_limit" (default) puts the failed key on a temporary
            cooldown; "invalid" permanently disables it for the lifetime
            of the rotator.
        failed_key: Credential snapshot used by the failed request. When
            omitted, the current key is treated as the failed one.

    Returns True if a different key was selected and the underlying SDK
    client was rebuilt, False otherwise (no rotator, pool of one, or no
    alternative key available).
    """
    with self._get_client_state_lock():
      rotator = self._rotator
      current_key = self._current_key
      key_to_mark = failed_key if failed_key is not None else current_key
      if rotator is None or len(rotator) <= 1 or not key_to_mark:
        return False

      old_idx = rotator.position_of(key_to_mark)
      if reason == "invalid":
        rotator.mark_invalid(key_to_mark)
      else:
        rotator.mark_rate_limited(key_to_mark)

      # Another in-flight request may already have rotated the shared client.
      # Its replacement key did not produce this failure, so never mark or
      # rebuild it on behalf of an older request.
      if key_to_mark != current_key:
        return False

      new_key = rotator.get_key()
      if not new_key or new_key == current_key:
        return False

      try:
        self._rebuild_client(new_key)
      except Exception:
        print(
            "Failed to rebuild SDK client during key rotation; keeping previous"
            " client."
        )
        traceback.print_exc()
        return False

      new_idx = rotator.position_of(new_key)
      label = "invalid" if reason == "invalid" else "rate-limit"
      print(
          f"Rotated API key #{old_idx} -> #{new_idx} "
          f"(pool size {len(rotator)}, reason: {label})"
      )
      self._current_key = new_key
      return True

  def _rebuild_client(self, api_key: str) -> None:
    """Rebuild `self.client` (or equivalent state) using the new api_key.

    Each provider client must implement this — the SDK construction call
    differs per provider (e.g. genai.Client(api_key=...) vs
    Anthropic(api_key=..., timeout=...)).
    """
    raise NotImplementedError
