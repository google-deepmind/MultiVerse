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

"""Tests for trusted OpenClaw projection evidence."""

from __future__ import annotations

import copy
import hashlib
from unittest import mock

import pytest

from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.execution import HarnessToolExecutionContext
from multiverse.harnesses.openclaw.projection import call_set_mismatch_diagnostic
from multiverse.harnesses.openclaw.projection import canonical_event_digest
from multiverse.harnesses.openclaw.projection import canonical_json_bytes
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_NONE
from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_SANDBOX_FILESYSTEM
from multiverse.harnesses.openclaw.projection import validate_projection_snapshot
from multiverse.harnesses.openclaw.rest_gate import LeaseRegistry
from multiverse.harnesses.openclaw.rest_gate import LeaseStateError
from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime
from multiverse.harnesses.openclaw.terminal import OpenClawTimedOutToolCallError

_SESSION_KEY = "agent:main:multiverse-task-" + "a" * 32


class _LedgerBuilder:

  def __init__(self) -> None:
    self.registry = LeaseRegistry(30)
    opened = self.registry.open(
        run_id="run-1",
        sample_id="sample-1",
        session_id=_SESSION_KEY,
        turn_id="native-1",
        native_call_id="native-1",
    )
    self.lease_id = opened["lease_id"]
    self.request_token = opened["request_token"]
    self.handlers: list[tuple[str, object]] = []

  def open_lease(self, native_call_id: str) -> None:
    opened = self.registry.open(
        run_id="run-1",
        sample_id="sample-1",
        session_id=_SESSION_KEY,
        turn_id=native_call_id,
        native_call_id=native_call_id,
    )
    self.lease_id = opened["lease_id"]
    self.request_token = opened["request_token"]

  def commit(
      self,
      gate_call_id: str,
      *,
      side_effect_class: str = SIDE_EFFECT_NONE,
  ) -> tuple[str, object]:
    handler_id = self.registry.start_handler()
    assert self.registry.classify_handler(handler_id, data_plane=True)
    context = self.registry.begin_request(self.lease_id, self.request_token)
    assert context is not None
    self.registry.record_request_commit(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        side_effect_class=side_effect_class,
    )
    pair = (handler_id, context)
    self.handlers.append(pair)
    return pair

  def finish(
      self,
      pair: tuple[str, object],
      gate_call_id: str,
      *,
      admission: str = "recorded",
      delivery: str = "completed",
  ) -> None:
    handler_id, context = pair
    self.registry.record_admission(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome=admission,
    )
    self.registry.response_barrier(handler_id, reason="final_response")
    self.registry.record_delivery(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome=delivery,
    )
    self.registry.end_request()
    self.registry.finish_handler(handler_id)

  def snapshot(self) -> dict:
    self.registry.close(self.lease_id)
    self.registry.cleanup_complete(self.lease_id)
    return self.registry.projection_snapshot()


def _validate(snapshot: dict, **kwargs):
  return validate_projection_snapshot(
      snapshot,
      expected_run_id="run-1",
      expected_sample_id="sample-1",
      expected_session_id=_SESSION_KEY,
      **kwargs,
  )


def _resign(snapshot: dict) -> dict:
  snapshot = copy.deepcopy(snapshot)
  for sequence, event in enumerate(snapshot["events"], start=1):
    event["sequence"] = sequence
  snapshot["event_count"] = len(snapshot["events"])
  snapshot["event_bytes"] = sum(
      len(canonical_json_bytes(event)) + 1 for event in snapshot["events"]
  )
  snapshot["event_digest"] = canonical_event_digest(snapshot["events"])
  return snapshot


def test_calls_committed_before_any_response_share_an_epoch():
  builder = _LedgerBuilder()
  call_a = "a" * 32
  call_b = "b" * 32

  attempt_a = builder.commit(call_a)
  attempt_b = builder.commit(call_b)
  builder.finish(attempt_b, call_b)
  builder.finish(attempt_a, call_a)

  ledger = _validate(builder.snapshot())
  assert ledger.calls[call_a].commit_sequence == 1
  assert ledger.calls[call_b].commit_sequence == 2
  assert ledger.calls[call_a].exposure_epoch == 0
  assert ledger.calls[call_b].exposure_epoch == 0


