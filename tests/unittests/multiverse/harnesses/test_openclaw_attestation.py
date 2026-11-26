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

"""Host-side identity checks for OpenClaw trace projection."""

from __future__ import annotations

import copy
import json

import pytest

from multiverse.harnesses.openclaw.attestation import ATTESTATION_FIELD
from multiverse.harnesses.openclaw.attestation import bind_scoring_identity
from multiverse.harnesses.openclaw.attestation import build_host_attestation
from multiverse.harnesses.openclaw.attestation import CAPTURE_FIELD
from multiverse.harnesses.openclaw.attestation import CONTEXT_FIELD
from multiverse.harnesses.openclaw.attestation import EVIDENCE_FIELD
from multiverse.harnesses.openclaw.attestation import stamp_host_attestation
from multiverse.harnesses.openclaw.attestation import validate_stored_attestation
from multiverse.harnesses.openclaw.projection import projection_contract
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import side_effect_inventory_digest
from multiverse.harnesses.openclaw.projection import validate_projection_snapshot
from multiverse.harnesses.openclaw.rest_gate import LeaseRegistry


def _sealed_ledger(
    *,
    run_id: str = "run-1",
    sample_id: str = "sample-1",
    session_id: str = "session-1",
) -> dict:
  registry = LeaseRegistry(30)
  opened = registry.open(
      run_id=run_id,
      sample_id=sample_id,
      session_id=session_id,
      turn_id="native-1",
      native_call_id="native-1",
  )
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  return registry.seal()["projection_ledger"]


def _sealed_call_ledger() -> tuple[dict, str]:
  registry = LeaseRegistry(30)
  opened = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id="session-1",
      turn_id="native-1",
      native_call_id="native-1",
  )
  handler_id = registry.start_handler()
  assert registry.classify_handler(handler_id, data_plane=True)
  context = registry.begin_request(opened["lease_id"], opened["request_token"])
  assert context is not None
  gate_call_id = "a" * 32
  registry.record_request_commit(
      context,
      handler_id=handler_id,
      gate_call_id=gate_call_id,
      side_effect_class="none",
  )
  registry.record_admission(
      context,
      handler_id=handler_id,
      gate_call_id=gate_call_id,
      outcome="recorded",
  )
  registry.response_barrier(handler_id, reason="final_response")
  registry.record_delivery(
      context,
      handler_id=handler_id,
      gate_call_id=gate_call_id,
      outcome="completed",
  )
  registry.end_request()
  registry.finish_handler(handler_id)
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  return registry.seal()["projection_ledger"], gate_call_id


def _sealed_two_batch_ledger() -> tuple[dict, tuple[str, str]]:
  registry = LeaseRegistry(30)
  opened = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id="session-1",
      turn_id="native-1",
      native_call_id="native-1",
  )
  call_ids = ("a" * 32, "b" * 32)
  for gate_call_id in call_ids:
    handler_id = registry.start_handler()
    assert registry.classify_handler(handler_id, data_plane=True)
    context = registry.begin_request(
        opened["lease_id"], opened["request_token"]
    )
    assert context is not None
    registry.record_request_commit(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        side_effect_class="none",
    )
    registry.record_admission(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome="recorded",
    )
    registry.response_barrier(handler_id, reason="final_response")
    registry.record_delivery(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome="completed",
    )
    registry.end_request()
    registry.finish_handler(handler_id)
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  return registry.seal()["projection_ledger"], call_ids


