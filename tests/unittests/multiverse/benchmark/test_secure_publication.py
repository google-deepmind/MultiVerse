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

"""Tests for the secure publication of evaluation results."""

from __future__ import annotations

import base64
import os
from pathlib import Path
from queue import Queue
import shutil
import subprocess
import tempfile
import threading
from types import SimpleNamespace
from unittest import mock

import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import runner
from multiverse.benchmark import scheduler
from multiverse.benchmark import worker as task_worker
from multiverse.benchmark.scheduler import ScheduledTask
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common import lifecycle as harness_lifecycle
from multiverse.harnesses.openclaw.projection import projection_contract
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import side_effect_inventory_digest
from multiverse.results import publication
from multiverse.results.accounting import scheduled_case_outcome
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.persistence import RESULT_SCHEMA_VERSION
from multiverse.results.publication import PublicationPlan
from multiverse.results.state import classify_result_state
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION

_INFERENCE_IDENTITY = {
    "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
    "test_identity": "current",
}
_SCORING_IDENTITY = {
    "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
    "test_scoring": "current",
    "verifier_model": "verifier",
    "scoring_semantics": {
        "schema_version": SCORING_SEMANTICS_VERSION,
        "number_of_verifier_votes": 3,
    },
}


def _worker_publication(stage_dir: str = "/private/stage") -> PublicationPlan:
  return PublicationPlan(
      stage_dir=stage_dir,
      stage_results_dir=f"{stage_dir}/results",
      stage_log_dir=f"{stage_dir}/logs",
      stage_result_path=f"{stage_dir}/results/current.json",
      final_result_path="/public/current.json",
  )


def test_openclaw_host_projection_context_uses_runner_owned_state():
  gate_instance_id = "a" * 32
  isolation = mock.Mock()
  isolation.side_effect_policy_digest = "d" * 64
  isolation.quiesce_and_seal.return_value = {
      "state": "sealed",
      "gate_instance_id": gate_instance_id,
  }

  context = task_worker._openclaw_host_projection_context(
      {
          "openclaw_isolation": isolation,
          "openclaw_session_binding": {
              "session_key": "agent:main:multiverse-task-" + "b" * 32,
              "session_id": "session-id",
              "transcript_filename": "session-id.jsonl",
          },
      },
      sample_id="sample-1",
  )

  assert context == {
      "expected_gate_instance_id": gate_instance_id,
      "expected_run_id": f"runner-{task_worker.MULTIVERSE_RUN_PID}",
      "expected_sample_id": "sample-1",
      "expected_session_id": "agent:main:multiverse-task-" + "b" * 32,
      "expected_side_effect_policy_digest": "d" * 64,
  }


def test_openclaw_host_projection_context_rejects_an_invalid_gate():
  isolation = mock.Mock()
  isolation.side_effect_policy_digest = "d" * 64
  isolation.quiesce_and_seal.return_value = {
      "state": "sealed",
      "gate_instance_id": "not-a-gate-id",
  }

  with pytest.raises(
      ProjectionEvidenceError, match="projection_host_context_unavailable"
  ):
    task_worker._openclaw_host_projection_context(
        {
            "openclaw_isolation": isolation,
            "openclaw_session_binding": {
                "session_key": "agent:main:multiverse-task-" + "c" * 32,
                "session_id": "session-id",
                "transcript_filename": "session-id.jsonl",
            },
        },
        sample_id="sample-1",
    )


def test_openclaw_host_projection_context_types_a_control_timeout_unscored():
  isolation = mock.Mock()
  isolation.quiesce_and_seal.side_effect = subprocess.TimeoutExpired(
      ["docker", "exec"], 20
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    task_worker._openclaw_host_projection_context(
        {
            "openclaw_isolation": isolation,
            "openclaw_session_binding": {
                "session_key": "agent:main:multiverse-task-" + "c" * 32,
                "session_id": "session-id",
                "transcript_filename": "session-id.jsonl",
            },
        },
        sample_id="sample-1",
    )

  assert raised.value.error_kind == "projection_host_context_unavailable"


def _task(tmp_path: Path, result_bytes: bytes) -> dict:
  stage = tmp_path / "stage"
  stage_result = stage / "results" / "eval" / "model" / "sample.json"
  stage_logs = stage / "logs"
  stage_result.parent.mkdir(parents=True)
  stage_logs.mkdir()
  try:
    payload = runner.json.loads(result_bytes)
  except (UnicodeDecodeError, runner.json.JSONDecodeError):
    payload = None
  if isinstance(payload, dict):
    payload[INFERENCE_IDENTITY_FIELD] = _INFERENCE_IDENTITY
    payload[SCORING_IDENTITY_FIELD] = _SCORING_IDENTITY
    result_bytes = runner.json.dumps(payload).encode("utf-8")
  stage_result.write_bytes(result_bytes)
  (stage_logs / "sample.log").write_text("clean log", encoding="utf-8")
  sample = tmp_path / "source.json"
  sample.write_text('{"query":"hello"}', encoding="utf-8")
  publication = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=stage_logs,
      stage_result_path=stage_result,
      final_result_path=tmp_path / "public" / "sample.json",
  )
  return {
      "eval_name": "eval",
      "sample_file": str(sample),
      "sample_id": "sample",
      "sample_index": 1,
      "action_model": "action",
      "model_dir": "model",
      "inference_identity": _INFERENCE_IDENTITY,
      "scoring_identity": _SCORING_IDENTITY,
      "do_inference": True,
      "publication": publication,
      "log_path": str(stage_logs / "sample.log"),
      "worker_status": "success",
  }


def _scored_result_bytes(**extra) -> bytes:
  payload = {
      "sample_id": "sample",
      "model_name": "model",
      "termination_reason": "completed",
      "final_assertion_verdict": True,
      "trajectory": [{"type": "ai", "data": {"content": "done"}}],
      "scored_at": "2026-08-04T00:00:00Z",
      "verifier_model": "verifier",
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
      SCORING_IDENTITY_FIELD: _SCORING_IDENTITY,
      **extra,
  }
  return runner.json.dumps(payload).encode("utf-8")


def test_finalize_publishes_completed_output(tmp_path, monkeypatch):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  final_logs = tmp_path / "logs"

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(final_logs),
  )

  assert counts == {"published": 1, "failed": 0}
  assert Path(task["publication"].final_result_path).is_file()
  assert (final_logs / "sample.log").read_text(encoding="utf-8") == "clean log"
  assert not Path(task["publication"].stage_dir).exists()
  assert task["publication_status"] == "published"


def test_finalize_stamps_the_task_canary_on_a_scored_result(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  staged = runner.json.loads(
      Path(task["publication"].stage_result_path).read_text(encoding="utf-8")
  )
  task["contamination_canary"] = "MULTIVERSE-CANARY-test-only"

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 1, "failed": 0}
  published = runner.json.loads(
      Path(task["publication"].final_result_path).read_text(encoding="utf-8")
  )
  assert published.pop("contamination_canary") == "MULTIVERSE-CANARY-test-only"
  # The stamp adds one field and leaves the scored record as it was staged.
  assert published == staged