def test_concurrent_handlers_may_classify_outside_socket_start_order():
  builder = _LedgerBuilder()
  first_handler = builder.registry.start_handler()
  second_handler = builder.registry.start_handler()

  assert builder.registry.classify_handler(second_handler, data_plane=True)
  assert builder.registry.classify_handler(first_handler, data_plane=True)

  for handler_id in (first_handler, second_handler):
    builder.registry.response_barrier(handler_id, reason="final_response")
    builder.registry.finish_handler(handler_id)

  validated = _validate(builder.snapshot())

  assert validated.evidence_status == "complete"


def test_validator_rejects_duplicate_handler_start_order():
  builder = _LedgerBuilder()
  first_handler = builder.registry.start_handler()
  second_handler = builder.registry.start_handler()

  for handler_id in (first_handler, second_handler):
    assert builder.registry.classify_handler(handler_id, data_plane=True)
    builder.registry.response_barrier(handler_id, reason="final_response")
    builder.registry.finish_handler(handler_id)

  snapshot = builder.snapshot()
  starts = [
      event
      for event in snapshot["events"]
      if event["kind"] == "handler_started"
  ]
  starts[1]["handler_start_order"] = starts[0]["handler_start_order"]

  with pytest.raises(
      ProjectionEvidenceError, match="projection_handler_lifecycle_invalid"
  ):
    _validate(_resign(snapshot))


def test_call_committed_after_a_response_has_a_later_epoch():
  builder = _LedgerBuilder()
  call_a = "a" * 32
  call_b = "b" * 32

  attempt_a = builder.commit(call_a)
  builder.finish(attempt_a, call_a)
  attempt_b = builder.commit(call_b)
  builder.finish(attempt_b, call_b)

  ledger = _validate(builder.snapshot())
  assert ledger.calls[call_a].exposure_epoch == 0
  assert ledger.calls[call_b].exposure_epoch == 1


def test_filesystem_producer_fences_a_later_commit_before_activation():
  builder = _LedgerBuilder()
  producer = "a" * 32
  consumer = "b" * 32

  producer_attempt = builder.commit(
      producer, side_effect_class=SIDE_EFFECT_SANDBOX_FILESYSTEM
  )
  consumer_attempt = builder.commit(consumer)
  builder.finish(producer_attempt, producer)
  builder.finish(consumer_attempt, consumer)

  ledger = _validate(builder.snapshot())
  assert ledger.calls[producer].exposure_epoch == 0
  assert ledger.calls[consumer].exposure_epoch == 1


def test_recorded_call_with_failed_delivery_is_not_projection_eligible():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id, delivery="failed")

  with pytest.raises(
      ProjectionEvidenceError, match="projection_evidence_incomplete"
  ):
    _validate(builder.snapshot())


def test_recorded_delivery_failure_remains_valid_for_unscored_audit():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id, delivery="failed")

  ledger = _validate(builder.snapshot(), require_complete=False)

  assert ledger.evidence_status == "attempt_incomplete"
  assert set(ledger.calls) == {call_id}


def _sealed_overflow_ledger(*, filesystem_commit: bool = False) -> dict:
  registry = LeaseRegistry(
      30,
      max_data_plane_attempts=2,
      max_evidence_events=13,
      max_evidence_bytes=100_000,
  )
  opened = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id=_SESSION_KEY,
      turn_id="native-1",
      native_call_id="native-1",
  )
  handler_id = registry.start_handler()
  assert registry.classify_handler(handler_id, data_plane=True)
  context = registry.begin_request(opened["lease_id"], opened["request_token"])
  assert context is not None
  gate_call_id = "a" * 32
  if filesystem_commit:
    with pytest.raises(LeaseStateError, match="capacity is exhausted"):
      registry.record_request_commit(
          context,
          handler_id=handler_id,
          gate_call_id=gate_call_id,
          side_effect_class=SIDE_EFFECT_SANDBOX_FILESYSTEM,
      )
  else:
    registry.record_request_commit(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        side_effect_class=SIDE_EFFECT_NONE,
    )
    # Each real phase falls back to the terminal reserve after ordinary
    # capacity is exhausted, so the gate/MultiVerse semantic audit remains
    # exact even though the sample is unscored for host evidence overflow.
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
  return registry.seal()["projection_ledger"]


