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

"""Narrow, lease-bound REST boundary from OpenClaw to MultiVerse.

The model-controlled sandbox cannot reach MultiVerse directly. This standard
library-only process is the one permitted HTTP peer. It forwards only the
exact routes in a validated per-sample policy and requires each request to
belong to one currently active native-call lease.

Lease control is deliberately separate from request admission. The trusted
gateway opens a lease for an exact native call ID and gives the sandbox only
that lease's random request token. The sandbox never receives the control
secret that can open, close, or seal leases. Closing a lease immediately
invalidates its token, and a closed native call ID is never accepted again.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import hmac
import http.client
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import logging
import os
from pathlib import Path
import re
import secrets
import threading
import time
from types import MappingProxyType
from typing import Any
from typing import FrozenSet
from typing import Mapping
from urllib.parse import urlsplit

from multiverse_cli.release import get_api_version

from multiverse.harnesses.openclaw.policy import openclaw_string_units
from multiverse.harnesses.openclaw.policy import OPENCLAW_TOOL_RESULT_MAX_CHARS
from multiverse.harnesses.openclaw.policy import reject_nonstandard_json_constant
from multiverse.harnesses.openclaw.projection import canonical_event_digest
from multiverse.harnesses.openclaw.projection import canonical_json_bytes
from multiverse.harnesses.openclaw.projection import delivery_completes_attempt
from multiverse.harnesses.openclaw.projection import DELIVERY_OUTCOMES
from multiverse.harnesses.openclaw.projection import EVIDENCE_SCHEMA_VERSION
from multiverse.harnesses.openclaw.projection import GATE_POLICY_VERSION
from multiverse.harnesses.openclaw.projection import MAX_DATA_PLANE_ATTEMPTS
from multiverse.harnesses.openclaw.projection import MAX_EVIDENCE_BYTES
from multiverse.harnesses.openclaw.projection import MAX_EVIDENCE_EVENTS
from multiverse.harnesses.openclaw.projection import PROJECTION_PROTOCOL
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_NONE
from multiverse.harnesses.openclaw.projection import side_effect_policy_for_routes
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_POLICY_VERSION
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_SANDBOX_FILESYSTEM
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS

_SAFE_PATH = re.compile(r"^/[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+){0,2}$")
_SAFE_ARGUMENT_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SAFE_NATIVE_CALL_ID = re.compile(r"^[A-Za-z0-9._:|-]{1,256}$")
_SAFE_LEASE_ID = re.compile(r"^[0-9a-f]{32}$")
_SAFE_LEASE_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_SAFE_CONTEXT_ID = re.compile(r"^[A-Za-z0-9._:/|-]{1,256}$")
_SAFE_FAILURE_STAGE = re.compile(r"^[a-z0-9_]{1,80}$")
_SAFE_FAILURE_REQUEST_CONTEXTS = frozenset({
    ("GET", "discovery", "root"),
    ("GET", "discovery", "toolset"),
    ("GET", "discovery", "tool"),
    ("POST", "semantic", "none"),
})
_SAFE_FAILURE_ELAPSED_TIME_BUCKETS = frozenset({
    "under_100ms",
    "under_1s",
    "under_10s",
    "under_60s",
    "60s_or_more",
})

# A lease spans one sandbox exec, which may issue several sequential MultiVerse
# calls; keep it well above the per-call upstream timeout so a lease never
# expires under a single slow-but-valid call (120s exec cap + 370s drain).
_DEFAULT_LEASE_TIMEOUT_SECONDS = 600.0
# Per-call upstream (MultiVerse) read timeout. Expensive API operations such
# as GridwellDrive's O(N^2) `contains` query can remain active under load.
# Timing out before the API finishes leaves completion unknown and prevents
# later leases from proceeding safely.
# The value is the shared tool-call timeout (multiverse.config
# TOOL_CALL_TIMEOUT_SECONDS). This module runs standalone in the boundary image
# and cannot import it, so a test pins the two together. No derived deadline
# other than the drain waits scales with it.
DEFAULT_UPSTREAM_TIMEOUT_SECONDS = 360.0
DEFAULT_REQUEST_READ_TIMEOUT_SECONDS = 5.0
_MAX_CONTROL_REQUEST_BYTES = 16 * 1024
_POLICY_VERSION = GATE_POLICY_VERSION
_MAX_BOUNDED_DISCOVERY_BYTES = OPENCLAW_TOOL_RESULT_MAX_CHARS * 3
DEFAULT_MAX_DATA_PLANE_ATTEMPTS = MAX_DATA_PLANE_ATTEMPTS
DEFAULT_MAX_EVIDENCE_EVENTS = MAX_EVIDENCE_EVENTS
DEFAULT_MAX_EVIDENCE_BYTES = MAX_EVIDENCE_BYTES
_TERMINAL_EVENTS_PER_ATTEMPT = 4
_TERMINAL_SAMPLE_EVENTS = 2
_MAX_TERMINAL_EVENT_BYTES = 1024
_DOWNSTREAM_DISCOVERY_CHUNK_BYTES = 16 * 1024

_GATE_CALL_HEADER = "X-MultiVerse-Gate-Call-Id"
_CALL_ADMISSION_HEADER = "X-MultiVerse-Call-Admission"
_NATIVE_CALL_HEADER = "X-MultiVerse-OpenClaw-Native-Call-Id"
_LEASE_ID_HEADER = "X-MultiVerse-OpenClaw-Lease-Id"
_LEASE_TOKEN_HEADER = "X-MultiVerse-OpenClaw-Lease-Token"
_CONTROL_SECRET_HEADER = "X-MultiVerse-Gate-Control-Secret"
_RUN_ID_HEADER = "X-MultiVerse-Run-Id"
_SAMPLE_ID_HEADER = "X-MultiVerse-Sample-Id"
_SESSION_ID_HEADER = "X-MultiVerse-Session-Id"
_TURN_ID_HEADER = "X-MultiVerse-Turn-Id"
_GATE_INSTANCE_ID_HEADER = "X-MultiVerse-Gate-Instance-Id"

logger = logging.getLogger("openclaw_rest_gate")


def _monotonic_elapsed_time_bucket(started_at: float) -> str:
  """Return coarse request timing without persisting an exact timestamp."""
  elapsed = max(0.0, time.monotonic() - started_at)
  if elapsed < 0.1:
    return "under_100ms"
  if elapsed < 1:
    return "under_1s"
  if elapsed < 10:
    return "under_10s"
  if elapsed < 60:
    return "under_60s"
  return "60s_or_more"


@dataclass(frozen=True)
class GatePolicy:
  """Immutable per-sample forwarding and control policy."""

  get_paths: FrozenSet[str]
  post_paths: FrozenSet[str]
  upstream_host: str
  upstream_port: int
  control_key: bytes
  upstream_timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS
  lease_timeout_seconds: float = _DEFAULT_LEASE_TIMEOUT_SECONDS
  request_read_timeout_seconds: float = DEFAULT_REQUEST_READ_TIMEOUT_SECONDS
  filesystem_arguments: Mapping[str, FrozenSet[tuple[str, ...]]] = (
      MappingProxyType({})
  )
  side_effect_classes: Mapping[str, str] = MappingProxyType({})
  side_effect_policy_version: int = SIDE_EFFECT_POLICY_VERSION
  side_effect_policy_digest: str = ""


@dataclass
class _Lease:
  lease_id: str
  run_id: str
  sample_id: str
  session_id: str
  turn_id: str
  native_call_id: str
  request_token_hash: bytes
  expires_at: float
  in_flight: int = 0


@dataclass(frozen=True)
class GateRequestContext:
  """Trusted identities attached to one admitted upstream request."""

  lease_id: str
  gate_instance_id: str
  run_id: str
  sample_id: str
  session_id: str
  turn_id: str
  native_call_id: str


@dataclass
class _HandlerEvidence:
  handler_id: str
  start_order: int
  lease_id: str | None
  native_call_id: str | None
  data_plane: bool | None = None
  attempt_admitted: bool | None = None
  barrier_recorded: bool = False
  terminal_outcome: str | None = None


@dataclass
class _AttemptEvidence:
  handler_id: str
  lease_id: str
  native_call_id: str
  committed: bool = False
  admission: str | None = None
  delivery: str | None = None


_LEASE_REJECTION_CODES = frozenset({
    "cleanup_in_flight",
    "cleanup_mismatch",
    "evidence_capacity_exhausted",
    "evidence_not_admissible",
    "gate_not_idle",
    "invalid_close_state",
    "lease_identity_mismatch",
    "native_call_id_reused",
    "seal_not_idle",
})


class LeaseStateError(RuntimeError):
  """A typed rejection and its state snapshot from one locked transition."""

  def __init__(
      self, reason_code: str, detail: str, snapshot: Mapping[str, Any]
  ):
    if reason_code not in _LEASE_REJECTION_CODES:
      raise ValueError("lease rejection code is not allowlisted")
    super().__init__(detail)
    self.reason_code = reason_code
    self.snapshot = dict(snapshot)


class LeaseRegistry:
  """Lease state plus a bounded append-only projection-evidence ledger."""

  def __init__(
      self,
      lease_timeout_seconds: float,
      *,
      side_effect_policy_version: int = SIDE_EFFECT_POLICY_VERSION,
      side_effect_policy_digest: str | None = None,
      max_data_plane_attempts: int = DEFAULT_MAX_DATA_PLANE_ATTEMPTS,
      max_evidence_events: int = DEFAULT_MAX_EVIDENCE_EVENTS,
      max_evidence_bytes: int = DEFAULT_MAX_EVIDENCE_BYTES,
  ):
    if lease_timeout_seconds <= 0:
      raise ValueError("lease timeout must be positive")
    if (
        side_effect_policy_version != SIDE_EFFECT_POLICY_VERSION
        or type(max_data_plane_attempts) is not int
        or max_data_plane_attempts <= 0
        or type(max_evidence_events) is not int
        or max_evidence_events <= 0
        or type(max_evidence_bytes) is not int
        or max_evidence_bytes <= 0
        or max_data_plane_attempts > MAX_DATA_PLANE_ATTEMPTS
        or max_evidence_events > MAX_EVIDENCE_EVENTS
        or max_evidence_bytes > MAX_EVIDENCE_BYTES
    ):
      raise ValueError("projection evidence policy is invalid")
    terminal_event_reserve = (
        _TERMINAL_EVENTS_PER_ATTEMPT * max_data_plane_attempts
        + _TERMINAL_SAMPLE_EVENTS
    )
    terminal_byte_reserve = terminal_event_reserve * _MAX_TERMINAL_EVENT_BYTES
    if (
        max_evidence_events <= terminal_event_reserve
        or max_evidence_bytes <= terminal_byte_reserve
    ):
      raise ValueError("projection evidence terminal reserve is too small")
    if side_effect_policy_digest is None:
      side_effect_policy_digest = side_effect_policy_for_routes(
          (), filesystem_producer_routes=FILESYSTEM_PRODUCERS
      )["digest"]
    if re.fullmatch(r"[0-9a-f]{64}", side_effect_policy_digest) is None:
      raise ValueError("side-effect policy digest is invalid")

    self._lease_timeout_seconds = lease_timeout_seconds
    self._lock = threading.Lock()
    self._instance_id = secrets.token_hex(16)
    self._state = "idle"
    self._lease: _Lease | None = None
    self._used_native_call_ids: set[str] = set()
    self._semantic_call_ids: set[str] = set()
    self._transport_failure: dict[str, str | int] | None = None

    self._side_effect_policy_version = side_effect_policy_version
    self._side_effect_policy_digest = side_effect_policy_digest
    self._max_data_plane_attempts = max_data_plane_attempts
    self._max_evidence_events = max_evidence_events
    self._max_evidence_bytes = max_evidence_bytes
    self._terminal_event_reserve = terminal_event_reserve
    self._terminal_byte_reserve = terminal_byte_reserve
    self._event_sequence = 0
    self._commit_sequence = 0
    self._exposure_epoch = 0
    self._events: list[dict[str, Any]] = []
    self._event_bytes = 0
    self._finalized_event_count = 0
    self._finalized_lease_count = 0
    self._evidence_status = "complete"
    self._finalized_evidence_status = "complete"
    self._sealed_event_recorded = False
    self._handler_start_order = 0
    self._data_plane_attempt_count = 0
    self._handlers: dict[str, _HandlerEvidence] = {}
    self._attempts: dict[str, _AttemptEvidence] = {}

  def _latch_evidence_status_locked(self, status: str) -> None:
    if self._evidence_status == "complete":
      self._evidence_status = status

  def _append_event_locked(
      self, kind: str, *, terminal: bool = False, **fields: Any
  ) -> bool:
    event = {
        "sequence": self._event_sequence + 1,
        "kind": kind,
        "exposure_epoch": self._exposure_epoch,
        **fields,
    }
    if not self._events_fit_locked((event,), terminal=terminal):
      self._latch_evidence_status_locked("evidence_overflow")
      if self._state == "open":
        self._state = "cleanup_pending"
      return False
    encoded_bytes = len(canonical_json_bytes(event)) + 1
    self._event_sequence += 1
    self._events.append(event)
    self._event_bytes += encoded_bytes
    return True

  def _events_fit_locked(
      self, events: tuple[Mapping[str, Any], ...], *, terminal: bool
  ) -> bool:
    """Return whether a whole event transaction fits the selected budget."""
    encoded_bytes = sum(
        len(canonical_json_bytes(event)) + 1 for event in events
    )
    ordinary_limit = self._max_evidence_events - self._terminal_event_reserve
    ordinary_byte_limit = self._max_evidence_bytes - self._terminal_byte_reserve
    return not (
        len(self._events) + len(events) > self._max_evidence_events
        or (not terminal and len(self._events) + len(events) > ordinary_limit)
        or self._event_bytes + encoded_bytes > self._max_evidence_bytes
        or (
            not terminal
            and self._event_bytes + encoded_bytes > ordinary_byte_limit
        )
    )

  def _latch_event_overflow_locked(self) -> None:
    self._latch_evidence_status_locked("evidence_overflow")
    if self._state == "open":
      self._state = "cleanup_pending"

  def _expire_locked(self) -> None:
    if (
        self._state == "open"
        and self._lease is not None
        and time.monotonic() >= self._lease.expires_at
    ):
      self._state = "cleanup_pending"

  def _snapshot_locked(self) -> dict[str, Any]:
    lease = self._lease
    result: dict[str, Any] = {
        "state": self._state,
        "gate_instance_id": self._instance_id,
        "semantic_call_count": len(self._semantic_call_ids),
        "semantic_call_digest": (
            hashlib.sha256(
                "\n".join(sorted(self._semantic_call_ids)).encode()
            ).hexdigest()
        ),
        "projection_evidence_status": self._evidence_status,
    }
    if lease is not None:
      result.update({
          "lease_id": lease.lease_id,
          "run_id": lease.run_id,
          "sample_id": lease.sample_id,
          "session_id": lease.session_id,
          "turn_id": lease.turn_id,
          "native_call_id": lease.native_call_id,
          "in_flight": lease.in_flight,
      })
    if self._transport_failure is not None:
      result["transport_failure"] = dict(self._transport_failure)
    return result

  def _projection_snapshot_locked(self) -> dict[str, Any]:
    events = [
        dict(event) for event in self._events[: self._finalized_event_count]
    ]
    return {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "projection_protocol": PROJECTION_PROTOCOL,
        "gate_instance_id": self._instance_id,
        "policy_version": _POLICY_VERSION,
        "side_effect_policy_version": self._side_effect_policy_version,
        "side_effect_policy_digest": self._side_effect_policy_digest,
        "finalized_lease_count": self._finalized_lease_count,
        "event_count": len(events),
        "event_bytes": sum(
            len(canonical_json_bytes(event)) + 1 for event in events
        ),
        "event_digest": canonical_event_digest(events),
        "evidence_status": self._finalized_evidence_status,
        "sealed": self._sealed_event_recorded,
        "limits": {
            "max_attempts": self._max_data_plane_attempts,
            "max_events": self._max_evidence_events,
            "max_bytes": self._max_evidence_bytes,
        },
        "events": events,
    }

  def snapshot(self) -> dict[str, Any]:
    with self._lock:
      self._expire_locked()
      return self._snapshot_locked()

  def projection_snapshot(self) -> dict[str, Any]:
    """Return only the most recent immutable, lease-finalized prefix."""
    with self._lock:
      self._expire_locked()
      return self._projection_snapshot_locked()

  def start_handler(self) -> str:
    """Count a connection before BaseHTTPRequestHandler parses its request."""
    with self._lock:
      self._expire_locked()
      self._handler_start_order += 1
      handler_id = secrets.token_hex(16)
      lease = self._lease
      self._handlers[handler_id] = _HandlerEvidence(
          handler_id=handler_id,
          start_order=self._handler_start_order,
          lease_id=lease.lease_id if lease is not None else None,
          native_call_id=lease.native_call_id if lease is not None else None,
      )
      return handler_id

  def classify_handler(self, handler_id: str, *, data_plane: bool) -> bool:
    """Classify a pre-counted handler; return whether its attempt is admitted."""
    with self._lock:
      handler = self._handlers.get(handler_id)
      if handler is None:
        raise RuntimeError("gate handler evidence is missing")
      return self._classify_handler_locked(handler, data_plane=data_plane)

  def _classify_handler_locked(
      self,
      handler: _HandlerEvidence,
      *,
      data_plane: bool,
      terminal: bool = False,
  ) -> bool:
    if handler.data_plane is not None:
      if handler.data_plane != data_plane:
        raise RuntimeError("gate handler classification changed")
      return handler.attempt_admitted is not False
    handler.data_plane = data_plane
    if not data_plane or handler.lease_id is None:
      handler.attempt_admitted = True
      return True
    if self._evidence_status == "model_attempt_limit_exceeded":
      # The terminal model-owned cutoff is already durable. Do not let a
      # post-revocation connection consume the reserve needed to close the
      # attributed prefix.
      handler.lease_id = None
      handler.native_call_id = None
      handler.attempt_admitted = False
      return False
    self._data_plane_attempt_count += 1
    admitted = self._data_plane_attempt_count < self._max_data_plane_attempts
    if not admitted:
      self._latch_evidence_status_locked("model_attempt_limit_exceeded")
      if self._state == "open":
        self._state = "cleanup_pending"
    if not self._append_event_locked(
        "handler_started",
        terminal=terminal,
        lease_id=handler.lease_id,
        native_call_id=handler.native_call_id,
        handler_id=handler.handler_id,
        handler_start_order=handler.start_order,
    ):
      # Once ordinary capacity is gone, retain a complete handler lifecycle
      # in the terminal reserve. Without its start row, the later barrier and
      # terminal rows would themselves make the sealed prefix malformed.
      if not self._append_event_locked(
          "handler_started",
          terminal=True,
          lease_id=handler.lease_id,
          native_call_id=handler.native_call_id,
          handler_id=handler.handler_id,
          handler_start_order=handler.start_order,
      ):
        raise RuntimeError("projection terminal evidence capacity exhausted")
      admitted = False
    handler.attempt_admitted = admitted
    return admitted

  def response_barrier(self, handler_id: str, *, reason: str) -> None:
    """Advance the sample-wide epoch before any final response is exposed."""
    if not re.fullmatch(r"[a-z_]{1,40}", reason):
      raise ValueError("response barrier reason is invalid")
    with self._lock:
      handler = self._handlers.get(handler_id)
      if (
          handler is None
          or handler.data_plane is False
          or handler.lease_id is None
          or handler.barrier_recorded
      ):
        return
      if handler.data_plane is None:
        self._classify_handler_locked(handler, data_plane=True)
        if handler.lease_id is None:
          return
      next_epoch = self._exposure_epoch + 1
      event = {
          "sequence": self._event_sequence + 1,
          "kind": "response_barrier",
          "exposure_epoch": next_epoch,
          "lease_id": handler.lease_id,
          "native_call_id": handler.native_call_id,
          "handler_id": handler.handler_id,
          "reason": reason,
      }
      if not self._events_fit_locked((event,), terminal=False):
        self._latch_event_overflow_locked()
        self._exposure_epoch = next_epoch
        if not self._append_event_locked(
            "response_barrier",
            terminal=True,
            lease_id=handler.lease_id,
            native_call_id=handler.native_call_id,
            handler_id=handler.handler_id,
            reason=reason,
        ):
          raise RuntimeError("projection terminal evidence capacity exhausted")
        handler.barrier_recorded = True
        return
      handler.barrier_recorded = True
      self._exposure_epoch = next_epoch
      if not self._append_event_locked(
          "response_barrier",
          lease_id=handler.lease_id,
          native_call_id=handler.native_call_id,
          handler_id=handler.handler_id,
          reason=reason,
      ):
        raise RuntimeError("preflighted response barrier did not fit")

  def finish_handler(self, handler_id: str, *, failed: bool = False) -> None:
    """Finalize every attributed attempt, including parser failures and EOF."""
    with self._lock:
      handler = self._handlers.get(handler_id)
      if handler is None:
        return
      parse_failed = handler.data_plane is None and handler.lease_id is not None
      if parse_failed:
        self._classify_handler_locked(
            handler,
            data_plane=True,
            terminal=True,
        )
      if handler.data_plane and handler.lease_id is not None:
        handler_attempts = [
            (gate_call_id, attempt)
            for gate_call_id, attempt in self._attempts.items()
            if attempt.handler_id == handler_id
        ]
        # Admission is an upstream fact and must precede the response barrier
        # even when terminal cleanup has to synthesize its unknown outcome.
        for gate_call_id, attempt in handler_attempts:
          if attempt.admission is None:
            if not self._append_event_locked(
                "admission",
                terminal=True,
                lease_id=attempt.lease_id,
                native_call_id=attempt.native_call_id,
                handler_id=handler_id,
                gate_call_id=gate_call_id,
                outcome="unknown",
            ):
              raise RuntimeError(
                  "projection terminal evidence capacity exhausted"
              )
            attempt.admission = "unknown"
        if not handler.barrier_recorded:
          self._exposure_epoch += 1
          if not self._append_event_locked(
              "response_barrier",
              terminal=True,
              lease_id=handler.lease_id,
              native_call_id=handler.native_call_id,
              handler_id=handler.handler_id,
              reason="handler_close",
          ):
            raise RuntimeError(
                "projection terminal evidence capacity exhausted"
            )
          handler.barrier_recorded = True
        for gate_call_id, attempt in handler_attempts:
          if attempt.delivery is None:
            if not self._append_event_locked(
                "delivery",
                terminal=True,
                lease_id=attempt.lease_id,
                native_call_id=attempt.native_call_id,
                handler_id=handler_id,
                gate_call_id=gate_call_id,
                outcome="failed",
            ):
              raise RuntimeError(
                  "projection terminal evidence capacity exhausted"
              )
            attempt.delivery = "failed"
        if not self._append_event_locked(
            "handler_terminal",
            terminal=True,
            lease_id=handler.lease_id,
            native_call_id=handler.native_call_id,
            handler_id=handler.handler_id,
            outcome=(
                "parse_failed"
                if parse_failed
                else handler.terminal_outcome
                or ("failed" if failed else "completed")
            ),
        ):
          raise RuntimeError("projection terminal evidence capacity exhausted")
      del self._handlers[handler_id]

  def record_bounded_discovery_early_close(self, handler_id: str) -> None:
    """Type one safe close after a validated discovery body was buffered."""
    with self._lock:
      handler = self._handlers.get(handler_id)
      if (
          handler is None
          or handler.data_plane is not True
          or handler.lease_id is None
          or not handler.barrier_recorded
          or handler.terminal_outcome is not None
      ):
        raise RuntimeError("bounded discovery close evidence is invalid")
      if any(
          attempt.handler_id == handler_id
          for attempt in self._attempts.values()
      ):
        raise RuntimeError("semantic delivery cannot use discovery close")
      handler.terminal_outcome = "bounded_discovery_early_close"

  def open(
      self,
      *,
      run_id: str,
      sample_id: str,
      session_id: str,
      turn_id: str,
      native_call_id: str,
  ) -> dict[str, Any]:
    context_values = (run_id, sample_id, session_id, turn_id)
    if any(not _SAFE_CONTEXT_ID.fullmatch(value) for value in context_values):
      raise ValueError("lease context IDs are invalid")
    if not _SAFE_NATIVE_CALL_ID.fullmatch(native_call_id):
      raise ValueError("native call ID is invalid")
    with self._lock:
      self._expire_locked()
      if self._state != "idle":
        raise LeaseStateError(
            "gate_not_idle",
            f"cannot open a lease while gate state is {self._state}",
            self._snapshot_locked(),
        )
      if self._evidence_status != "complete":
        raise LeaseStateError(
            "evidence_not_admissible",
            "projection evidence is no longer admissible",
            self._snapshot_locked(),
        )
      if native_call_id in self._used_native_call_ids:
        raise LeaseStateError(
            "native_call_id_reused",
            "native call ID was already used",
            self._snapshot_locked(),
        )
      request_token = secrets.token_hex(32)
      lease = _Lease(
          lease_id=secrets.token_hex(16),
          run_id=run_id,
          sample_id=sample_id,
          session_id=session_id,
          turn_id=turn_id,
          native_call_id=native_call_id,
          request_token_hash=hashlib.sha256(request_token.encode()).digest(),
          expires_at=time.monotonic() + self._lease_timeout_seconds,
      )
      event = {
          "sequence": self._event_sequence + 1,
          "kind": "lease_open",
          "exposure_epoch": self._exposure_epoch,
          "lease_id": lease.lease_id,
          "native_call_id": native_call_id,
          "run_id": run_id,
          "sample_id": sample_id,
          "session_id": session_id,
      }
      if not self._events_fit_locked((event,), terminal=False):
        self._latch_event_overflow_locked()
        raise LeaseStateError(
            "evidence_capacity_exhausted",
            "projection evidence capacity is exhausted",
            self._snapshot_locked(),
        )
      if not self._append_event_locked(
          "lease_open",
          lease_id=lease.lease_id,
          native_call_id=native_call_id,
          run_id=run_id,
          sample_id=sample_id,
          session_id=session_id,
      ):
        raise RuntimeError("preflighted lease open did not fit")
      self._lease = lease
      self._used_native_call_ids.add(native_call_id)
      self._state = "open"
      return {**self._snapshot_locked(), "request_token": request_token}

  def begin_request(
      self, lease_id: str, request_token: str
  ) -> GateRequestContext | None:
    """Atomically authenticate/admit one request and count it in flight."""
    if not _SAFE_LEASE_ID.fullmatch(
        lease_id
    ) or not _SAFE_LEASE_TOKEN.fullmatch(request_token):
      return None
    presented_hash = hashlib.sha256(request_token.encode()).digest()
    with self._lock:
      self._expire_locked()
      lease = self._lease
      if (
          self._state != "open"
          or lease is None
          or not hmac.compare_digest(lease.lease_id, lease_id)
          or not hmac.compare_digest(lease.request_token_hash, presented_hash)
      ):
        return None
      lease.in_flight += 1
      return GateRequestContext(
          lease_id=lease.lease_id,
          gate_instance_id=self._instance_id,
          run_id=lease.run_id,
          sample_id=lease.sample_id,
          session_id=lease.session_id,
          turn_id=lease.turn_id,
          native_call_id=lease.native_call_id,
      )

  def end_request(self) -> None:
    with self._lock:
      if self._lease is None or self._lease.in_flight <= 0:
        raise RuntimeError("gate request accounting underflow")
      self._lease.in_flight -= 1

  def _require_active_context_locked(
      self, context: GateRequestContext
  ) -> _Lease:
    lease = self._lease
    if (
        lease is None
        or lease.in_flight <= 0
        or lease.lease_id != context.lease_id
        or self._instance_id != context.gate_instance_id
    ):
      raise RuntimeError("evidence does not match an in-flight lease")
    return lease

  def record_request_commit(
      self,
      context: GateRequestContext,
      *,
      handler_id: str,
      gate_call_id: str,
      side_effect_class: str,
  ) -> None:
    """Commit ordering evidence before MultiVerse can activate the request."""
    if not _SAFE_LEASE_ID.fullmatch(gate_call_id) or side_effect_class not in {
        SIDE_EFFECT_NONE,
        SIDE_EFFECT_SANDBOX_FILESYSTEM,
    }:
      raise ValueError("semantic request evidence is invalid")
    with self._lock:
      self._require_active_context_locked(context)
      handler = self._handlers.get(handler_id)
      if (
          handler is None
          or handler.data_plane is not True
          or handler.lease_id != context.lease_id
          or gate_call_id in self._attempts
      ):
        raise RuntimeError("semantic request handler evidence is invalid")
      commit_sequence = self._commit_sequence + 1
      commit_event = {
          "sequence": self._event_sequence + 1,
          "kind": "request_commit",
          "exposure_epoch": self._exposure_epoch,
          "lease_id": context.lease_id,
          "native_call_id": context.native_call_id,
          "handler_id": handler_id,
          "gate_call_id": gate_call_id,
          "commit_sequence": commit_sequence,
          "side_effect_class": side_effect_class,
      }
      events = [commit_event]
      if side_effect_class == SIDE_EFFECT_SANDBOX_FILESYSTEM:
        events.append({
            "sequence": self._event_sequence + 2,
            "kind": "sandbox_side_effect_fence",
            "exposure_epoch": self._exposure_epoch + 1,
            "lease_id": context.lease_id,
            "native_call_id": context.native_call_id,
            "handler_id": handler_id,
            "gate_call_id": gate_call_id,
        })
      if not self._events_fit_locked(tuple(events), terminal=False):
        self._latch_event_overflow_locked()
        raise LeaseStateError(
            "evidence_capacity_exhausted",
            "projection evidence capacity is exhausted",
            self._snapshot_locked(),
        )

      attempt = _AttemptEvidence(
          handler_id=handler_id,
          lease_id=context.lease_id,
          native_call_id=context.native_call_id,
          committed=True,
      )
      self._commit_sequence = commit_sequence
      if not self._append_event_locked(
          "request_commit",
          lease_id=context.lease_id,
          native_call_id=context.native_call_id,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          commit_sequence=commit_sequence,
          side_effect_class=side_effect_class,
      ):
        raise RuntimeError("preflighted request commit did not fit")
      if side_effect_class == SIDE_EFFECT_SANDBOX_FILESYSTEM:
        self._exposure_epoch += 1
        if not self._append_event_locked(
            "sandbox_side_effect_fence",
            lease_id=context.lease_id,
            native_call_id=context.native_call_id,
            handler_id=handler_id,
            gate_call_id=gate_call_id,
        ):
          raise RuntimeError("preflighted side-effect fence did not fit")
      self._attempts[gate_call_id] = attempt

  def record_admission(
      self,
      context: GateRequestContext,
      *,
      handler_id: str,
      gate_call_id: str,
      outcome: str,
  ) -> None:
    if outcome not in {"recorded", "rejected", "unknown"}:
      raise ValueError("semantic admission outcome is invalid")
    with self._lock:
      self._require_active_context_locked(context)
      attempt = self._attempts.get(gate_call_id)
      if (
          attempt is None
          or attempt.handler_id != handler_id
          or attempt.admission is not None
      ):
        raise RuntimeError("semantic admission evidence is invalid")
      if not self._append_event_locked(
          "admission",
          lease_id=context.lease_id,
          native_call_id=context.native_call_id,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          outcome=outcome,
      ):
        if not self._append_event_locked(
            "admission",
            terminal=True,
            lease_id=context.lease_id,
            native_call_id=context.native_call_id,
            handler_id=handler_id,
            gate_call_id=gate_call_id,
            outcome=outcome,
        ):
          raise RuntimeError("projection terminal evidence capacity exhausted")
      attempt.admission = outcome
      if outcome == "recorded":
        if gate_call_id in self._semantic_call_ids:
          raise RuntimeError("semantic gate call ID was already recorded")
        self._semantic_call_ids.add(gate_call_id)

  def record_delivery(
      self,
      context: GateRequestContext,
      *,
      handler_id: str,
      gate_call_id: str,
      outcome: str,
  ) -> None:
    if outcome not in DELIVERY_OUTCOMES:
      raise ValueError("semantic delivery outcome is invalid")
    with self._lock:
      self._require_active_context_locked(context)
      attempt = self._attempts.get(gate_call_id)
      if (
          attempt is None
          or attempt.handler_id != handler_id
          or attempt.delivery is not None
      ):
        raise RuntimeError("semantic delivery evidence is invalid")
      if not self._append_event_locked(
          "delivery",
          lease_id=context.lease_id,
          native_call_id=context.native_call_id,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          outcome=outcome,
      ):
        if not self._append_event_locked(
            "delivery",
            terminal=True,
            lease_id=context.lease_id,
            native_call_id=context.native_call_id,
            handler_id=handler_id,
            gate_call_id=gate_call_id,
            outcome=outcome,
        ):
          raise RuntimeError("projection terminal evidence capacity exhausted")
      attempt.delivery = outcome

  def record_transport_failure(
      self,
      context: GateRequestContext,
      *,
      stage: str,
      disposition: str,
      request_method: str,
      request_class: str,
      discovery_route_category: str,
      elapsed_time_bucket: str,
  ) -> None:
    """Latch one trusted forwarding failure without retaining error prose."""
    request_context = (
        request_method,
        request_class,
        discovery_route_category,
    )
    if (
        not isinstance(stage, str)
        or not _SAFE_FAILURE_STAGE.fullmatch(stage)
        or not isinstance(disposition, str)
        or disposition not in {"transient_infra", "unresolved"}
        or not all(isinstance(value, str) for value in request_context)
        or request_context not in _SAFE_FAILURE_REQUEST_CONTEXTS
        or not isinstance(elapsed_time_bucket, str)
        or elapsed_time_bucket not in _SAFE_FAILURE_ELAPSED_TIME_BUCKETS
    ):
      raise ValueError("invalid gate transport failure")
    with self._lock:
      self._require_active_context_locked(context)
      if self._transport_failure is None:
        self._transport_failure = {
            "version": 2,
            "stage": stage,
            "disposition": disposition,
            "request_method": request_method,
            "request_class": request_class,
            "discovery_route_category": discovery_route_category,
            "elapsed_time_bucket": elapsed_time_bucket,
            "turn_id": context.turn_id,
            "native_call_id": context.native_call_id,
        }

  def close(self, lease_id: str) -> dict[str, Any]:
    if not _SAFE_LEASE_ID.fullmatch(lease_id):
      raise ValueError("lease ID is invalid")
    with self._lock:
      self._expire_locked()
      lease = self._lease
      if lease is None or lease.lease_id != lease_id:
        raise LeaseStateError(
            "lease_identity_mismatch",
            "lease ID does not identify the current lease",
            self._snapshot_locked(),
        )
      if self._state == "open":
        self._state = "cleanup_pending"
      elif self._state != "cleanup_pending":
        raise LeaseStateError(
            "invalid_close_state",
            f"cannot close a lease in {self._state} state",
            self._snapshot_locked(),
        )
      return self._snapshot_locked()

  def revoke_active(self) -> dict[str, Any]:
    """Fail closed at terminal shutdown, even if the proxy lost its ID."""
    with self._lock:
      self._expire_locked()
      if self._state == "open":
        self._state = "cleanup_pending"
      return self._snapshot_locked()

  def drain_status(self, lease_id: str) -> dict[str, Any]:
    """Report whether a revoked lease has no attributed request activity."""
    if not _SAFE_LEASE_ID.fullmatch(lease_id):
      raise ValueError("lease ID is invalid")
    with self._lock:
      self._expire_locked()
      lease = self._lease
      if (
          self._state != "cleanup_pending"
          or lease is None
          or lease.lease_id != lease_id
      ):
        raise LeaseStateError(
            "cleanup_mismatch",
            "drain query does not match the pending lease",
            self._snapshot_locked(),
        )
      pending_handler = any(
          handler.lease_id == lease_id and handler.data_plane is not False
          for handler in self._handlers.values()
      )
      return {
          **self._snapshot_locked(),
          "drained": lease.in_flight == 0 and not pending_handler,
      }

  def cleanup_complete(self, lease_id: str) -> dict[str, Any]:
    if not _SAFE_LEASE_ID.fullmatch(lease_id):
      raise ValueError("lease ID is invalid")
    with self._lock:
      self._expire_locked()
      lease = self._lease
      if (
          self._state != "cleanup_pending"
          or lease is None
          or lease.lease_id != lease_id
      ):
        raise LeaseStateError(
            "cleanup_mismatch",
            "cleanup does not match the pending lease",
            self._snapshot_locked(),
        )
      pending_handlers = [
          handler
          for handler in self._handlers.values()
          if handler.lease_id == lease_id and handler.data_plane is not False
      ]
      if lease.in_flight or pending_handlers:
        raise LeaseStateError(
            "cleanup_in_flight",
            "MultiVerse requests are still in flight",
            self._snapshot_locked(),
        )

      outcome = "complete"
      for attempt in self._attempts.values():
        if attempt.lease_id != lease_id:
          continue
        if attempt.admission is None or attempt.delivery is None:
          outcome = "incomplete"
        elif not delivery_completes_attempt(
            attempt.admission, attempt.delivery
        ):
          outcome = "incomplete"
      if outcome != "complete":
        self._latch_evidence_status_locked("attempt_incomplete")
      finalized = self._append_event_locked(
          "lease_finalized",
          terminal=True,
          lease_id=lease.lease_id,
          native_call_id=lease.native_call_id,
          outcome=outcome,
      )
      if finalized:
        self._finalized_lease_count += 1
      self._finalized_event_count = len(self._events)
      self._finalized_evidence_status = self._evidence_status
      self._lease = None
      self._state = "idle"
      return self._snapshot_locked()

  def seal(self) -> dict[str, Any]:
    with self._lock:
      self._expire_locked()
      if self._state != "idle" or self._lease is not None:
        raise LeaseStateError(
            "seal_not_idle",
            "gate may be sealed only after lease cleanup is complete",
            self._snapshot_locked(),
        )
      if not self._sealed_event_recorded:
        sealed = self._append_event_locked(
            "sample_sealed",
            terminal=True,
            outcome=(
                "complete"
                if self._evidence_status in {
                    "complete",
                    "model_attempt_limit_exceeded",
                }
                else "incomplete"
            ),
        )
        self._sealed_event_recorded = sealed
        self._finalized_event_count = len(self._events)
        self._finalized_evidence_status = self._evidence_status
      self._state = "sealed"
      return {
          **self._snapshot_locked(),
          "projection_ledger": self._projection_snapshot_locked(),
      }


def _validate_allowlisted_path(path: object) -> str:
  if not isinstance(path, str) or not _SAFE_PATH.fullmatch(path):
    raise ValueError(f"unsafe allowlist path: {path!r}")
  segments = path.removeprefix("/").split("/")
  if any(segment in {".", "..", "_control"} for segment in segments):
    raise ValueError("control-plane paths may not be allowlisted")
  if len(segments) == 3 and segments[0] != "discover":
    raise ValueError("only exact discovery paths may have three segments")
  return path


def load_policy(
    allowlist_path: str,
    *,
    upstream_host: str,
    upstream_port: int,
    control_key: bytes,
    upstream_timeout_seconds: float = DEFAULT_UPSTREAM_TIMEOUT_SECONDS,
    lease_timeout_seconds: float = _DEFAULT_LEASE_TIMEOUT_SECONDS,
    request_read_timeout_seconds: float = DEFAULT_REQUEST_READ_TIMEOUT_SECONDS,
) -> GatePolicy:
  """Load a generated policy and reject any unrecognized policy shape."""
  with open(allowlist_path, encoding="utf-8") as f:
    raw = json.load(f)
  if not isinstance(raw, dict) or set(raw) != {
      "version",
      "tool_version",
      "get",
      "post",
      "filesystem_arguments",
      "side_effect_policy",
  }:
    raise ValueError("allowlist has an unsupported shape")
  if (
      raw["version"] != _POLICY_VERSION
      or raw["tool_version"] != get_api_version()
  ):
    raise ValueError("allowlist has an unsupported policy or tool version")

  raw_get = raw["get"]
  raw_post = raw["post"]
  raw_filesystem_arguments = raw["filesystem_arguments"]
  raw_side_effect_policy = raw["side_effect_policy"]
  if (
      not isinstance(raw_get, list)
      or not isinstance(raw_post, list)
      or not isinstance(raw_filesystem_arguments, dict)
      or not isinstance(raw_side_effect_policy, dict)
  ):
    raise ValueError(
        "allowlist must contain get/post arrays and a filesystem_arguments"
        " object"
    )

  get_paths = frozenset(_validate_allowlisted_path(path) for path in raw_get)
  post_paths = frozenset(_validate_allowlisted_path(path) for path in raw_post)
  if len(get_paths) != len(raw_get) or len(post_paths) != len(raw_post):
    raise ValueError("allowlist paths must not be duplicated")
  if "/discover" not in get_paths:
    raise ValueError("allowlist must include GET /discover")
  if not post_paths:
    raise ValueError("allowlist must contain at least one tool endpoint")
  exact_get_paths = {"/discover"}
  whole_get_paths = {"/discover"}
  for post_path in post_paths:
    post_segments = post_path.removeprefix("/").split("/")
    if len(post_segments) != 2 or post_segments[0] == "discover":
      raise ValueError("allowlist POST paths must be exact tool routes")
    toolset, _tool_name = post_segments
    whole_get_paths.add(f"/discover/{toolset}")
    exact_get_paths.add(f"/discover{post_path}")
    whole_get_paths.add(f"/discover{post_path}")
  valid_get_path_sets = {
      frozenset(exact_get_paths),
      frozenset(whole_get_paths),
  }
  if get_paths not in valid_get_path_sets:
    raise ValueError(
        "allowlist GET paths must exactly match one POST-derived discovery mode"
    )
  if not upstream_host or any(c.isspace() for c in upstream_host):
    raise ValueError("invalid upstream host")
  if not 1 <= upstream_port <= 65535:
    raise ValueError("invalid upstream port")
  if not isinstance(control_key, bytes) or len(control_key) != 32:
    raise ValueError("control key must contain exactly 32 bytes")
  if (
      upstream_timeout_seconds <= 0
      or lease_timeout_seconds <= 0
      or request_read_timeout_seconds <= 0
  ):
    raise ValueError("timeouts must be positive")
  filesystem_arguments: dict[str, FrozenSet[tuple[str, ...]]] = {}
  for raw_path, raw_pointers in raw_filesystem_arguments.items():
    path = _validate_allowlisted_path(raw_path)
    if path not in post_paths:
      raise ValueError(
          "filesystem argument policy references a non-POST endpoint"
      )
    if not isinstance(raw_pointers, list):
      raise ValueError("filesystem argument policy values must be arrays")
    pointers = []
    for pointer in raw_pointers:
      if not isinstance(pointer, str) or not pointer.startswith("/"):
        raise ValueError(
            "filesystem argument policy contains an unsafe JSON pointer"
        )
      segments = tuple(pointer.removeprefix("/").split("/"))
      if not segments or any(
          not _SAFE_ARGUMENT_NAME.fullmatch(segment) for segment in segments
      ):
        raise ValueError(
            "filesystem argument policy contains an unsafe JSON pointer"
        )
      pointers.append(segments)
    if len(set(pointers)) != len(raw_pointers):
      raise ValueError("filesystem argument policy contains duplicates")
    filesystem_arguments[path] = frozenset(pointers)
  if set(filesystem_arguments) != set(post_paths):
    raise ValueError(
        "filesystem argument policy must cover every POST endpoint exactly"
    )

  expected_side_effect_policy = side_effect_policy_for_routes(
      post_paths,
      filesystem_producer_routes=FILESYSTEM_PRODUCERS,
  )
  if raw_side_effect_policy != expected_side_effect_policy:
    raise ValueError("allowlist side-effect policy is inconsistent")

  return GatePolicy(
      get_paths=get_paths,
      post_paths=post_paths,
      upstream_host=upstream_host,
      upstream_port=upstream_port,
      control_key=control_key,
      upstream_timeout_seconds=upstream_timeout_seconds,
      lease_timeout_seconds=lease_timeout_seconds,
      request_read_timeout_seconds=request_read_timeout_seconds,
      filesystem_arguments=MappingProxyType(filesystem_arguments),
      side_effect_classes=MappingProxyType(
          dict(expected_side_effect_policy["routes"])
      ),
      side_effect_policy_version=expected_side_effect_policy["version"],
      side_effect_policy_digest=expected_side_effect_policy["digest"],
  )


class MultiVerseGateServer(ThreadingHTTPServer):
  """HTTP server carrying immutable policy and mutable trusted lease state."""

  daemon_threads = True
  allow_reuse_address = True

  def __init__(self, server_address, policy: GatePolicy):
    super().__init__(server_address, MultiVerseGateHandler)
    self.policy = policy
    self.leases = LeaseRegistry(
        policy.lease_timeout_seconds,
        side_effect_policy_version=policy.side_effect_policy_version,
        side_effect_policy_digest=policy.side_effect_policy_digest,
    )
    self._handler_local = threading.local()

  def get_request(self):
    connection, address = super().get_request()
    connection.settimeout(self.policy.request_read_timeout_seconds)
    return connection, address

  @property
  def current_handler_id(self) -> str:
    handler_id = getattr(self._handler_local, "handler_id", None)
    if not isinstance(handler_id, str):
      raise RuntimeError("gate handler has no pre-parse evidence ID")
    return handler_id

  def finish_request(self, request, client_address) -> None:
    """Count a handler before HTTP parsing, then always finalize its row."""
    handler_id = self.leases.start_handler()
    self._handler_local.handler_id = handler_id
    failed = False
    try:
      super().finish_request(request, client_address)
    except BaseException:
      failed = True
      raise
    finally:
      try:
        self.leases.finish_handler(handler_id, failed=failed)
      finally:
        self._handler_local.handler_id = None


class MultiVerseGateHandler(BaseHTTPRequestHandler):
  """Strict reverse proxy plus authenticated lease-control endpoints."""

  protocol_version = "HTTP/1.1"
  server_version = "MultiVerseGate/2"
  sys_version = ""

  @property
  def policy(self) -> GatePolicy:
    return self.server.policy

  @property
  def leases(self) -> LeaseRegistry:
    return self.server.leases

  @property
  def handler_id(self) -> str:
    return self.server.current_handler_id

  def log_message(self, format: str, *args) -> None:
    logger.info("%s - %s", self.client_address[0], format % args)

  def _classify_handler(self, *, data_plane: bool) -> bool:
    return self.leases.classify_handler(self.handler_id, data_plane=data_plane)

  def send_response_only(self, code: int, message: str | None = None) -> None:
    self._multiverse_response_status = code
    super().send_response_only(code, message)

  def end_headers(self) -> None:
    if getattr(self, "_multiverse_response_status", 0) >= 200:
      self.leases.response_barrier(self.handler_id, reason="final_response")
    super().end_headers()

  def send_error(
      self,
      code: int,
      message: str | None = None,
      explain: str | None = None,
  ) -> None:
    # BaseHTTPRequestHandler reaches this path for parser failures before any
    # do_* method can authenticate a lease. Conservatively attribute the final
    # response to the sole active lease and fence it before bytes are exposed.
    self._classify_handler(data_plane=True)
    super().send_error(code, message, explain)

  def _send_json(self, status: int, payload: Mapping[str, Any]) -> None:
    body = json.dumps(payload, separators=(",", ":")).encode()
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.send_header("Connection", "close")
    self.end_headers()
    self.wfile.write(body)
    self.close_connection = True

  def _send_json_error(self, status: int, detail: str) -> None:
    self._send_json(status, {"detail": detail})

  def _request_path(self) -> str | None:
    parsed = urlsplit(self.path)
    if (
        parsed.scheme
        or parsed.netloc
        or parsed.query
        or parsed.fragment
        or "%" in parsed.path
        or "\\" in parsed.path
    ):
      return None
    return parsed.path

  def _begin_leased_request(self) -> GateRequestContext | None:
    if not self._classify_handler(data_plane=True):
      self._send_json_error(429, "gate request evidence limit exceeded")
      return None
    lease_ids = self.headers.get_all(_LEASE_ID_HEADER, failobj=[]) or []
    request_tokens = self.headers.get_all(_LEASE_TOKEN_HEADER, failobj=[]) or []
    if len(lease_ids) != 1 or len(request_tokens) != 1:
      self._send_json_error(403, "native-call lease is required")
      return None
    context = self.leases.begin_request(lease_ids[0], request_tokens[0])
    if context is None:
      self._send_json_error(403, "native-call lease is not active")
    return context

  def _request_body_length(self) -> int | None:
    """Validate data-plane framing without buffering or interpreting JSON."""
    if self.headers.get("Transfer-Encoding"):
      self._send_json_error(400, "streaming request bodies are not accepted")
      return None
    raw_lengths = self.headers.get_all("Content-Length", failobj=[]) or []
    if len(raw_lengths) != 1:
      self._send_json_error(411, "one Content-Length is required")
      return None
    try:
      length = int(raw_lengths[0])
    except ValueError:
      length = -1
    if length < 0:
      self._send_json_error(411, "one Content-Length is required")
      return None
    content_types = self.headers.get_all("Content-Type", failobj=[]) or []
    if (
        len(content_types) != 1
        or content_types[0].split(";", 1)[0].strip().lower()
        != "application/json"
    ):
      self._send_json_error(415, "Content-Type must be application/json")
      return None
    return length

  def _read_control_object(self) -> dict[str, Any] | None:
    if self.headers.get("Transfer-Encoding"):
      self._send_json_error(400, "streaming control bodies are not accepted")
      return None
    raw_lengths = self.headers.get_all("Content-Length", failobj=[]) or []
    try:
      length = int(raw_lengths[0]) if len(raw_lengths) == 1 else -1
    except ValueError:
      length = -1
    if length < 0 or length > _MAX_CONTROL_REQUEST_BYTES:
      self._send_json_error(400, "control request length is invalid")
      return None
    content_types = self.headers.get_all("Content-Type", failobj=[]) or []
    if content_types != ["application/json"]:
      self._send_json_error(
          415, "control Content-Type must be application/json"
      )
      return None
    try:
      payload = json.loads(self.rfile.read(length))
    except (UnicodeDecodeError, json.JSONDecodeError):
      self._send_json_error(400, "control body must be valid JSON")
      return None
    if not isinstance(payload, dict):
      self._send_json_error(400, "control body must be a JSON object")
      return None
    return payload

  def _control_authorized(self) -> bool:
    values = self.headers.get_all(_CONTROL_SECRET_HEADER, failobj=[]) or []
    expected = self.policy.control_key.hex()
    if len(values) != 1 or not hmac.compare_digest(values[0], expected):
      self._classify_handler(data_plane=True)
      self._send_json_error(403, "gate control authentication failed")
      return False
    self._classify_handler(data_plane=False)
    return True

  def _handle_control_post(self, path: str) -> None:
    if not self._control_authorized():
      return
    payload = self._read_control_object()
    if payload is None:
      return
    try:
      if path == "/_control/lease/open":
        if set(payload) != {
            "run_id",
            "sample_id",
            "session_id",
            "turn_id",
            "native_call_id",
        }:
          raise ValueError("lease-open body has an unsupported shape")
        result = self.leases.open(
            run_id=payload["run_id"],
            sample_id=payload["sample_id"],
            session_id=payload["session_id"],
            turn_id=payload["turn_id"],
            native_call_id=payload["native_call_id"],
        )
      elif path == "/_control/lease/close":
        if set(payload) != {"lease_id"}:
          raise ValueError("lease-close body has an unsupported shape")
        result = self.leases.close(payload["lease_id"])
      elif path == "/_control/lease/cleanup-complete":
        if set(payload) != {"lease_id"}:
          raise ValueError("cleanup body has an unsupported shape")
        result = self.leases.cleanup_complete(payload["lease_id"])
      elif path == "/_control/lease/drain-status":
        if set(payload) != {"lease_id"}:
          raise ValueError("drain-status body has an unsupported shape")
        result = self.leases.drain_status(payload["lease_id"])
      elif path == "/_control/lease/revoke-active":
        if payload:
          raise ValueError("revoke-active body must be empty")
        result = self.leases.revoke_active()
      elif path == "/_control/seal":
        if payload:
          raise ValueError("seal body must be empty")
        result = self.leases.seal()
      else:
        self._send_json_error(404, "unknown gate control path")
        return
    except (TypeError, ValueError) as error:
      self._send_json_error(400, str(error))
      return
    except LeaseStateError as error:
      # The authenticated controller needs the exact gate identity and
      # in-flight count to distinguish a bounded drain from a restarted or
      # inconsistent gate. Never return only ambiguous prose here.
      self._send_json(
          409,
          {
              "detail": str(error),
              "reason_code": error.reason_code,
              **error.snapshot,
          },
      )
      return
    self._send_json(200, result)

  @staticmethod
  def _discovery_route_category(method: str, path: str) -> str | None:
    """Return the exact safe discovery shape, never a raw request path."""
    if method != "GET" or not path.startswith("/"):
      return None
    segments = path.removeprefix("/").split("/")
    if not all(segments):
      return None
    if segments == ["discover"]:
      return "root"
    if len(segments) == 2 and segments[0] == "discover":
      return "toolset"
    if len(segments) == 3 and segments[0] == "discover":
      return "tool"
    return None

  @classmethod
  def _bounded_discovery_path(cls, method: str, path: str) -> bool:
    """Apply OpenClaw's result bound to every exact discovery GET."""
    return cls._discovery_route_category(method, path) is not None

  def _write_downstream_chunk(self, chunk: bytes) -> None:
    """Write one complete body chunk or raise a typed short-write failure."""
    written = self.wfile.write(chunk)
    if written != len(chunk):
      raise ConnectionError("downstream response body write ended early")

  def _read_bounded_discovery_response(
      self,
      response: http.client.HTTPResponse,
      *,
      upstream_length: int | None,
  ) -> tuple[bytes | None, str | None]:
    """Read and validate one model-visible bounded discovery response."""
    if (
        upstream_length is not None
        and upstream_length > _MAX_BOUNDED_DISCOVERY_BYTES
    ):
      return None, "discovery_response_oversized"
    body = bytearray()
    while len(body) <= _MAX_BOUNDED_DISCOVERY_BYTES:
      remaining = _MAX_BOUNDED_DISCOVERY_BYTES + 1 - len(body)
      chunk = response.read(min(64 * 1024, remaining))
      if not chunk:
        break
      body.extend(chunk)
    if len(body) > _MAX_BOUNDED_DISCOVERY_BYTES:
      return None, "discovery_response_oversized"
    if upstream_length is not None and len(body) != upstream_length:
      raise ConnectionError("upstream response body ended early")
    try:
      text = body.decode("utf-8")
    except UnicodeDecodeError:
      return None, "discovery_response_invalid"
    if openclaw_string_units(text) > OPENCLAW_TOOL_RESULT_MAX_CHARS:
      return None, "discovery_response_oversized"
    try:
      payload = json.loads(
          text, parse_constant=reject_nonstandard_json_constant
      )
    except (json.JSONDecodeError, ValueError):
      return None, "discovery_response_invalid"
    if not isinstance(payload, dict):
      return None, "discovery_response_invalid"
    return bytes(body), None

  def _forward(
      self,
      method: str,
      path: str,
      *,
      body_length: int | None = None,
      gate_call_id: str | None = None,
      context: GateRequestContext,
  ) -> None:
    request_started_at = time.monotonic()
    discovery_route_category = self._discovery_route_category(method, path)
    if path not in self.policy.get_paths:
      discovery_route_category = None
    request_class = "discovery" if method == "GET" else "semantic"
    headers = {
        "Accept": "application/json",
        "Connection": "close",
        _RUN_ID_HEADER: context.run_id,
        _SAMPLE_ID_HEADER: context.sample_id,
        _SESSION_ID_HEADER: context.session_id,
        _TURN_ID_HEADER: context.turn_id,
        _GATE_INSTANCE_ID_HEADER: context.gate_instance_id,
        _LEASE_ID_HEADER: context.lease_id,
        _NATIVE_CALL_HEADER: context.native_call_id,
    }
    if body_length is not None:
      headers["Content-Type"] = "application/json"
      headers["Content-Length"] = str(body_length)
    if gate_call_id is not None:
      headers[_GATE_CALL_HEADER] = gate_call_id
    conn = http.client.HTTPConnection(
        self.policy.upstream_host,
        self.policy.upstream_port,
        timeout=self.policy.upstream_timeout_seconds,
    )
    response_started = False
    response_headers_complete = False
    completed_discovery_body_writes = 0
    failure_stage = "upstream_connect"
    handler_id = self.handler_id
    committed = False
    admission_recorded = False
    delivery_recorded = False
    bounded_body: bytes | None = None

    def latch(stage: str, disposition: str) -> str:
      elapsed_time_bucket = _monotonic_elapsed_time_bucket(request_started_at)
      self.leases.record_transport_failure(
          context,
          stage=stage,
          disposition=disposition,
          request_method=method,
          request_class=request_class,
          discovery_route_category=discovery_route_category or "none",
          elapsed_time_bucket=elapsed_time_bucket,
      )
      return elapsed_time_bucket

    def record_admission(outcome: str) -> None:
      nonlocal admission_recorded
      if gate_call_id is None or not committed or admission_recorded:
        return
      self.leases.record_admission(
          context,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          outcome=outcome,
      )
      admission_recorded = True

    def record_delivery(outcome: str) -> None:
      nonlocal delivery_recorded
      if gate_call_id is None or not committed or delivery_recorded:
        return
      # Delivery is a terminal fact. Ensure the response/close barrier is
      # durable first even when writing the generated error response itself
      # failed before BaseHTTPRequestHandler reached end_headers().
      self.leases.response_barrier(handler_id, reason="handler_close")
      self.leases.record_delivery(
          context,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          outcome=outcome,
      )
      delivery_recorded = True

    def commit_request() -> None:
      nonlocal committed
      if gate_call_id is None or committed:
        return
      self.leases.record_request_commit(
          context,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          side_effect_class=self.policy.side_effect_classes[path],
      )
      committed = True

    try:
      if body_length is None:
        failure_stage = "upstream_request"
        conn.request(method, path, headers=headers)
      else:
        failure_stage = "upstream_request_headers"
        conn.putrequest(method, path)
        for name, value in headers.items():
          conn.putheader(name, value)
        remaining = body_length
        if not remaining:
          # With an empty body, upstream headers activate the request. Commit
          # evidence before endheaders can make the route observable.
          commit_request()
          conn.endheaders()
        else:
          conn.endheaders()
        while remaining:
          failure_stage = "client_request_body"
          chunk = self.rfile.read(min(1024 * 1024, remaining))
          if not chunk:
            raise ConnectionError("client request body ended early")
          remaining -= len(chunk)
          if not remaining:
            # Retain the final body chunk until the commit/fence event exists.
            # MultiVerse cannot parse and activate the connector before this.
            commit_request()
          failure_stage = "upstream_request_body"
          conn.send(chunk)
      failure_stage = "upstream_response_headers"
      response = conn.getresponse()
      if gate_call_id is not None:
        admission_values = (
            response.headers.get_all(_CALL_ADMISSION_HEADER) or []
        )
        if len(admission_values) != 1 or admission_values[0] not in {
            "recorded",
            "rejected",
        }:
          record_admission("unknown")
          latch("call_admission_invalid", "unresolved")
          self._send_json_error(
              502, "MultiVerse call admission evidence is invalid"
          )
          record_delivery("completed")
          return
        # Admission and delivery are intentionally separate facts. A call may
        # be durably logged even if its response later resets downstream.
        record_admission(admission_values[0])

      raw_response_lengths = response.headers.get_all("Content-Length") or []
      upstream_length = None
      if raw_response_lengths:
        try:
          upstream_length = (
              int(raw_response_lengths[0])
              if len(raw_response_lengths) == 1
              else -1
          )
        except ValueError:
          upstream_length = -1
        if upstream_length < 0:
          latch("upstream_framing_invalid", "unresolved")
          self._send_json_error(502, "upstream response framing is invalid")
          record_delivery("completed")
          return

      bounded_discovery = discovery_route_category is not None
      if bounded_discovery:
        failure_stage = "upstream_response_body"
        try:
          bounded_body, discovery_failure = (
              self._read_bounded_discovery_response(
                  response, upstream_length=upstream_length
              )
          )
        except (ConnectionError, http.client.IncompleteRead):
          failure_stage = "upstream_response_incomplete"
          raise
        if discovery_failure is not None:
          latch(discovery_failure, "unresolved")
          detail = (
              "MultiVerse discovery response exceeds OpenClaw's limit"
              if discovery_failure == "discovery_response_oversized"
              else "MultiVerse discovery response is invalid"
          )
          self._send_json_error(
              502,
              detail,
          )
          record_delivery("completed")
          return

      failure_stage = "downstream_response_headers"
      response_started = True
      self.send_response(response.status, response.reason)
      self.send_header(
          "Content-Type", response.getheader("Content-Type", "application/json")
      )
      if bounded_body is not None:
        self.send_header("Content-Length", str(len(bounded_body)))
      elif upstream_length is not None:
        self.send_header("Content-Length", str(upstream_length))
      self.send_header("Connection", "close")
      self.end_headers()
      response_headers_complete = True
      forwarded = 0
      if bounded_body is not None:
        for offset in range(
            0, len(bounded_body), _DOWNSTREAM_DISCOVERY_CHUNK_BYTES
        ):
          chunk = bounded_body[
              offset : offset + _DOWNSTREAM_DISCOVERY_CHUNK_BYTES
          ]
          failure_stage = "downstream_response_body"
          self._write_downstream_chunk(chunk)
          completed_discovery_body_writes += 1
          forwarded += len(chunk)
      else:
        while True:
          failure_stage = "upstream_response_body"
          chunk = response.read(1024 * 1024)
          if not chunk:
            break
          failure_stage = "downstream_response_body"
          self._write_downstream_chunk(chunk)
          forwarded += len(chunk)
      if upstream_length is not None and forwarded != upstream_length:
        failure_stage = "upstream_response_incomplete"
        raise ConnectionError("upstream response body ended early")
      record_delivery("completed")
      self.close_connection = True
    except (OSError, http.client.HTTPException) as error:
      tolerated_discovery_disconnect = (
          isinstance(error, (BrokenPipeError, ConnectionResetError))
          and failure_stage == "downstream_response_body"
          and discovery_route_category is not None
          and path in self.policy.get_paths
          and response_headers_complete
          and completed_discovery_body_writes > 0
      )
      if tolerated_discovery_disconnect:
        self.leases.record_bounded_discovery_early_close(handler_id)
        logger.info(
            "client closed validated %s discovery response after %d complete "
            "body chunk(s) in %s",
            discovery_route_category,
            completed_discovery_body_writes,
            _monotonic_elapsed_time_bucket(request_started_at),
        )
        self.close_connection = True
        return
      # A semantic call whose admission MultiVerse already recorded (the call
      # executed and is logged), then whose response headers or body hit a
      # client disconnect — typically the sandbox exec timed out waiting on a
      # slow upstream and curl was gone by the time MultiVerse answered. Only
      # delivery to the sandbox failed: retryable infrastructure, and never a
      # reason to latch attempt_incomplete and 409 every later lease.
      client_aborted_semantic_delivery = (
          isinstance(error, (BrokenPipeError, ConnectionResetError))
          and failure_stage in (
              "downstream_response_headers",
              "downstream_response_body",
          )
          and discovery_route_category is None
          and admission_recorded
      )
      upstream_stage = failure_stage.startswith("upstream_")
      if client_aborted_semantic_delivery:
        disposition = "transient_infra"
        failure_stage = "downstream_client_abort"
      elif failure_stage == "upstream_response_incomplete":
        disposition = "unresolved"
      elif upstream_stage and isinstance(error, TimeoutError):
        disposition = "transient_infra"
        failure_stage = "upstream_timeout"
      elif upstream_stage and isinstance(error, OSError):
        disposition = "transient_infra"
        failure_stage = "upstream_connection"
      elif upstream_stage and isinstance(error, http.client.HTTPException):
        disposition = "unresolved"
        failure_stage = "upstream_protocol"
      else:
        disposition = "unresolved"
      elapsed_time_bucket = latch(failure_stage, disposition)
      logger.warning(
          "gate forwarding failed for %s %s (%s) at %s in %s: %s",
          method,
          request_class,
          discovery_route_category or "none",
          failure_stage,
          elapsed_time_bucket,
          error,
      )
      record_admission("unknown")
      if not response_started:
        try:
          self._send_json_error(502, "MultiVerse upstream is unavailable")
        except (OSError, http.client.HTTPException):
          record_delivery(
              "reset"
              if isinstance(error, (BrokenPipeError, ConnectionResetError))
              else "failed"
          )
        else:
          record_delivery("completed")
      else:
        record_delivery(
            "client_aborted"
            if client_aborted_semantic_delivery
            else "reset"
            if isinstance(error, (BrokenPipeError, ConnectionResetError))
            else "failed"
        )
        self.close_connection = True
    finally:
      conn.close()

  def do_GET(self) -> None:
    path = self._request_path()
    if path == "/healthz":
      self._classify_handler(data_plane=False)
      self._send_json(200, {"status": "ok"})
      return
    if path == "/_control/state":
      if self._control_authorized():
        self._send_json(200, self.leases.snapshot())
      return
    if path == "/_control/projection-ledger":
      if self._control_authorized():
        self._send_json(200, self.leases.projection_snapshot())
      return
    context = self._begin_leased_request()
    if context is None:
      return
    try:
      if path is None or path not in self.policy.get_paths:
        self._send_json_error(403, "path is not allowed")
      else:
        self._forward("GET", path, context=context)
    finally:
      self.leases.end_request()

  def do_POST(self) -> None:
    path = self._request_path()
    if path is not None and path.startswith("/_control/"):
      self._handle_control_post(path)
      return
    context = self._begin_leased_request()
    if context is None:
      return
    try:
      if path is None or path not in self.policy.post_paths:
        self._send_json_error(403, "path is not allowed")
        return
      body_length = self._request_body_length()
      if body_length is None:
        return
      self._forward(
          "POST",
          path,
          body_length=body_length,
          gate_call_id=secrets.token_hex(16),
          context=context,
      )
    finally:
      self.leases.end_request()

  def _method_not_allowed(self) -> None:
    if self._request_path() == "/healthz":
      self._classify_handler(data_plane=False)
      self._send_json_error(405, "method is not allowed")
      return
    context = self._begin_leased_request()
    if context is None:
      return
    try:
      self._send_json_error(405, "method is not allowed")
    finally:
      self.leases.end_request()

  do_CONNECT = _method_not_allowed
  do_DELETE = _method_not_allowed
  do_HEAD = _method_not_allowed
  do_OPTIONS = _method_not_allowed
  do_PATCH = _method_not_allowed
  do_PUT = _method_not_allowed
  do_TRACE = _method_not_allowed