def test_finalize_replaces_a_canary_that_the_staged_result_brought(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(
      tmp_path, _scored_result_bytes(contamination_canary="from-the-container")
  )
  task["contamination_canary"] = "MULTIVERSE-CANARY-test-only"

  runner._finalize_staged_tasks([task], final_log_dir=str(tmp_path / "logs"))

  published = runner.json.loads(
      Path(task["publication"].final_result_path).read_text(encoding="utf-8")
  )
  assert published["contamination_canary"] == "MULTIVERSE-CANARY-test-only"


def test_finalize_adds_no_canary_field_for_a_task_without_canary(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  staged = Path(task["publication"].stage_result_path).read_bytes()

  runner._finalize_staged_tasks([task], final_log_dir=str(tmp_path / "logs"))

  assert Path(task["publication"].final_result_path).read_bytes() == staged


def test_finalize_stamps_the_task_canary_on_a_typed_skip(tmp_path, monkeypatch):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(
      tmp_path,
      b'{"sample_id":"sample","model_name":"model","skipped":true,'
      b'"query":"the task query","skip_kind":"transient_infra",'
      b'"failure_disposition":'
      b'{"disposition":"transient_infra","error_kind":"provider_timeout"}}',
  )
  task["worker_status"] = "error"
  task["error_message"] = (
      'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
      '"error_kind":"provider_timeout"}'
  )
  task["contamination_canary"] = "MULTIVERSE-CANARY-test-only"

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 1, "failed": 0}
  published = runner.json.loads(
      Path(task["publication"].final_result_path).read_text(encoding="utf-8")
  )
  assert published["contamination_canary"] == "MULTIVERSE-CANARY-test-only"
  assert published["skipped"] is True


def test_finalize_publishes_assertion_patch_without_inference_identity(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  result_path = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  payload.pop(INFERENCE_IDENTITY_FIELD)
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")
  task["inference_identity"] = None
  task["do_inference"] = False
  task["recheck_assertion"] = True

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 1, "failed": 0}
  assert Path(task["publication"].final_result_path).is_file()


def test_finalize_rejects_mismatched_payload_names_for_assertion_patch(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  result_path = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  payload["sample_id"] = "other-sample"
  payload["model_name"] = "other-model"
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")
  task["inference_identity"] = None
  task["do_inference"] = False
  task["recheck_assertion"] = True

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert "wrong sample identity" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


def test_finalize_preserves_exact_source_inference_identity(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  task["do_inference"] = False
  task["recheck_assertion"] = True

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 1, "failed": 0}
  published = runner.json.loads(
      Path(task["publication"].final_result_path).read_text(encoding="utf-8")
  )
  assert published[INFERENCE_IDENTITY_FIELD] == task["inference_identity"]


def test_finalize_rejects_container_authored_inference_identity(tmp_path):
  task = _task(tmp_path, _scored_result_bytes())
  result_path = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  payload[INFERENCE_IDENTITY_FIELD] = {
      "schema_version": 1,
      "test_identity": "container-forgery",
  }
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert "wrong inference identity" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


def test_finalize_rejects_container_authored_scoring_identity(tmp_path):
  task = _task(tmp_path, _scored_result_bytes())
  result_path = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  payload[SCORING_IDENTITY_FIELD] = {
      "schema_version": 1,
      "test_scoring": "container-forgery",
  }
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert "wrong scoring identity" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


def test_finalize_rejects_scalar_score_without_vote_evidence(tmp_path):
  payload = runner.json.loads(_scored_result_bytes())
  payload.pop("verifier_votes")
  task = _task(tmp_path, runner.json.dumps(payload).encode("utf-8"))

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  diagnostic = Path(task["validation_error_log"]).read_text(encoding="utf-8")
  assert "invalid scoring stamp" in diagnostic
  assert "votes" in diagnostic


def _add_projection_contract(task: dict) -> dict:
  contract = projection_contract(
      side_effect_digest=side_effect_inventory_digest(FILESYSTEM_PRODUCERS)
  )
  inference_identity = {
      **task["inference_identity"],
      "harness": "openclaw",
  }
  task["inference_identity"] = inference_identity
  result_path = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  payload[INFERENCE_IDENTITY_FIELD] = inference_identity
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")
  return contract


def test_finalize_validates_new_openclaw_projection_attestation(
    tmp_path, monkeypatch
):
  task = _task(tmp_path, _scored_result_bytes())
  contract = _add_projection_contract(task)
  validated = []

  def validate(payload, observed_contract):
    validated.append((payload, observed_contract))
    return True, "", {"schema_version": 1}

  monkeypatch.setattr(publication, "validate_stored_attestation", validate)

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 1, "failed": 0}
  assert task["publication_status"] == "published"
  assert validated and validated[0][1] == contract


def test_finalize_rejects_invalid_new_projection_attestation(
    tmp_path, monkeypatch
):
  task = _task(tmp_path, _scored_result_bytes())
  _add_projection_contract(task)
  monkeypatch.setattr(
      publication,
      "validate_stored_attestation",
      lambda _payload, _contract: (False, "trace mismatch", None),
  )

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert "projection attestation" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


def test_finalize_rejects_new_inference_without_termination_reason(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  payload = runner.json.loads(_scored_result_bytes())
  payload.pop("termination_reason")
  task = _task(tmp_path, runner.json.dumps(payload).encode("utf-8"))

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "validation_failed"
  assert not Path(task["publication"].final_result_path).exists()
  assert "no certified termination reason" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


def test_finalize_rejects_non_json_output_without_quarantine(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  secret = "frozen-provider-secret"
  task = _task(tmp_path, base64.b64encode(secret.encode("utf-8")))

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert not Path(task["publication"].final_result_path).exists()
  assert not (tmp_path / "output" / ".quarantine").exists()


def test_finalize_publication_collision_cannot_reuse_other_result(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes(new=True))
  original_expected = Path(task["publication"].final_result_path)
  original_expected.parent.mkdir(parents=True)
  original_expected.write_text('{"other_run":true}', encoding="utf-8")

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts["failed"] == 1
  assert original_expected.read_text(encoding="utf-8") == '{"other_run":true}'
  assert task["publication_attempted"] is True
  assert task["publication_status"] == "publication_failed"
  assert Path(task["log_path"]).read_text(encoding="utf-8") == "clean log"
  diagnostic = Path(task["publication_error_log"])
  assert diagnostic.is_file()
  assert "FileExistsError" in diagnostic.read_text(encoding="utf-8")
  outcome = runner._scheduled_case_outcome(task)
  assert outcome["category"] == "unresolved"
  assert outcome["reason"] == "publication_failed"


def test_finalize_missing_result_after_success_is_validation_failure(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, _scored_result_bytes())
  Path(task["publication"].stage_result_path).unlink()

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "validation_failed"
  assert Path(task["log_path"]).read_text(encoding="utf-8") == "clean log"
  assert "did not stage a regular result" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")
  assert not Path(task["publication"].stage_dir).exists()


def test_finalize_redacts_publication_exception_detail(tmp_path, monkeypatch):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  secret = "publication-provider-secret"
  task = _task(tmp_path, _scored_result_bytes())

  def fail_publication(**_kwargs):
    raise RuntimeError(f"publisher echoed {secret}")

  monkeypatch.setattr(publication, "publish_staging_tree", fail_publication)
  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=SimpleNamespace(credential_values=(secret,)),
  )

  assert counts == {"published": 0, "failed": 1}
  detail = Path(task["publication_error_log"]).read_text(encoding="utf-8")
  assert secret not in detail
  assert "RuntimeError: publisher echoed [REDACTED_CREDENTIAL]" == detail


def test_finalize_worker_failure_without_result_is_not_publication_failure(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  secret = "provider-secret-that-must-not-survive"
  task = _task(tmp_path, b'{"sample_id":"sample"}')
  Path(task["publication"].stage_result_path).unlink()
  task["worker_status"] = "error"
  task["error_message"] = f"UNRESOLVED_WORKER_FAILURE: boom {secret}"

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=SimpleNamespace(credential_values=(secret,)),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "not_attempted"
  assert Path(task["log_path"]).read_text(encoding="utf-8") == "clean log"
  diagnostic = Path(task["worker_error_log"])
  detail = diagnostic.read_text(encoding="utf-8")
  assert "UNRESOLVED_WORKER_FAILURE: boom" in detail
  assert secret not in detail
  assert "[REDACTED_CREDENTIAL]" in detail
  outcome = scheduled_case_outcome(task)
  assert outcome["category"] == "unresolved"
  assert outcome["reason"] == "worker_failed"
  assert outcome["diagnostic_log_path"] == str(diagnostic)
  assert not Path(task["publication"].stage_dir).exists()


def test_finalize_worker_error_publishes_typed_skip_skeleton(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(
      tmp_path,
      b'{"sample_id":"sample","model_name":"model","skipped":true,'
      b'"skip_kind":"transient_infra","failure_disposition":'
      b'{"disposition":"transient_infra","error_kind":"provider_timeout"}}',
  )
  task["worker_status"] = "error"
  task["error_message"] = (
      'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
      '"error_kind":"provider_timeout"}'
  )

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 1, "failed": 0}
  assert task["publication_attempted"] is True
  assert task["publication_status"] == "published"
  outcome = scheduled_case_outcome(task)
  assert outcome["category"] == "transient_infra"
  assert outcome["reason"] == "provider_timeout"


def test_typed_failure_replaces_container_authored_partial_with_host_skeleton(
    tmp_path,
):
  sample_file = tmp_path / "sample.json"
  sample_file.write_text(
      '{"query":"do the task","sample_id":"sample"}', encoding="utf-8"
  )
  result_path = tmp_path / "stage" / "result.json"
  result_path.parent.mkdir()
  result_path.write_text(
      '{"sample_id":"sample","model_name":"model",'
      '"skipped":false,"trajectory":[{"untrusted":"partial"}]}',
      encoding="utf-8",
  )
  detail = (
      'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
      '"error_kind":"provider_timeout","phase":"model_call"}'
  )

  written = task_worker._write_skeleton_result(
      "eval",
      "action",
      "sample",
      str(sample_file),
      detail,
      {"action": "model"},
      result_path=result_path,
      inference_identity=_INFERENCE_IDENTITY,
      agent_type="openclaw",
  )

  assert written is True
  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  assert payload["skipped"] is True
  assert payload["skip_kind"] == "transient_infra"
  assert payload["failure_disposition"] == {
      "disposition": "transient_infra",
      "error_kind": "provider_timeout",
      "phase": "model_call",
  }
  assert payload[INFERENCE_IDENTITY_FIELD] == _INFERENCE_IDENTITY
  assert payload["trajectory"] == []
  # A skip record is a result file like any other: it states its format.
  assert next(iter(payload)) == "schema_version"
  assert payload["schema_version"] == RESULT_SCHEMA_VERSION
  assert "parsed_logs" not in payload


@pytest.mark.parametrize("worker_status", (None, "unknown"))
def test_typed_skip_requires_explicit_failed_worker_status(
    tmp_path, worker_status
):
  task = _task(
      tmp_path,
      b'{"sample_id":"sample","model_name":"model","skipped":true,'
      b'"skip_kind":"transient_infra","failure_disposition":'
      b'{"disposition":"transient_infra","error_kind":"provider_timeout"}}',
  )
  if worker_status is None:
    task.pop("worker_status")
  else:
    task["worker_status"] = worker_status
  task["error_message"] = (
      'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
      '"error_kind":"provider_timeout"}'
  )

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "not_attempted"
  assert not Path(task["publication"].final_result_path).exists()
  assert scheduled_case_outcome(task)["category"] == "unresolved"


@pytest.mark.parametrize(
    ("result_bytes", "error_message"),
    (
        (
            (
                b'{"sample_id":"other","model_name":"model","skipped":true,'
                b'"skip_kind":"transient_infra","failure_disposition":'
                b'{"disposition":"transient_infra","error_kind":"timeout"}}'
            ),
            (
                'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
                '"error_kind":"timeout"}'
            ),
        ),
        (
            (
                b'{"sample_id":"sample","skipped":true,'
                b'"skip_kind":"transient_infra","failure_disposition":'
                b'{"disposition":"transient_infra","error_kind":"timeout"}}'
            ),
            (
                'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
                '"error_kind":"timeout"}'
            ),
        ),
        (
            (
                b'{"sample_id":"sample","model_name":"model","skipped":true,'
                b'"skip_kind":"transient_infra","failure_disposition":'
                b'{"disposition":"transient_infra","error_kind":"timeout"}}'
            ),
            (
                'OUTPUT_UNRESOLVED_JSON: {"error_kind":"worker_exception",'
                '"phase":"host_worker"}'
            ),
        ),
        (
            (
                b'{"sample_id":"sample","model_name":"model","skipped":true,'
                b'"skip_kind":"transient_infra","failure_disposition":'
                b'{"disposition":"transient_infra","error_kind":"timeout"}}'
            ),
            (
                'OUTPUT_DISPOSITION_JSON: {"disposition":"setup_infra",'
                '"error_kind":"authentication"}'
            ),
        ),
    ),
)
def test_failed_worker_skip_must_match_task_and_worker_evidence(
    tmp_path, result_bytes, error_message
):
  task = _task(tmp_path, result_bytes)
  task["worker_status"] = "error"
  task["error_message"] = error_message

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "not_attempted"
  assert not Path(task["publication"].final_result_path).exists()
  assert scheduled_case_outcome(task)["category"] == "unresolved"


@pytest.mark.parametrize(
    "result_bytes",
    (
        b"{not-json",
        b'{"sample_id":"sample","model_name":"model"}',
        (
            b'{"sample_id":"sample","model_name":"model",'
            b'"final_assertion_verdict":true,"trajectory":[],'
            b'"scored_at":"2026-08-04T00:00:00Z",'
            b'"verifier_dblevel_verdict":true}'
        ),
        _scored_result_bytes(sample_id="other"),
        _scored_result_bytes(model_name="other"),
    ),
)
def test_successful_worker_never_publishes_invalid_or_wrong_result(
    tmp_path, result_bytes
):
  task = _task(tmp_path, result_bytes)

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert task["publication_attempted"] is False
  assert not Path(task["publication"].final_result_path).exists()
  outcome = scheduled_case_outcome(task)
  assert outcome["category"] == "unresolved"
  assert outcome["reason"] == "validation_failed"


def test_new_inference_cannot_publish_score_without_assertion_boundary(
    tmp_path,
):
  task = _task(
      tmp_path,
      _scored_result_bytes(final_assertion_verdict=None),
  )

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "validation_failed"
  assert "no completed assertion boundary" in Path(
      task["validation_error_log"]
  ).read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "result_bytes",
    (
        b'{"sample_id":"sample","trajectory":[]}',
        b'{"sample_id":"sample","skipped":true}',
        (
            b'{"sample_id":"sample","skipped":true,'
            b'"skip_kind":"setup_infra","failure_disposition":'
            b'{"disposition":"transient_infra","error_kind":"timeout"}}'
        ),
        b"{not-json",
    ),
)
def test_finalize_worker_error_never_publishes_partial_result(
    tmp_path, monkeypatch, result_bytes
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _task(tmp_path, result_bytes)
  task["worker_status"] = "error"

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "not_attempted"
  assert not Path(task["publication"].final_result_path).exists()
  assert not Path(task["publication"].stage_dir).exists()
  assert scheduled_case_outcome(task)["category"] == "unresolved"


def test_finalize_preserves_redacted_teardown_detail_and_deletes_result(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  secret = "teardown-provider-secret"
  task = _task(tmp_path, b'{"sample_id":"sample"}')
  original_expected = task["publication"].final_result_path
  publication.record_teardown_failure(
      task["publication"].stage_dir,
      RuntimeError(f"cleanup failed with {secret}"),
      SimpleNamespace(credential_values=(secret,)),
  )
  # Exercise the on-disk marker path used when in-memory state is unavailable.
  publication._TEARDOWN_FAILURE_DETAILS.pop(  # noqa: SLF001
      task["publication"].stage_dir
  )

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=SimpleNamespace(credential_values=(secret,)),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "teardown_failed"
  assert Path(task["log_path"]).read_text(encoding="utf-8") == "clean log"
  teardown_detail = Path(task["teardown_error_log"]).read_text(encoding="utf-8")
  assert "RuntimeError: cleanup failed with" in teardown_detail
  assert secret not in teardown_detail
  assert "[REDACTED_CREDENTIAL]" in teardown_detail
  assert Path(task["teardown_error_log"]).stat().st_size <= 2048
  assert not Path(original_expected).exists()
  assert not Path(task["publication"].stage_dir).exists()
  assert not (tmp_path / "output" / ".quarantine").exists()


def test_curator_failure_blocks_score_but_preserves_cleanup_diagnostics(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  secret = "curator-provider-secret"
  task = _task(tmp_path, b'{"sample_id":"sample"}')
  original_expected = task["publication"].final_result_path
  publication.record_curator_failure(
      task["publication"].stage_dir,
      RuntimeError(f"review failed with {secret}"),
      SimpleNamespace(credential_values=(secret,)),
  )
  # Exercise the durable marker path, not only the in-process detail map.
  publication._CURATOR_FAILURE_DETAILS.pop(  # noqa: SLF001
      task["publication"].stage_dir
  )

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=SimpleNamespace(credential_values=(secret,)),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_attempted"] is False
  assert task["publication_status"] == "curator_failed"
  assert Path(task["log_path"]).read_text(encoding="utf-8") == "clean log"
  detail = Path(task["curator_error_log"]).read_text(encoding="utf-8")
  assert "RuntimeError: review failed with" in detail
  assert secret not in detail
  assert "[REDACTED_CREDENTIAL]" in detail
  assert Path(task["curator_error_log"]).stat().st_size <= 2048
  assert scheduled_case_outcome(task)["reason"] == "curator_failed"
  assert not Path(original_expected).exists()
  assert not Path(task["publication"].stage_dir).exists()


def test_dual_curator_and_teardown_failure_retains_both_diagnostics(tmp_path):
  task = _task(tmp_path, b'{"sample_id":"sample"}')
  publication.record_curator_failure(
      task["publication"].stage_dir,
      RuntimeError("curator broke"),
      None,
  )
  publication.record_teardown_failure(
      task["publication"].stage_dir,
      RuntimeError("cleanup broke"),
      None,
  )

  counts = runner._finalize_staged_tasks(
      [task], final_log_dir=str(tmp_path / "logs")
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "teardown_failed"
  assert task["publication_blockers"] == [
      "curator_failed",
      "teardown_failed",
  ]
  assert "curator broke" in Path(task["curator_error_log"]).read_text()
  assert "cleanup broke" in Path(task["teardown_error_log"]).read_text()
  outcome = scheduled_case_outcome(task)
  assert outcome["publication_blockers"] == [
      "curator_failed",
      "teardown_failed",
  ]
  assert outcome["curator_error_log"] == task["curator_error_log"]
  assert outcome["teardown_error_log"] == task["teardown_error_log"]
  assert not Path(task["publication"].stage_dir).exists()


def test_copy_result_into_staging_rejects_symlink_source(tmp_path):
  real = tmp_path / "real.json"
  real.write_text("{}", encoding="utf-8")
  link = tmp_path / "link.json"
  link.symlink_to(real)

  try:
    publication.copy_result_into_staging(
        str(link), str(tmp_path / "stage.json")
    )
  except OSError:
    pass
  else:
    raise AssertionError("scoring-only staging followed a result symlink")


def test_force_score_preparation_strips_only_the_private_copy(tmp_path):
  result_path = tmp_path / "sample.json"
  result_path.write_text(
      '{"sample_id":"sample","trajectory":[{"type":"ai"}],'
      '"verifier_dblevel_output_text":"pass",'
      '"verifier_dblevel_verdict":true,"verifier_votes":[{}]}',
      encoding="utf-8",
  )
  before = runner.json.loads(result_path.read_text(encoding="utf-8"))
  assert classify_result_state(before) == "scored"

  task_worker._strip_scores_from_copy(str(result_path))

  payload = runner.json.loads(result_path.read_text(encoding="utf-8"))
  assert payload == {
      "sample_id": "sample",
      "trajectory": [{"type": "ai"}],
  }
  assert classify_result_state(payload) == "inputs_only"
  assert scheduler.decide_actions(
      "inputs_only", force=False, force_score=False
  ) == (False, True)


def test_force_score_preparation_accepts_inputs_only_copy(tmp_path):
  result_path = tmp_path / "sample.json"
  payload = {"sample_id": "sample", "trajectory": [{"type": "ai"}]}
  result_path.write_text(runner.json.dumps(payload), encoding="utf-8")

  task_worker._strip_scores_from_copy(str(result_path))
  assert runner.json.loads(result_path.read_text(encoding="utf-8")) == payload


def test_force_score_preparation_fails_if_old_score_survives(tmp_path):
  result_path = tmp_path / "sample.json"
  result_path.write_text(
      '{"sample_id":"sample","verifier_dblevel_verdict":true}',
      encoding="utf-8",
  )

  with mock.patch(
      "multiverse.benchmark.worker.strip_verifier_outputs",
      return_value=False,
  ):
    try:
      task_worker._strip_scores_from_copy(str(result_path))
    except RuntimeError as error:
      assert "old verifier output remains" in str(error)
    else:
      raise AssertionError("a failed --force_score rewrite was accepted")


def test_force_score_preparation_fails_if_copy_is_unreadable(tmp_path):
  missing = tmp_path / "missing.json"

  try:
    task_worker._strip_scores_from_copy(str(missing))
  except OSError:
    pass
  else:
    raise AssertionError("a missing --force_score source was accepted")


@mock.patch(
    "multiverse.benchmark.worker._run_verifiers_on_host",
    return_value=(True, None, None),
)
@mock.patch("multiverse.benchmark.worker.stamp_scoring_identity")
@mock.patch(
    "multiverse.benchmark.worker.read_inference_identity",
    return_value=_INFERENCE_IDENTITY,
)
@mock.patch("multiverse.benchmark.worker._copy_result_into_staging")
def test_scoring_only_worker_scores_exact_private_copy(
    copy_result, read_identity, stamp_scoring, verifiers
):
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/public/prior.json",
          publication=_worker_publication(),
          inference_identity=_INFERENCE_IDENTITY,
          scoring_identity=_SCORING_IDENTITY,
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  copy_result.assert_called_once_with(
      "/public/prior.json", "/private/stage/results/current.json"
  )
  read_identity.assert_called_once_with("/private/stage/results/current.json")
  assert verifiers.call_args.kwargs["result_path"] == (
      "/private/stage/results/current.json"
  )
  stamp_scoring.assert_called_once_with(
      "/private/stage/results/current.json",
      _SCORING_IDENTITY,
      reused_score_sha256=None,
  )
  assert results_queue.get()[:3] == ("success", "sample", "action")


def test_force_score_worker_patches_and_scores_a_copy(tmp_path):
  source = tmp_path / "public" / "old.json"
  source.parent.mkdir()
  source.write_text(
      runner.json.dumps({
          "sample_id": "sample",
          "model_name": "model",
          "assertion_code": "assert False",
          "final_assertion_verdict": False,
          "trajectory": [{
              "final_assertion_passed": False,
              "final_assertion_errors": ["old error"],
          }],
          "verifier_dblevel_output_text": "old score",
          "verifier_dblevel_verdict": False,
          "scored_at": "old timestamp",
      }),
      encoding="utf-8",
  )
  source_bytes = source.read_bytes()
  sample = tmp_path / "sample.json"
  sample.write_text('{"sample_id":"sample"}', encoding="utf-8")
  stage = tmp_path / "stage"
  publication_plan = PublicationPlan(
      stage_dir=str(stage),
      stage_results_dir=str(stage / "results"),
      stage_log_dir=str(stage / "logs"),
      stage_result_path=str(stage / "results" / "new.json"),
      final_result_path=str(tmp_path / "public" / "new.json"),
  )
  Path(publication_plan.stage_log_dir).mkdir(parents=True)

  def recheck(_sample, result_path, _image, _index, _log_dir):
    copied = runner.json.loads(Path(result_path).read_text(encoding="utf-8"))
    copied["assertion_code"] = "assert True"
    copied["final_assertion_verdict"] = True
    copied["trajectory"][-1]["final_assertion_passed"] = True
    Path(result_path).write_text(runner.json.dumps(copied), encoding="utf-8")
    return str(stage / "logs" / "assertion_recheck.log")

  def score(*_args, **kwargs):
    copied = runner.json.loads(
        Path(kwargs["result_path"]).read_text(encoding="utf-8")
    )
    assert copied["assertion_code"] == "assert True"
    assert copied["final_assertion_verdict"] is True
    assert "verifier_dblevel_output_text" not in copied
    assert "scored_at" not in copied
    return True, None, None

  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file=str(sample),
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path=str(source),
          publication=publication_plan,
          recheck_assertion=True,
          scoring_identity=_SCORING_IDENTITY,
      )
  )
  task_queue.put(None)

  with (
      mock.patch.object(
          task_worker,
          "_run_assertion_recheck_in_container",
          side_effect=recheck,
      ) as recheck_mock,
      mock.patch.object(
          task_worker, "_run_verifiers_on_host", side_effect=score
      ),
      mock.patch.object(task_worker, "stamp_scoring_identity"),
  ):
    task_worker.run_task_worker(
        task_queue, results_queue, 0, {"action": "model"}
    )

  assert source.read_bytes() == source_bytes
  recheck_mock.assert_called_once()
  assert results_queue.get()[:3] == ("success", "sample", "action")


@pytest.mark.parametrize("failure_phase", ["assertion", "scorer", "shutdown"])
def test_force_score_failures_never_mutate_source(tmp_path, failure_phase):
  source = tmp_path / "public" / "old.json"
  source.parent.mkdir()
  source.write_text(
      runner.json.dumps({
          "sample_id": "sample",
          "model_name": "model",
          INFERENCE_IDENTITY_FIELD: _INFERENCE_IDENTITY,
          "assertion_code": "assert False",
          "final_assertion_verdict": False,
          "trajectory": [{}],
          "verifier_dblevel_output_text": "old score",
          "verifier_dblevel_verdict": False,
      }),
      encoding="utf-8",
  )
  source_bytes = source.read_bytes()
  sample = tmp_path / "sample.json"
  sample.write_text('{"sample_id":"sample"}', encoding="utf-8")
  stage = tmp_path / "stage"
  plan = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=stage / "logs",
      stage_result_path=stage / "results" / "new.json",
      final_result_path=tmp_path / "public" / "new.json",
  )
  Path(plan.stage_log_dir).mkdir(parents=True)
  shutdown_event = threading.Event()

  def recheck(_sample, result_path, _image, _index, _log_dir):
    if failure_phase == "assertion":
      raise RuntimeError("assertion recheck failed")
    copied = runner.json.loads(Path(result_path).read_text(encoding="utf-8"))
    copied["assertion_code"] = "assert True"
    copied["final_assertion_verdict"] = True
    Path(result_path).write_text(runner.json.dumps(copied), encoding="utf-8")
    if failure_phase == "shutdown":
      shutdown_event.set()
    return str(stage / "logs" / "assertion-recheck.log")

  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file=str(sample),
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path=str(source),
          publication=plan,
          recheck_assertion=True,
          inference_identity=_INFERENCE_IDENTITY,
          scoring_identity=_SCORING_IDENTITY,
      )
  )
  task_queue.put(None)

  with (
      mock.patch.object(
          task_worker,
          "_run_assertion_recheck_in_container",
          side_effect=recheck,
      ),
      mock.patch.object(
          task_worker,
          "_run_verifiers_on_host",
          return_value=(False, "scorer failed", {"reason": "scorer failed"}),
      ),
  ):
    task_worker.run_task_worker(
        task_queue,
        results_queue,
        0,
        {"action": "model"},
        shutdown_event=shutdown_event,
    )

  assert source.read_bytes() == source_bytes


def test_force_score_rejects_a_changed_source_identity_after_copy(tmp_path):
  source = tmp_path / "public" / "old.json"
  source.parent.mkdir()
  source.write_text(
      runner.json.dumps({
          "sample_id": "sample",
          "model_name": "model",
          INFERENCE_IDENTITY_FIELD: {
              "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
              "test_identity": "replacement",
          },
          "assertion_code": "assert True",
          "final_assertion_verdict": True,
          "trajectory": [{}],
      }),
      encoding="utf-8",
  )
  source_bytes = source.read_bytes()
  sample = tmp_path / "sample.json"
  sample.write_text('{"sample_id":"sample"}', encoding="utf-8")
  stage = tmp_path / "stage"
  plan = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=stage / "logs",
      stage_result_path=stage / "results" / "new.json",
      final_result_path=tmp_path / "public" / "new.json",
  )
  Path(plan.stage_log_dir).mkdir(parents=True)
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file=str(sample),
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path=str(source),
          publication=plan,
          recheck_assertion=True,
          inference_identity=_INFERENCE_IDENTITY,
          scoring_identity=_SCORING_IDENTITY,
      )
  )
  task_queue.put(None)

  with (
      mock.patch.object(
          task_worker,
          "_run_assertion_recheck_in_container",
          return_value=str(stage / "logs" / "assertion-recheck.log"),
      ),
      mock.patch.object(task_worker, "_run_verifiers_on_host") as score,
  ):
    task_worker.run_task_worker(
        task_queue, results_queue, 0, {"action": "model"}
    )

  assert source.read_bytes() == source_bytes
  score.assert_not_called()
  status = results_queue.get()
  assert status[:3] == ("error", "sample", "action")
  assert "inference identity changed after scheduling" in status[4]