def _sealed_two_turn_ledger() -> tuple[dict, tuple[str, str]]:
  registry = LeaseRegistry(30)
  call_ids = ("a" * 32, "b" * 32)
  for turn_index, gate_call_id in enumerate(call_ids, start=1):
    native_call_id = f"native-{turn_index}"
    opened = registry.open(
        run_id="run-1",
        sample_id="sample-1",
        session_id="session-1",
        turn_id=native_call_id,
        native_call_id=native_call_id,
    )
    handler_id = registry.start_handler()
    assert registry.classify_handler(handler_id, data_plane=True)
    context = registry.begin_request(
        opened["lease_id"], opened["request_token"]
    )
    assert context is not None
    registry.record_request_commit(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        side_effect_class="none",
    )
    registry.record_admission(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome="recorded",
    )
    registry.response_barrier(handler_id, reason="final_response")
    registry.record_delivery(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome="completed",
    )
    registry.end_request()
    registry.finish_handler(handler_id)
    registry.close(opened["lease_id"])
    registry.cleanup_complete(opened["lease_id"])
  return registry.seal()["projection_ledger"], call_ids


def _projected_call_logs(ledger: dict, gate_call_id: str) -> list:
  call = validate_projection_snapshot(
      ledger, require_complete=True, require_sealed=True
  ).calls[gate_call_id]
  data = {
      "content": [{
          "type": "native_activity",
          "phase": "invocation",
          "tool_name": "exec",
          "arguments": {"command": "curl ..."},
          "native_call_id": call.native_call_id,
          "counted_as_tool_call": False,
      }],
      "tool_calls": [{
          "name": "contacts_search",
          "args": {"q": "Ada"},
          "id": gate_call_id,
          "projection_native_call_id": call.native_call_id,
          "projection_commit_sequence": call.commit_sequence,
          "projection_exposure_epoch": call.exposure_epoch,
          "projection_side_effect_class": call.side_effect_class,
      }],
      "trace_projection_version": 2,
      "native_turn_id": "assistant-1",
      "native_turn_index": 0,
      "projection_role": "native_turn_start",
      "semantic_batch_index": 0,
      "semantic_batch_count": 1,
  }
  return [
      {"type": "ai", "data": data},
      {
          "type": "tool",
          "data": {
              "content": "PERSON",
              "tool_call_id": gate_call_id,
              "name": "contacts_search",
          },
      },
  ]


def _projected_two_batch_logs(ledger: dict, call_ids: tuple[str, str]) -> list:
  calls = validate_projection_snapshot(
      ledger, require_complete=True, require_sealed=True
  ).calls
  logs = []
  for batch_index, gate_call_id in enumerate(call_ids):
    call = calls[gate_call_id]
    logs.extend([
        {
            "type": "ai",
            "data": {
                "content": (
                    [{
                        "type": "native_activity",
                        "phase": "invocation",
                        "tool_name": "exec",
                        "arguments": {"command": "curl ..."},
                        "result": "done",
                        "native_call_id": call.native_call_id,
                        "counted_as_tool_call": False,
                    }]
                    if batch_index == 0
                    else ""
                ),
                "tool_calls": [{
                    "name": "contacts_search",
                    "args": {"q": str(batch_index)},
                    "id": gate_call_id,
                    "projection_native_call_id": call.native_call_id,
                    "projection_commit_sequence": call.commit_sequence,
                    "projection_exposure_epoch": call.exposure_epoch,
                    "projection_side_effect_class": call.side_effect_class,
                }],
                "trace_projection_version": 2,
                "native_turn_id": "assistant-1",
                "native_turn_index": 0,
                "projection_role": (
                    "native_turn_start"
                    if batch_index == 0
                    else "native_turn_continuation"
                ),
                "semantic_batch_index": batch_index,
                "semantic_batch_count": 2,
            },
        },
        {
            "type": "tool",
            "data": {
                "content": "PERSON",
                "tool_call_id": gate_call_id,
                "name": "contacts_search",
            },
        },
    ])
  return logs