@pytest.mark.parametrize("filesystem_commit", [False, True])
def test_evidence_overflow_seals_a_structurally_valid_prefix(filesystem_commit):
  snapshot = _sealed_overflow_ledger(filesystem_commit=filesystem_commit)

  ledger = _validate(snapshot, require_complete=False, require_sealed=True)

  assert ledger.evidence_status == "evidence_overflow"
  if filesystem_commit:
    assert not any(
        event["kind"] in {"request_commit", "sandbox_side_effect_fence"}
        for event in snapshot["events"]
    )
  else:
    assert set(ledger.calls) == {"a" * 32}


def test_required_runtime_classifies_valid_evidence_overflow_as_unscored():
  snapshot = _sealed_overflow_ledger()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  gate_call_id = "a" * 32
  call_digest = hashlib.sha256(gate_call_id.encode()).hexdigest()
  row = _call_log_row(
      snapshot,
      gate_call_id,
      "native-1",
      require_complete=False,
      require_sealed=True,
  )
  with pytest.raises(UnscoredExecutionError) as call_log_error:
    runtime.validate_call_log([row], projection_snapshot=snapshot)
  assert call_log_error.value.error_kind == (
      "openclaw_projection_evidence_overflow"
  )
  assert runtime.seen_gate_call_ids == {gate_call_id}

  state = {
      "state": "sealed",
      "gate_instance_id": snapshot["gate_instance_id"],
      "semantic_call_count": 1,
      "semantic_call_digest": call_digest,
      "multiverse_call_count": 1,
      "multiverse_call_digest": call_digest,
      "projection_ledger": snapshot,
  }

  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=state,
  ):
    with pytest.raises(UnscoredExecutionError) as raised:
      runtime.seal()

  assert raised.value.error_kind == "openclaw_projection_evidence_overflow"


def test_evidence_overflow_does_not_hide_a_missing_call_log_row():
  snapshot = _sealed_overflow_ledger()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])

  with pytest.raises(
      HarnessSecurityError, match="projection_call_log_set_mismatch"
  ):
    runtime.validate_call_log([], projection_snapshot=snapshot)


def test_call_log_set_mismatch_records_counts_and_digests():
  snapshot = _sealed_overflow_ledger()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])

  with pytest.raises(HarnessSecurityError) as raised:
    runtime.validate_call_log([], projection_snapshot=snapshot)

  evidence = raised.value.diagnostic_record()["evidence"]
  assert evidence["expected_count"] == 0
  assert evidence["observed_count"] == 1
  assert evidence["expected_digest"] == hashlib.sha256(b"").hexdigest()
  assert (
      evidence["observed_digest"]
      == hashlib.sha256(("a" * 32).encode()).hexdigest()
  )


def test_call_set_mismatch_diagnostic_is_order_independent_and_bounded():
  first = call_set_mismatch_diagnostic(["b", "a"], {"c": 1})
  second = call_set_mismatch_diagnostic(["a", "b"], ["c"])

  assert first == second
  assert first["expected_count"] == 2
  assert first["observed_count"] == 1
  assert set(first) == {
      "expected_count",
      "observed_count",
      "expected_digest",
      "observed_digest",
  }
  assert first["expected_digest"] != first["observed_digest"]


def test_projection_error_without_diagnostic_stays_evidence_free():
  error = ProjectionEvidenceError("projection_evidence_incomplete")

  assert error.diagnostic is None
  assert error.code == "projection_evidence_incomplete"


def test_evidence_overflow_does_not_hide_a_multiverse_digest_mismatch():
  snapshot = _sealed_overflow_ledger()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  gate_call_id = "a" * 32
  call_digest = hashlib.sha256(gate_call_id.encode()).hexdigest()
  row = _call_log_row(
      snapshot,
      gate_call_id,
      "native-1",
      require_complete=False,
      require_sealed=True,
  )
  with pytest.raises(UnscoredExecutionError):
    runtime.validate_call_log([row], projection_snapshot=snapshot)

  state = {
      "state": "sealed",
      "gate_instance_id": snapshot["gate_instance_id"],
      "semantic_call_count": 1,
      "semantic_call_digest": call_digest,
      "multiverse_call_count": 1,
      "multiverse_call_digest": "f" * 64,
      "projection_ledger": snapshot,
  }
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=state,
  ):
    with pytest.raises(
        HarnessSecurityError, match="terminal_semantic_call_audit_mismatch"
    ):
      runtime.seal()