def test_assertion_recheck_logs_remain_distinct_after_publication(tmp_path):
  final_logs = tmp_path / "published-logs"
  retained = []

  def docker_result(args, **_kwargs):
    if args[0] == "run":
      return subprocess.CompletedProcess(args, 0, "assertion output\n", "")
    if args[0] == "rm":
      return subprocess.CompletedProcess(args, 0, "", "")
    assert args[0] == "inspect"
    return subprocess.CompletedProcess(args, 1, "", "Error: No such container")

  with mock.patch.object(task_worker, "run_docker", side_effect=docker_result):
    for stage_name in ("model-a-sample-x-one", "model-b-sample-x-two"):
      stage = tmp_path / stage_name
      logs = stage / "logs"
      results = stage / "results"
      logs.mkdir(parents=True)
      results.mkdir()
      result = results / "result.json"
      result.write_text("{}", encoding="utf-8")
      sample = tmp_path / f"{stage_name}.json"
      sample.write_text("{}", encoding="utf-8")
      plan = PublicationPlan(
          stage_dir=stage,
          stage_results_dir=results,
          stage_log_dir=logs,
          stage_result_path=result,
          final_result_path=tmp_path / "public" / f"{stage_name}.json",
      )

      staged_log = task_worker._run_assertion_recheck_in_container(
          str(sample), str(result), "image", 7, str(logs)
      )
      retained.append(Path(staged_log).name)
      publication._publish_staged_logs(plan, final_logs)

  assert retained[0] != retained[1]
  assert sorted(path.name for path in final_logs.iterdir()) == sorted(retained)


def test_assertion_recheck_timeout_cleans_exact_named_container(tmp_path):
  logs = tmp_path / "stage" / "logs"
  results = tmp_path / "stage" / "results"
  logs.mkdir(parents=True)
  results.mkdir()
  sample = tmp_path / "sample.json"
  sample.write_text("{}", encoding="utf-8")
  result = results / "result.json"
  result.write_text("{}", encoding="utf-8")
  calls = []

  def docker_result(args, **_kwargs):
    calls.append(args)
    if args[0] == "run":
      return subprocess.CompletedProcess(args, 124, "", "timed out")
    if args[0] == "rm":
      return subprocess.CompletedProcess(args, 0, "", "")
    assert args[0] == "inspect"
    return subprocess.CompletedProcess(args, 1, "", "Error: No such container")

  with (
      mock.patch.object(task_worker, "run_docker", side_effect=docker_result),
      pytest.raises(RuntimeError, match="current assertion recheck failed"),
  ):
    task_worker._run_assertion_recheck_in_container(
        str(sample), str(result), "image", 7, str(logs)
    )

  name_index = calls[0].index("--name") + 1
  container_name = calls[0][name_index]
  assert calls[1] == ["rm", "-f", container_name]
  assert calls[2] == ["inspect", container_name]


def test_assertion_recheck_fails_if_container_absence_is_unproven(tmp_path):
  logs = tmp_path / "stage" / "logs"
  results = tmp_path / "stage" / "results"
  logs.mkdir(parents=True)
  results.mkdir()
  sample = tmp_path / "sample.json"
  sample.write_text("{}", encoding="utf-8")
  result = results / "result.json"
  result.write_text("{}", encoding="utf-8")

  def docker_result(args, **_kwargs):
    if args[0] in {"run", "rm"}:
      return subprocess.CompletedProcess(args, 0, "", "")
    assert args[0] == "inspect"
    return subprocess.CompletedProcess(args, 1, "", "daemon unavailable")

  with (
      mock.patch.object(task_worker, "run_docker", side_effect=docker_result),
      pytest.raises(RuntimeError, match="absence could not be proven"),
  ):
    task_worker._run_assertion_recheck_in_container(
        str(sample), str(result), "image", 7, str(logs)
    )


@pytest.mark.parametrize("votes", [None, 1, 3])
def test_host_scorer_uses_authoritative_source_and_vote_policy(tmp_path, votes):
  from multiverse.results.inference_identity import sample_input_digests

  result_path = tmp_path / "result.json"
  result_path.write_text('{"sample_id":"sample"}', encoding="utf-8")
  source_path = tmp_path / "sample.json"
  source_path.write_text('{"sample_id":"sample"}', encoding="utf-8")
  identity = {"sample_scoring_sha256": sample_input_digests(source_path)[1]}
  if votes is not None:
    identity["scoring_semantics"] = {"number_of_verifier_votes": votes}

  with mock.patch(
      "multiverse.benchmark.worker.run_verifiers", return_value=False
  ) as verifiers:
    task_worker._run_verifiers_on_host(
        "eval",
        "sample",
        "verifier",
        "bare_harness_agent",
        sample_file=str(source_path),
        result_path=str(result_path),
        scoring_identity=identity,
    )

  assert verifiers.call_args.kwargs["source_sample_path"] == str(source_path)
  assert verifiers.call_args.kwargs["require_authoritative_source"] is True
  assert verifiers.call_args.kwargs["votes"] == (1 if votes is None else votes)
  assert verifiers.call_args.kwargs["expected_sample_scoring_sha256"] == (
      sample_input_digests(source_path)[1]
  )


