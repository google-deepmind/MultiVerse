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

"""Tests for multiverse.results.accounting."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from multiverse.harnesses.openclaw.attestation import ATTESTATION_FIELD
from multiverse.harnesses.openclaw.attestation import bind_scoring_identity
from multiverse.harnesses.openclaw.attestation import build_host_attestation
from multiverse.harnesses.openclaw.attestation import CONTEXT_FIELD
from multiverse.harnesses.openclaw.attestation import EVIDENCE_FIELD
from multiverse.harnesses.openclaw.projection import projection_contract
from multiverse.harnesses.openclaw.rest_gate import LeaseRegistry
from multiverse.results.accounting import finalize_outcome_accounting
from multiverse.results.accounting import OUTCOME_SCHEMA_VERSION
from multiverse.results.accounting import scheduled_case_outcome
from multiverse.results.accounting import write_interrupted_outcome_accounting
from multiverse.results.accounting import write_outcome_accounting
from multiverse.results.accounting import write_pending_outcome_accounting
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION


def _task(result_path, *, sample_id="sample", model="model"):
  return {
      "sample_id": sample_id,
      "action_model": model,
      "model_dir": model,
      "expected_result_path": str(result_path),
  }


def _scored_result(*, sample_id="sample", model="model"):
  return {
      "sample_id": sample_id,
      "model_name": model,
      "scored_at": "2026-07-27T00:00:00Z",
      "verifier_model": "verifier",
      "final_assertion_verdict": True,
      "verifier_dimension_status": {
          "dblevel": "scored",
          "final_response": "not_applicable",
          "instruction": "not_applicable",
      },
      "verifier_dblevel_output_text": "Evaluation: CORRECT_CHANGES",
      "verifier_dblevel_verdict": True,
      "verifier_dblevel_majority_vote_verdict_representer": 1,
      "verifier_votes": [
          {
              "voter_id": ordinal,
              "dblevel": {
                  "output_text": "Evaluation: CORRECT_CHANGES",
                  "verdict": True,
              },
          }
          for ordinal in range(1, 4)
      ],
      "multiverse_scoring_identity": {
          "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
          "verifier_model": "verifier",
          "scoring_semantics": {
              "schema_version": SCORING_SEMANTICS_VERSION,
              "number_of_verifier_votes": 3,
          },
      },
      "multiverse_inference_identity": {
          "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
          "harness_execution": None,
      },
      "trajectory": [{"type": "ai", "data": {}}],
  }


def _resumed_case(tmp_path, *, sample_id="sample", model="model"):
  result_path = tmp_path / "eval" / model / f"{sample_id}.run.json"
  result_path.parent.mkdir(parents=True, exist_ok=True)
  result_path.write_text(
      json.dumps(_scored_result(sample_id=sample_id, model=model)),
      encoding="utf-8",
  )
  return {
      "sample_id": sample_id,
      "action_model": model,
      "model_dir": model,
      "scheduled": False,
      "result_path_at_start": str(result_path),
  }


def _write_aggregate_artifacts(tmp_path):
  eval_dir = tmp_path / "eval"
  (eval_dir / "result_summary.csv").write_text(
      "sample_id,model\nsample,model\n", encoding="utf-8"
  )
  (eval_dir / "scoring_disagreements.json").write_text(
      json.dumps({"schema_version": 1, "records": []}),
      encoding="utf-8",
  )


def _openclaw_scored_result():
  payload = _scored_result()
  payload["trajectory"] = [{
      "type": "ai",
      "data": {
          "content": "done",
          "tool_calls": [],
          "trace_projection_version": 2,
          "native_turn_id": "assistant-1",
          "native_turn_index": 0,
          "projection_role": "native_turn_start",
          "semantic_batch_count": 0,
          "terminal_outcome": {"status": "completed"},
      },
  }]
  contract = projection_contract(side_effect_digest="a" * 64)
  registry = LeaseRegistry(30, side_effect_policy_digest="a" * 64)
  opened = registry.open(
      run_id="runner-test",
      sample_id=payload["sample_id"],
      session_id="session-test",
      turn_id="native-1",
      native_call_id="native-1",
  )
  registry.close(opened["lease_id"])
  registry.cleanup_complete(opened["lease_id"])
  payload[EVIDENCE_FIELD] = registry.seal()["projection_ledger"]
  gate_instance_id = payload[EVIDENCE_FIELD]["gate_instance_id"]
  payload["multiverse_inference_identity"]["harness_execution"] = {
      "trace_projection": contract
  }
  payload["multiverse_inference_identity"]["harness"] = "openclaw"
  payload["multiverse_scoring_identity"]["trace_projection"] = contract
  payload["multiverse_scoring_identity"]["harness"] = "openclaw"
  attestation, _ = build_host_attestation(
      payload,
      contract,
      expected_gate_instance_id=gate_instance_id,
      expected_run_id="runner-test",
      expected_sample_id=payload["sample_id"],
      expected_session_id="session-test",
      expected_side_effect_policy_digest="a" * 64,
  )
  payload[CONTEXT_FIELD] = {
      "schema_version": 1,
      "gate_instance_id": gate_instance_id,
      "run_id": "runner-test",
      "sample_id": payload["sample_id"],
      "session_id": "session-test",
      "side_effect_policy_digest": "a" * 64,
  }
  payload[ATTESTATION_FIELD] = attestation
  payload["multiverse_scoring_identity"] = bind_scoring_identity(
      payload["multiverse_scoring_identity"], attestation
  )
  return payload, attestation


@pytest.mark.parametrize(
    ("changed_field", "changed_value", "reason"),
    (
        ("sample_id", "other-sample", "result_sample_id_mismatch"),
        ("model_name", "other-model", "result_model_mismatch"),
    ),
)
def test_scheduled_case_rejects_result_identity_substitution(
    tmp_path, changed_field, changed_value, reason
):
  result_path = tmp_path / "result.json"
  payload = _scored_result()
  payload[changed_field] = changed_value
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == reason


@pytest.mark.parametrize(
    ("missing_field", "reason"),
    (
        ("sample_id", "result_sample_id_missing"),
        ("model_name", "result_model_missing"),
    ),
)
def test_scheduled_case_rejects_missing_result_identity(
    tmp_path, missing_field, reason
):
  result_path = tmp_path / "result.json"
  payload = _scored_result()
  payload.pop(missing_field)
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == reason


def test_scheduled_case_rejects_scalar_score_without_vote_evidence(tmp_path):
  result_path = tmp_path / "result.json"
  payload = _scored_result()
  payload.pop("verifier_votes")
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == "result_scoring_stamp_invalid"
  assert "votes" in case["scoring_stamp_error"]


def test_validation_failure_is_an_explicit_unresolved_outcome(tmp_path):
  task = _task(tmp_path / "never-published.json")
  task.update({
      "worker_status": "success",
      "publication_status": "validation_failed",
      "diagnostic_log_path": str(tmp_path / "validation_failed.log"),
  })

  case = scheduled_case_outcome(task)

  assert case["category"] == "unresolved"
  assert case["reason"] == "validation_failed"
  assert case["diagnostic_log_path"] == str(tmp_path / "validation_failed.log")


@pytest.mark.parametrize(
    ("failure_disposition", "skip_kind", "reason"),
    (
        (
            {"disposition": "transient_infra", "error_kind": "has spaces"},
            "transient_infra",
            "failure_disposition_invalid",
        ),
        (
            {"disposition": "transient_infra", "error_kind": "timeout"},
            "setup_infra",
            "failure_disposition_mismatch",
        ),
    ),
)
def test_scheduled_case_rejects_untrusted_skip_classification(
    tmp_path, failure_disposition, skip_kind, reason
):
  result_path = tmp_path / "result.json"
  result_path.write_text(
      json.dumps({
          **_scored_result(),
          "skipped": True,
          "skip_kind": skip_kind,
          "failure_disposition": failure_disposition,
      }),
      encoding="utf-8",
  )

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == reason


def test_scheduled_case_reads_only_the_exact_planned_path(tmp_path):
  planned_path = tmp_path / "planned.json"
  sibling_path = tmp_path / "newer-looking.20991231_235959.json"
  sibling_path.write_text(json.dumps(_scored_result()), encoding="utf-8")

  case = scheduled_case_outcome(_task(planned_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == "result_missing"
  assert case["result_path"] == str(planned_path)


def test_worker_failure_is_counted_separately_from_publication_failure(
    tmp_path,
):
  task = _task(tmp_path / "missing.json")
  task.update({
      "worker_status": "error",
      "publication_status": "not_attempted",
      "diagnostic_log_path": str(tmp_path / "worker_failed.log"),
  })

  report = write_outcome_accounting(str(tmp_path), "eval", "run", [task])

  assert report["unresolved"] == 1
  assert report["worker_failed"] == 1
  assert report["cases"][0]["reason"] == "worker_failed"
  assert report["cases"][0]["worker_status"] == "error"
  assert report["publication_gate_passed"] is False


def test_pending_gate_is_durable_before_worker_publication(tmp_path):
  selected = [{
      "sample_id": "sample",
      "selection_ordinal": 1,
      "action_model": "model",
      "model_dir": "model",
      "harness": "hermes",
      "agent": "end_user_harness_agent",
      "scheduled": True,
  }]

  report = write_pending_outcome_accounting(
      str(tmp_path), "eval", "run", selected
  )

  assert report["attempted"] == 1
  assert report["scored"] == 0
  assert report["unresolved"] == 1
  assert report["publication_gate_state"] == "pending"
  assert report["publication_gate_passed"] is False
  assert report["declared_cases"] == [{
      "sample_id": "sample",
      "action_model": "model",
      "model_dir": "model",
  }]
  with open(report["path"], encoding="utf-8") as report_file:
    assert json.load(report_file)["publication_gate_state"] == "pending"


def test_operator_interrupt_durably_closes_pending_gate(tmp_path):
  selected = [{
      "sample_id": "sample",
      "selection_ordinal": 1,
      "action_model": "model",
      "model_dir": "model",
      "harness": "openclaw",
      "agent": "end_user_harness_agent",
      "scheduled": True,
  }]
  report = write_pending_outcome_accounting(
      str(tmp_path), "eval", "run", selected
  )

  write_interrupted_outcome_accounting(report)

  assert report["publication_gate_state"] == "interrupted"
  assert report["publication_gate_passed"] is False
  assert report["aggregate_complete"] is False
  assert report["reconciled"] is False
  assert report["unresolved"] == 1
  assert report["cases"][0]["reason"] == "evaluation_interrupted"
  assert report["interruption"] == {
      "reason": "operator_interrupt",
      "cleanup_status": "complete",
  }
  with open(report["path"], encoding="utf-8") as report_file:
    persisted = json.load(report_file)
  assert persisted == {
      key: value for key, value in report.items() if key != "path"
  }


def test_interrupt_cleanup_failure_is_distinct_and_remains_closed(tmp_path):
  selected = [{
      "sample_id": "sample",
      "selection_ordinal": 1,
      "action_model": "model",
      "model_dir": "model",
      "scheduled": True,
  }]
  report = write_pending_outcome_accounting(
      str(tmp_path), "eval", "run", selected
  )

  write_interrupted_outcome_accounting(
      report, cleanup_failure_reason="harness_teardown: absence unproven"
  )

  assert report["publication_gate_state"] == "interrupted_cleanup_failed"
  assert report["publication_gate_passed"] is False
  assert report["cases"][0]["reason"] == "evaluation_interrupted_cleanup_failed"
  assert report["interruption"] == {
      "reason": "operator_interrupt",
      "cleanup_status": "failed",
      "cleanup_failure_reason": "harness_teardown: absence unproven",
  }


@pytest.mark.parametrize("state", ["provisional", "summary_pending"])
def test_stale_pending_snapshot_never_rolls_back_newer_closed_gate(
    tmp_path, state
):
  report = write_pending_outcome_accounting(
      str(tmp_path),
      "eval",
      "run",
      [{
          "sample_id": "sample",
          "action_model": "model",
          "model_dir": "model",
          "scheduled": True,
      }],
  )
  current = {
      "schema_version": OUTCOME_SCHEMA_VERSION,
      "eval_name": "eval",
      "run_ts": "run",
      "attempted": 1,
      "scored": 1,
      "cases": [{"sample_id": "sample", "category": "ordinary_model_outcome"}],
      "publication_gate_state": state,
      "publication_gate_passed": False,
  }
  with open(report["path"], "w", encoding="utf-8") as output:
    json.dump(current, output)

  write_interrupted_outcome_accounting(report)

  assert report["attempted"] == 1
  assert report["scored"] == 1
  assert report["cases"] == current["cases"]
  assert report["publication_gate_state"] == state
  assert report["interruption"] == {
      "reason": "operator_interrupt",
      "cleanup_status": "complete",
  }


def test_interrupt_after_final_gate_does_not_modify_it(tmp_path):
  report = write_pending_outcome_accounting(str(tmp_path), "eval", "run", [])
  final = {
      "schema_version": OUTCOME_SCHEMA_VERSION,
      "eval_name": "eval",
      "run_ts": "run",
      "publication_gate_state": "final",
      "publication_gate_passed": True,
      "scored": 3,
  }
  with open(report["path"], "w", encoding="utf-8") as output:
    json.dump(final, output)

  write_interrupted_outcome_accounting(
      report, cleanup_failure_reason="late cleanup diagnostic"
  )

  with open(report["path"], encoding="utf-8") as report_file:
    assert json.load(report_file) == final
  assert {key: value for key, value in report.items() if key != "path"} == final


def test_interrupt_rejects_gate_with_another_schema_version(tmp_path):
  report = write_pending_outcome_accounting(str(tmp_path), "eval", "run", [])
  with open(report["path"], encoding="utf-8") as report_file:
    current = json.load(report_file)
  current["schema_version"] = OUTCOME_SCHEMA_VERSION + 1
  with open(report["path"], "w", encoding="utf-8") as output:
    json.dump(current, output)

  with pytest.raises(RuntimeError, match="invalid schema"):
    write_interrupted_outcome_accounting(report)

  with open(report["path"], encoding="utf-8") as report_file:
    assert json.load(report_file) == current


def test_typed_skip_retains_its_diagnostic_log_path(tmp_path):
  result_path = tmp_path / "skipped.json"
  result_path.write_text(
      json.dumps({
          **_scored_result(),
          "skipped": True,
          "skip_kind": "setup_infra",
          "failure_disposition": {
              "disposition": "setup_infra",
              "error_kind": "harness_server_startup",
          },
      }),
      encoding="utf-8",
  )
  task = _task(result_path)
  task["diagnostic_log_path"] = str(tmp_path / "runner.log")

  case = scheduled_case_outcome(task)

  assert case["category"] == "setup_infra"
  assert case["diagnostic_log_path"] == str(tmp_path / "runner.log")


def test_security_case_retains_valid_structured_diagnostic(tmp_path):
  result_path = tmp_path / "security.json"
  diagnostic = {
      "version": 1,
      "error_kind": "native_parent_invalid",
      "evidence": {"record_id": "record-2", "parent_id": "record-1"},
  }
  result_path.write_text(
      json.dumps({
          **_scored_result(),
          "skipped": True,
          "skip_kind": "security_failure",
          "failure_disposition": {
              "disposition": "security_failure",
              "error_kind": "native_parent_invalid",
          },
          "security_diagnostic": diagnostic,
      }),
      encoding="utf-8",
  )

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "security_invalid"
  assert case["security_diagnostic"] == diagnostic


def test_security_case_rejects_mismatched_structured_diagnostic(tmp_path):
  result_path = tmp_path / "security.json"
  result_path.write_text(
      json.dumps({
          **_scored_result(),
          "skipped": True,
          "skip_kind": "security_failure",
          "failure_disposition": {
              "disposition": "security_failure",
              "error_kind": "native_parent_invalid",
          },
          "security_diagnostic": {
              "version": 1,
              "error_kind": "different_error",
              "evidence": {},
          },
      }),
      encoding="utf-8",
  )

  case = scheduled_case_outcome(_task(result_path))

  assert case["category"] == "unresolved"
  assert case["reason"] == "security_diagnostic_invalid"


def test_duplicate_scheduled_identity_blocks_publication(tmp_path):
  first_path = tmp_path / "first.json"
  second_path = tmp_path / "second.json"
  payload = json.dumps(_scored_result())
  first_path.write_text(payload, encoding="utf-8")
  second_path.write_text(payload, encoding="utf-8")

  report = write_outcome_accounting(
      str(tmp_path),
      "eval",
      "run",
      [_task(first_path), _task(second_path)],
  )

  assert report["attempted"] == 2
  assert report["scored"] == 1
  assert report["unresolved"] == 1
  assert report["cases"][1]["reason"] == "duplicate_scheduled_identity"
  assert report["publication_gate_passed"] is False


def test_terminal_security_and_infra_cases_block_comparable_aggregate(
    tmp_path,
):
  scored_path = tmp_path / "scored.json"
  skipped_path = tmp_path / "skipped.json"
  scored_path.write_text(json.dumps(_scored_result()), encoding="utf-8")
  skipped_path.write_text(
      json.dumps({
          **_scored_result(sample_id="skipped"),
          "skipped": True,
          "skip_kind": "security_failure",
          "failure_disposition": {
              "disposition": "security_failure",
              "error_kind": "trace_mismatch",
          },
      }),
      encoding="utf-8",
  )

  report = write_outcome_accounting(
      str(tmp_path),
      "eval",
      "run",
      [
          _task(scored_path),
          _task(skipped_path, sample_id="skipped"),
      ],
  )

  assert report["reconciled"] is True
  assert report["scored"] == 1
  assert report["attempted"] == 2
  assert report["aggregate_complete"] is False
  assert report["publication_gate_passed"] is False


def test_all_ordinary_cases_allow_comparable_aggregate(tmp_path):
  first = tmp_path / "first.json"
  second = tmp_path / "second.json"
  first.write_text(json.dumps(_scored_result()), encoding="utf-8")
  second.write_text(
      json.dumps(_scored_result(sample_id="second")), encoding="utf-8"
  )

  report = write_outcome_accounting(
      str(tmp_path),
      "eval",
      "run",
      [_task(first), _task(second, sample_id="second")],
  )

  assert report["aggregate_complete"] is True
  assert report["scheduled_publication_gate_passed"] is True
  assert report["publication_gate_passed"] is False
  assert report["publication_gate_state"] == "provisional"


def test_empty_rerun_does_not_mark_aggregate_incomplete(tmp_path):
  # A mop-up rerun that scheduled 0 cases must not write a latest report that
  # makes an already fully scored aggregate look incomplete.
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])

  assert report["attempted"] == 0
  assert report["reconciled"] is True
  assert report["aggregate_complete"] is True
  assert report["scheduled_publication_gate_passed"] is True
  # The externally consumed gate still stays closed until finalization binds
  # a non-empty declared matrix.
  assert report["publication_gate_passed"] is False
  assert report["publication_gate_state"] == "provisional"
  with pytest.raises(RuntimeError, match="complete scheduled and declared"):
    finalize_outcome_accounting(
        report,
        [],
        {"fully_scored": True, "scored_case_count": 0, "certified": True},
        publication_gate_passed=False,
        publication_gate_state="summary_pending",
    )


def test_final_gate_allows_fully_scored_resumed_only_selection(tmp_path):
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  selected = [_resumed_case(tmp_path)]
  result_path = Path(selected[0]["result_path_at_start"])
  original = result_path.read_bytes()

  pending = finalize_outcome_accounting(
      report,
      selected,
      {"fully_scored": True, "scored_case_count": 1, "certified": True},
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  _write_aggregate_artifacts(tmp_path)
  finalized = finalize_outcome_accounting(
      pending,
      selected,
      {"fully_scored": True, "scored_case_count": 1, "certified": True},
      publication_gate_passed=True,
  )

  # Nothing was scheduled, so the scheduled subset is vacuously complete; the
  # declared matrix is what opened the final gate.
  assert finalized["aggregate_complete"] is True
  assert finalized["scheduled_publication_gate_passed"] is True
  assert finalized["publication_gate_passed"] is True
  assert finalized["declared_attempted"] == 1
  assert finalized["declared_scored"] == 1
  with open(finalized["path"], encoding="utf-8") as report_file:
    persisted = json.load(report_file)
  assert persisted["schema_version"] == 3
  assert persisted["declared_cases"][0]["execution_mode"] == "fully_resumed"
  assert (
      persisted["declared_cases"][0]["result_artifact"]["identifier"]
      == "model/sample.run.json"
  )
  assert persisted["declared_matrix_identity_certified"] is True
  assert persisted["declared_matrix_release_certified"] is True
  assert persisted["declared_matrix_publication_compatible"] is True
  assert result_path.read_bytes() == original


def test_score_only_stage_retains_exact_identity_bindings(tmp_path):
  from multiverse.results.publication import _validated_staged_scored_result
  from multiverse.results.publication import PublicationPlan

  stage = tmp_path / "stage"
  result_path = stage / "results" / "result.json"
  result_path.parent.mkdir(parents=True)
  payload = _scored_result()
  inference = payload["multiverse_inference_identity"]
  scoring = payload["multiverse_scoring_identity"]
  result_path.write_text(json.dumps(payload), encoding="utf-8")
  original = result_path.read_bytes()
  publication = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=stage / "logs",
      stage_result_path=result_path,
      final_result_path=tmp_path / "public" / "result.json",
  )
  task = {
      "sample_id": "sample",
      "model_dir": "model",
      "inference_identity": inference,
      "scoring_identity": scoring,
      "do_inference": False,
      "recheck_assertion": True,
  }
  assert _validated_staged_scored_result(publication, task) == (True, "")
  assert result_path.read_bytes() == original

  # A malformed identity field is not an absent identity, even during
  # assertion rechecks that accept a source without an inference identity.
  payload["multiverse_inference_identity"] = "invalid"
  result_path.write_text(json.dumps(payload), encoding="utf-8")
  assert not _validated_staged_scored_result(
      publication, {**task, "inference_identity": None}
  )[0]


def test_final_gate_allows_compatible_unattested_selection(tmp_path):
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  selected = [_resumed_case(tmp_path)]
  declared_matrix = {
      "fully_scored": True,
      "scored_case_count": 1,
      "publication_compatible": True,
      "release_certified": False,
      "certified": False,
  }

  pending = finalize_outcome_accounting(
      report,
      selected,
      declared_matrix,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  _write_aggregate_artifacts(tmp_path)
  finalized = finalize_outcome_accounting(
      pending,
      selected,
      declared_matrix,
      publication_gate_passed=True,
  )

  assert finalized["publication_gate_passed"] is True
  assert finalized["declared_matrix_publication_compatible"] is True
  assert finalized["declared_matrix_release_certified"] is False
  assert finalized["declared_matrix_identity_certified"] is False


@pytest.mark.parametrize(
    ("source_identity", "expected_status"),
    (
        (None, "missing"),
        (
            {"schema_version": 0, "other_schema": True, "harness": "hermes"},
            "stale_schema",
        ),
    ),
)
def test_final_gate_binds_assertion_recheck_without_current_identity(
    tmp_path, source_identity, expected_status
):
  result_path = tmp_path / "eval" / "model" / "sample.run.json"
  result_path.parent.mkdir(parents=True)
  payload = _scored_result()
  if source_identity is None:
    payload.pop("multiverse_inference_identity")
  else:
    payload["multiverse_inference_identity"] = source_identity
  result_path.write_text(json.dumps(payload), encoding="utf-8")

  report = write_outcome_accounting(
      str(tmp_path), "eval", "run", [_task(result_path)]
  )
  selected = [{
      "sample_id": "sample",
      "action_model": "model",
      "model_dir": "model",
      "scheduled": True,
      "do_inference": False,
      "recheck_assertion": True,
  }]
  declared_matrix = {
      "fully_scored": True,
      "scored_case_count": 1,
      "publication_compatible": True,
      "historical_recheck_publication_compatible": True,
      "assertion_rechecked_case_count": 1,
      "semantic_input_compatibility_attested": False,
      "scoring_input_compatibility_attested": True,
      "exact_current_input_identity_attested": False,
      "mixed_inference_provenance": True,
      "release_certified": False,
      "certified": False,
  }

  pending = finalize_outcome_accounting(
      report,
      selected,
      declared_matrix,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  binding = pending["declared_cases"][0]
  assert binding["execution_mode"] == "historical_assertion_recheck"
  assert binding["historical_inference_identity_status"] == expected_status
  if source_identity is None:
    assert binding["inference_identity_sha256"] is None
  else:
    assert isinstance(binding["inference_identity_sha256"], str)
  assert isinstance(binding["scoring_identity_sha256"], str)
  assert "projection_attestation_sha256" not in binding
  assert "evidence_certificate" not in binding
  assert "trace_projection" not in binding
  assert pending["projection_compatibility"] is None

  _write_aggregate_artifacts(tmp_path)
  finalized = finalize_outcome_accounting(
      pending,
      selected,
      declared_matrix,
      publication_gate_passed=True,
  )

  assert finalized["publication_gate_passed"] is True
  assert finalized["declared_matrix_publication_compatible"] is True
  assert finalized["declared_matrix_release_certified"] is False
  assert finalized["declared_matrix_identity_certified"] is False
  assert (
      finalized["declared_matrix_semantic_input_compatibility_attested"]
      is False
  )
  assert (
      finalized["declared_matrix_scoring_input_compatibility_attested"] is True
  )
  assert (
      finalized["declared_matrix_exact_current_input_identity_attested"]
      is False
  )
  assert finalized["declared_matrix_mixed_inference_provenance"] is True
  assert (
      finalized["declared_matrix_historical_recheck_publication_compatible"]
      is True
  )
  assert finalized["declared_matrix_assertion_rechecked_case_count"] == 1


def test_mixed_openclaw_cases_use_common_result_bindings(tmp_path):
  result_path = tmp_path / "eval" / "model" / "sample.run.json"
  new_result_path = tmp_path / "eval" / "model" / "new.run.json"
  result_path.parent.mkdir(parents=True)
  payload, _ = _openclaw_scored_result()
  result_path.write_text(json.dumps(payload), encoding="utf-8")
  new_payload = _scored_result(sample_id="new")
  new_payload["multiverse_inference_identity"]["harness"] = "openclaw"
  new_payload["multiverse_scoring_identity"]["harness"] = "openclaw"
  new_result_path.write_text(json.dumps(new_payload), encoding="utf-8")
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  selected = [
      {
          "sample_id": "sample",
          "action_model": "model",
          "model_dir": "model",
          "scheduled": False,
          "result_path_at_start": str(result_path),
      },
      {
          "sample_id": "new",
          "action_model": "model",
          "model_dir": "model",
          "scheduled": False,
          "result_path_at_start": str(new_result_path),
      },
  ]

  pending = finalize_outcome_accounting(
      report,
      selected,
      {"fully_scored": True, "scored_case_count": 2, "certified": True},
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )

  for binding in pending["declared_cases"]:
    assert "projection_attestation_sha256" not in binding
    assert "trace_projection" not in binding
    assert "evidence_certificate" not in binding
  assert pending["projection_compatibility"] is None


def test_summary_pending_rejects_unattested_resumed_selection(tmp_path):
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  selected = [{
      "sample_id": "sample",
      "action_model": "model",
      "model_dir": "model",
  }]

  with pytest.raises(RuntimeError, match="complete scheduled and declared"):
    finalize_outcome_accounting(
        report,
        selected,
        {"fully_scored": True, "scored_case_count": 1, "certified": False},
        publication_gate_passed=False,
        publication_gate_state="summary_pending",
    )


def test_final_gate_cannot_open_directly_from_provisional_report(tmp_path):
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  selected = [{
      "sample_id": "sample",
      "action_model": "model",
      "model_dir": "model",
  }]

  with pytest.raises(RuntimeError, match="only from summary_pending"):
    finalize_outcome_accounting(
        report,
        selected,
        {"fully_scored": True, "scored_case_count": 1, "certified": True},
        publication_gate_passed=True,
    )

  with open(report["path"], encoding="utf-8") as report_file:
    persisted = json.load(report_file)
  assert persisted["publication_gate_state"] == "provisional"
  assert persisted["publication_gate_passed"] is False


def test_final_gate_same_second_supersession_uses_fraction_before_nonce(
    tmp_path,
):
  earlier_ts = "20260727_000000_000001-ffffffff"
  later_ts = "20260727_000000_000002-00000000"
  report = write_outcome_accounting(str(tmp_path), "eval", earlier_ts, [])
  selected = [_resumed_case(tmp_path)]
  declared_matrix = {
      "fully_scored": True,
      "scored_case_count": 1,
      "certified": True,
  }
  finalize_outcome_accounting(
      report,
      selected,
      declared_matrix,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )
  later = tmp_path / "eval" / f"outcome_report.{later_ts}.json"
  later.write_text(json.dumps({"publication_gate_passed": False}))

  with pytest.raises(RuntimeError, match="superseded"):
    finalize_outcome_accounting(
        report,
        selected,
        declared_matrix,
        publication_gate_passed=True,
    )


def test_summary_pending_rejects_mismatched_scheduled_counts(tmp_path):
  report = write_outcome_accounting(str(tmp_path), "eval", "run", [])
  report["attempted"] = 1
  report["scored"] = 0

  with pytest.raises(RuntimeError, match="complete scheduled and declared"):
    finalize_outcome_accounting(
        report,
        [{
            "sample_id": "sample",
            "action_model": "model",
            "model_dir": "model",
        }],
        {"fully_scored": True, "scored_case_count": 1},
        publication_gate_passed=False,
        publication_gate_state="summary_pending",
    )


def test_provisional_report_durably_includes_curator_finalization(tmp_path):
  finalization = {
      "scope": "curator_process_and_llm_completion",
      "cadence": "per_eval",
      "required": True,
      "status": "failed",
      "reason": "RuntimeError: [REDACTED_CREDENTIAL]",
  }

  report = write_outcome_accounting(
      str(tmp_path),
      "eval",
      "run",
      [],
      curator_finalization=finalization,
  )

  with open(report["path"], encoding="utf-8") as report_file:
    persisted = json.load(report_file)
  assert persisted["publication_gate_state"] == "provisional"
  assert persisted["publication_gate_passed"] is False
  assert persisted["curator_finalization"] == finalization


def test_final_gate_blocks_incomplete_declared_matrix(tmp_path):
  scored_path = tmp_path / "scored.json"
  scored_path.write_text(json.dumps(_scored_result()), encoding="utf-8")
  report = write_outcome_accounting(
      str(tmp_path), "eval", "run", [_task(scored_path)]
  )

  finalized = finalize_outcome_accounting(
      report,
      [
          {
              "sample_id": "sample",
              "action_model": "model",
              "model_dir": "model",
          },
          {
              "sample_id": "missing",
              "action_model": "model",
              "model_dir": "model",
          },
      ],
      {"fully_scored": False},
      publication_gate_passed=False,
  )

  assert finalized["scheduled_publication_gate_passed"] is True
  assert finalized["publication_gate_passed"] is False


def test_published_inference_only_case_is_scoring_failed_not_worker_failed():
  from multiverse.results.accounting import scheduled_case_outcome
  from multiverse.results.scoring_failure import format_scoring_failure_marker
  from multiverse.results.scoring_failure import ScoringFailure

  task = {
      "sample_id": "sample",
      "action_model": "action",
      "model_dir": "model",
      "expected_result_path": "/nonexistent/result.json",
      "publication_status": "published_inference_only",
      "worker_status": "error",
      "error_message": format_scoring_failure_marker(
          ScoringFailure(error_kind="scorer_exception"), "traceback prose"
      ),
  }

  case = scheduled_case_outcome(task)

  assert case["category"] == "unresolved"
  assert case["reason"] == "scoring_failed"
  assert case["worker_status"] == "error"
  assert case["scoring_failure"] == {
      "scoring_status": "failed",
      "error_kind": "scorer_exception",
  }