def test_agent_rollback_preserves_verified_overflow_for_terminal_audit():
  snapshot = _sealed_overflow_ledger()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  gate_call_id = "a" * 32
  row = _call_log_row(
      snapshot,
      gate_call_id,
      "native-1",
      require_complete=False,
      require_sealed=True,
  )
  agent = object.__new__(EndUserHarnessAgent)
  agent._harness_type = "openclaw"
  agent._openclaw_runtime = runtime
  agent._execution_context = HarnessToolExecutionContext()
  agent._trusted_tool_failure = None
  agent._trusted_tool_unresolved_failure = None
  agent._last_usage = {"model_calls": 0}
  agent._is_first_turn = True

  def validate_overflow(_history, _call_type):
    runtime.validate_call_log([row], projection_snapshot=snapshot)

  agent._step_impl = validate_overflow
  with pytest.raises(UnscoredExecutionError) as step_error:
    agent.step([])

  assert step_error.value.error_kind == "openclaw_projection_evidence_overflow"
  assert runtime.seen_gate_call_ids == set()
  assert runtime.terminal_audit_gate_call_ids == {gate_call_id}
  assert runtime.gate_instance_id is None
  assert runtime.terminal_audit_gate_instance_id == snapshot["gate_instance_id"]
  assert runtime.projection_event_count == 0
  assert runtime.terminal_audit_event_count == snapshot["event_count"]
  assert runtime.terminal_audit_event_digest == snapshot["event_digest"]

  call_digest = hashlib.sha256(gate_call_id.encode()).hexdigest()
  state = {
      "state": "sealed",
      "gate_instance_id": snapshot["gate_instance_id"],
      "semantic_call_count": 1,
      "semantic_call_digest": call_digest,
      "multiverse_call_count": 1,
      "multiverse_call_digest": call_digest,
      "projection_ledger": snapshot,
  }
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=state,
  ):
    with pytest.raises(UnscoredExecutionError) as seal_error:
      agent.seal_inference()

  assert seal_error.value.error_kind == "openclaw_projection_evidence_overflow"

  restarted_state = copy.deepcopy(state)
  restarted_state["gate_instance_id"] = "b" * 32
  restarted_state["projection_ledger"]["gate_instance_id"] = "b" * 32
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=restarted_state,
  ):
    with pytest.raises(
        HarnessSecurityError, match="projection_gate_instance_mismatch"
    ):
      agent.seal_inference()


def test_lease_open_overflow_leaves_no_unrecorded_live_lease():
  registry = LeaseRegistry(
      30,
      max_data_plane_attempts=2,
      max_evidence_events=11,
      max_evidence_bytes=100_000,
  )
  first = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id=_SESSION_KEY,
      turn_id="native-1",
      native_call_id="native-1",
  )
  registry.close(first["lease_id"])
  registry.cleanup_complete(first["lease_id"])

  with pytest.raises(LeaseStateError, match="capacity is exhausted"):
    registry.open(
        run_id="run-1",
        sample_id="sample-1",
        session_id=_SESSION_KEY,
        turn_id="native-2",
        native_call_id="native-2",
    )

  state = registry.snapshot()
  assert state["state"] == "idle"
  assert "lease_id" not in state
  ledger = _validate(
      registry.seal()["projection_ledger"],
      require_complete=False,
      require_sealed=True,
  )
  assert ledger.evidence_status == "evidence_overflow"
  assert ledger.finalized_lease_count == 1