@mock.patch(
    "multiverse.benchmark.worker._run_verifiers_on_host",
    return_value=(True, None, None),
)
@mock.patch("multiverse.benchmark.worker.stamp_inference_identity")
@mock.patch(
    "multiverse.benchmark.worker.read_inference_identity",
    return_value={**_INFERENCE_IDENTITY, "tool_version": "another-release"},
)
@mock.patch("multiverse.benchmark.worker._copy_result_into_staging")
def test_scoring_only_worker_rejects_source_changed_after_schedule(
    copy_result, read_identity, stamp_identity, verifiers
):
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/public/prior.json",
          publication=_worker_publication(),
          inference_identity=_INFERENCE_IDENTITY,
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  copy_result.assert_called_once_with(
      "/public/prior.json", "/private/stage/results/current.json"
  )
  read_identity.assert_called_once_with("/private/stage/results/current.json")
  stamp_identity.assert_not_called()
  verifiers.assert_not_called()
  result = results_queue.get()
  assert result[:3] == ("error", "sample", "action")
  assert "scoring-only source inference identity changed" in result[4]
  assert task_worker._parse_unresolved_failure_marker(result[4]) == {
      "error_kind": "worker_exception",
      "phase": "host_worker",
  }


@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
def test_untyped_worker_failure_remains_structured_unresolved(write_skeleton):
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/missing/model-controlled-result.json",
          publication=_worker_publication(),
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  write_skeleton.assert_not_called()
  result = results_queue.get()
  assert result[:3] == ("error", "sample", "action")
  marker = task_worker._parse_unresolved_failure_marker(result[4])
  assert marker == {
      "error_kind": "worker_exception",
      "phase": "host_worker",
  }


@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
@mock.patch("multiverse.benchmark.worker._copy_result_into_staging")
def test_openrouter_403_host_worker_is_unscored_without_claiming_infra(
    copy_result, write_skeleton
):
  class PermissionDeniedError(RuntimeError):
    pass

  PermissionDeniedError.__module__ = "litellm.exceptions"
  provider_error = PermissionDeniedError("provider-owned diagnostic")
  provider_error.status_code = 403
  copy_result.side_effect = provider_error

  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="openhands",
          action_model="gpt_oss_120b",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/public/prior.json",
          publication=_worker_publication(),
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(
      task_queue,
      results_queue,
      0,
      {"gpt_oss_120b": "openai/gpt-oss-120b"},
  )

  write_skeleton.assert_not_called()
  result = results_queue.get()
  assert result[:3] == ("error", "sample", "gpt_oss_120b")
  marker = task_worker._parse_unresolved_failure_marker(result[4])
  assert marker == {
      "error_kind": "worker_exception",
      "phase": "host_worker",
  }


@pytest.mark.parametrize("exception_shape", ["httpx", "litellm"])
@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
@mock.patch("multiverse.benchmark.worker._copy_result_into_staging")
def test_provider_shaped_non_provider_failure_remains_unresolved(
    copy_result, write_skeleton, exception_shape
):
  if exception_shape == "httpx":
    import httpx

    provider_shaped_error = httpx.ConnectError(
        "local staging transport failed",
        request=httpx.Request("GET", "https://example.invalid"),
    )
  else:
    error_type = type("RateLimitError", (RuntimeError,), {})
    error_type.__module__ = "litellm.exceptions"
    provider_shaped_error = error_type("local staging dependency failed")
    provider_shaped_error.status_code = 429
  copy_result.side_effect = provider_shaped_error

  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="gemini_3_5_flash",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/public/prior.json",
          publication=_worker_publication(),
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(
      task_queue,
      results_queue,
      0,
      {"gemini_3_5_flash": "gemini-3.5-flash"},
  )

  write_skeleton.assert_not_called()
  result = results_queue.get()
  assert result[:3] == (
      "error",
      "sample",
      "gemini_3_5_flash",
  )
  assert task_worker._parse_unresolved_failure_marker(result[4]) == {
      "error_kind": "worker_exception",
      "phase": "host_worker",
  }


@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
@mock.patch("multiverse.benchmark.worker._copy_result_into_staging")
def test_typed_unresolved_worker_failure_preserves_its_record(
    copy_result, write_skeleton
):
  from multiverse.exceptions import UnscoredExecutionError

  copy_result.side_effect = UnscoredExecutionError(
      error_kind="scoring_state_unknown",
      phase="scoring",
      detail="scoring boundary did not produce a verdict",
  )
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=False,
          source_result_path="/public/prior.json",
          publication=_worker_publication(),
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  write_skeleton.assert_not_called()
  result = results_queue.get()
  assert task_worker._parse_unresolved_failure_marker(result[4]) == {
      "error_kind": "scoring_state_unknown",
      "phase": "scoring",
  }


@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
@mock.patch(
    "multiverse.benchmark.worker.run_docker_for_sample",
    return_value=(
        False,
        "/private/stage/logs/container.log",
        (
            "OUTPUT_UNRESOLVED_JSON: {"
            '"error_kind":"container_exit_unclassified",'
            '"phase":"evaluation_container"}\nmodel-influenceable crash'
        ),
    ),
)
def test_generic_container_execution_error_does_not_write_skip_skeleton(
    _run_container, write_skeleton
):
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=True,
          source_result_path=None,
          publication=_worker_publication(),
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  write_skeleton.assert_not_called()
  result = results_queue.get()
  assert result[:3] == ("error", "sample", "action")
  marker = task_worker._parse_unresolved_failure_marker(result[4])
  assert marker == {
      "error_kind": "container_exit_unclassified",
      "phase": "evaluation_container",
  }


@mock.patch("multiverse.benchmark.worker._write_skeleton_result")
@mock.patch("multiverse.benchmark.worker.run_docker_for_sample")
def test_typed_container_exit_replaces_staged_partial_with_host_skip(
    run_container, write_skeleton, tmp_path
):
  stage = tmp_path / "stage"
  result_path = stage / "results" / "sample.json"
  log_dir = stage / "logs"
  result_path.parent.mkdir(parents=True)
  log_dir.mkdir()
  detailed = {
      "sample_id": "sample",
      "model_name": "model",
      "trajectory": [{"type": "ai", "data": {"content": "partial"}}],
      "skipped": True,
      "skip_kind": "transient_infra",
      "failure_disposition": {
          "disposition": "transient_infra",
          "error_kind": "rate_limit",
          "provider": "google",
          "http_status": 429,
          "phase": "model_call",
      },
      "termination_reason": "transient_infra",
  }
  result_path.write_text(runner.json.dumps(detailed), encoding="utf-8")
  marker = task_worker._format_failure_disposition(
      detailed["failure_disposition"], "container exited after persistence"
  )
  run_container.return_value = (
      False,
      str(log_dir / "container.log"),
      marker,
  )
  publication_plan = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=log_dir,
      stage_result_path=result_path,
      final_result_path=tmp_path / "public" / "sample.json",
  )
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/sample.json",
          sample_index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=True,
          source_result_path=None,
          publication=publication_plan,
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(task_queue, results_queue, 0, {"action": "model"})

  write_skeleton.assert_called_once()
  assert write_skeleton.call_args.kwargs["result_path"] == str(result_path)
  assert write_skeleton.call_args.args[4] == marker
  assert results_queue.get()[:3] == ("error", "sample", "action")


@mock.patch("multiverse.benchmark.worker.start_harness_containers")
def test_typed_worker_exception_stamps_skip_with_host_inference_identity(
    start_harness, tmp_path
):
  start_harness.side_effect = SetupInfrastructureError(
      error_kind="harness_startup_failed",
      phase="harness_startup",
      detail="trusted startup failed",
  )
  sample = tmp_path / "sample.json"
  sample.write_text('{"sample_id":"sample","query":"hello"}', encoding="utf-8")
  stage = tmp_path / "stage"
  result_path = stage / "results" / "eval" / "model" / "sample.json"
  log_dir = stage / "logs"
  log_dir.mkdir(parents=True)
  publication_plan = PublicationPlan(
      stage_dir=stage,
      stage_results_dir=stage / "results",
      stage_log_dir=log_dir,
      stage_result_path=result_path,
      final_result_path=tmp_path / "public" / "sample.json",
  )
  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(
      ScheduledTask(
          sample_file=str(sample),
          sample_index=1,
          sample_id="sample",
          agent="end_user_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=True,
          source_result_path=None,
          publication=publication_plan,
          inference_identity=_INFERENCE_IDENTITY,
      )
  )
  task_queue.put(None)

  task_worker.run_task_worker(
      task_queue,
      results_queue,
      0,
      {"action": "model"},
      harness_type="opencode",
  )

  result = runner.json.loads(result_path.read_text(encoding="utf-8"))
  assert result["skipped"] is True
  assert result["skip_kind"] == "setup_infra"
  assert result[INFERENCE_IDENTITY_FIELD] == _INFERENCE_IDENTITY
  queued = results_queue.get()
  assert queued[:3] == ("error", "sample", "action")
  assert task_worker._parse_failure_disposition_marker(queued[4]) == {
      "disposition": "setup_infra",
      "error_kind": "harness_startup_failed",
      "phase": "harness_startup",
  }
  publication_task = {
      "eval_name": "eval",
      "sample_file": str(sample),
      "sample_id": "sample",
      "sample_index": 1,
      "action_model": "action",
      "model_dir": "model",
      "inference_identity": _INFERENCE_IDENTITY,
      "do_inference": True,
      "publication": publication_plan,
      "log_path": None,
      "worker_status": "error",
      "error_message": queued[4],
  }
  counts = runner._finalize_staged_tasks(
      [publication_task], final_log_dir=str(tmp_path / "published-logs")
  )
  assert counts == {"published": 1, "failed": 0}
  published = runner.json.loads(
      Path(publication_plan.final_result_path).read_text(encoding="utf-8")
  )
  assert published["skip_kind"] == "setup_infra"
  assert published[INFERENCE_IDENTITY_FIELD] == _INFERENCE_IDENTITY


@pytest.mark.parametrize("failure_point", ["predicate", "trigger"])
def test_per_n_curator_resume_boundary_blocks_itself_and_later_tasks(
    tmp_path, failure_point
):
  """Declared ordinal 5 must curate even when it is the first resumed task."""
  secret = "curator-provider-secret"
  task_queue = Queue()
  results_queue = Queue()

  def task(sample_id, ordinal):
    stage = tmp_path / f"stage-{sample_id}"
    (stage / "results").mkdir(parents=True)
    (stage / "logs").mkdir()
    return ScheduledTask(
        sample_file=f"/source/{sample_id}.json",
        sample_index=ordinal,
        sample_id=sample_id,
        agent="end_user_harness_agent",
        action_model="action",
        user_simulator_model="framework",
        image_name="image",
        eval_name="eval",
        verifier_model="verifier",
        do_inference=True,
        source_result_path=None,
        publication=PublicationPlan(
            stage_dir=stage,
            stage_results_dir=stage / "results",
            stage_log_dir=stage / "logs",
            stage_result_path=stage / "results" / f"{sample_id}.json",
            final_result_path=tmp_path / "public" / f"{sample_id}.json",
        ),
        selection_ordinal=ordinal,
    )

  boundary = task("boundary", 5)
  later = task("later", 6)
  task_queue.put(boundary)
  task_queue.put(later)
  task_queue.put(None)

  with (
      mock.patch.object(
          task_worker,
          "start_harness_containers",
          return_value={"agent_port": 7102},
      ) as start,
      mock.patch.object(
          task_worker, "build_harness_eval_runtime", return_value=({}, [])
      ),
      mock.patch.object(
          task_worker,
          "run_docker_for_sample",
          return_value=(True, None, None),
      ) as run_sample,
      mock.patch.object(
          task_worker,
          "_run_verifiers_on_host",
          return_value=(True, None, None),
      ),
      mock.patch.object(task_worker, "stop_harness_containers") as stop,
      mock.patch(
          "multiverse.harnesses.hermes.backend.should_curate_after_sample",
          **(
              {
                  "side_effect": RuntimeError(
                      f"cadence predicate failed with {secret}"
                  )
              }
              if failure_point == "predicate"
              else {"return_value": True}
          ),
      ),
      mock.patch(
          "multiverse.harnesses.hermes.backend.trigger_curator",
          side_effect=RuntimeError(f"structured curator failure with {secret}"),
      ) as trigger,
      mock.patch.object(task_worker.tqdm, "write") as progress_write,
  ):
    task_worker.run_task_worker(
        task_queue,
        results_queue,
        0,
        {"action": "model"},
        harness_type="hermes",
        hermes_self_improving=True,
        hermes_curator_cadence_kind="per_n_samples",
        hermes_curator_cadence_interval=5,
        credential_snapshot=SimpleNamespace(credential_values=(secret,)),
    )

  if failure_point == "trigger":
    trigger.assert_called_once_with(harness_url="http://localhost:7102")
  else:
    trigger.assert_not_called()
  # The boundary sample is always cleaned up, despite curator failure.
  stop.assert_called_once()
  # The failure latch prevents the later task from running against stale state.
  start.assert_called_once()
  run_sample.assert_called_once()
  assert (
      Path(boundary.publication.stage_dir) / ".multiverse-curator-failed"
  ).is_file()
  assert (
      Path(later.publication.stage_dir) / ".multiverse-curator-failed"
  ).is_file()
  outcomes = [results_queue.get(), results_queue.get()]
  assert outcomes[0][:3] == ("success", "boundary", "action")
  assert outcomes[1][:3] == ("error", "later", "action")
  assert outcomes[1][4].startswith("UNRESOLVED_CURATOR_FAILURE:")
  terminal_text = "\n".join(
      str(call.args[0]) for call in progress_write.call_args_list if call.args
  )
  assert secret not in terminal_text
  assert "[REDACTED_CREDENTIAL]" in terminal_text


