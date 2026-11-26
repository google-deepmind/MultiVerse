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

"""Versioned evidence and trace-projection contract for secured OpenClaw."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import re
from typing import Any
from typing import Iterable
from typing import Mapping

GATE_POLICY_VERSION = 2
SIDE_EFFECT_POLICY_VERSION = 1
EVIDENCE_SCHEMA_VERSION = 1
PROJECTION_CONTRACT_VERSION = 1
PROJECTION_PROTOCOL = "openclaw.gate_projection.v1"
TRACE_FORMAT_V2 = "multiverse.execution_trace.v2"
OPENCLAW_TRACE_POLICY = "native-v2"
MAX_DATA_PLANE_ATTEMPTS = 1024
MAX_EVIDENCE_EVENTS = 16_384
MAX_EVIDENCE_BYTES = 8 * 1024 * 1024

SIDE_EFFECT_NONE = "none"
SIDE_EFFECT_SANDBOX_FILESYSTEM = "sandbox_filesystem_producer"
SIDE_EFFECT_CLASSES = frozenset({
    SIDE_EFFECT_NONE,
    SIDE_EFFECT_SANDBOX_FILESYSTEM,
})
DELIVERY_OUTCOMES = frozenset({
    "completed",
    "reset",
    "failed",
    "client_aborted",
})

_HEX_32 = re.compile(r"^[0-9a-f]{32}$")
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_CONTEXT_ID = re.compile(r"^[A-Za-z0-9._:/|-]{1,256}$")


def delivery_completes_attempt(admission: str, delivery: str) -> bool:
  """Whether one terminal delivery is complete for its admission outcome.

  A recorded MultiVerse call remains complete when only the sandbox-bound
  response bytes are lost after a client disconnect: the call executed and
  its trusted receipt is durable. A rejected call is complete only when its
  rejection response reached the sandbox. Unknown admission is never enough.
  """
  return (
      admission == "recorded" and delivery in {"completed", "client_aborted"}
  ) or (admission == "rejected" and delivery == "completed")


class ProjectionEvidenceError(ValueError):
  """A finalized gate ledger cannot support the requested projection."""

  def __init__(
      self, code: str, *, diagnostic: Mapping[str, object] | None = None
  ):
    super().__init__(code)
    self.code = code
    # Bounded evidence for HarnessSecurityError; only whitelisted fields.
    self.diagnostic = dict(diagnostic) if diagnostic else None


def call_set_mismatch_diagnostic(
    expected: Iterable[str], observed: Iterable[str]
) -> dict[str, object]:
  """Counts and digests that show how two call-id sets differ.

  These diagnostics distinguish extra or missing sealed-ledger entries
  without exposing the calls' contents.
  """
  expected_ids = sorted(expected)
  observed_ids = sorted(observed)
  return {
      "expected_count": len(expected_ids),
      "observed_count": len(observed_ids),
      "expected_digest": (
          hashlib.sha256("\n".join(expected_ids).encode()).hexdigest()
      ),
      "observed_digest": (
          hashlib.sha256("\n".join(observed_ids).encode()).hexdigest()
      ),
  }


def canonical_json_bytes(value: object) -> bytes:
  """Encode a bounded evidence value using one stable JSON representation."""
  return json.dumps(
      value,
      allow_nan=False,
      ensure_ascii=True,
      separators=(",", ":"),
      sort_keys=True,
  ).encode("ascii")


def canonical_json_digest(value: object) -> str:
  return hashlib.sha256(canonical_json_bytes(value)).hexdigest()


def canonical_event_digest(events: Iterable[Mapping[str, Any]]) -> str:
  digest = hashlib.sha256()
  for event in events:
    digest.update(canonical_json_bytes(event))
    digest.update(b"\n")
  return digest.hexdigest()


def side_effect_policy_for_routes(
    routes: Iterable[str], *, filesystem_producer_routes: Iterable[str]
) -> dict[str, Any]:
  """Build the exact route classification consumed by the trusted gate."""
  producer_routes = frozenset(filesystem_producer_routes)
  classified = {
      route: (
          SIDE_EFFECT_SANDBOX_FILESYSTEM
          if route in producer_routes
          else SIDE_EFFECT_NONE
      )
      for route in sorted(frozenset(routes))
  }
  signed = {"version": SIDE_EFFECT_POLICY_VERSION, "routes": classified}
  return {**signed, "digest": canonical_json_digest(signed)}


def side_effect_inventory_digest(
    filesystem_producer_routes: Iterable[str],
) -> str:
  """Bind the complete trusted producer inventory, independent of one sample."""
  return canonical_json_digest({
      "version": SIDE_EFFECT_POLICY_VERSION,
      "producer_routes": sorted(frozenset(filesystem_producer_routes)),
  })


def projection_contract(*, side_effect_digest: str) -> dict[str, Any]:
  """Return the single OpenClaw trace contract used for every new run."""
  if _HEX_64.fullmatch(side_effect_digest) is None:
    raise ValueError("OpenClaw side-effect policy digest is invalid")
  return {
      "schema_version": PROJECTION_CONTRACT_VERSION,
      "projection_protocol": PROJECTION_PROTOCOL,
      "policy": OPENCLAW_TRACE_POLICY,
      "scored_view": "native_v2",
      "trace_format": TRACE_FORMAT_V2,
      "side_effect_policy_version": SIDE_EFFECT_POLICY_VERSION,
      "side_effect_policy_digest": side_effect_digest,
  }


@dataclass(frozen=True)
class ValidatedGateCall:
  gate_call_id: str
  lease_id: str
  native_call_id: str
  commit_sequence: int
  exposure_epoch: int
  side_effect_class: str


@dataclass(frozen=True)
class ValidatedProjectionLedger:
  gate_instance_id: str
  event_count: int
  event_digest: str
  finalized_lease_count: int
  evidence_status: str
  sealed: bool
  calls: Mapping[str, ValidatedGateCall]


def group_native_turn_calls(
    calls: Iterable[ValidatedGateCall],
    *,
    native_call_order: Iterable[str],
) -> list[list[ValidatedGateCall]]:
  """Recover the call batches emitted by one native assistant turn.

  OpenClaw may execute sibling native tool calls serially even though the
  model emitted them together.  Gate response epochs therefore establish
  ordering only between requests made by the *same* native tool call.  The
  first request from each sibling belongs to one model-emitted batch, as do
  their respective second requests, and so on.
  """
  ordered = sorted(calls, key=lambda call: call.commit_sequence)
  parent_order = list(native_call_order)
  if len(parent_order) != len(set(parent_order)):
    raise ProjectionEvidenceError("projection_native_turn_binding_invalid")
  by_parent: dict[str, list[list[ValidatedGateCall]]] = {
      parent: [] for parent in parent_order
  }
  for call in ordered:
    if call.native_call_id not in by_parent:
      raise ProjectionEvidenceError("projection_native_turn_binding_invalid")
    parent_batches = by_parent[call.native_call_id]
    if (
        not parent_batches
        or parent_batches[-1][-1].exposure_epoch != call.exposure_epoch
    ):
      parent_batches.append([])
    parent_batches[-1].append(call)

  groups: list[list[ValidatedGateCall]] = []
  depth = max((len(by_parent[parent]) for parent in parent_order), default=0)
  for batch_index in range(depth):
    group = [
        call
        for parent in parent_order
        if batch_index < len(by_parent[parent])
        for call in by_parent[parent][batch_index]
    ]
    groups.append(group)
  return groups


_EVENT_FIELDS = {
    "lease_open": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "run_id",
        "sample_id",
        "session_id",
    },
    "handler_started": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "handler_start_order",
    },
    "request_commit": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "gate_call_id",
        "commit_sequence",
        "side_effect_class",
    },
    "sandbox_side_effect_fence": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "gate_call_id",
    },
    "admission": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "gate_call_id",
        "outcome",
    },
    "response_barrier": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "reason",
    },
    "delivery": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "gate_call_id",
        "outcome",
    },
    "handler_terminal": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "handler_id",
        "outcome",
    },
    "lease_finalized": {
        "sequence",
        "kind",
        "exposure_epoch",
        "lease_id",
        "native_call_id",
        "outcome",
    },
    "sample_sealed": {
        "sequence",
        "kind",
        "exposure_epoch",
        "outcome",
    },
}


def _valid_context(value: object) -> bool:
  return isinstance(value, str) and _CONTEXT_ID.fullmatch(value) is not None


def _require_event_shape(event: object, sequence: int) -> Mapping[str, Any]:
  if not isinstance(event, Mapping):
    raise ProjectionEvidenceError("projection_event_shape_invalid")
  kind = event.get("kind")
  if kind not in _EVENT_FIELDS or set(event) != _EVENT_FIELDS[kind]:
    raise ProjectionEvidenceError("projection_event_shape_invalid")
  if type(event.get("sequence")) is not int or event["sequence"] != sequence:
    raise ProjectionEvidenceError("projection_event_sequence_invalid")
  if (
      type(event.get("exposure_epoch")) is not int
      or event["exposure_epoch"] < 0
  ):
    raise ProjectionEvidenceError("projection_event_epoch_invalid")
  for field in ("lease_id", "handler_id", "gate_call_id"):
    if field in event and (
        not isinstance(event[field], str)
        or _HEX_32.fullmatch(event[field]) is None
    ):
      raise ProjectionEvidenceError("projection_event_id_invalid")
  if "native_call_id" in event and not _valid_context(event["native_call_id"]):
    raise ProjectionEvidenceError("projection_event_id_invalid")
  return event


def validate_projection_snapshot(
    snapshot: object,
    *,
    expected_gate_instance_id: str | None = None,
    expected_side_effect_policy_digest: str | None = None,
    expected_run_id: str | None = None,
    expected_sample_id: str | None = None,
    expected_session_id: str | None = None,
    previous_event_count: int = 0,
    previous_event_digest: str | None = None,
    require_complete: bool = True,
    require_sealed: bool = False,
) -> ValidatedProjectionLedger:
  """Validate one immutable cumulative ledger and its append-only prefix."""
  fields = {
      "schema_version",
      "projection_protocol",
      "gate_instance_id",
      "policy_version",
      "side_effect_policy_version",
      "side_effect_policy_digest",
      "finalized_lease_count",
      "event_count",
      "event_bytes",
      "event_digest",
      "evidence_status",
      "sealed",
      "limits",
      "events",
  }
  if not isinstance(snapshot, Mapping) or set(snapshot) != fields:
    raise ProjectionEvidenceError("projection_snapshot_shape_invalid")
  gate_instance_id = snapshot.get("gate_instance_id")
  side_effect_digest = snapshot.get("side_effect_policy_digest")
  events = snapshot.get("events")
  limits = snapshot.get("limits")
  if (
      snapshot.get("schema_version") != EVIDENCE_SCHEMA_VERSION
      or snapshot.get("projection_protocol") != PROJECTION_PROTOCOL
      or snapshot.get("policy_version") != GATE_POLICY_VERSION
      or snapshot.get("side_effect_policy_version")
      != SIDE_EFFECT_POLICY_VERSION
      or not isinstance(gate_instance_id, str)
      or _HEX_32.fullmatch(gate_instance_id) is None
      or not isinstance(side_effect_digest, str)
      or _HEX_64.fullmatch(side_effect_digest) is None
      or not isinstance(events, list)
      or not isinstance(limits, Mapping)
      or set(limits) != {"max_attempts", "max_events", "max_bytes"}
      or any(
          type(limits.get(key)) is not int or limits[key] <= 0 for key in limits
      )
      or limits.get("max_attempts", 0) > MAX_DATA_PLANE_ATTEMPTS
      or limits.get("max_events", 0) > MAX_EVIDENCE_EVENTS
      or limits.get("max_bytes", 0) > MAX_EVIDENCE_BYTES
  ):
    raise ProjectionEvidenceError("projection_snapshot_shape_invalid")
  if expected_gate_instance_id is not None and gate_instance_id != (
      expected_gate_instance_id
  ):
    raise ProjectionEvidenceError("projection_gate_instance_mismatch")
  if expected_side_effect_policy_digest is not None and side_effect_digest != (
      expected_side_effect_policy_digest
  ):
    raise ProjectionEvidenceError("projection_side_effect_policy_mismatch")

  event_count = snapshot.get("event_count")
  event_bytes = snapshot.get("event_bytes")
  finalized_lease_count = snapshot.get("finalized_lease_count")
  if (
      type(event_count) is not int
      or event_count != len(events)
      or event_count > limits["max_events"]
      or type(event_bytes) is not int
      or event_bytes < 0
      or event_bytes > limits["max_bytes"]
      or type(finalized_lease_count) is not int
      or finalized_lease_count < 0
      or type(snapshot.get("sealed")) is not bool
      or not isinstance(snapshot.get("evidence_status"), str)
  ):
    raise ProjectionEvidenceError("projection_snapshot_bounds_invalid")
  try:
    calculated_bytes = sum(
        len(canonical_json_bytes(event)) + 1 for event in events
    )
    calculated_digest = canonical_event_digest(events)
  except (TypeError, ValueError) as error:
    raise ProjectionEvidenceError("projection_event_shape_invalid") from error
  if (
      event_bytes != calculated_bytes
      or snapshot.get("event_digest") != calculated_digest
  ):
    raise ProjectionEvidenceError("projection_snapshot_digest_mismatch")
  if previous_event_count < 0 or previous_event_count > event_count:
    raise ProjectionEvidenceError("projection_snapshot_not_extension")
  if previous_event_count:
    if (
        previous_event_digest is None
        or canonical_event_digest(events[:previous_event_count])
        != previous_event_digest
    ):
      raise ProjectionEvidenceError("projection_snapshot_not_extension")
  elif previous_event_digest not in {None, canonical_event_digest(())}:
    raise ProjectionEvidenceError("projection_snapshot_not_extension")
  evidence_status = snapshot.get("evidence_status")
  complete_statuses = {"complete", "model_attempt_limit_exceeded"}
  if evidence_status not in complete_statuses | {
      "attempt_incomplete",
      "evidence_overflow",
  }:
    raise ProjectionEvidenceError("projection_evidence_status_invalid")
  if require_sealed and snapshot.get("sealed") is not True:
    raise ProjectionEvidenceError("projection_evidence_not_sealed")

  epoch = 0
  commit_sequence = 0
  open_leases: dict[str, str] = {}
  used_lease_ids: set[str] = set()
  used_native_call_ids: set[str] = set()
  observed_context: tuple[str, str, str] | None = None
  finalized_leases = 0
  handlers: dict[str, dict[str, Any]] = {}
  handler_count = 0
  handler_start_orders: set[int] = set()
  attempts: dict[str, dict[str, Any]] = {}
  calls: dict[str, ValidatedGateCall] = {}
  incomplete_lease = False
  sample_sealed = False
  for sequence, raw_event in enumerate(events, start=1):
    event = _require_event_shape(raw_event, sequence)
    kind = event["kind"]
    event_epoch = event["exposure_epoch"]
    if kind in {"response_barrier", "sandbox_side_effect_fence"}:
      if event_epoch != epoch + 1:
        raise ProjectionEvidenceError("projection_event_epoch_invalid")
      epoch = event_epoch
    elif event_epoch != epoch:
      raise ProjectionEvidenceError("projection_event_epoch_invalid")

    if kind == "lease_open":
      lease_id = event["lease_id"]
      native_call_id = event["native_call_id"]
      context = (event["run_id"], event["sample_id"], event["session_id"])
      if (
          sample_sealed
          or open_leases
          or lease_id in used_lease_ids
          or native_call_id in used_native_call_ids
      ):
        raise ProjectionEvidenceError("projection_lease_lifecycle_invalid")
      if any(
          not _valid_context(event[field])
          for field in ("run_id", "sample_id", "session_id")
      ):
        raise ProjectionEvidenceError("projection_event_id_invalid")
      if (
          (expected_run_id is not None and event["run_id"] != expected_run_id)
          or (
              expected_sample_id is not None
              and event["sample_id"] != expected_sample_id
          )
          or (
              expected_session_id is not None
              and event["session_id"] != expected_session_id
          )
      ):
        raise ProjectionEvidenceError("projection_lease_context_mismatch")
      if observed_context is None:
        observed_context = context
      elif context != observed_context:
        raise ProjectionEvidenceError("projection_lease_context_mismatch")
      open_leases[lease_id] = native_call_id
      used_lease_ids.add(lease_id)
      used_native_call_ids.add(native_call_id)
    elif "lease_id" in event:
      lease_id = event["lease_id"]
      if open_leases.get(lease_id) != event["native_call_id"]:
        raise ProjectionEvidenceError("projection_lease_lifecycle_invalid")

    if "handler_id" in event and kind != "handler_started":
      handler = handlers.get(event["handler_id"])
      if (
          handler is None
          or handler["lease_id"] != event.get("lease_id")
          or handler["native_call_id"] != event.get("native_call_id")
          or handler["terminal"]
      ):
        raise ProjectionEvidenceError("projection_handler_lifecycle_invalid")

    if kind == "handler_started":
      handler_id = event["handler_id"]
      handler_start_order = event.get("handler_start_order")
      handler_count += 1
      if (
          handler_id in handlers
          or type(handler_start_order) is not int
          or handler_start_order <= 0
          or handler_start_order in handler_start_orders
          or handler_count > limits["max_attempts"]
      ):
        raise ProjectionEvidenceError("projection_handler_lifecycle_invalid")
      handler_start_orders.add(handler_start_order)
      handlers[handler_id] = {
          "lease_id": event["lease_id"],
          "native_call_id": event["native_call_id"],
          "barrier": False,
          "terminal": False,
          "attempt": None,
      }
    elif kind == "request_commit":
      gate_call_id = event["gate_call_id"]
      commit_sequence += 1
      handler = handlers[event["handler_id"]]
      if (
          gate_call_id in attempts
          or event.get("commit_sequence") != commit_sequence
          or event.get("side_effect_class") not in SIDE_EFFECT_CLASSES
          or handler["barrier"]
          or handler["attempt"] is not None
      ):
        raise ProjectionEvidenceError("projection_commit_invalid")
      attempts[gate_call_id] = {
          "event": event,
          "admission": None,
          "delivery": None,
          "fenced": False,
      }
      handler["attempt"] = gate_call_id
    elif kind == "sandbox_side_effect_fence":
      attempt = attempts.get(event["gate_call_id"])
      if (
          attempt is None
          or attempt["fenced"]
          or attempt["event"]["side_effect_class"]
          != SIDE_EFFECT_SANDBOX_FILESYSTEM
          or sequence <= 1
          or events[sequence - 2].get("kind") != "request_commit"
          or events[sequence - 2].get("gate_call_id") != event["gate_call_id"]
      ):
        raise ProjectionEvidenceError("projection_side_effect_fence_invalid")
      attempt["fenced"] = True
    elif kind == "admission":
      attempt = attempts.get(event["gate_call_id"])
      if (
          attempt is None
          or attempt["admission"] is not None
          or attempt["event"]["handler_id"] != event["handler_id"]
          or handlers[event["handler_id"]]["barrier"]
          or event.get("outcome") not in {"recorded", "rejected", "unknown"}
      ):
        raise ProjectionEvidenceError("projection_admission_invalid")
      attempt["admission"] = event["outcome"]
    elif kind == "delivery":
      attempt = attempts.get(event["gate_call_id"])
      if (
          attempt is None
          or attempt["delivery"] is not None
          or attempt["admission"] is None
          or attempt["event"]["handler_id"] != event["handler_id"]
          or not handlers[event["handler_id"]]["barrier"]
          or event.get("outcome") not in DELIVERY_OUTCOMES
      ):
        raise ProjectionEvidenceError("projection_delivery_invalid")
      attempt["delivery"] = event["outcome"]
    elif kind == "response_barrier":
      handler = handlers[event["handler_id"]]
      if handler["barrier"] or event.get("reason") not in {
          "final_response",
          "handler_close",
      }:
        raise ProjectionEvidenceError("projection_handler_lifecycle_invalid")
      handler["barrier"] = True
    elif kind == "handler_terminal":
      handler = handlers[event["handler_id"]]
      attempt_id = handler["attempt"]
      attempt = attempts.get(attempt_id) if attempt_id is not None else None
      if (
          not handler["barrier"]
          or (
              attempt is not None
              and (attempt["admission"] is None or attempt["delivery"] is None)
          )
          or event.get("outcome")
          not in {
              "completed",
              "failed",
              "parse_failed",
              "bounded_discovery_early_close",
          }
      ):
        raise ProjectionEvidenceError("projection_handler_lifecycle_invalid")
      handler["terminal"] = True
    elif kind == "lease_finalized":
      lease_outcome = event.get("outcome")
      if lease_outcome not in {"complete", "incomplete"} or any(
          not handler["terminal"]
          for handler in handlers.values()
          if handler["lease_id"] == event["lease_id"]
      ):
        raise ProjectionEvidenceError("projection_evidence_incomplete")
      incomplete_lease = incomplete_lease or lease_outcome == "incomplete"
      del open_leases[event["lease_id"]]
      finalized_leases += 1
    elif kind == "sample_sealed":
      expected_outcome = (
          "complete" if evidence_status in complete_statuses else "incomplete"
      )
      if (
          sample_sealed
          or open_leases
          or any(not handler["terminal"] for handler in handlers.values())
          or event.get("outcome") != expected_outcome
          or sequence != event_count
      ):
        raise ProjectionEvidenceError("projection_sample_seal_invalid")
      sample_sealed = True

  if (
      open_leases
      or any(not handler["terminal"] for handler in handlers.values())
      or finalized_leases != finalized_lease_count
  ):
    raise ProjectionEvidenceError("projection_lease_lifecycle_invalid")
  if snapshot["sealed"] != sample_sealed:
    raise ProjectionEvidenceError("projection_sample_seal_invalid")
  incomplete_attempt = False
  for gate_call_id, attempt in attempts.items():
    admission = attempt["admission"]
    delivery = attempt["delivery"]
    if admission is None or delivery is None:
      raise ProjectionEvidenceError("projection_attempt_incomplete")
    if (
        attempt["event"]["side_effect_class"] == SIDE_EFFECT_SANDBOX_FILESYSTEM
        and not attempt["fenced"]
    ):
      raise ProjectionEvidenceError("projection_side_effect_fence_invalid")
    if not delivery_completes_attempt(admission, delivery):
      incomplete_attempt = True
    if admission == "recorded":
      event = attempt["event"]
      calls[gate_call_id] = ValidatedGateCall(
          gate_call_id=gate_call_id,
          lease_id=event["lease_id"],
          native_call_id=event["native_call_id"],
          commit_sequence=event["commit_sequence"],
          exposure_epoch=event["exposure_epoch"],
          side_effect_class=event["side_effect_class"],
      )

  if incomplete_attempt and not incomplete_lease:
    raise ProjectionEvidenceError("projection_evidence_status_invalid")
  if evidence_status == "attempt_incomplete" and not incomplete_lease:
    raise ProjectionEvidenceError("projection_evidence_status_invalid")
  if evidence_status in complete_statuses and incomplete_lease:
    raise ProjectionEvidenceError("projection_evidence_incomplete")
  if require_complete and evidence_status not in complete_statuses:
    raise ProjectionEvidenceError("projection_evidence_incomplete")

  return ValidatedProjectionLedger(
      gate_instance_id=gate_instance_id,
      event_count=event_count,
      event_digest=calculated_digest,
      finalized_lease_count=finalized_lease_count,
      evidence_status=evidence_status,
      sealed=sample_sealed,
      calls=calls,
  )


__all__ = [
    "canonical_event_digest",
    "canonical_json_bytes",
    "canonical_json_digest",
    "DELIVERY_OUTCOMES",
    "delivery_completes_attempt",
    "EVIDENCE_SCHEMA_VERSION",
    "GATE_POLICY_VERSION",
    "projection_contract",
    "ProjectionEvidenceError",
    "OPENCLAW_TRACE_POLICY",
    "PROJECTION_PROTOCOL",
    "SIDE_EFFECT_NONE",
    "SIDE_EFFECT_POLICY_VERSION",
    "SIDE_EFFECT_SANDBOX_FILESYSTEM",
    "side_effect_inventory_digest",
    "side_effect_policy_for_routes",
    "TRACE_FORMAT_V2",
    "ValidatedGateCall",
    "ValidatedProjectionLedger",
    "validate_projection_snapshot",
]