def test_snapshot_must_extend_the_last_accepted_prefix_exactly():
  builder = _LedgerBuilder()
  first_call = "a" * 32
  attempt = builder.commit(first_call)
  builder.finish(attempt, first_call)
  first_snapshot = builder.snapshot()
  first_ledger = _validate(first_snapshot)

  builder.open_lease("native-2")
  second_call = "b" * 32
  attempt = builder.commit(second_call)
  builder.finish(attempt, second_call)
  second_snapshot = builder.snapshot()

  second_ledger = _validate(
      second_snapshot,
      expected_gate_instance_id=first_ledger.gate_instance_id,
      previous_event_count=first_ledger.event_count,
      previous_event_digest=first_ledger.event_digest,
  )
  assert second_ledger.event_count > first_ledger.event_count

  with pytest.raises(
      ProjectionEvidenceError, match="projection_snapshot_not_extension"
  ):
    _validate(
        second_snapshot,
        expected_gate_instance_id=first_ledger.gate_instance_id,
        previous_event_count=first_ledger.event_count,
        previous_event_digest="0" * 64,
    )


def test_validator_rejects_a_missing_filesystem_fence():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(
      call_id, side_effect_class=SIDE_EFFECT_SANDBOX_FILESYSTEM
  )
  builder.finish(attempt, call_id)
  snapshot = builder.snapshot()
  fence_index = next(
      index
      for index, event in enumerate(snapshot["events"])
      if event["kind"] == "sandbox_side_effect_fence"
  )
  del snapshot["events"][fence_index]
  for event in snapshot["events"][fence_index:]:
    event["exposure_epoch"] -= 1

  with pytest.raises(
      ProjectionEvidenceError, match="projection_side_effect_fence_invalid"
  ):
    _validate(_resign(snapshot))


def test_validator_rejects_cross_lease_sample_context():
  builder = _LedgerBuilder()
  builder.registry.close(builder.lease_id)
  builder.registry.cleanup_complete(builder.lease_id)
  builder.open_lease("native-2")
  snapshot = builder.snapshot()
  lease_opens = [
      event for event in snapshot["events"] if event["kind"] == "lease_open"
  ]
  lease_opens[1]["sample_id"] = "different-sample"

  with pytest.raises(
      ProjectionEvidenceError, match="projection_lease_context_mismatch"
  ):
    validate_projection_snapshot(_resign(snapshot))


def test_validator_rejects_overlapping_exclusive_leases():
  builder = _LedgerBuilder()
  builder.registry.close(builder.lease_id)
  builder.registry.cleanup_complete(builder.lease_id)
  builder.open_lease("native-2")
  snapshot = builder.snapshot()
  lease_open_indexes = [
      index
      for index, event in enumerate(snapshot["events"])
      if event["kind"] == "lease_open"
  ]
  second_open = snapshot["events"].pop(lease_open_indexes[1])
  snapshot["events"].insert(1, second_open)

  with pytest.raises(
      ProjectionEvidenceError, match="projection_lease_lifecycle_invalid"
  ):
    _validate(_resign(snapshot))


def test_model_attempt_limit_remains_complete_typed_evidence():
  registry = LeaseRegistry(
      30,
      max_data_plane_attempts=2,
      max_evidence_events=64,
      max_evidence_bytes=64 * 1024,
  )
  opened = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id=_SESSION_KEY,
      turn_id="native-1",
      native_call_id="native-1",
  )
  first = registry.start_handler()
  assert registry.classify_handler(first, data_plane=True)
  registry.response_barrier(first, reason="final_response")
  registry.finish_handler(first)
  second = registry.start_handler()
  assert not registry.classify_handler(second, data_plane=True)
  registry.response_barrier(second, reason="final_response")
  registry.finish_handler(second)
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  snapshot = registry.projection_snapshot()

  ledger = _validate(snapshot)

  assert ledger.evidence_status == "model_attempt_limit_exceeded"


def test_raw_eof_handlers_cannot_bypass_the_model_attempt_limit():
  registry = LeaseRegistry(
      30,
      max_data_plane_attempts=2,
      max_evidence_events=64,
      max_evidence_bytes=64 * 1024,
  )
  opened = registry.open(
      run_id="run-1",
      sample_id="sample-1",
      session_id=_SESSION_KEY,
      turn_id="native-1",
      native_call_id="native-1",
  )

  first = registry.start_handler()
  registry.finish_handler(first)
  second = registry.start_handler()
  registry.finish_handler(second)
  third = registry.start_handler()
  registry.finish_handler(third)

  assert registry.snapshot()["projection_evidence_status"] == (
      "model_attempt_limit_exceeded"
  )
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  ledger = _validate(registry.projection_snapshot())

  assert ledger.evidence_status == "model_attempt_limit_exceeded"
  assert (
      len([
          event
          for event in registry.projection_snapshot()["events"]
          if event["kind"] == "handler_started"
      ])
      == 2
  )