def test_per_n_curator_reports_usage_to_runner_channel(tmp_path):
  task_queue = Queue()
  results_queue = Queue()
  curator_usage_queue = Queue()
  stage = tmp_path / "stage"
  (stage / "results").mkdir(parents=True)
  (stage / "logs").mkdir()
  task_queue.put(
      ScheduledTask(
          sample_file="/source/boundary.json",
          sample_index=5,
          sample_id="boundary",
          agent="end_user_harness_agent",
          action_model="action",
          user_simulator_model="framework",
          image_name="image",
          eval_name="eval",
          verifier_model="verifier",
          do_inference=True,
          source_result_path=None,
          publication=PublicationPlan(
              stage_dir=stage,
              stage_results_dir=stage / "results",
              stage_log_dir=stage / "logs",
              stage_result_path=stage / "results" / "boundary.json",
              final_result_path=tmp_path / "public" / "boundary.json",
          ),
          selection_ordinal=5,
      )
  )
  task_queue.put(None)
  usage = {
      "schema_version": 1,
      "status": "reported",
      "source": "hermes_state_db_profile_delta",
      "input_tokens": 20,
      "output_tokens": 5,
      "reasoning_tokens": 0,
      "cache_read_tokens": 0,
      "cache_write_tokens": 0,
      "uncached_input_tokens": 20,
      "api_call_count": 1,
      "tool_call_count": 0,
      "message_count": 2,
      "total_tokens": 25,
      "model_calls": 1,
  }

  with (
      mock.patch.object(
          task_worker,
          "start_harness_containers",
          return_value={"agent_port": 7102},
      ),
      mock.patch.object(
          task_worker, "build_harness_eval_runtime", return_value=({}, [])
      ),
      mock.patch.object(
          task_worker,
          "run_docker_for_sample",
          return_value=(True, None, None),
      ),
      mock.patch.object(
          task_worker,
          "_run_verifiers_on_host",
          return_value=(True, None, None),
      ),
      mock.patch.object(task_worker, "stop_harness_containers"),
      mock.patch(
          "multiverse.harnesses.hermes.backend.should_curate_after_sample",
          return_value=True,
      ),
      mock.patch(
          "multiverse.harnesses.hermes.backend.trigger_curator",
          return_value=usage,
      ),
  ):
    task_worker.run_task_worker(
        task_queue,
        results_queue,
        0,
        {"action": "model"},
        harness_type="hermes",
        hermes_self_improving=True,
        hermes_curator_cadence_kind="per_n_samples",
        hermes_curator_cadence_interval=5,
        curator_usage_queue=curator_usage_queue,
    )

  event = curator_usage_queue.get_nowait()
  assert event["cadence"] == "per_n_samples"
  assert event["selection_ordinal"] == 5
  assert event["sample_id"] == "boundary"
  assert event["usage"] == usage


def test_per_n_curator_terminal_diagnostic_is_bounded_and_redacted():
  secret = "curator-provider-secret"
  detail = task_worker._bounded_curator_failure_detail(  # noqa: SLF001
      RuntimeError("x" * 3000 + secret),
      SimpleNamespace(credential_values=(secret,)),
  )

  assert len(detail.encode("utf-8")) <= 2048
  assert secret not in detail


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_teardown_waits_for_openclaw_log_writer_before_scan(_tqdm):
  follower = mock.Mock()

  harness_lifecycle.stop_harness_containers({"openclaw_log_follower": follower})

  follower.terminate.assert_called_once_with()
  follower.wait.assert_called_once_with(timeout=5)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_teardown_interrupt_is_raised_only_after_resources_and_lease(_tqdm):
  follower = mock.Mock()
  follower.terminate.side_effect = KeyboardInterrupt
  isolation = mock.Mock()
  lease = mock.Mock()

  with pytest.raises(KeyboardInterrupt):
    harness_lifecycle.stop_harness_containers({
        "harness_type": "openclaw",
        "openclaw_log_follower": follower,
        "openclaw_isolation": isolation,
        "openclaw_active_lease": lease,
    })

  isolation.cleanup.assert_called_once_with()
  lease.release.assert_called_once_with()


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_teardown_removes_only_captured_harness_workspaces(_tqdm):
  workspaces = {
      "opencode_workspace": tempfile.mkdtemp(prefix="opencode-harness-"),
      "openclaw_workspace": tempfile.mkdtemp(prefix="openclaw-harness-"),
      "openhands_workspace": tempfile.mkdtemp(prefix="openhands-harness-"),
      "hermes_profile_dir": tempfile.mkdtemp(prefix="hermes-harness-"),
  }
  for path in workspaces.values():
    with open(os.path.join(path, "model-state"), "w", encoding="utf-8") as fh:
      fh.write("untrusted")

  harness_lifecycle.stop_harness_containers(workspaces)

  assert all(not os.path.lexists(path) for path in workspaces.values())


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_hermes_teardown_normalizes_only_disposable_profile(_tqdm, monkeypatch):
  profile = tempfile.mkdtemp(prefix="hermes-harness-")
  persistent_skills = tempfile.mkdtemp(prefix="persistent-hermes-skills-")
  image_id = "sha256:" + "a" * 64
  calls = []

  def fake_run_docker(argv, **_kwargs):
    calls.append(argv)
    if argv[:3] == ["inspect", "-f", "{{.Image}}"]:
      return SimpleNamespace(stdout=image_id + "\n")
    return SimpleNamespace(stdout="")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.stop_harness_containers({
      "harness_type": "hermes",
      "agent_container": "hermes-agent",
      "hermes_profile_dir": profile,
      # This is deliberately present to prove the cleanup command never mounts
      # or names the separately-owned persistent skills pool.
      "hermes_persistent_skills": persistent_skills,
  })

  cleanup_calls = [argv for argv in calls if argv[:2] == ["run", "--rm"]]
  assert len(cleanup_calls) == 1
  cleanup = cleanup_calls[0]
  assert image_id in cleanup
  assert "none" in cleanup
  assert f"type=bind,src={profile},dst=/multiverse-hermes-cleanup" in cleanup
  assert not any(persistent_skills in argument for argument in cleanup)
  assert not os.path.lexists(profile)
  assert os.path.isdir(persistent_skills)
  os.rmdir(persistent_skills)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_teardown_normalizes_only_captured_workspace(
    _tqdm, monkeypatch
):
  workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
  image_id = "sha256:" + "b" * 64
  calls = []

  def fake_run_docker(argv, **_kwargs):
    calls.append(argv)
    return SimpleNamespace(stdout="")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.stop_harness_containers({
      "openclaw_workspace": workspace,
      "openclaw_image_id": image_id,
  })

  cleanup_calls = [argv for argv in calls if argv[:2] == ["run", "--rm"]]
  assert len(cleanup_calls) == 1
  cleanup = cleanup_calls[0]
  assert image_id in cleanup
  assert "none" in cleanup
  assert (
      f"type=bind,src={workspace},dst=/multiverse-openclaw-cleanup" in cleanup
  )
  assert not os.path.lexists(workspace)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_teardown_rejects_mutable_cleanup_image(_tqdm):
  workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
  try:
    with pytest.raises(RuntimeError, match="captured harness resources"):
      harness_lifecycle.stop_harness_containers({
          "openclaw_workspace": workspace,
          "openclaw_image_id": "openclaw:latest",
      })
    assert not os.path.lexists(workspace)
  finally:
    shutil.rmtree(workspace, ignore_errors=True)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_teardown_refuses_workspace_outside_owned_prefix(_tqdm):
  with tempfile.TemporaryDirectory(prefix="not-a-harness-workspace-") as path:
    try:
      harness_lifecycle.stop_harness_containers({"openclaw_workspace": path})
    except RuntimeError as exc:
      assert "captured harness resources" in str(exc)
    else:
      raise AssertionError("unowned workspace was accepted")
    assert os.path.isdir(path)


def test_orphan_cleanup_preserves_both_live_runner_owners(monkeypatch):
  current_pid = str(os.getpid())
  concurrent_pid = str(os.getppid())
  dead_pid = "999999999"
  labels = {
      "harness-current": current_pid,
      "opencode-concurrent": concurrent_pid,
      "eval_s9_dead": dead_pid,
  }
  removed = []

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(
          stdout="\n".join([*labels, "unrelated"]), returncode=0
      )
    if argv[0] == "inspect":
      if "--format" in argv:
        return SimpleNamespace(stdout=labels[argv[-1]], returncode=0)
      return SimpleNamespace(
          stdout="", stderr=f"Error: No such object: {argv[-1]}", returncode=1
      )
    if argv[:2] == ["rm", "-f"]:
      removed.extend(argv[2:])
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] in (["network", "ls"], ["volume", "ls"]):
      return SimpleNamespace(stdout="", returncode=0)
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == ["eval_s9_dead"]


def test_orphan_cleanup_skips_inspecting_owners_proven_live_by_the_listing(
    monkeypatch,
):
  live_pid = str(os.getpid())
  live_start = harness_lifecycle._proc_process_identity(live_pid)[1]
  version = harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION
  live_owner = f"{live_pid}\t{version}\t{live_start}"
  listing = {
      # Same PID and birth time as a running process: skipped outright.
      "harness-live": f"{live_pid}\t{version}\t{live_start}",
      # A recycled PID (other birth time) and a dead owner still get the
      # exact per-object checks.
      "openhands-recycled": f"{live_pid}\t{version}\t1",
      "eval_s9_dead": f"999999999\t{version}\t1",
  }
  labels = {
      "openhands-recycled": {
          harness_lifecycle.MULTIVERSE_RUN_LABEL: live_pid,
          harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION_LABEL: version,
          harness_lifecycle.MULTIVERSE_RUN_STARTTIME_LABEL: "1",
          harness_lifecycle.MULTIVERSE_RUN_NONCE_LABEL: "a" * 32,
      },
      "eval_s9_dead": {
          harness_lifecycle.MULTIVERSE_RUN_LABEL: "999999999",
          harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION_LABEL: version,
          harness_lifecycle.MULTIVERSE_RUN_STARTTIME_LABEL: "1",
          harness_lifecycle.MULTIVERSE_RUN_NONCE_LABEL: "a" * 32,
      },
  }
  inspected = []
  removed = []

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      lines = [f"{name}\t{rest}" for name, rest in listing.items()]
      return SimpleNamespace(stdout="\n".join(lines), returncode=0)
    if argv[:2] == ["network", "ls"]:
      return SimpleNamespace(
          stdout=f"{'0' * 64}\tmultiverse-oc-sandbox-live\t{live_owner}",
          returncode=0,
      )
    if argv[:2] == ["volume", "ls"]:
      return SimpleNamespace(
          stdout=f"multiverse-oc-files-live\t{live_owner}", returncode=0
      )
    if "inspect" in argv[:2] and argv[0] != "inspect":
      inspected.append(argv[-1])
      return SimpleNamespace(stdout="", returncode=0)
    if argv[0] == "inspect":
      name = argv[-1]
      if "--format" in argv:
        inspected.append(name)
        label = argv[argv.index("--format") + 1].split('"')[1]
        return SimpleNamespace(stdout=labels[name][label], returncode=0)
      return SimpleNamespace(
          stdout="", stderr=f"Error: No such object: {name}", returncode=1
      )
    if argv[:2] == ["rm", "-f"]:
      removed.extend(argv[2:])
      return SimpleNamespace(stdout="", returncode=0)
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  # Live-owned OpenClaw networks and volumes are not inspected either.
  assert "0" * 64 not in inspected
  assert "multiverse-oc-files-live" not in inspected
  assert "harness-live" not in inspected
  assert {"openhands-recycled", "eval_s9_dead"} <= set(inspected)
  assert sorted(removed) == ["eval_s9_dead", "openhands-recycled"]


def test_docker_daemon_failure_is_not_absence_evidence():
  from multiverse.benchmark.docker import docker_inspect_proves_absent

  daemon_failure = SimpleNamespace(
      returncode=1,
      stdout="",
      stderr="Cannot connect to the Docker daemon",
  )
  missing = SimpleNamespace(
      returncode=1,
      stdout="",
      stderr="Error: No such object: harness-dead",
  )

  assert not docker_inspect_proves_absent(
      daemon_failure, resource_type="container"
  )
  assert docker_inspect_proves_absent(missing, resource_type="container")


def test_orphan_reconciliation_fails_closed_when_inventory_is_unavailable(
    monkeypatch,
):
  def fake_run_docker(argv, **_kwargs):
    assert argv[:2] == ["ps", "-a"]
    return SimpleNamespace(
        returncode=1,
        stdout="",
        stderr="Cannot connect to the Docker daemon",
    )

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  with pytest.raises(TransientInfrastructureError) as raised:
    harness_lifecycle.cleanup_orphan_containers()
  assert raised.value.error_kind == "orphan_resource_inventory_unavailable"
  assert raised.value.phase == "harness_setup"


def test_orphan_cleanup_removes_only_dead_openclaw_networks_and_volumes(
    monkeypatch,
):
  dead_pid = "999999999"
  live_pid = str(os.getpid())
  dead_network = "a" * 64
  live_network = "b" * 64
  dead_network_name = "multiverse-oc-network-dead"
  live_network_name = "multiverse-oc-network-live"
  malformed_network = "short-id"
  labels = {
      ("network", dead_network): dead_pid,
      ("network", live_network): live_pid,
      ("volume", "multiverse-oc-files-dead"): dead_pid,
      ("volume", "multiverse-oc-files-live"): live_pid,
  }
  removed = []
  monkeypatch.setattr(
      harness_lifecycle,
      "protected_pending_create_resources",
      lambda _directory: frozenset(),
  )

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] == ["network", "ls"]:
      return SimpleNamespace(
          stdout=(
              f"{dead_network}\t{dead_network_name}\n"
              f"{live_network}\t{live_network_name}\n"
              f"{malformed_network}\tmalformed\n"
          ),
          returncode=0,
      )
    if argv[:2] == ["volume", "ls"]:
      return SimpleNamespace(
          stdout="multiverse-oc-files-dead\nmultiverse-oc-files-live\n",
          returncode=0,
      )
    if len(argv) >= 3 and argv[1] == "inspect" and "--format" in argv:
      return SimpleNamespace(stdout=labels[(argv[0], argv[-1])], returncode=0)
    if len(argv) == 3 and argv[1] == "rm":
      removed.append((argv[0], argv[2]))
      return SimpleNamespace(stdout="", returncode=0)
    if len(argv) == 3 and argv[1] == "inspect":
      return SimpleNamespace(
          stdout="",
          stderr=f"Error: No such {argv[0]}: {argv[-1]}",
          returncode=1,
      )
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == [
      ("network", dead_network),
      ("volume", "multiverse-oc-files-dead"),
  ]