def _projected_two_turn_logs(ledger: dict, call_ids: tuple[str, str]) -> list:
  calls = validate_projection_snapshot(
      ledger, require_complete=True, require_sealed=True
  ).calls
  logs = []
  for turn_index, gate_call_id in enumerate(call_ids):
    call = calls[gate_call_id]
    logs.extend([
        {
            "type": "ai",
            "data": {
                "content": [{
                    "type": "native_activity",
                    "phase": "invocation",
                    "tool_name": "exec",
                    "arguments": {"command": "curl ..."},
                    "result": "done",
                    "native_call_id": call.native_call_id,
                    "counted_as_tool_call": False,
                }],
                "tool_calls": [{
                    "name": "contacts_search",
                    "args": {"q": str(turn_index)},
                    "id": gate_call_id,
                    "projection_native_call_id": call.native_call_id,
                    "projection_commit_sequence": call.commit_sequence,
                    "projection_exposure_epoch": call.exposure_epoch,
                    "projection_side_effect_class": call.side_effect_class,
                }],
                "trace_projection_version": 2,
                "native_turn_id": f"assistant-{turn_index}",
                "native_turn_index": turn_index,
                "projection_role": "native_turn_start",
                "semantic_batch_index": 0,
                "semantic_batch_count": 1,
            },
        },
        {
            "type": "tool",
            "data": {
                "content": "PERSON",
                "tool_call_id": gate_call_id,
                "name": "contacts_search",
            },
        },
    ])
  return logs


def _contract() -> dict:
  return projection_contract(
      side_effect_digest=side_effect_inventory_digest(()),
  )


def _payload(
    *,
    evidence: bool = True,
    capture_status: str = "validated_sealed",
) -> dict:
  payload = {
      "sample_id": "sample-1",
      "model_logs": [{
          "type": "ai",
          "data": {
              "content": "done",
              "trace_projection_version": 2,
              "native_turn_id": "assistant-1",
              "native_turn_index": 0,
              "projection_role": "native_turn_start",
              "semantic_batch_count": 0,
          },
      }],
      "developer_instructions": [],
      CAPTURE_FIELD: {
          "schema_version": 1,
          "policy": "native-v2",
          "evidence_status": capture_status,
      },
  }
  if evidence:
    payload[EVIDENCE_FIELD] = _sealed_ledger()
  return payload


def _expected_context(payload: dict) -> dict[str, str]:
  ledger = payload.get(EVIDENCE_FIELD)
  if isinstance(ledger, dict):
    lease = next(
        event for event in ledger["events"] if event["kind"] == "lease_open"
    )
    return {
        "expected_gate_instance_id": ledger["gate_instance_id"],
        "expected_run_id": lease["run_id"],
        "expected_sample_id": lease["sample_id"],
        "expected_session_id": lease["session_id"],
        "expected_side_effect_policy_digest": ledger[
            "side_effect_policy_digest"
        ],
    }
  return {
      "expected_gate_instance_id": "a" * 32,
      "expected_run_id": "run-1",
      "expected_sample_id": payload["sample_id"],
      "expected_session_id": "session-1",
      "expected_side_effect_policy_digest": "a" * 64,
  }


def _stamp(path, *, contract: dict) -> dict:
  payload = json.loads(path.read_text(encoding="utf-8"))
  return stamp_host_attestation(
      str(path), contract=contract, **_expected_context(payload)
  )


def test_required_attestation_retains_and_revalidates_replay_evidence(tmp_path):
  path = tmp_path / "result.json"
  path.write_text(json.dumps(_payload()), encoding="utf-8")
  contract = _contract()

  attestation = _stamp(path, contract=contract)
  stored = json.loads(path.read_text(encoding="utf-8"))

  assert stored[ATTESTATION_FIELD] == attestation
  assert EVIDENCE_FIELD in stored
  assert attestation["evidence_disposition"] == "validated_required"
  assert attestation["evidence_certificate_disposition"] == "persisted"
  valid, reason, observed = validate_stored_attestation(stored, contract)
  assert (valid, reason, observed) == (True, "", attestation)

  stored[EVIDENCE_FIELD]["event_digest"] = "0" * 64
  valid, reason, _ = validate_stored_attestation(stored, contract)
  assert not valid
  assert reason == "projection_snapshot_digest_mismatch"