def test_validated_bounded_discovery_early_close_is_typed_and_nonfatal():
  builder = _LedgerBuilder()
  handler_id = builder.registry.start_handler()
  assert builder.registry.classify_handler(handler_id, data_plane=True)
  builder.registry.response_barrier(handler_id, reason="final_response")
  builder.registry.record_bounded_discovery_early_close(handler_id)
  builder.registry.finish_handler(handler_id)

  ledger = _validate(builder.snapshot())

  assert ledger.evidence_status == "complete"
  assert any(
      event["kind"] == "handler_terminal"
      and event["outcome"] == "bounded_discovery_early_close"
      for event in builder.registry.projection_snapshot()["events"]
  )


def _required_runtime(side_effect_policy_digest: str) -> OpenClawTurnRuntime:
  return OpenClawTurnRuntime(
      url="http://localhost:18789",
      token="",
      model_ref="test/model",
      turn_deadline=30,
      max_model_calls=None,
      multiverse_url="http://localhost:7100",
      session_key=_SESSION_KEY,
      session_id="12345678-1234-4123-8123-123456789abc",
      transcript_filename="12345678-1234-4123-8123-123456789abc.jsonl",
      run_id="run-1",
      sample_id="sample-1",
      config_dir="",
      sessions_dir="",
      logs_dir="",
      terminal={"enabled": True},
      side_effect_policy_digest=side_effect_policy_digest,
  )


def _call_log_row(
    snapshot: dict,
    call_id: str,
    native_call_id: str,
    **validation_kwargs,
) -> dict:
  ledger = _validate(snapshot, **validation_kwargs)
  call = ledger.calls[call_id]
  return {
      "id": "semantic-1",
      "tool_name": "contacts_search",
      "args": {"q": "Ada"},
      "status": "success",
      "gate_evidence": {
          "run_id": "run-1",
          "sample_id": "sample-1",
          "session_id": _SESSION_KEY,
          "turn_id": native_call_id,
          "gate_instance_id": ledger.gate_instance_id,
          "lease_id": call.lease_id,
          "native_call_id": native_call_id,
          "gate_call_id": call_id,
      },
  }


def test_terminal_seal_preserves_projection_context_failure():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id)
  builder.snapshot()
  snapshot = builder.registry.seal()["projection_ledger"]
  snapshot["events"][0]["run_id"] = "run-other"
  snapshot = _resign(snapshot)
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  state = {
      "state": "sealed",
      "gate_instance_id": snapshot["gate_instance_id"],
      "semantic_call_count": 1,
      "semantic_call_digest": hashlib.sha256(call_id.encode()).hexdigest(),
      "multiverse_call_count": 1,
      "multiverse_call_digest": hashlib.sha256(call_id.encode()).hexdigest(),
      "projection_ledger": snapshot,
  }

  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=state,
  ):
    with pytest.raises(
        HarnessSecurityError, match="projection_lease_context_mismatch"
    ):
      runtime.seal()


_GATE_TOOL_TIMEOUT = {
    "version": 2,
    "stage": "upstream_timeout",
    "disposition": "transient_infra",
    "request_method": "POST",
    "request_class": "semantic",
    "discovery_route_category": "none",
    "elapsed_time_bucket": "60s_or_more",
    "turn_id": "native-1",
    "native_call_id": "native-1",
}


def _timed_out_seal_state(
    *, tamper: bool = False, recorded_call_id: str | None = None
) -> dict:
  """A sealed gate state with one timed-out call (admission unknown).

  ``recorded_call_id`` adds a normally recorded call before it.
  """
  builder = _LedgerBuilder()
  if recorded_call_id is not None:
    recorded = builder.commit(recorded_call_id)
    builder.finish(recorded, recorded_call_id)
  call_id = "a" * 32
  pair = builder.commit(call_id)
  builder.finish(pair, call_id, admission="unknown", delivery="failed")
  builder.snapshot()
  state = builder.registry.seal()
  state["transport_failure"] = dict(_GATE_TOOL_TIMEOUT)
  if tamper:
    state["projection_ledger"]["events"][0]["run_id"] = "run-other"
  return state