def test_orphan_cleanup_defers_exact_pending_container_to_intent_reconciler(
    monkeypatch,
):
  pending = "openclaw-delayed-create"
  ordinary = "opencode-dead-owner"
  removed = []

  monkeypatch.setattr(
      harness_lifecycle,
      "protected_pending_create_resources",
      lambda _directory: frozenset({("container", pending)}),
  )
  monkeypatch.setattr(
      harness_lifecycle, "_resource_owner_label", lambda *_args: "999999999"
  )
  monkeypatch.setattr(
      harness_lifecycle, "_dead_resource_owner", lambda *_args: True
  )
  monkeypatch.setattr(
      harness_lifecycle, "_verify_resource_absent", lambda *_args: True
  )

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(stdout=f"{pending}\n{ordinary}\n", returncode=0)
    if argv[:2] == ["rm", "-f"]:
      removed.append(("container", argv[-1]))
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] in (["network", "ls"], ["volume", "ls"]):
      return SimpleNamespace(stdout="", returncode=0)
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == [("container", ordinary)]


def test_orphan_cleanup_matches_pending_network_name_not_inventory_id(
    monkeypatch,
):
  pending_id = "c" * 64
  ordinary_id = "d" * 64
  pending_name = "multiverse-oc-pending-network"
  ordinary_name = "multiverse-oc-ordinary-network"
  removed = []

  monkeypatch.setattr(
      harness_lifecycle,
      "protected_pending_create_resources",
      lambda _directory: frozenset({("network", pending_name)}),
  )
  monkeypatch.setattr(
      harness_lifecycle, "_dead_resource_owner", lambda *_args: True
  )
  monkeypatch.setattr(
      harness_lifecycle, "_verify_resource_absent", lambda *_args: True
  )

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] == ["network", "ls"]:
      return SimpleNamespace(
          stdout=(
              f"{pending_id}\t{pending_name}\n{ordinary_id}\t{ordinary_name}\n"
          ),
          returncode=0,
      )
    if argv[:2] == ["volume", "ls"]:
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] == ["network", "rm"]:
      removed.append(("network", argv[-1]))
      return SimpleNamespace(stdout="", returncode=0)
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == [("network", ordinary_id)]


def test_corrupt_intent_preserves_possible_openclaw_resources_only(
    monkeypatch,
):
  removed = []
  invalid = SetupInfrastructureError(
      error_kind="openclaw_create_intent_invalid",
      phase="harness_setup",
      detail="injected corrupt intent",
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "protected_pending_create_resources",
      mock.Mock(side_effect=invalid),
  )
  monkeypatch.setattr(
      harness_lifecycle, "_resource_owner_label", lambda *_args: "999999999"
  )
  monkeypatch.setattr(
      harness_lifecycle, "_dead_resource_owner", lambda *_args: True
  )
  monkeypatch.setattr(
      harness_lifecycle, "_verify_resource_absent", lambda *_args: True
  )

  network_id = "e" * 64

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(
          stdout="openclaw-pending\nharness-pending\nopencode-dead\n",
          returncode=0,
      )
    if argv[:2] == ["rm", "-f"]:
      removed.append(("container", argv[-1]))
      return SimpleNamespace(stdout="", returncode=0)
    if argv[:2] == ["network", "ls"]:
      return SimpleNamespace(
          stdout=f"{network_id}\tmultiverse-oc-pending\n", returncode=0
      )
    if argv[:2] == ["volume", "ls"]:
      return SimpleNamespace(
          stdout="multiverse-oc-volume-pending\n", returncode=0
      )
    if len(argv) >= 2 and argv[1] == "rm":
      removed.append((argv[0], argv[-1]))
      return SimpleNamespace(stdout="", returncode=0)
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == [("container", "opencode-dead")]


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_transcript_export_preserves_runner_owned_stage(
    _tqdm, monkeypatch, tmp_path
):
  stage = tmp_path / "stage"
  logs = stage / "logs"
  logs.mkdir(parents=True)
  archive = b"opaque container transcript archive"
  calls = []

  def fake_docker(argv, **kwargs):
    calls.append(argv)
    if argv[0] == "cp":
      # A privileged Docker CLI must stream bytes, not extract a foreign-owned
      # directory that the runner's secure stage cleanup cannot remove.
      assert argv[-1] == "-"
      kwargs["stdout"].write(archive)
    return SimpleNamespace(returncode=0)

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_docker)
  monkeypatch.setattr(
      harness_lifecycle, "_verify_resource_absent", lambda *_args: True
  )
  harness_lifecycle.stop_harness_containers(
      {
          "harness_type": "openclaw",
          "agent_container": "openclaw-agent",
          "agent_container_id": "captured-agent-id",
      },
      log_dir=str(logs),
      sample_id="sample",
  )

  exported = logs / "sample__openclaw-agent__openclaw_sessions.tar"
  assert exported.read_bytes() == archive
  assert exported.stat().st_uid == os.getuid()
  assert not (logs / "sample__openclaw_sessions").exists()
  assert ["rm", "-f", "captured-agent-id"] in calls
  runner._remove_private_stage_tree(str(stage))
  assert not stage.exists()


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_teardown_cleans_every_captured_resource_after_seal_failure(
    _tqdm, monkeypatch
):
  isolation = mock.Mock()
  isolation.quiesce_and_seal.side_effect = RuntimeError("seal failed")
  run_docker = mock.Mock()
  release = mock.Mock()
  monkeypatch.setattr(harness_lifecycle, "run_docker", run_docker)
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release)
  monkeypatch.setattr(
      harness_lifecycle, "_verify_resource_absent", lambda *_args: True
  )

  try:
    harness_lifecycle.stop_harness_containers({
        "agent_container": "openclaw-agent",
        "agent_container_id": "sha256:agent",
        "harness_container": "harness-server",
        "openclaw_isolation": isolation,
        "base_port": 7100,
    })
  except RuntimeError as exc:
    assert "captured harness resources" in str(exc)
  else:
    raise AssertionError("seal failure was not reported")

  removed = [
      call.args[0]
      for call in run_docker.call_args_list
      if call.args[0][:2] == ["rm", "-f"]
  ]
  assert removed == [
      ["rm", "-f", "sha256:agent"],
      ["rm", "-f", "harness-server"],
  ]
  isolation.cleanup.assert_called_once_with()
  release.assert_called_once_with(7100)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_active_lease_releases_after_isolation_cleanup(_tqdm):
  events = []
  isolation = mock.Mock()
  isolation.cleanup.side_effect = lambda: events.append("resources_removed")
  lease = mock.Mock()
  lease.release.side_effect = lambda: events.append("lease_released")

  harness_lifecycle.stop_harness_containers({
      "harness_type": "openclaw",
      "openclaw_isolation": isolation,
      "openclaw_active_lease": lease,
  })

  assert events == ["resources_removed", "lease_released"]


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_cleanup_failure_retains_active_lease_until_process_exit(
    _tqdm, monkeypatch
):
  isolation = mock.Mock()
  isolation.cleanup.side_effect = RuntimeError("network still attached")
  lease = mock.Mock()
  release_port = mock.Mock()
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release_port)
  retained = harness_lifecycle._RETAINED_OPENCLAW_ACTIVE_LEASES
  before = len(retained)
  try:
    with pytest.raises(RuntimeError, match="captured harness resources"):
      harness_lifecycle.stop_harness_containers({
          "harness_type": "openclaw",
          "openclaw_isolation": isolation,
          "openclaw_active_lease": lease,
          "base_port": 7100,
      })
    release_port.assert_not_called()
    lease.release.assert_not_called()
    assert retained[before:] == [lease]
  finally:
    del retained[before:]


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_cleanup_quarantine_proof_control_preserves_first_control_failure(
    _tqdm, monkeypatch
):
  isolation = mock.Mock()
  isolation.cleanup.side_effect = KeyboardInterrupt("first cleanup stop")
  lease = mock.Mock()
  release_port = mock.Mock()
  proof = mock.Mock(side_effect=SystemExit("later proof stop"))
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release_port)
  monkeypatch.setattr(
      harness_lifecycle, "cleanup_quarantine_is_published", proof
  )
  retained = harness_lifecycle._RETAINED_OPENCLAW_ACTIVE_LEASES
  before = len(retained)
  try:
    with pytest.raises(KeyboardInterrupt, match="first cleanup stop"):
      harness_lifecycle.stop_harness_containers({
          "harness_type": "openclaw",
          "openclaw_isolation": isolation,
          "openclaw_active_lease": lease,
          "base_port": 7100,
      })
      proof.assert_called_once()
      assert proof.call_args.args == ({},)
      assert proof.call_args.kwargs["deadline"] > 0
    release_port.assert_not_called()
    lease.release.assert_not_called()
    assert retained[before:] == [lease]
  finally:
    del retained[before:]


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_later_control_exception_overrides_earlier_ordinary_cleanup_failure(
    _tqdm, monkeypatch
):
  isolation = mock.Mock()
  isolation.cleanup.side_effect = RuntimeError("ordinary cleanup failure")
  lease = mock.Mock()
  release_port = mock.Mock()
  proof = mock.Mock(side_effect=KeyboardInterrupt("operator cancelled"))
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release_port)
  monkeypatch.setattr(
      harness_lifecycle, "cleanup_quarantine_is_published", proof
  )
  retained = harness_lifecycle._RETAINED_OPENCLAW_ACTIVE_LEASES
  before = len(retained)
  try:
    with pytest.raises(KeyboardInterrupt, match="operator cancelled"):
      harness_lifecycle.stop_harness_containers({
          "harness_type": "openclaw",
          "openclaw_isolation": isolation,
          "openclaw_active_lease": lease,
          "base_port": 7100,
      })
      proof.assert_called_once()
      assert proof.call_args.args == ({},)
      assert proof.call_args.kwargs["deadline"] > 0
    release_port.assert_not_called()
    lease.release.assert_not_called()
    assert retained[before:] == [lease]
  finally:
    del retained[before:]


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_cleanup_guard_retires_after_record_failure_and_absence(
    _tqdm, tmp_path, monkeypatch
):
  from multiverse.harnesses.common import docker_cleanup_quarantine
  from multiverse.harnesses.common import ports
  from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease

  port_directory = tmp_path / "ports"
  active_directory = tmp_path / "active"
  monkeypatch.setattr(ports, "_PORT_LOCK_DIR", str(port_directory))
  monkeypatch.setattr(
      ports, "_PORT_GLOBAL_LOCK", str(port_directory / "alloc.lock")
  )
  monkeypatch.setattr(ports, "_RESERVED_PORT_BLOCKS", set())
  monkeypatch.setattr(ports, "_RESERVATION_TOKENS", {})
  monkeypatch.setattr(ports, "_PORT_BLOCK_LOCK", threading.Lock())
  monkeypatch.setattr(ports, "_port_free", lambda _port: True)

  lease = acquire_openclaw_active_lease(
      directory=str(active_directory), capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  cleanup_name = docker_cleanup_quarantine.pending_cleanup_name(0)
  original_open = docker_cleanup_quarantine.os.open

  def fail_record_publication(path, flags, *args, **kwargs):
    if path == cleanup_name and flags & os.O_CREAT:
      raise OSError("injected record publication failure")
    return original_open(path, flags, *args, **kwargs)

  def docker(arguments, **_kwargs):
    if arguments[:2] == ["rm", "-f"]:
      return subprocess.CompletedProcess(arguments, 0, "", "")
    if arguments[0] == "inspect":
      return subprocess.CompletedProcess(
          arguments,
          1,
          "",
          f"Error: No such object: {arguments[-1]}",
      )
    raise AssertionError(arguments)

  monkeypatch.setattr(harness_lifecycle, "run_docker", docker)
  with mock.patch.object(
      docker_cleanup_quarantine.os,
      "open",
      side_effect=fail_record_publication,
  ):
    with pytest.raises(RuntimeError, match="captured harness resources"):
      harness_lifecycle.stop_harness_containers({
          "harness_type": "openclaw",
          "harness_container": "openclaw-guard-only-lifecycle",
          "openclaw_active_lease": lease,
          "base_port": base_port,
      })

  assert lease.released
  assert not docker_cleanup_quarantine.pending_cleanup_path(
      active_directory, 0
  ).exists()
  assert not ports.port_block_cleanup_guard_blocks_slot(0)
  assert not (port_directory / f"block-{base_port}.pid").exists()
  reclaimed = ports.allocate_port_block(base_port, max_attempts=1)
  assert reclaimed == base_port
  ports.release_port_block(reclaimed)


@mock.patch("multiverse.harnesses.common.lifecycle.tqdm")
def test_openclaw_cleanup_failure_durably_transfers_slot_and_port(
    _tqdm, tmp_path, monkeypatch
):
  from multiverse.harnesses.common import docker_cleanup_quarantine
  from multiverse.harnesses.common import ports
  from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease

  port_directory = tmp_path / "ports"
  active_directory = tmp_path / "active"
  monkeypatch.setattr(ports, "_PORT_LOCK_DIR", str(port_directory))
  monkeypatch.setattr(
      ports, "_PORT_GLOBAL_LOCK", str(port_directory / "alloc.lock")
  )
  monkeypatch.setattr(ports, "_RESERVED_PORT_BLOCKS", set())
  monkeypatch.setattr(ports, "_RESERVATION_TOKENS", {})
  monkeypatch.setattr(ports, "_PORT_BLOCK_LOCK", threading.Lock())
  monkeypatch.setattr(ports, "_port_free", lambda _port: True)

  lease = acquire_openclaw_active_lease(
      directory=str(active_directory), capacity=1, wait_seconds=1
  )
  base_port = ports.allocate_port_block(17100, max_attempts=1)
  isolation = mock.Mock()
  isolation.expected_owner_labels = {
      "multiverse-openclaw-isolation": "true",
      "multiverse-run-pid": harness_lifecycle.MULTIVERSE_RUN_PID,
      "multiverse-run-owner-version": "1",
      "multiverse-run-starttime": harness_lifecycle.MULTIVERSE_RUN_STARTTIME,
      "multiverse-run-nonce": harness_lifecycle.MULTIVERSE_RUN_NONCE,
  }
  for attribute, value in {
      "rest_gate_container": "openclaw-gate-transfer-test",
      "ssh_forwarder_container": "openclaw-ssh-transfer-test",
      "cleanup_forwarder_container": "openclaw-cleanup-transfer-test",
      "sandbox_container": "openclaw-sandbox-transfer-test",
      "trusted_network": "multiverse-oc-trusted-transfer-test",
      "sandbox_network": "multiverse-oc-sandbox-transfer-test",
      "agent_file_volume": "multiverse-oc-files-transfer-test",
  }.items():
    setattr(isolation, attribute, value)
  for attribute in (
      "rest_gate_container_id",
      "ssh_forwarder_container_id",
      "cleanup_forwarder_container_id",
      "sandbox_container_id",
      "trusted_network_id",
      "sandbox_network_id",
  ):
    setattr(isolation, attribute, None)
  isolation.cleanup.side_effect = RuntimeError("network still attached")

  with pytest.raises(RuntimeError, match="captured harness resources"):
    harness_lifecycle.stop_harness_containers({
        "harness_type": "openclaw",
        "openclaw_isolation": isolation,
        "openclaw_active_lease": lease,
        "base_port": base_port,
    })

  quarantine_path = docker_cleanup_quarantine.pending_cleanup_path(
      active_directory, 0
  )
  assert lease.released
  assert quarantine_path.is_file()
  assert ports.port_block_cleanup_guard_blocks_slot(0)
  assert base_port not in ports._RESERVED_PORT_BLOCKS
  assert base_port not in ports._RESERVATION_TOKENS

  def absent(arguments, **_kwargs):
    return subprocess.CompletedProcess(
        arguments, 1, "", f"Error: No such object: {arguments[-1]}"
    )

  monkeypatch.setattr(docker_cleanup_quarantine, "run_docker", absent)
  assert (
      docker_cleanup_quarantine.reconcile_cleanup_quarantines(
          str(active_directory), capacity=1
      )
      == set()
  )
  assert not quarantine_path.exists()
  assert not ports.port_block_cleanup_guard_blocks_slot(0)
  ports.release_port_block(base_port)


def test_failed_openclaw_startup_preserves_cause_and_both_reservations(
    monkeypatch,
):
  original = RuntimeError("causal startup failure")
  active = mock.Mock(slot_index=0, waited_seconds=0.0)
  release_port = mock.Mock()
  isolation = mock.Mock()
  isolation.runtime_dir = "/tmp/nonexistent-openclaw-lifecycle-test"
  for attribute, value in {
      "rest_gate_container": "openclaw-gate-failed",
      "ssh_forwarder_container": "openclaw-ssh-failed",
      "cleanup_forwarder_container": "openclaw-cleanup-failed",
      "sandbox_container": "openclaw-sandbox-failed",
      "trusted_network": "multiverse-oc-trusted-failed",
      "sandbox_network": "multiverse-oc-sandbox-failed",
      "agent_file_volume": "multiverse-oc-files-failed",
  }.items():
    setattr(isolation, attribute, value)
  isolation.cleanup.side_effect = OSError("Docker daemon unavailable")

  def fail_start(**kwargs):
    kwargs["startup_state"].update({
        "resource_creation_started": True,
        "agent_container": "openclaw-agent-failed",
        "harness_container": "harness-failed",
        "openclaw_isolation": isolation,
    })
    raise original

  monkeypatch.setattr(
      harness_lifecycle,
      "acquire_openclaw_active_lease",
      lambda **_kwargs: active,
  )
  monkeypatch.setattr(
      harness_lifecycle, "cleanup_orphan_containers", lambda: None
  )
  monkeypatch.setattr(
      harness_lifecycle, "allocate_port_block", lambda _seed: 7100
  )
  monkeypatch.setattr(
      harness_lifecycle, "bind_create_intent_port_block", lambda *_args: None
  )
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release_port)
  monkeypatch.setattr(
      harness_lifecycle, "_start_harness_containers_impl", fail_start
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "_verify_resource_absent",
      mock.Mock(side_effect=OSError("inspection unavailable")),
  )
  retained = harness_lifecycle._RETAINED_OPENCLAW_ACTIVE_LEASES
  before = len(retained)
  try:
    with pytest.raises(RuntimeError) as raised:
      harness_lifecycle.start_harness_containers(
          "/not/read/by-patched-starter",
          "sample",
          "openclaw",
          "gemini_3_5_flash",
      )
    assert raised.value is original
    release_port.assert_not_called()
    active.release.assert_not_called()
    assert retained[before:] == [active]
  finally:
    del retained[before:]