def test_attestation_rejoins_the_trace_to_each_ledger_call():
  ledger, gate_call_id = _sealed_call_ledger()
  payload = _payload()
  payload[EVIDENCE_FIELD] = ledger
  payload["model_logs"] = _projected_call_logs(ledger, gate_call_id)

  attestation, retained = build_host_attestation(
      payload, _contract(), **_expected_context(payload)
  )

  assert retained == ledger
  assert isinstance(attestation["trace_ledger_binding_digest"], str)
  assert len(attestation["trace_ledger_binding_digest"]) == 64


def test_required_attestation_rejects_a_ledger_call_missing_from_trace():
  ledger, _ = _sealed_call_ledger()
  payload = _payload()
  payload[EVIDENCE_FIELD] = ledger

  with pytest.raises(
      ProjectionEvidenceError, match="projection_trace_call_set_mismatch"
  ):
    build_host_attestation(
        payload,
        _contract(),
        **_expected_context(payload),
    )


@pytest.mark.parametrize(
    ("mutation", "error_code"),
    [
        ("wrong_parent", "projection_trace_call_set_mismatch"),
        ("wrong_epoch", "projection_trace_call_set_mismatch"),
        ("duplicate_call", "projection_trace_call_set_mismatch"),
        ("missing_result", "projection_trace_result_invalid"),
        ("result_before_call", "projection_trace_result_invalid"),
        ("wrong_result_name", "projection_trace_result_invalid"),
    ],
)
def test_required_attestation_rejects_a_changed_trace_ledger_join(
    mutation, error_code
):
  ledger, gate_call_id = _sealed_call_ledger()
  payload = _payload()
  payload[EVIDENCE_FIELD] = ledger
  payload["model_logs"] = _projected_call_logs(ledger, gate_call_id)
  if mutation == "wrong_parent":
    payload["model_logs"][0]["data"]["tool_calls"][0][
        "projection_native_call_id"
    ] = "native-other"
  elif mutation == "wrong_epoch":
    payload["model_logs"][0]["data"]["tool_calls"][0][
        "projection_exposure_epoch"
    ] += 1
  elif mutation == "duplicate_call":
    payload["model_logs"][0]["data"]["tool_calls"].append(
        copy.deepcopy(payload["model_logs"][0]["data"]["tool_calls"][0])
    )
  elif mutation == "missing_result":
    payload["model_logs"].pop()
  elif mutation == "result_before_call":
    payload["model_logs"].reverse()
  else:
    payload["model_logs"][1]["data"]["name"] = "gridwell_mail_search"

  with pytest.raises(ProjectionEvidenceError, match=error_code):
    build_host_attestation(
        payload,
        _contract(),
        **_expected_context(payload),
    )


def test_attestation_rejects_physically_reordered_batches():
  ledger, call_ids = _sealed_two_batch_ledger()
  payload = _payload()
  payload[EVIDENCE_FIELD] = ledger
  logs = _projected_two_batch_logs(ledger, call_ids)
  payload["model_logs"] = [*logs[2:4], *logs[0:2]]

  with pytest.raises(
      ProjectionEvidenceError,
      match="projection_(model_logs|trace_batch|native_turn)",
  ):
    build_host_attestation(
        payload,
        _contract(),
        **_expected_context(payload),
    )


def test_required_attestation_rejects_physically_reordered_native_turns():
  ledger, call_ids = _sealed_two_turn_ledger()
  payload = _payload()
  payload[EVIDENCE_FIELD] = ledger
  logs = _projected_two_turn_logs(ledger, call_ids)
  payload["model_logs"] = logs
  build_host_attestation(
      payload,
      _contract(),
      **_expected_context(payload),
  )
  payload["model_logs"] = [*logs[2:4], *logs[0:2]]

  with pytest.raises(
      ProjectionEvidenceError,
      match="projection_(model_logs|native_turn_binding)_invalid",
  ):
    build_host_attestation(
        payload,
        _contract(),
        **_expected_context(payload),
    )