def _seal_runtime(state: dict) -> OpenClawTurnRuntime:
  runtime = _required_runtime(
      state["projection_ledger"]["side_effect_policy_digest"]
  )
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  return runtime


@pytest.mark.parametrize(
    ("seen_mid_turn", "read_state", "expected"),
    [
        (True, {}, TransientInfrastructureError),
        (
            False,
            {"transport_failure": _GATE_TOOL_TIMEOUT},
            TransientInfrastructureError,
        ),
        (False, {}, OpenClawTimedOutToolCallError),
        (
            False,
            {
                "transport_failure": {
                    **_GATE_TOOL_TIMEOUT,
                    "stage": "downstream_client_abort",
                }
            },
            OpenClawTimedOutToolCallError,
        ),
    ],
)
def test_timed_out_call_seal_is_transient_only_after_a_gate_tool_timeout(
    seen_mid_turn, read_state, expected
):
  state = _timed_out_seal_state()
  runtime = _seal_runtime(state)
  if seen_mid_turn:
    runtime._gate_failure = dict(_GATE_TOOL_TIMEOUT)

  with (
      mock.patch(
          "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
          side_effect=OpenClawTimedOutToolCallError(
              "still running", gate_state=state
          ),
      ),
      mock.patch(
          "multiverse.harnesses.openclaw.terminal.read_gate_state",
          return_value=read_state,
      ),
      pytest.raises(expected) as raised,
  ):
    runtime.seal()

  if expected is TransientInfrastructureError:
    assert raised.value.error_kind == "openclaw_gate_upstream_timeout"


@pytest.mark.parametrize("in_call_log", [True, False])
def test_timed_out_call_seal_requires_recorded_calls_to_match_the_call_log(
    in_call_log,
):
  state = _timed_out_seal_state(recorded_call_id="b" * 32)
  runtime = _seal_runtime(state)
  runtime._gate_failure = dict(_GATE_TOOL_TIMEOUT)
  runtime.terminal_audit_gate_call_ids = {"b" * 32} if in_call_log else set()

  with (
      mock.patch(
          "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
          side_effect=OpenClawTimedOutToolCallError(
              "still running", gate_state=state
          ),
      ),
      pytest.raises(
          TransientInfrastructureError if in_call_log else HarnessSecurityError
      ) as raised,
  ):
    runtime.seal()

  if not in_call_log:
    assert not isinstance(raised.value, TransientInfrastructureError)


def test_timed_out_call_seal_with_invalid_ledger_stays_a_security_failure():
  state = _timed_out_seal_state(tamper=True)
  runtime = _seal_runtime(state)
  runtime._gate_failure = dict(_GATE_TOOL_TIMEOUT)

  with (
      mock.patch(
          "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
          side_effect=OpenClawTimedOutToolCallError(
              "still running", gate_state=state
          ),
      ),
      pytest.raises(HarnessSecurityError) as raised,
  ):
    runtime.seal()

  assert not isinstance(raised.value, TransientInfrastructureError)


def test_runtime_matches_each_call_log_row_to_one_finalized_gate_call():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id)
  snapshot = builder.snapshot()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])

  runtime.validate_call_log(
      [_call_log_row(snapshot, call_id, "native-1")],
      projection_snapshot=snapshot,
  )

  assert runtime.projection_evidence_status == "validated"
  assert runtime.projection_event_count == snapshot["event_count"]
  assert runtime.seen_gate_call_ids == {call_id}
  assert runtime.projection_calls[call_id].commit_sequence == 1


def test_runtime_validation_failure_advances_none_of_its_evidence_cursors():
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id)
  snapshot = builder.snapshot()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  row = _call_log_row(snapshot, call_id, "native-1")
  row["gate_evidence"]["native_call_id"] = "native-other"
  row["gate_evidence"]["turn_id"] = "native-other"

  with pytest.raises(
      HarnessSecurityError, match="projection_call_log_context_mismatch"
  ):
    runtime.validate_call_log([row], projection_snapshot=snapshot)

  assert runtime.gate_instance_id is None
  assert runtime.seen_gate_call_ids == set()
  assert runtime.projection_event_count == 0
  assert runtime.projection_calls == {}