def test_failed_start_releases_active_slot_when_durable_quarantine_is_proven(
    monkeypatch,
):
  original = RuntimeError("ambiguous Docker create")
  active = mock.Mock(slot_index=0, waited_seconds=0.0)
  release_port = mock.Mock()

  def fail_start(**kwargs):
    kwargs["startup_state"].update({
        "resource_creation_started": True,
        "creation_outcome_uncertain": True,
        "openclaw_pending_create_intent_id": "a" * 32,
    })
    raise original

  def cleanup_except_durable_pending(state):
    state["openclaw_cleanup_without_pending_uncertainty_proven"] = True
    return False

  monkeypatch.setattr(
      harness_lifecycle,
      "acquire_openclaw_active_lease",
      lambda **_kwargs: active,
  )
  monkeypatch.setattr(
      harness_lifecycle, "cleanup_orphan_containers", lambda: None
  )
  monkeypatch.setattr(
      harness_lifecycle, "allocate_port_block", lambda _seed: 7100
  )
  monkeypatch.setattr(
      harness_lifecycle, "bind_create_intent_port_block", lambda *_args: None
  )
  monkeypatch.setattr(harness_lifecycle, "release_port_block", release_port)
  monkeypatch.setattr(
      harness_lifecycle, "_start_harness_containers_impl", fail_start
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "_cleanup_failed_openclaw_startup",
      cleanup_except_durable_pending,
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "durable_create_quarantine_is_published",
      mock.Mock(return_value=True),
  )

  with pytest.raises(RuntimeError) as raised:
    harness_lifecycle.start_harness_containers(
        "/not/read/by-patched-starter",
        "sample",
        "openclaw",
        "gemini_3_5_flash",
    )

  assert raised.value is original
  release_port.assert_not_called()
  active.release.assert_called_once_with()


def test_keyboard_interrupt_during_harness_bootstrap_removes_secret_directory(
    tmp_path, monkeypatch
):
  sample = tmp_path / "sample.json"
  sample.write_text(
      '{"user_simulation_metadata":{"query":"Test task."},'
      '"environment_config":{"available_services":[],"initialization":{}}}',
      encoding="utf-8",
  )
  captured = {}
  original_writer = harness_lifecycle._write_harness_runtime_sample

  def capture_runtime_dir(sample_path):
    runtime_dir, runtime_path = original_writer(sample_path)
    captured["runtime_dir"] = runtime_dir
    return runtime_dir, runtime_path

  monkeypatch.setattr(
      harness_lifecycle, "_write_harness_runtime_sample", capture_runtime_dir
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "run_docker",
      mock.Mock(side_effect=KeyboardInterrupt("operator interrupt")),
  )

  with pytest.raises(KeyboardInterrupt, match="operator interrupt"):
    harness_lifecycle._start_harness_containers_impl(
        sample_file_path=str(sample),
        sample_id="sample",
        harness_type="opencode",
        harness_model="gemini_3_5_flash",
        base_port=7100,
    )

  runtime_dir = Path(captured["runtime_dir"])
  assert runtime_dir.parent == harness_lifecycle.managed_workspace_root()
  assert runtime_dir.name.startswith("multiverse-runtime-sample-")
  assert not os.path.lexists(captured["runtime_dir"])


def test_unproven_runtime_bootstrap_cleanup_fails_openclaw_cleanup_proof(
    monkeypatch,
):
  monkeypatch.setattr(
      harness_lifecycle,
      "_remove_harness_runtime_bootstrap",
      mock.Mock(return_value=False),
  )

  assert not harness_lifecycle._cleanup_failed_openclaw_startup({
      "runtime_sample_dir": "/tmp/multiverse-runtime-sample-unproven",
      "resource_creation_started": False,
  })


def test_failed_openclaw_startup_removes_and_proves_captured_workspace(
    monkeypatch,
):
  workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
  Path(workspace, "config").mkdir()
  isolation = mock.Mock(runtime_dir="/tmp/nonexistent-openclaw-runtime")
  isolation.creation_outcome_uncertain = False
  for attribute in (
      "rest_gate_container",
      "ssh_forwarder_container",
      "cleanup_forwarder_container",
      "sandbox_container",
      "trusted_network",
      "sandbox_network",
      "agent_file_volume",
  ):
    setattr(isolation, attribute, "")
  monkeypatch.setattr(
      harness_lifecycle, "_normalize_openclaw_workspace_ownership", mock.Mock()
  )

  assert harness_lifecycle._cleanup_failed_openclaw_startup({
      "resource_creation_started": True,
      "openclaw_isolation": isolation,
      "openclaw_workspace": workspace,
      "openclaw_workspace_image_id": "sha256:" + "a" * 64,
  })
  assert not os.path.lexists(workspace)


def test_unproven_openclaw_workspace_cleanup_retains_admission(
    monkeypatch,
):
  workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
  isolation = mock.Mock(runtime_dir="/tmp/nonexistent-openclaw-runtime")
  isolation.creation_outcome_uncertain = False
  for attribute in (
      "rest_gate_container",
      "ssh_forwarder_container",
      "cleanup_forwarder_container",
      "sandbox_container",
      "trusted_network",
      "sandbox_network",
      "agent_file_volume",
  ):
    setattr(isolation, attribute, "")
  monkeypatch.setattr(
      harness_lifecycle,
      "_normalize_openclaw_workspace_ownership",
      mock.Mock(side_effect=PermissionError("uid-1000 private tree")),
  )
  try:
    assert not harness_lifecycle._cleanup_failed_openclaw_startup({
        "resource_creation_started": True,
        "openclaw_isolation": isolation,
        "openclaw_workspace": workspace,
        "openclaw_workspace_image_id": "sha256:" + "a" * 64,
    })
    assert os.path.lexists(workspace)
  finally:
    shutil.rmtree(workspace)


def test_delayed_docker_create_uncertainty_retains_openclaw_admission():
  isolation = mock.Mock(runtime_dir="/tmp/nonexistent-openclaw-runtime")
  isolation.creation_outcome_uncertain = False
  for attribute in (
      "rest_gate_container",
      "ssh_forwarder_container",
      "cleanup_forwarder_container",
      "sandbox_container",
      "trusted_network",
      "sandbox_network",
      "agent_file_volume",
  ):
    setattr(isolation, attribute, "")

  assert not harness_lifecycle._cleanup_failed_openclaw_startup({
      "resource_creation_started": True,
      "openclaw_isolation": isolation,
      "creation_outcome_uncertain": True,
  })


def _openclaw_isolation_without_resources():
  isolation = mock.Mock(runtime_dir="/tmp/nonexistent-openclaw-runtime")
  isolation.creation_outcome_uncertain = False
  for attribute in (
      "rest_gate_container",
      "ssh_forwarder_container",
      "cleanup_forwarder_container",
      "sandbox_container",
      "trusted_network",
      "sandbox_network",
      "agent_file_volume",
  ):
    setattr(isolation, attribute, "")
  return isolation


@pytest.mark.parametrize("label_reads_before_removal", [0, 1, 2, 3])
def test_container_removed_between_owner_label_reads_counts_as_cleaned(
    monkeypatch, label_reads_before_removal
):
  """A gateway that Docker removes during the ownership check is cleaned.

  The first inspection finds the container, and each owner label that is read
  while it exists names this runner. Docker then removes the container, so
  the next label reads as empty and ownership is not shown. The cleanup
  inspects the container once more, finds it absent, and proves the cleanup
  without a removal.
  """
  gateway = "openclaw-gateway-removed-during-check"
  owner_labels = {
      harness_lifecycle.MULTIVERSE_RUN_LABEL: (
          harness_lifecycle.MULTIVERSE_RUN_PID
      ),
      harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION_LABEL: (
          harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION
      ),
      harness_lifecycle.MULTIVERSE_RUN_STARTTIME_LABEL: (
          harness_lifecycle.MULTIVERSE_RUN_STARTTIME
      ),
      harness_lifecycle.MULTIVERSE_RUN_NONCE_LABEL: (
          harness_lifecycle.MULTIVERSE_RUN_NONCE
      ),
  }
  docker_calls = []

  def run_docker(arguments, **_kwargs):
    arguments = list(arguments)
    docker_calls.append(arguments)
    absent = subprocess.CompletedProcess(
        arguments, 1, "", f"Error: No such object: {gateway}"
    )
    if arguments == ["inspect", gateway]:
      if docker_calls.count(arguments) == 1:
        return subprocess.CompletedProcess(arguments, 0, "[{}]", "")
      return absent
    if arguments[:2] == ["inspect", "--format"]:
      label_reads = sum(
          call[:2] == ["inspect", "--format"] for call in docker_calls
      )
      if label_reads > label_reads_before_removal:
        return absent
      for name, value in owner_labels.items():
        if f'"{name}"' in arguments[2]:
          return subprocess.CompletedProcess(arguments, 0, value + "\n", "")
    raise AssertionError(f"unexpected Docker call: {arguments}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", run_docker)

  assert harness_lifecycle._cleanup_failed_openclaw_startup({
      "resource_creation_started": True,
      "agent_container": gateway,
      "openclaw_isolation": _openclaw_isolation_without_resources(),
  })
  # One inspection, the label reads up to the first empty one, and one more
  # inspection: the cleanup issues no removal.
  assert [call[:2] for call in docker_calls] == [
      ["inspect", gateway],
      *([["inspect", "--format"]] * (label_reads_before_removal + 1)),
      ["inspect", gateway],
  ]