def main() -> int:
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument(
      "--allowlist",
      default=os.environ.get(
          "MULTIVERSE_GATE_ALLOWLIST", "/run/multiverse-gate/allowlist.json"
      ),
  )
  parser.add_argument(
      "--upstream-host",
      default=os.environ.get(
          "MULTIVERSE_GATE_UPSTREAM_HOST", "multiverse-harness"
      ),
  )
  parser.add_argument(
      "--upstream-port",
      type=int,
      default=int(os.environ.get("MULTIVERSE_GATE_UPSTREAM_PORT", "8000")),
  )
  parser.add_argument(
      "--listen-port",
      type=int,
      default=int(os.environ.get("MULTIVERSE_GATE_LISTEN_PORT", "8080")),
  )
  parser.add_argument(
      "--control-key-file",
      default=os.environ.get(
          "MULTIVERSE_GATE_CONTROL_KEY_FILE", "/run/multiverse-gate/control.key"
      ),
  )
  args = parser.parse_args()

  logging.basicConfig(
      level=os.environ.get("MULTIVERSE_GATE_LOG_LEVEL", "INFO"),
      format="%(asctime)s %(levelname)s %(name)s %(message)s",
  )
  policy = load_policy(
      str(Path(args.allowlist)),
      upstream_host=args.upstream_host,
      upstream_port=args.upstream_port,
      control_key=Path(args.control_key_file).read_bytes(),
  )
  server = MultiVerseGateServer(("0.0.0.0", args.listen_port), policy)
  logger.info(
      "gate ready on :%d with %d GET and %d POST paths",
      args.listen_port,
      len(policy.get_paths),
      len(policy.post_paths),
  )
  try:
    server.serve_forever()
  except KeyboardInterrupt:
    pass
  finally:
    server.server_close()
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