@pytest.mark.parametrize(
    "stage", ["downstream_response_headers", "downstream_response_body"]
)
def test_required_runtime_classifies_semantic_disconnect_as_unscored(stage):
  builder = _LedgerBuilder()
  call_id = "a" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id, delivery="failed")
  snapshot = builder.snapshot()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  row = _call_log_row(snapshot, call_id, "native-1", require_complete=False)

  runtime.validate_call_log([row], projection_snapshot=snapshot)

  sealed = builder.registry.seal()
  call_digest = hashlib.sha256(call_id.encode()).hexdigest()
  sealed.update({
      "multiverse_call_count": 1,
      "multiverse_call_digest": call_digest,
      "transport_failure": {
          "version": 2,
          "stage": stage,
          "disposition": "unresolved",
          "request_method": "POST",
          "request_class": "semantic",
          "discovery_route_category": "none",
          "elapsed_time_bucket": "under_100ms",
          "turn_id": "native-1",
          "native_call_id": "native-1",
      },
  })
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=sealed,
  ):
    with pytest.raises(UnscoredExecutionError) as raised:
      runtime.seal()

  assert raised.value.error_kind == f"openclaw_gate_{stage}"


@pytest.mark.parametrize(
    "stage", ["discovery_response_invalid", "discovery_response_oversized"]
)
def test_required_runtime_classifies_discovery_failure_as_unscored(stage):
  builder = _LedgerBuilder()
  handler_id = builder.registry.start_handler()
  assert builder.registry.classify_handler(handler_id, data_plane=True)
  builder.registry.response_barrier(handler_id, reason="final_response")
  builder.registry.finish_handler(handler_id)
  snapshot = builder.snapshot()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  runtime.validate_call_log([], projection_snapshot=snapshot)

  sealed = builder.registry.seal()
  sealed.update({
      "multiverse_call_count": 0,
      "multiverse_call_digest": hashlib.sha256(b"").hexdigest(),
      "transport_failure": {
          "version": 2,
          "stage": stage,
          "disposition": "unresolved",
          "request_method": "GET",
          "request_class": "discovery",
          "discovery_route_category": "tool",
          "elapsed_time_bucket": "under_100ms",
          "turn_id": "native-1",
          "native_call_id": "native-1",
      },
  })
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=sealed,
  ):
    with pytest.raises(UnscoredExecutionError) as raised:
      runtime.seal()

  assert raised.value.error_kind == f"openclaw_gate_{stage}"


def test_required_runtime_classifies_semantic_client_abort_as_transient():
  """A client disconnect mid-body on an admitted semantic call is a retryable
  delivery failure, not an unresolved boundary fault."""
  from multiverse.exceptions import TransientInfrastructureError

  builder = _LedgerBuilder()
  call_id = "b" * 32
  attempt = builder.commit(call_id)
  builder.finish(attempt, call_id, delivery="client_aborted")
  snapshot = builder.snapshot()
  runtime = _required_runtime(snapshot["side_effect_policy_digest"])
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  row = _call_log_row(snapshot, call_id, "native-1", require_complete=False)

  runtime.validate_call_log([row], projection_snapshot=snapshot)

  sealed = builder.registry.seal()
  call_digest = hashlib.sha256(call_id.encode()).hexdigest()
  sealed.update({
      "multiverse_call_count": 1,
      "multiverse_call_digest": call_digest,
      "transport_failure": {
          "version": 2,
          "stage": "downstream_client_abort",
          "disposition": "transient_infra",
          "request_method": "POST",
          "request_class": "semantic",
          "discovery_route_category": "none",
          "elapsed_time_bucket": "under_100ms",
          "turn_id": "native-1",
          "native_call_id": "native-1",
      },
  })
  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      return_value=sealed,
  ):
    with pytest.raises(TransientInfrastructureError) as raised:
      runtime.seal()

  assert raised.value.error_kind == "openclaw_gate_downstream_client_abort"