def test_unowned_present_container_keeps_openclaw_cleanup_unproven(
    monkeypatch,
):
  """A container that stays present without owner labels is not removed."""
  gateway = "openclaw-gateway-of-another-owner"
  docker_calls = []

  def run_docker(arguments, **_kwargs):
    arguments = list(arguments)
    docker_calls.append(arguments)
    if arguments == ["inspect", gateway]:
      return subprocess.CompletedProcess(arguments, 0, "[{}]", "")
    if arguments[:2] == ["inspect", "--format"]:
      return subprocess.CompletedProcess(arguments, 0, "<no value>\n", "")
    raise AssertionError(f"unexpected Docker call: {arguments}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", run_docker)

  assert not harness_lifecycle._cleanup_failed_openclaw_startup({
      "resource_creation_started": True,
      "agent_container": gateway,
      "openclaw_isolation": _openclaw_isolation_without_resources(),
  })
  assert not any(call[0] == "rm" for call in docker_calls)


def test_port_release_failure_does_not_mask_startup_or_skip_active_release(
    monkeypatch,
):
  original = LookupError("causal startup failure")
  active = mock.Mock(slot_index=0, waited_seconds=0.0)

  monkeypatch.setattr(
      harness_lifecycle,
      "acquire_openclaw_active_lease",
      lambda **_kwargs: active,
  )
  monkeypatch.setattr(
      harness_lifecycle, "cleanup_orphan_containers", lambda: None
  )
  monkeypatch.setattr(
      harness_lifecycle, "allocate_port_block", lambda _seed: 7100
  )
  monkeypatch.setattr(
      harness_lifecycle, "bind_create_intent_port_block", lambda *_args: None
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "release_port_block",
      mock.Mock(side_effect=OSError("reservation unlink failed")),
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "_start_harness_containers_impl",
      mock.Mock(side_effect=original),
  )

  with pytest.raises(LookupError) as raised:
    harness_lifecycle.start_harness_containers(
        "/not/read/by-patched-starter",
        "sample",
        "openclaw",
        "gemini_3_5_flash",
    )
  assert raised.value is original
  active.release.assert_called_once_with()


def test_versioned_owner_detects_zombie_and_recycled_pid(monkeypatch):
  labels = {
      harness_lifecycle.MULTIVERSE_RUN_LABEL: "123",
      harness_lifecycle.MULTIVERSE_RUN_OWNER_VERSION_LABEL: "1",
      harness_lifecycle.MULTIVERSE_RUN_STARTTIME_LABEL: "456",
      harness_lifecycle.MULTIVERSE_RUN_NONCE_LABEL: "a" * 32,
  }
  monkeypatch.setattr(
      harness_lifecycle,
      "_resource_label",
      lambda _kind, _target, name: labels.get(name, ""),
  )

  monkeypatch.setattr(
      harness_lifecycle, "_proc_process_identity", lambda _pid: ("Z", "456")
  )
  assert harness_lifecycle._dead_resource_owner("container", "owned")

  monkeypatch.setattr(
      harness_lifecycle, "_proc_process_identity", lambda _pid: ("S", "999")
  )
  assert harness_lifecycle._dead_resource_owner("container", "owned")

  monkeypatch.setattr(
      harness_lifecycle, "_proc_process_identity", lambda _pid: ("S", "456")
  )
  assert not harness_lifecycle._dead_resource_owner("container", "owned")


def test_orphan_cleanup_serializes_inside_public_function(monkeypatch):
  events = []

  class Admission:

    def __enter__(self):
      events.append("entered")

    def __exit__(self, *_args):
      events.append("exited")

  monkeypatch.setattr(
      harness_lifecycle,
      "openclaw_reconciliation_admission",
      lambda: Admission(),
  )
  monkeypatch.setattr(
      harness_lifecycle,
      "_cleanup_orphan_containers_locked",
      lambda: events.append("cleaned"),
  )

  harness_lifecycle.cleanup_orphan_containers()

  assert events == ["entered", "cleaned", "exited"]


def test_orphan_cleanup_unavailable_self_proc_preserves_all_resources(
    monkeypatch,
):
  cleanup = mock.Mock()
  monkeypatch.setattr(
      harness_lifecycle, "_proc_process_identity", lambda _pid: None
  )
  monkeypatch.setattr(
      harness_lifecycle, "_cleanup_orphan_containers_locked", cleanup
  )

  with pytest.raises(TransientInfrastructureError) as raised:
    harness_lifecycle.cleanup_orphan_containers()

  assert raised.value.error_kind == "runner_process_identity_unavailable"
  cleanup.assert_not_called()


def test_concurrent_orphan_removal_that_is_already_absent_is_idempotent(
    monkeypatch,
):
  removed = []
  monkeypatch.setattr(
      harness_lifecycle,
      "protected_pending_create_resources",
      lambda _directory: frozenset(),
  )

  def fake_run_docker(argv, **_kwargs):
    if argv[:2] == ["ps", "-a"]:
      return SimpleNamespace(returncode=0, stdout="openclaw-dead\n", stderr="")
    if argv[0] == "inspect" and "--format" in argv:
      label_name = argv[argv.index("--format") + 1]
      value = (
          "999999999"
          if harness_lifecycle.MULTIVERSE_RUN_LABEL in label_name
          else ""
      )
      return SimpleNamespace(returncode=0, stdout=value, stderr="")
    if argv[:2] == ["rm", "-f"]:
      removed.append(argv[-1])
      return SimpleNamespace(
          returncode=1,
          stdout="",
          stderr="Error: No such container: openclaw-dead",
      )
    if argv[0] == "inspect":
      return SimpleNamespace(
          returncode=1,
          stdout="",
          stderr="Error: No such object: openclaw-dead",
      )
    if argv[:2] in (["network", "ls"], ["volume", "ls"]):
      return SimpleNamespace(returncode=0, stdout="", stderr="")
    raise AssertionError(f"unexpected docker argv: {argv}")

  monkeypatch.setattr(harness_lifecycle, "run_docker", fake_run_docker)

  harness_lifecycle.cleanup_orphan_containers()

  assert removed == ["openclaw-dead"]


def _inference_only_result_bytes() -> bytes:
  """A completed rollout that reached the assertion boundary but was never
  scored — exactly the artifact a scoring failure leaves in staging."""
  return runner.json.dumps({
      "sample_id": "sample",
      "model_name": "model",
      "termination_reason": "completed",
      "final_assertion_verdict": True,
      "trajectory": [{"type": "ai", "data": {"content": "done"}}],
  }).encode("utf-8")


def _scoring_failed_task(tmp_path, result_bytes):
  from multiverse.results.scoring_failure import format_scoring_failure_marker
  from multiverse.results.scoring_failure import ScoringFailure

  task = _task(tmp_path, result_bytes)
  # The host stamps a scoring identity only after scoring succeeds; strip the
  # fixture's convenience stamp so the artifact matches the real shape.
  stage_result = Path(task["publication"].stage_result_path)
  payload = runner.json.loads(stage_result.read_bytes())
  payload.pop(SCORING_IDENTITY_FIELD, None)
  stage_result.write_bytes(runner.json.dumps(payload).encode("utf-8"))
  task["worker_status"] = "error"
  task["error_message"] = format_scoring_failure_marker(
      ScoringFailure(error_kind="verdict_unparseable"),
      "Scoring unresolved: rater returned analysis prose with no verdict",
  )
  return task


def test_finalize_scoring_failed_rollout_publishes_inference_only(
    tmp_path, monkeypatch
):
  """An attested rollout with failed scoring remains published_inference_only.
  A subsequent run re-scores that artifact rather than repeating inference."""
  from multiverse.results.state import classify_result_state

  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _scoring_failed_task(tmp_path, _inference_only_result_bytes())

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 1, "failed": 0}
  assert task["publication_status"] == "published_inference_only"
  final_path = Path(task["publication"].final_result_path)
  assert final_path.exists()
  assert not Path(task["publication"].stage_dir).exists()
  published = runner.json.loads(final_path.read_bytes())
  assert classify_result_state(published) == "inputs_only"
  assert SCORING_IDENTITY_FIELD not in published
  outcome = scheduled_case_outcome(task)
  assert outcome["category"] == "unresolved"
  assert outcome["reason"] == "scoring_failed"
  assert outcome["scoring_failure"] == {
      "scoring_status": "failed",
      "error_kind": "verdict_unparseable",
  }


def test_failed_vote_extension_keeps_the_previous_score_for_resume(
    tmp_path, monkeypatch
):
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _scoring_failed_task(tmp_path, _inference_only_result_bytes())
  task["reuse_verifier_votes"] = True
  task["do_inference"] = False

  counts = runner._finalize_staged_tasks([task], final_log_dir=str(tmp_path))

  assert counts == {"published": 0, "failed": 1}
  assert not Path(task["publication"].final_result_path).exists()
  assert scheduled_case_outcome(task)["reason"] == "scoring_failed"


@pytest.mark.parametrize(
    "marker_only", [False, True], ids=["scored", "scored_at_only"]
)
def test_finalize_scoring_failed_marker_cannot_publish_scored_outputs(
    tmp_path, monkeypatch, marker_only
):
  """The marker never launders an artifact that already carries verifier
  outputs: that is not the un-scored inference shape, so it stays
  worker_failed and is deleted like any other partial result."""
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  result = _scored_result_bytes()
  if marker_only:
    record = runner.json.loads(_inference_only_result_bytes())
    record["scored_at"] = "2026-07-01T00:00:00Z"
    result = runner.json.dumps(record).encode()
  task = _scoring_failed_task(tmp_path, result)

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "not_attempted"
  assert not Path(task["publication"].final_result_path).exists()
  assert scheduled_case_outcome(task)["reason"] == "worker_failed"


def _unscored_result_from_real_scoring_failure() -> bytes:
  """Run the real all-or-nothing voting loop against a rater that fails and
  return the exact payload it leaves behind: the completed rollout plus the
  ``verifier_dimension_status`` plan that ``mark_unresolved`` persists."""
  from unittest.mock import patch

  from multiverse.verification.scoring import _run_verifiers_voting_inplace

  eval_data = {
      "sample_id": "sample",
      "model_name": "model",
      "query": "hello",
      "termination_reason": "completed",
      "final_assertion_verdict": True,
      "trajectory": [{"type": "ai", "data": {"content": "done"}}],
      "developer_instructions": [{
          "instruction": "Do X",
          "rubrics": [{"rubric": "X is done", "applicable": True}],
      }],
  }

  def failing_pass(pass_data, *_args, failure_details=None, **_kwargs):
    failure_details.update({"error_kind": "provider_timeout"})
    return False

  with patch(
      "multiverse.verification.scoring._run_verifiers_inplace",
      side_effect=failing_pass,
  ):
    assert _run_verifiers_voting_inplace(eval_data, "model") is False
  # The scorer's own footprint: exactly one scoring-owned field, all error/N/A.
  assert eval_data["verifier_dimension_status"] == {
      "dblevel": "error",
      "final_response": "not_applicable",
      "instruction": "error",
  }
  assert [k for k in eval_data if k.startswith("verifier_")] == [
      "verifier_dimension_status"
  ]
  return runner.json.dumps(eval_data).encode("utf-8")


def test_finalize_publishes_inference_only_after_real_scoring_failure(
    tmp_path, monkeypatch
):
  """Inference-only publication accepts unresolved verifier_dimension_status.
  The scorer retains this status in payloads when scoring fails."""
  from multiverse.results.state import classify_result_state

  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  task = _scoring_failed_task(
      tmp_path, _unscored_result_from_real_scoring_failure()
  )

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 1, "failed": 0}
  assert task["publication_status"] == "published_inference_only"
  published = runner.json.loads(
      Path(task["publication"].final_result_path).read_bytes()
  )
  assert published["verifier_dimension_status"] == {
      "dblevel": "error",
      "final_response": "not_applicable",
      "instruction": "error",
  }
  assert classify_result_state(published) == "inputs_only"
  assert SCORING_IDENTITY_FIELD not in published
  assert scheduled_case_outcome(task)["reason"] == "scoring_failed"


@pytest.mark.parametrize(
    "status",
    [
        {
            "dblevel": "scored",
            "final_response": "not_applicable",
            "instruction": "error",
        },
        {"dblevel": "error", "instruction": "error"},
        {
            "dblevel": "error",
            "final_response": "not_applicable",
            "instruction": "bogus",
        },
        "error",
    ],
    ids=[
        "scored_dimension",
        "missing_dimension",
        "unknown_state",
        "not_mapping",
    ],
)
def test_finalize_scoring_failed_marker_rejects_non_unresolved_status(
    tmp_path, monkeypatch, status
):
  """Only the exact unresolved plan is admitted; a ``scored`` entry or any
  malformed status is not the un-scored shape and stays worker_failed."""
  monkeypatch.setattr(multiverse_config, "OUTPUT_DIR", tmp_path / "output")
  payload = runner.json.loads(_inference_only_result_bytes())
  payload["verifier_dimension_status"] = status
  task = _scoring_failed_task(
      tmp_path, runner.json.dumps(payload).encode("utf-8")
  )

  counts = runner._finalize_staged_tasks(
      [task],
      final_log_dir=str(tmp_path / "logs"),
  )

  assert counts == {"published": 0, "failed": 1}
  assert task["publication_status"] == "not_attempted"
  assert not Path(task["publication"].final_result_path).exists()
