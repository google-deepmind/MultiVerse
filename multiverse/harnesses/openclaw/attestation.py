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

"""Host-owned validation and identity binding for OpenClaw projection."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from typing import Any
from typing import Mapping

from multiverse.harnesses.openclaw.projection import canonical_json_digest
from multiverse.harnesses.openclaw.projection import EVIDENCE_SCHEMA_VERSION
from multiverse.harnesses.openclaw.projection import group_native_turn_calls
from multiverse.harnesses.openclaw.projection import OPENCLAW_TRACE_POLICY
from multiverse.harnesses.openclaw.projection import PROJECTION_CONTRACT_VERSION
from multiverse.harnesses.openclaw.projection import PROJECTION_PROTOCOL
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_POLICY_VERSION
from multiverse.harnesses.openclaw.projection import TRACE_FORMAT_V2
from multiverse.harnesses.openclaw.projection import validate_projection_snapshot
from multiverse.harnesses.openclaw.projection import ValidatedProjectionLedger
from multiverse.results.persistence import atomic_write_json
from multiverse.verification.execution_trace import build_execution_trace

ATTESTATION_FIELD = "multiverse_trace_projection_attestation"
EVIDENCE_FIELD = "multiverse_trace_projection_evidence"
CAPTURE_FIELD = "multiverse_trace_projection_capture"
CONTEXT_FIELD = "multiverse_trace_projection_context"
ATTESTATION_SCHEMA_VERSION = 1
_HEX_64 = re.compile(r"^[0-9a-f]{64}$")
_HEX_32 = re.compile(r"^[0-9a-f]{32}$")
_CONTEXT_ID = re.compile(r"^[A-Za-z0-9._:/|-]{1,256}$")
_ATTESTATION_FIELDS = {
    "schema_version",
    "projection_protocol",
    "policy",
    "scored_view",
    "trace_format",
    "evidence_disposition",
    "evidence_schema_version",
    "event_count",
    "gate_instance_digest",
    "projection_context_digest",
    "canonical_ledger_digest",
    "route_side_effect_policy_digest",
    "evidence_certificate_digest",
    "evidence_certificate_disposition",
    "projected_trace_digest",
    "trace_ledger_binding_digest",
}
_CONTEXT_FIELDS = {
    "schema_version",
    "gate_instance_id",
    "run_id",
    "sample_id",
    "session_id",
    "side_effect_policy_digest",
}
_PROJECTED_TOOL_CALL_FIELDS = {
    "name",
    "args",
    "id",
    "projection_native_call_id",
    "projection_commit_sequence",
    "projection_exposure_epoch",
    "projection_side_effect_class",
}


def _projection_context(
    *,
    gate_instance_id: object,
    run_id: object,
    sample_id: object,
    session_id: object,
    side_effect_policy_digest: object,
) -> dict[str, Any]:
  context = {
      "schema_version": 1,
      "gate_instance_id": gate_instance_id,
      "run_id": run_id,
      "sample_id": sample_id,
      "session_id": session_id,
      "side_effect_policy_digest": side_effect_policy_digest,
  }
  if (
      not isinstance(gate_instance_id, str)
      or _HEX_32.fullmatch(gate_instance_id) is None
      or any(
          not isinstance(value, str) or _CONTEXT_ID.fullmatch(value) is None
          for value in (run_id, sample_id, session_id)
      )
      or not isinstance(side_effect_policy_digest, str)
      or _HEX_64.fullmatch(side_effect_policy_digest) is None
  ):
    raise ProjectionEvidenceError("projection_context_invalid")
  return context


def _stored_projection_context(payload: Mapping[str, Any]) -> dict[str, Any]:
  raw_context = payload.get(CONTEXT_FIELD)
  if (
      not isinstance(raw_context, Mapping)
      or set(raw_context) != _CONTEXT_FIELDS
  ):
    raise ProjectionEvidenceError("projection_context_invalid")
  context = _projection_context(
      gate_instance_id=raw_context.get("gate_instance_id"),
      run_id=raw_context.get("run_id"),
      sample_id=raw_context.get("sample_id"),
      session_id=raw_context.get("session_id"),
      side_effect_policy_digest=raw_context.get("side_effect_policy_digest"),
  )
  if dict(raw_context) != context:
    raise ProjectionEvidenceError("projection_context_invalid")
  if payload.get("sample_id") != context["sample_id"]:
    raise ProjectionEvidenceError("projection_result_context_mismatch")
  return context


def _trace_digest(model_logs: object, *, trace_format: str) -> tuple[str, str]:
  if not isinstance(model_logs, list):
    raise ProjectionEvidenceError("projection_model_logs_invalid")
  try:
    trace = build_execution_trace(model_logs, trace_format=trace_format)
  except (TypeError, ValueError) as error:
    raise ProjectionEvidenceError("projection_model_logs_invalid") from error
  trace_format = trace.get("trace_format")
  if not isinstance(trace_format, str):
    raise ProjectionEvidenceError("projection_trace_format_invalid")
  return trace_format, canonical_json_digest(trace)


def _required_trace_ledger_binding(
    model_logs: object,
    ledger: ValidatedProjectionLedger,
) -> str:
  """Rejoin every scorer-visible call to its sealed gate evidence."""
  if not isinstance(model_logs, list):
    raise ProjectionEvidenceError("projection_model_logs_invalid")

  expected_version = 2
  calls_by_id: dict[str, dict[str, Any]] = {}
  result_rows: list[dict[str, Any]] = []
  invocations: dict[str, list[str]] = {}
  invocation_order_by_turn: dict[str, list[str]] = {}
  batches_by_turn: dict[str, list[dict[str, Any]]] = {}
  turn_indexes: dict[str, int] = {}
  index_owners: dict[int, str] = {}
  last_started_turn_index = -1
  active_turn_id: str | None = None

  for position, entry in enumerate(model_logs):
    if not isinstance(entry, Mapping):
      raise ProjectionEvidenceError("projection_model_logs_invalid")
    entry_type = entry.get("type")
    data = entry.get("data")
    if not isinstance(data, Mapping):
      if entry_type in {"ai", "tool"}:
        raise ProjectionEvidenceError("projection_model_logs_invalid")
      continue

    if entry_type == "tool":
      result_id = data.get("tool_call_id")
      if not isinstance(result_id, str) or not result_id:
        raise ProjectionEvidenceError("projection_trace_result_invalid")
      result_rows.append({
          "position": position,
          "id": result_id,
          "name": data.get("name"),
      })
      continue
    if entry_type != "ai":
      continue

    content = data.get("content", "")
    if isinstance(content, list):
      for block in content:
        if not isinstance(block, Mapping):
          continue
        if block.get("type") == "tool_use":
          # Required OpenClaw writes semantic calls only through the
          # canonical tool_calls field. A second scorer-visible source would
          # not have a gate-owned join key.
          raise ProjectionEvidenceError("projection_trace_call_set_mismatch")
        if block.get("type") != "native_activity":
          continue
        phase = block.get("phase")
        is_invocation = phase == "invocation"
        if not is_invocation:
          continue
        native_call_id = block.get("native_call_id")
        native_turn_id = data.get("native_turn_id")
        if (
            not isinstance(native_call_id, str)
            or not native_call_id
            or not isinstance(native_turn_id, str)
            or not native_turn_id
        ):
          raise ProjectionEvidenceError(
              "projection_native_turn_binding_invalid"
          )
        invocations.setdefault(native_call_id, []).append(native_turn_id)
        invocation_order_by_turn.setdefault(native_turn_id, []).append(
            native_call_id
        )
    elif not isinstance(content, str):
      raise ProjectionEvidenceError("projection_model_logs_invalid")

    raw_calls = data.get("tool_calls", [])
    if not isinstance(raw_calls, list):
      raise ProjectionEvidenceError("projection_model_logs_invalid")
    if not raw_calls:
      continue

    native_turn_id = data.get("native_turn_id")
    native_turn_index = data.get("native_turn_index")
    batch_index = data.get("semantic_batch_index")
    batch_count = data.get("semantic_batch_count")
    role = data.get("projection_role")
    if (
        data.get("trace_projection_version") != expected_version
        or not isinstance(native_turn_id, str)
        or not native_turn_id
        or type(native_turn_index) is not int
        or native_turn_index < 0
        or type(batch_index) is not int
        or batch_index < 0
        or type(batch_count) is not int
        or batch_count <= 0
        or batch_index >= batch_count
        or role
        != (
            "native_turn_start"
            if batch_index == 0
            else "native_turn_continuation"
        )
    ):
      raise ProjectionEvidenceError("projection_trace_batch_invalid")
    if turn_indexes.setdefault(native_turn_id, native_turn_index) != (
        native_turn_index
    ) or index_owners.setdefault(native_turn_index, native_turn_id) != (
        native_turn_id
    ):
      raise ProjectionEvidenceError("projection_native_turn_binding_invalid")
    if batch_index == 0:
      if native_turn_index <= last_started_turn_index:
        raise ProjectionEvidenceError("projection_native_turn_binding_invalid")
      last_started_turn_index = native_turn_index
      active_turn_id = native_turn_id
    elif active_turn_id != native_turn_id:
      raise ProjectionEvidenceError("projection_trace_batch_invalid")

    batch_ids = []
    batch_names = []
    for raw_call in raw_calls:
      if (
          not isinstance(raw_call, Mapping)
          or set(raw_call) != _PROJECTED_TOOL_CALL_FIELDS
          or not isinstance(raw_call.get("name"), str)
          or not raw_call["name"]
          or not isinstance(raw_call.get("args"), Mapping)
      ):
        raise ProjectionEvidenceError("projection_trace_call_invalid")
      gate_call_id = raw_call.get("id")
      projected = ledger.calls.get(gate_call_id)
      if (
          not isinstance(gate_call_id, str)
          or gate_call_id in calls_by_id
          or projected is None
          or raw_call.get("projection_native_call_id")
          != projected.native_call_id
          or raw_call.get("projection_commit_sequence")
          != projected.commit_sequence
          or raw_call.get("projection_exposure_epoch")
          != projected.exposure_epoch
          or raw_call.get("projection_side_effect_class")
          != projected.side_effect_class
      ):
        raise ProjectionEvidenceError("projection_trace_call_set_mismatch")
      record = {
          "gate_call_id": gate_call_id,
          "native_call_id": projected.native_call_id,
          "native_turn_id": native_turn_id,
          "native_turn_index": native_turn_index,
          "semantic_batch_index": batch_index,
          "commit_sequence": projected.commit_sequence,
          "exposure_epoch": projected.exposure_epoch,
          "side_effect_class": projected.side_effect_class,
      }
      calls_by_id[gate_call_id] = record
      batch_ids.append(gate_call_id)
      batch_names.append(raw_call["name"])
    batches_by_turn.setdefault(native_turn_id, []).append({
        "position": position,
        "index": batch_index,
        "count": batch_count,
        "call_ids": batch_ids,
        "call_names": batch_names,
    })

  if set(calls_by_id) != set(ledger.calls):
    raise ProjectionEvidenceError("projection_trace_call_set_mismatch")
  result_ids = [row["id"] for row in result_rows]
  if len(result_ids) != len(set(result_ids)) or set(result_ids) != set(
      ledger.calls
  ):
    raise ProjectionEvidenceError("projection_trace_result_invalid")

  for observed_batches in batches_by_turn.values():
    for batch in observed_batches:
      following = model_logs[
          batch["position"] + 1 : batch["position"] + 1 + len(batch["call_ids"])
      ]
      if len(following) != len(batch["call_ids"]):
        raise ProjectionEvidenceError("projection_trace_result_invalid")
      for expected_id, expected_name, result_entry in zip(
          batch["call_ids"], batch["call_names"], following
      ):
        result_data = (
            result_entry.get("data")
            if isinstance(result_entry, Mapping)
            and result_entry.get("type") == "tool"
            else None
        )
        if (
            not isinstance(result_data, Mapping)
            or result_data.get("tool_call_id") != expected_id
            or result_data.get("name") != expected_name
        ):
          raise ProjectionEvidenceError("projection_trace_result_invalid")

  for gate_call_id, record in calls_by_id.items():
    parent_turns = invocations.get(record["native_call_id"], [])
    if parent_turns != [record["native_turn_id"]]:
      raise ProjectionEvidenceError("projection_native_turn_binding_invalid")

  for native_turn_id, observed_batches in batches_by_turn.items():
    turn_calls = [
        ledger.calls[record["gate_call_id"]]
        for record in calls_by_id.values()
        if record["native_turn_id"] == native_turn_id
    ]
    expected_batches = [
        [call.gate_call_id for call in group]
        for group in group_native_turn_calls(
            turn_calls,
            native_call_order=invocation_order_by_turn.get(native_turn_id, []),
        )
    ]
    if (
        [batch["index"] for batch in observed_batches]
        != list(range(len(expected_batches)))
        or any(
            batch["count"] != len(expected_batches)
            for batch in observed_batches
        )
        or [batch["call_ids"] for batch in observed_batches] != expected_batches
    ):
      raise ProjectionEvidenceError("projection_trace_batch_invalid")

  binding = {
      "schema_version": 1,
      "policy": OPENCLAW_TRACE_POLICY,
      "calls": sorted(
          calls_by_id.values(), key=lambda record: record["commit_sequence"]
      ),
  }
  return canonical_json_digest(binding)


def _contract_fields(contract: object) -> Mapping[str, Any]:
  fields = {
      "schema_version",
      "projection_protocol",
      "policy",
      "scored_view",
      "trace_format",
      "side_effect_policy_version",
      "side_effect_policy_digest",
  }
  if (
      not isinstance(contract, Mapping)
      or set(contract) != fields
      or contract.get("schema_version") != PROJECTION_CONTRACT_VERSION
      or contract.get("projection_protocol") != PROJECTION_PROTOCOL
      or contract.get("policy") != OPENCLAW_TRACE_POLICY
      or contract.get("side_effect_policy_version")
      != SIDE_EFFECT_POLICY_VERSION
      or not isinstance(contract.get("side_effect_policy_digest"), str)
      or _HEX_64.fullmatch(contract["side_effect_policy_digest"]) is None
  ):
    raise ProjectionEvidenceError("projection_contract_invalid")
  if (
      contract.get("scored_view") != "native_v2"
      or contract.get("trace_format") != TRACE_FORMAT_V2
  ):
    raise ProjectionEvidenceError("projection_contract_invalid")
  return contract


def build_host_attestation(
    payload: Mapping[str, Any],
    contract: object,
    *,
    expected_gate_instance_id: str,
    expected_run_id: str,
    expected_sample_id: str,
    expected_session_id: str,
    expected_side_effect_policy_digest: str,
    _require_capture: bool = False,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
  """Validate raw result evidence and build its bounded host attestation."""
  contract = _contract_fields(contract)
  context = _projection_context(
      gate_instance_id=expected_gate_instance_id,
      run_id=expected_run_id,
      sample_id=expected_sample_id,
      session_id=expected_session_id,
      side_effect_policy_digest=expected_side_effect_policy_digest,
  )
  if payload.get("sample_id") != expected_sample_id:
    raise ProjectionEvidenceError("projection_result_context_mismatch")
  capture = payload.get(CAPTURE_FIELD)
  capture_status = None
  if capture is not None:
    if (
        not isinstance(capture, Mapping)
        or set(capture) != {"schema_version", "policy", "evidence_status"}
        or capture.get("schema_version") != 1
        or capture.get("policy") != OPENCLAW_TRACE_POLICY
        or not isinstance(capture.get("evidence_status"), str)
        or not re.fullmatch(r"[a-z0-9_]{1,128}", capture["evidence_status"])
    ):
      raise ProjectionEvidenceError("projection_capture_invalid")
    capture_status = capture["evidence_status"]
  elif _require_capture:
    raise ProjectionEvidenceError("projection_capture_invalid")
  trace_format, projected_trace_digest = _trace_digest(
      payload.get("model_logs"), trace_format=contract["trace_format"]
  )
  if trace_format != contract["trace_format"]:
    raise ProjectionEvidenceError("projection_trace_format_mismatch")

  raw_evidence = payload.get(EVIDENCE_FIELD)
  ledger = validate_projection_snapshot(
      raw_evidence,
      expected_gate_instance_id=expected_gate_instance_id,
      expected_side_effect_policy_digest=expected_side_effect_policy_digest,
      expected_run_id=expected_run_id,
      expected_sample_id=expected_sample_id,
      expected_session_id=expected_session_id,
      require_complete=True,
      require_sealed=True,
  )
  trace_ledger_binding_digest = _required_trace_ledger_binding(
      payload.get("model_logs"), ledger
  )
  expected_capture_status = (
      "validated_sealed_model_attempt_limit"
      if ledger.evidence_status == "model_attempt_limit_exceeded"
      else "validated_sealed"
  )
  if capture_status is not None and capture_status != expected_capture_status:
    raise ProjectionEvidenceError("projection_capture_invalid")
  disposition = "validated_required"
  if ledger.evidence_status == "model_attempt_limit_exceeded":
    disposition += "_model_attempt_limit"
  attestation = {
      "schema_version": ATTESTATION_SCHEMA_VERSION,
      "projection_protocol": contract["projection_protocol"],
      "policy": OPENCLAW_TRACE_POLICY,
      "scored_view": contract["scored_view"],
      "trace_format": trace_format,
      "evidence_disposition": disposition,
      "evidence_schema_version": EVIDENCE_SCHEMA_VERSION,
      "event_count": ledger.event_count,
      "gate_instance_digest": (
          hashlib.sha256(ledger.gate_instance_id.encode("ascii")).hexdigest()
      ),
      "projection_context_digest": canonical_json_digest(context),
      "canonical_ledger_digest": ledger.event_digest,
      "route_side_effect_policy_digest": (
          raw_evidence.get("side_effect_policy_digest")
          if isinstance(raw_evidence, Mapping)
          else None
      ),
      "evidence_certificate_digest": (
          canonical_json_digest(raw_evidence) if ledger is not None else None
      ),
      "evidence_certificate_disposition": "persisted",
      "projected_trace_digest": projected_trace_digest,
      "trace_ledger_binding_digest": trace_ledger_binding_digest,
  }
  return attestation, copy.deepcopy(raw_evidence)


def attestation_digest(attestation: object) -> str:
  if not isinstance(attestation, Mapping):
    raise ProjectionEvidenceError("projection_attestation_invalid")
  return canonical_json_digest(attestation)


def bind_scoring_identity(
    base_identity: Mapping[str, Any], attestation: Mapping[str, Any]
) -> dict[str, Any]:
  identity = copy.deepcopy(dict(base_identity))
  identity.update({
      "execution_trace_format": attestation.get("trace_format"),
      "trace_projection_attestation_digest": attestation_digest(attestation),
  })
  return identity


def stamp_host_attestation(
    path: str,
    *,
    contract: Mapping[str, Any],
    expected_gate_instance_id: str,
    expected_run_id: str,
    expected_sample_id: str,
    expected_session_id: str,
    expected_side_effect_policy_digest: str,
) -> dict[str, Any]:
  """Replace any container-authored projection record with host validation."""
  with open(path, encoding="utf-8") as result_file:
    payload = json.load(result_file)
  if not isinstance(payload, dict):
    raise ProjectionEvidenceError("projection_result_invalid")
  payload.pop(ATTESTATION_FIELD, None)
  payload.pop(CONTEXT_FIELD, None)
  context = _projection_context(
      gate_instance_id=expected_gate_instance_id,
      run_id=expected_run_id,
      sample_id=expected_sample_id,
      session_id=expected_session_id,
      side_effect_policy_digest=expected_side_effect_policy_digest,
  )
  attestation, retained_evidence = build_host_attestation(
      payload,
      contract,
      expected_gate_instance_id=expected_gate_instance_id,
      expected_run_id=expected_run_id,
      expected_sample_id=expected_sample_id,
      expected_session_id=expected_session_id,
      expected_side_effect_policy_digest=(expected_side_effect_policy_digest),
      _require_capture=True,
  )
  payload.pop(CAPTURE_FIELD, None)
  if retained_evidence is None:
    payload.pop(EVIDENCE_FIELD, None)
  else:
    payload[EVIDENCE_FIELD] = retained_evidence
  payload[CONTEXT_FIELD] = context
  payload[ATTESTATION_FIELD] = attestation
  atomic_write_json(path, payload)
  return attestation


def validate_stored_attestation(
    payload: Mapping[str, Any], contract: Mapping[str, Any]
) -> tuple[bool, str, dict[str, Any] | None]:
  """Recompute all available host bindings before score reuse/publication."""
  if not isinstance(contract, Mapping):
    return False, "projection_contract_invalid", None
  observed = payload.get(ATTESTATION_FIELD)
  if not isinstance(observed, dict) or set(observed) != _ATTESTATION_FIELDS:
    return False, "projection attestation is missing", None
  try:
    contract = _contract_fields(contract)
  except ProjectionEvidenceError as error:
    return False, error.code, None
  try:
    context = _stored_projection_context(payload)
  except ProjectionEvidenceError as error:
    return False, error.code, None
  try:
    expected, _ = build_host_attestation(
        payload,
        contract,
        expected_gate_instance_id=context["gate_instance_id"],
        expected_run_id=context["run_id"],
        expected_sample_id=context["sample_id"],
        expected_session_id=context["session_id"],
        expected_side_effect_policy_digest=context["side_effect_policy_digest"],
    )
  except ProjectionEvidenceError as error:
    return False, error.code, None
  if observed != expected:
    return False, "projection attestation does not match result", None
  return True, "", dict(observed)


__all__ = [
    "ATTESTATION_FIELD",
    "bind_scoring_identity",
    "build_host_attestation",
    "CAPTURE_FIELD",
    "CONTEXT_FIELD",
    "EVIDENCE_FIELD",
    "stamp_host_attestation",
    "validate_stored_attestation",
]