def test_scoring_identity_content_hash_binds_the_exact_attestation(tmp_path):
  path = tmp_path / "result.json"
  path.write_text(json.dumps(_payload()), encoding="utf-8")
  attestation = _stamp(path, contract=_contract())
  base = {"schema_version": 2, "trace_projection": _contract()}

  first = bind_scoring_identity(base, attestation)
  changed = copy.deepcopy(attestation)
  changed["event_count"] += 1
  second = bind_scoring_identity(base, changed)

  assert (
      first["trace_projection_attestation_digest"]
      != second["trace_projection_attestation_digest"]
  )


def test_contract_cannot_claim_v1():
  payload = _payload()
  contract = _contract()
  contract["trace_format"] = "multiverse.execution_trace.v1"

  with pytest.raises(
      ProjectionEvidenceError, match="projection_contract_invalid"
  ):
    build_host_attestation(payload, contract, **_expected_context(payload))


def test_required_stamp_rejects_a_nonterminal_capture_status(tmp_path):
  path = tmp_path / "result.json"
  path.write_text(
      json.dumps(_payload(capture_status="validated")), encoding="utf-8"
  )

  with pytest.raises(
      ProjectionEvidenceError, match="projection_capture_invalid"
  ):
    _stamp(path, contract=_contract())


def test_host_attestation_rejects_a_cross_sample_ledger():
  payload = _payload()
  payload[EVIDENCE_FIELD] = _sealed_ledger(sample_id="sample-2")
  expected = _expected_context(payload)
  expected["expected_sample_id"] = "sample-1"

  with pytest.raises(
      ProjectionEvidenceError, match="projection_lease_context_mismatch"
  ):
    build_host_attestation(payload, _contract(), **expected)


@pytest.mark.parametrize(
    ("context_field", "wrong_value", "error_code"),
    [
        (
            "expected_gate_instance_id",
            "b" * 32,
            "projection_gate_instance_mismatch",
        ),
        ("expected_run_id", "run-2", "projection_lease_context_mismatch"),
        (
            "expected_session_id",
            "session-2",
            "projection_lease_context_mismatch",
        ),
        (
            "expected_side_effect_policy_digest",
            "f" * 64,
            "projection_side_effect_policy_mismatch",
        ),
    ],
)
def test_host_attestation_rejects_other_projection_contexts(
    context_field, wrong_value, error_code
):
  payload = _payload()
  expected = _expected_context(payload)
  expected[context_field] = wrong_value

  with pytest.raises(ProjectionEvidenceError, match=error_code):
    build_host_attestation(payload, _contract(), **expected)


def test_stored_attestation_rejects_cross_sample_evidence(tmp_path):
  path = tmp_path / "result.json"
  path.write_text(json.dumps(_payload()), encoding="utf-8")
  contract = _contract()
  _stamp(path, contract=contract)
  stored = json.loads(path.read_text(encoding="utf-8"))
  stored[EVIDENCE_FIELD] = _sealed_ledger(sample_id="sample-2")

  valid, reason, _ = validate_stored_attestation(stored, contract)

  assert not valid
  assert reason in {
      "projection_gate_instance_mismatch",
      "projection_lease_context_mismatch",
  }


def test_stored_attestation_rejects_context_substitution(tmp_path):
  path = tmp_path / "result.json"
  path.write_text(json.dumps(_payload()), encoding="utf-8")
  contract = _contract()
  _stamp(path, contract=contract)
  stored = json.loads(path.read_text(encoding="utf-8"))
  stored[CONTEXT_FIELD]["run_id"] = "run-2"

  valid, reason, _ = validate_stored_attestation(stored, contract)

  assert not valid
  assert reason == "projection_lease_context_mismatch"
