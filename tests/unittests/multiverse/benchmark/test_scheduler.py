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

"""Tests for multiverse.benchmark.scheduler."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from queue import Queue
import shutil
from unittest import mock

import pytest

from multiverse.benchmark import worker as task_worker
from multiverse.benchmark.run_plan import RunPlan
from multiverse.benchmark.scheduler import build_schedule
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.paths import result_filename
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION

_INFERENCE_IDENTITY = {
    "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
    "test_identity": "current",
}
_SCORING_IDENTITY = {
    "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
    "test_score_identity": "current",
    "verifier_model": "verifier",
    "scoring_semantics": {
        "schema_version": SCORING_SEMANTICS_VERSION,
        "number_of_verifier_votes": 3,
    },
}


def _current_inference_identity(sample_file: str) -> dict:
  inference_digest, _ = sample_input_digests(sample_file)
  return {
      **_INFERENCE_IDENTITY,
      "sample_inference_sha256": inference_digest,
  }


def _current_scoring_identity(sample_file: str) -> dict:
  _, scoring_digest = sample_input_digests(sample_file)
  return {
      **_SCORING_IDENTITY,
      "sample_scoring_sha256": scoring_digest,
  }


def _plan() -> RunPlan:
  return RunPlan(
      eval_name="eval",
      input_path="dataset.parquet",
      sample_selector=None,
      agent="end_user_harness_agent",
      harness="opencode",
      action_models=("action",),
      user_simulator_model="framework",
      verifier_model="verifier",
      image_name="image",
      tool_version="v1.0.0",
  )


def _sample(tmp_path: Path, sample_id: str = "00012_case") -> str:
  path = tmp_path / "sample.json"
  path.write_text(json.dumps({"sample_id": sample_id}), encoding="utf-8")
  return str(path)


def _scored_payload(sample_id: str, model_name: str = "action-name") -> dict:
  return {
      "sample_id": sample_id,
      "model_name": model_name,
      "trajectory": [{"type": "ai"}],
      "final_assertion_verdict": True,
      "scored_at": "2026-07-27T00:00:00Z",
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
      "multiverse_scoring_identity": _SCORING_IDENTITY,
  }


def _state_fetch_skip(
    sample_file: str,
    *,
    http_status=None,
    failure_scope="final.gridwell_drive",
    failure_subtype="readtimeout",
) -> dict:
  return {
      "sample_id": "00012_case",
      "model_name": "action-name",
      "skipped": True,
      "skip_kind": "transient_infra",
      "failure_disposition": {
          "disposition": "transient_infra",
          "error_kind": "state_fetch_transport",
          "provider": None,
          "http_status": http_status,
          "phase": "state_fetch",
          "failure_scope": failure_scope,
          "failure_subtype": failure_subtype,
          "provider_reason": None,
      },
      INFERENCE_IDENTITY_FIELD: _current_inference_identity(sample_file),
  }


def _build(tmp_path: Path, *, sample_files=None, **overrides):
  stage_root = tmp_path / "stage"
  stage_root.mkdir()
  options = {
      "resolved_model_names": {"action": "action-name"},
      "results_dir": str(tmp_path / "results"),
      "stage_run_root": str(stage_root),
      "run_timestamp": "20260728_010203",
      "force": False,
      "force_score": False,
      "limit": None,
      "inference_identities": {"action": _INFERENCE_IDENTITY},
      "scoring_identities": {"action": _SCORING_IDENTITY},
      "resume_source_validator": lambda _path, _model, _sample: (
          True,
          "",
          _INFERENCE_IDENTITY,
      ),
      "output": mock.Mock(),
  }
  options.update(overrides)
  with mock.patch(
      "multiverse.benchmark.scheduler.get_provider_for_model_ref",
      return_value="provider",
  ):
    return build_schedule(
        sample_files or [_sample(tmp_path)], _plan(), **options
    )


def test_resume_scans_the_folder_of_the_run_once(tmp_path):
  samples = []
  for index in range(12):
    directory = tmp_path / str(index)
    directory.mkdir()
    samples.append(_sample(directory, f"{index:05d}_case"))
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  with mock.patch("os.listdir", wraps=os.listdir) as listdir:
    schedule = _build(tmp_path, sample_files=samples)

  assert len(schedule.tasks) == len(samples)
  assert listdir.call_args_list == [mock.call(str(result_dir))]


def test_missing_result_schedules_inference_and_exact_private_public_paths(
    tmp_path,
):
  schedule = _build(tmp_path)

  assert schedule.skipped_count == 0
  assert len(schedule.tasks) == len(schedule.cases) == 1
  assert schedule.selected_cases == (
      {
          "sample_file": schedule.tasks[0].sample_file,
          "sample_id": "00012_case",
          "action_model": "action",
          "model_dir": "action-name",
          "harness": "opencode",
          "agent": "end_user_harness_agent",
          "state_at_start": "retry_required",
          "scheduled": True,
          "do_inference": True,
          "do_score": True,
          "result_path_at_start": None,
          "source_input_identity_attested": False,
          "source_semantic_input_attested": False,
          "source_scoring_input_attested": False,
          "source_scoring_identity_rejection": None,
          "selection_ordinal": 1,
      },
  )
  task = schedule.tasks[0]
  case = schedule.cases[0]
  assert task.sample_index == 12
  assert task.sample_id == "00012_case"
  assert task.selection_ordinal == 1
  assert task.do_inference is True
  assert task.inference_identity == _current_inference_identity(
      task.sample_file
  )
  assert task.scoring_identity == _current_scoring_identity(task.sample_file)
  assert case["do_inference"] is True
  assert task.source_result_path is None
  assert case["publication"] is task.publication
  assert task.publication.stage_result_path.endswith(
      "/results/eval/00012_case.20260728_010203.json"
  )
  assert task.publication.final_result_path.endswith(
      "/results/eval/00012_case.20260728_010203.json"
  )


def test_identical_state_fetch_failure_across_passes_stops_requeueing(
    tmp_path,
):
  sample_file = _sample(tmp_path)
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  payload = _state_fetch_skip(sample_file)
  for timestamp in ("20260727_000000", "20260728_000000"):
    (result_dir / result_filename("00012_case", timestamp)).write_text(
        json.dumps(payload), encoding="utf-8"
    )

  schedule = _build(tmp_path)

  assert schedule.tasks == ()
  assert schedule.skipped_count == 1
  assert schedule.selected_cases[0]["state_at_start"] == "skipped"


def test_state_fetch_failure_is_retried_until_a_second_matching_pass(
    tmp_path,
):
  sample_file = _sample(tmp_path)
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  payload = _state_fetch_skip(sample_file)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(payload), encoding="utf-8"
  )

  schedule = _build(tmp_path)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True


@pytest.mark.parametrize(
    "changed_evidence", ["status", "identity", "scope", "subtype"]
)
def test_state_fetch_failures_only_stabilize_for_matching_current_evidence(
    tmp_path, changed_evidence
):
  sample_file = _sample(tmp_path)
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  older = _state_fetch_skip(sample_file)
  newer = _state_fetch_skip(sample_file)
  if changed_evidence == "status":
    older["failure_disposition"]["http_status"] = 503
  elif changed_evidence == "identity":
    older[INFERENCE_IDENTITY_FIELD] = {
        **older[INFERENCE_IDENTITY_FIELD],
        "test_identity": "prior-runtime",
    }
  elif changed_evidence == "scope":
    older["failure_disposition"]["failure_scope"] = "initial.contacts"
  else:
    older["failure_disposition"]["failure_subtype"] = "connectionerror"
  for timestamp, payload in (
      ("20260727_000000", older),
      ("20260728_000000", newer),
  ):
    (result_dir / result_filename("00012_case", timestamp)).write_text(
        json.dumps(payload), encoding="utf-8"
    )

  schedule = _build(tmp_path)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True


def test_case_record_carries_the_task_canary_and_the_worker_task_does_not(
    tmp_path,
):
  marked = tmp_path / "marked.json"
  marked.write_text(
      json.dumps({
          "sample_id": "00012_case",
          "contamination_canary": "MULTIVERSE-CANARY-test-only",
      }),
      encoding="utf-8",
  )

  schedule = _build(tmp_path, sample_files=[str(marked)])

  assert schedule.cases[0]["contamination_canary"] == (
      "MULTIVERSE-CANARY-test-only"
  )
  assert "MULTIVERSE-CANARY-test-only" not in repr(schedule.tasks[0])
  assert "contamination_canary" not in schedule.selected_cases[0]


def test_case_record_of_a_task_without_canary_has_no_canary_field(tmp_path):
  schedule = _build(tmp_path)

  assert "contamination_canary" not in schedule.cases[0]


def test_scheduled_identity_binds_task_without_api_archive_digest(tmp_path):
  schedule = _build(tmp_path)

  assert schedule.tasks[0].inference_identity == _current_inference_identity(
      schedule.tasks[0].sample_file
  )


def test_completed_result_is_not_scheduled(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  payload = _scored_payload("00012_case")
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(payload),
      encoding="utf-8",
  )

  schedule = _build(tmp_path)

  assert schedule.tasks == ()
  assert schedule.cases == ()
  assert schedule.skipped_count == 1
  assert schedule.selected_cases[0]["state_at_start"] == "scored"
  assert schedule.selected_cases[0]["scheduled"] is False
  assert schedule.selected_cases[0]["selection_ordinal"] == 1
  assert schedule.selected_cases[0]["result_path_at_start"].endswith(
      "00012_case.20260727_000000.json"
  )


def test_current_score_identity_is_skipped_and_attested(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(_scored_payload("00012_case")),
      encoding="utf-8",
  )

  schedule = _build(
      tmp_path,
      semantic_source_validator=lambda _path, _sample: True,
      scoring_source_validator=lambda _path, _model, _sample: (
          True,
          "",
          True,
      ),
  )

  assert schedule.tasks == ()
  assert schedule.selected_cases[0]["source_semantic_input_attested"]
  assert schedule.selected_cases[0]["source_scoring_input_attested"]


def test_changed_scoring_inputs_rescore_without_repeating_inference(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  source = result_dir / result_filename("00012_case", "20260727_000000")
  source.write_text(json.dumps(_scored_payload("00012_case")), encoding="utf-8")
  source_identity = _current_inference_identity(_sample(tmp_path))

  schedule = _build(
      tmp_path,
      resume_source_validator=lambda _path, _model, _sample: (
          True,
          "",
          source_identity,
      ),
      semantic_source_validator=lambda _path, _sample: True,
      scoring_source_validator=lambda _path, _model, _sample: (
          False,
          "scoring identity differs in sample_scoring_sha256",
          True,
      ),
  )

  assert len(schedule.tasks) == 1
  task = schedule.tasks[0]
  assert task.do_inference is False
  assert task.source_result_path == str(source)
  assert task.inference_identity == source_identity
  assert task.scoring_identity == _current_scoring_identity(task.sample_file)
  assert schedule.selected_cases[0]["state_at_start"] == "inputs_only"
  assert not schedule.selected_cases[0]["source_scoring_input_attested"]


@pytest.mark.parametrize(
    "change,restore",
    [
        ("none", True),
        ("raw parent changed", False),
        ("different trajectory", False),
        ("different initial database", False),
        ("different vote one", False),
        ("no lineage", False),
    ],
)
def test_resume_restores_only_the_exact_three_vote_parent(
    tmp_path, change, restore
):
  sample = _sample(tmp_path)
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  parent_file = result_dir / result_filename("00012_case", "20260725_000000")
  latest_file = result_dir / result_filename("00012_case", "20260727_000000")
  parent = _scored_payload("00012_case")
  parent[INFERENCE_IDENTITY_FIELD] = _current_inference_identity(sample)
  parent["multiverse_scoring_identity"] = _current_scoring_identity(sample)
  parent_file.write_text(json.dumps(parent))
  latest = json.loads(parent_file.read_text())
  latest["multiverse_scoring_identity"]["scoring_semantics"][
      "number_of_verifier_votes"
  ] = 1
  latest["verifier_votes"] = latest["verifier_votes"][:1]
  latest["verifier_vote_source_sha256"] = hashlib.sha256(
      parent_file.read_bytes()
  ).hexdigest()
  if change == "raw parent changed":
    parent_file.write_text(json.dumps(parent, indent=2))
  elif change == "different trajectory":
    latest["trajectory"][0]["data"] = "another attempt"
  elif change == "different initial database":
    latest["initial_db_state"] = {"accounts": []}
  elif change == "different vote one":
    text = "Separate scoring attempt. Evaluation: CORRECT_CHANGES"
    latest["verifier_votes"][0]["dblevel"]["output_text"] = text
    latest["verifier_dblevel_output_text"] = text
  elif change == "no lineage":
    latest.pop("verifier_vote_source_sha256")
  latest_file.write_text(json.dumps(latest))
  schedule = _build(
      tmp_path,
      sample_files=[sample],
      resume_source_validator=lambda *_: (
          True,
          "",
          _current_inference_identity(sample),
      ),
      scoring_source_validator=lambda *_: (False, "vote count changed", True),
  )
  (task,) = schedule.tasks
  assert task.reuse_verifier_votes
  expected_file = parent_file if restore else latest_file
  assert task.source_result_path == str(expected_file)
  assert (
      task.source_result_sha256 == hashlib.sha256(
          expected_file.read_bytes()
      ).hexdigest()
  )
  assert schedule.cases[0]["reuse_verifier_votes"]


@pytest.mark.parametrize(
    "defect",
    [
        "incomplete votes",
        "stale task",
        "stale scoring schema",
        "different verifier settings",
    ],
)
def test_changed_count_does_not_reuse_stale_or_invalid_votes(tmp_path, defect):
  sample = _sample(tmp_path)
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  source = _scored_payload("00012_case")
  source[INFERENCE_IDENTITY_FIELD] = _current_inference_identity(sample)
  identity = _current_scoring_identity(sample)
  identity["scoring_semantics"] = {
      **identity["scoring_semantics"],
      "number_of_verifier_votes": 1,
  }
  source["multiverse_scoring_identity"] = identity
  source["verifier_votes"] = source["verifier_votes"][:1]
  if defect == "incomplete votes":
    source["verifier_votes"][0]["dblevel"].pop("output_text")
  elif defect == "stale task":
    identity["sample_scoring_sha256"] = "0" * 64
  elif defect == "stale scoring schema":
    identity["scoring_semantics"]["schema_version"] -= 1
  elif defect == "different verifier settings":
    identity["verifier_model_behavior"] = {"temperature": 0.9}
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(source)
  )
  schedule = _build(
      tmp_path,
      sample_files=[sample],
      resume_source_validator=lambda *_: (
          True,
          "",
          _current_inference_identity(sample),
      ),
      scoring_source_validator=lambda *_: (False, "incompatible score", True),
  )
  (task,) = schedule.tasks
  assert not task.do_inference
  assert not task.reuse_verifier_votes
  assert task.source_result_sha256 is None


def test_score_without_identity_is_rescored_without_new_inference(
    tmp_path,
):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps({
          "sample_id": "00012_case",
          "model_name": "action-name",
          "trajectory": [{"type": "ai"}],
          "scored_at": "2026-07-27T00:00:00Z",
          "verifier_dblevel_output_text": "PASS",
          "verifier_dblevel_verdict": True,
      }),
      encoding="utf-8",
  )

  schedule = _build(
      tmp_path,
      semantic_source_validator=lambda _path, _sample: True,
      scoring_source_validator=lambda _path, _model, _sample: (
          False,
          "result has no host-stamped scoring identity",
          False,
      ),
  )

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is False
  assert schedule.tasks[0].source_result_path is not None
  assert not schedule.selected_cases[0]["source_scoring_input_attested"]
  assert schedule.selected_cases[0]["source_scoring_identity_rejection"] == (
      "result has no host-stamped scoring identity"
  )


def test_vllm_profiles_cannot_resume_each_others_results(tmp_path):
  model = "vllm/CaseSensitive-Model"
  local_name = "vllm_local_CaseSensitive-Model__aaaaaaaaaaaa"
  hosted_name = "vllm_hosted_CaseSensitive-Model__bbbbbbbbbbbb"
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(_scored_payload("00012_case", model_name=local_name)),
      encoding="utf-8",
  )
  plan = RunPlan(
      eval_name="eval",
      input_path="dataset.parquet",
      sample_selector=None,
      agent="bare_harness_agent",
      harness=None,
      action_models=(model,),
      user_simulator_model="framework",
      verifier_model="verifier",
      image_name="image",
      tool_version="v1.0.0",
      vllm_profile="hosted",
  )
  stage_root = tmp_path / "stage"
  stage_root.mkdir()

  with mock.patch(
      "multiverse.benchmark.scheduler.get_provider_for_model_ref",
      return_value="vllm",
  ):
    schedule = build_schedule(
        [_sample(tmp_path)],
        plan,
        resolved_model_names={model: hosted_name},
        results_dir=str(tmp_path / "results"),
        stage_run_root=str(stage_root),
        run_timestamp="20260728_010203",
        force=False,
        force_score=False,
        limit=None,
        inference_identities={model: _INFERENCE_IDENTITY},
        resume_source_validator=lambda _path, _model, _sample: (
            True,
            "",
            _INFERENCE_IDENTITY,
        ),
        output=mock.Mock(),
    )

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert schedule.tasks[0].source_result_path is None
  assert schedule.selected_cases[0]["model_dir"] == hosted_name


def test_resumed_task_keeps_ordinal_from_complete_declared_selection(tmp_path):
  sample_files = []
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  for ordinal in range(1, 6):
    sample_id = f"{ordinal:05d}_case"
    sample_path = tmp_path / f"sample-{ordinal}.json"
    sample_path.write_text(
        json.dumps({"sample_id": sample_id}), encoding="utf-8"
    )
    sample_files.append(str(sample_path))
    if ordinal < 5:
      (result_dir / result_filename(sample_id, "20260727_000000")).write_text(
          json.dumps(_scored_payload(sample_id)),
          encoding="utf-8",
      )
  stage_root = tmp_path / "stage"
  stage_root.mkdir()

  with mock.patch(
      "multiverse.benchmark.scheduler.get_provider_for_model_ref",
      return_value="provider",
  ):
    schedule = build_schedule(
        sample_files,
        _plan(),
        resolved_model_names={"action": "action-name"},
        results_dir=str(tmp_path / "results"),
        stage_run_root=str(stage_root),
        run_timestamp="20260728_010203",
        force=False,
        force_score=False,
        limit=None,
        inference_identities={"action": _INFERENCE_IDENTITY},
        resume_source_validator=lambda _path, _model, _sample: (
            True,
            "",
            _INFERENCE_IDENTITY,
        ),
        output=mock.Mock(),
    )

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].sample_id == "00005_case"
  assert schedule.tasks[0].selection_ordinal == 5


def test_identityless_resume_source_fails_closed_to_fresh_inference(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(_scored_payload("00012_case")), encoding="utf-8"
  )

  messages = []
  schedule = _build(
      tmp_path,
      resume_source_validator=lambda _path, _model, _sample: (
          False,
          "result has no host-stamped inference identity",
      ),
      output=messages.append,
  )

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert schedule.tasks[0].source_result_path is None
  assert not schedule.selected_cases[0]["source_input_identity_attested"]
  assert any("incompatible resume source" in line for line in messages)


def test_successful_two_field_validator_is_rejected_for_reuse(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  (result_dir / result_filename("00012_case", "20260727_000000")).write_text(
      json.dumps(_scored_payload("00012_case")), encoding="utf-8"
  )

  messages = []
  schedule = _build(
      tmp_path,
      resume_source_validator=lambda _path, _model, _sample: (True, ""),
      output=messages.append,
  )

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert schedule.tasks[0].source_result_path is None
  assert schedule.tasks[0].inference_identity == _current_inference_identity(
      schedule.tasks[0].sample_file
  )
  assert not schedule.selected_cases[0]["source_input_identity_attested"]
  assert any("omitted the attested identity" in line for line in messages)


def test_compatible_provenance_drift_keeps_source_identity_through_worker(
    tmp_path,
):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  source_path = result_dir / result_filename("00012_case", "20260727_000000")
  source_identity = {
      "schema_version": 1,
      "test_identity": "compatible-older-provenance",
  }
  source_path.write_text(
      json.dumps({
          "sample_id": "00012_case",
          "model_name": "action-name",
          "trajectory": [{"type": "ai"}],
          "final_assertion_verdict": True,
          "multiverse_inference_identity": source_identity,
      }),
      encoding="utf-8",
  )

  schedule = _build(
      tmp_path,
      resume_source_validator=lambda _path, _model, _sample: (
          True,
          "",
          source_identity,
      ),
  )

  task = schedule.tasks[0]
  assert task.do_inference is False
  assert task.source_result_path == str(source_path)
  assert task.inference_identity == source_identity
  assert task.inference_identity != _INFERENCE_IDENTITY
  assert schedule.cases[0]["inference_identity"] == source_identity

  task_queue = Queue()
  results_queue = Queue()
  task_queue.put(task)
  task_queue.put(None)
  with (
      mock.patch.object(
          task_worker,
          "_run_verifiers_on_host",
          return_value=(True, None, None),
      ) as verifiers,
      mock.patch.object(task_worker, "stamp_inference_identity") as stamp,
  ):
    task_worker.run_task_worker(
        task_queue, results_queue, 0, {"action": "action-name"}
    )

  assert results_queue.get()[:3] == ("success", "00012_case", "action")
  stamp.assert_not_called()
  assert verifiers.call_args.kwargs["result_path"] == (
      task.publication.stage_result_path
  )
  staged = json.loads(
      Path(task.publication.stage_result_path).read_text(encoding="utf-8")
  )
  assert staged["multiverse_inference_identity"] == source_identity
  assert staged["multiverse_inference_identity"] != _INFERENCE_IDENTITY


def _write_run_records(result_dir: Path) -> list[str]:
  """Write the records a run keeps beside its result files; return them.

  Those with a timestamp have the form `<name>.<run_ts>.json` of a result
  file, and each holds what a scored result of the sample would hold.
  """
  names = [
      "outcome_report.20260727_000000.json",
      "result_summary.csv",
      "run_metadata.20260727_000000.json",
      "run_metadata.json",
      "run_metadata.lock",
      "scoring_disagreements.json",
      "skip_report.20260727_000000.md",
  ]
  for name in names:
    (result_dir / name).write_text(
        json.dumps(_scored_payload("00012_case")), encoding="utf-8"
    )
  (result_dir / "hermes_skills").mkdir()
  return sorted([*names, "hermes_skills"])


def test_force_deletes_every_old_version_before_scheduling(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  for timestamp in ("20260726_000000", "20260727_000000"):
    (result_dir / result_filename("00012_case", timestamp)).write_text(
        json.dumps(_scored_payload("00012_case")),
        encoding="utf-8",
    )
  # The result of a sample that this run does not select.
  kept = result_filename("00013_other", "20260727_000000")
  (result_dir / kept).write_text(
      json.dumps(_scored_payload("00013_other")), encoding="utf-8"
  )
  records = _write_run_records(result_dir)

  schedule = _build(tmp_path, force=True)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert list(result_dir.glob("00012_case*.json")) == []
  # Only result files of the selected sample are deleted.
  assert sorted(os.listdir(result_dir)) == sorted([kept, *records])


def test_the_records_of_a_run_are_not_resumed_as_results(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  _write_run_records(result_dir)

  schedule = _build(tmp_path)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert schedule.selected_cases[0]["result_path_at_start"] is None
  assert schedule.selected_cases[0]["state_at_start"] == "retry_required"


def test_force_score_schedules_assertion_patch_without_touching_source(
    tmp_path,
):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  source_identity = {
      "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
      "test_identity": "stored-source",
  }
  payload = _scored_payload("00012_case")
  payload[INFERENCE_IDENTITY_FIELD] = source_identity
  path.write_text(json.dumps(payload), encoding="utf-8")
  before = path.read_bytes()

  messages = []
  schedule = _build(tmp_path, force_score=True, output=messages.append)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is False
  assert schedule.tasks[0].source_result_path == str(path)
  assert schedule.tasks[0].recheck_assertion is True
  assert schedule.tasks[0].inference_identity == source_identity
  assert schedule.cases[0]["inference_identity"] == source_identity
  assert schedule.selected_cases[0]["recheck_assertion"] is True
  assert schedule.cases[0]["recheck_assertion"] is True
  assert path.read_bytes() == before
  assert any("running the current assertion" in message for message in messages)


def test_force_score_does_not_compare_old_and_current_inference_identity(
    tmp_path,
):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  source_identity = {
      "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
      "test_identity": "stored-source",
  }
  payload = _scored_payload("00012_case")
  payload[INFERENCE_IDENTITY_FIELD] = source_identity
  path.write_text(json.dumps(payload), encoding="utf-8")
  schedule = _build(
      tmp_path,
      force_score=True,
      resume_source_validator=lambda _path, _model, _sample: (
          False,
          "old and current inference differ",
      ),
  )

  assert schedule.tasks[0].recheck_assertion is True
  assert schedule.tasks[0].inference_identity == source_identity
  assert schedule.cases[0]["inference_identity"] == source_identity


def test_force_score_accepts_unattested_source_without_mutating_it(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  path.write_text(json.dumps(_scored_payload("00012_case")), encoding="utf-8")
  before = path.read_bytes()

  schedule = _build(
      tmp_path,
      force_score=True,
      resume_source_validator=lambda _path, _model, _sample: (
          False,
          "result has no host-stamped inference identity",
      ),
  )

  assert schedule.tasks[0].recheck_assertion is True
  assert schedule.tasks[0].inference_identity is None
  assert schedule.cases[0]["inference_identity"] is None
  assert path.read_bytes() == before


def test_force_score_rejects_mismatched_payload_identity(
    tmp_path,
):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  payload = _scored_payload("other-sample", model_name="other-model")
  path.write_text(json.dumps(payload), encoding="utf-8")

  schedule = _build(tmp_path, force_score=True)

  assert schedule.tasks == ()
  assert schedule.cases == ()
  assert schedule.selected_cases == ()
  assert schedule.skipped_count == 1


def _samples(tmp_path: Path, *sample_ids: str) -> list[str]:
  """Write one sample file for each ID, each in a folder of its own."""
  files = []
  for sample_id in sample_ids:
    directory = tmp_path / f"sample-{sample_id}"
    directory.mkdir()
    files.append(_sample(directory, sample_id))
  return files


def test_force_score_ignores_missing_and_typed_skipped_cells(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  for sample_id, payload in (
      ("00012_case", _scored_payload("00012_case")),
      (
          "00013_skipped",
          {
              "sample_id": "00013_skipped",
              "model_name": "action-name",
              "skipped": True,
              "skip_kind": "setup_infrastructure",
          },
      ),
  ):
    (result_dir / result_filename(sample_id, "20260727_000000")).write_text(
        json.dumps(payload), encoding="utf-8"
    )
  messages = []

  schedule = _build(
      tmp_path,
      sample_files=_samples(
          tmp_path, "00012_case", "00013_skipped", "00014_missing"
      ),
      force_score=True,
      output=messages.append,
  )

  assert [task.sample_id for task in schedule.tasks] == ["00012_case"]
  assert [case["sample_id"] for case in schedule.selected_cases] == [
      "00012_case"
  ]
  assert schedule.skipped_count == 2
  assert any("setup_infrastructure" in message for message in messages)
  assert any(
      "(00014_missing) and model action (missing)" in message
      for message in messages
  )


def test_normal_resume_rejects_mismatched_payload_names(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  payload = _scored_payload("other-sample", model_name="other-model")
  path.write_text(json.dumps(payload), encoding="utf-8")

  schedule = _build(tmp_path)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert schedule.tasks[0].source_result_path is None


def test_force_score_schedules_all_scoreable_cells_without_mutating_sources(
    tmp_path,
):
  sample_ids = ("00012_case", "00013_other")
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  before = {}
  for sample_id in sample_ids:
    path = result_dir / result_filename(sample_id, "20260727_000000")
    path.write_text(
        json.dumps(_scored_payload(sample_id)),
        encoding="utf-8",
    )
    before[sample_id] = (path, path.read_bytes())
  sample_files = _samples(tmp_path, *sample_ids)

  def validate(
      _path: str, _action_model: str, sample_file: str
  ) -> tuple[bool, str] | tuple[bool, str, dict]:
    if sample_file == sample_files[1]:
      return False, "inference identity differs in harness"
    return True, "", _INFERENCE_IDENTITY

  schedule = _build(
      tmp_path,
      sample_files=sample_files,
      force_score=True,
      resume_source_validator=validate,
  )

  assert len(schedule.tasks) == 2
  assert all(task.recheck_assertion for task in schedule.tasks)
  for path, original_bytes in before.values():
    assert path.read_bytes() == original_bytes


def test_result_with_wrong_or_missing_identity_is_retried(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")

  for payload in (
      _scored_payload("other-sample"),
      _scored_payload("00012_case", model_name="other-model"),
      {
          key: value
          for key, value in _scored_payload("00012_case").items()
          if key != "model_name"
      },
  ):
    path.write_text(json.dumps(payload), encoding="utf-8")
    schedule = _build(tmp_path)
    assert len(schedule.tasks) == 1
    assert schedule.tasks[0].do_inference is True
    # Remove the private schedule before the next malformed identity variant.
    shutil.rmtree(tmp_path / "stage")


def test_non_object_result_is_retried_as_corrupt(tmp_path):
  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  path = result_dir / result_filename("00012_case", "20260727_000000")
  path.write_text("[]", encoding="utf-8")

  messages = []
  schedule = _build(tmp_path, output=messages.append)

  assert len(schedule.tasks) == 1
  assert schedule.tasks[0].do_inference is True
  assert any("Corrupted or unreadable result" in line for line in messages)


def test_limit_counts_samples(tmp_path):
  schedule = _build(
      tmp_path,
      sample_files=_samples(tmp_path, "00012_case", "00013_other"),
      limit=1,
  )

  assert [task.sample_id for task in schedule.tasks] == ["00012_case"]
  assert len(schedule.selected_cases) == 1
  assert [task.selection_ordinal for task in schedule.tasks] == [1]


def test_published_inference_only_result_resumes_as_score_only(tmp_path):
  """A completed rollout with failed scoring is published without a score.
  The next run must re-score it rather than repeat inference."""
  from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD

  result_dir = tmp_path / "results" / "eval"
  result_dir.mkdir(parents=True)
  source = result_dir / result_filename("00012_case", "20260727_000000")
  inference_only = {
      key: value
      for key, value in _scored_payload("00012_case").items()
      if not key.startswith("verifier_")
      and key not in ("scored_at", "verifier_model", SCORING_IDENTITY_FIELD)
  }
  source.write_text(json.dumps(inference_only), encoding="utf-8")
  source_identity = _current_inference_identity(_sample(tmp_path))

  def _scoring_validator_must_not_run(_path, _model, _sample):
    raise AssertionError("inputs_only sources have no score to validate")

  schedule = _build(
      tmp_path,
      resume_source_validator=lambda _path, _model, _sample: (
          True,
          "",
          source_identity,
      ),
      semantic_source_validator=lambda _path, _sample: True,
      scoring_source_validator=_scoring_validator_must_not_run,
  )

  assert len(schedule.tasks) == 1
  task = schedule.tasks[0]
  assert task.do_inference is False
  assert task.source_result_path == str(source)
  assert task.inference_identity == source_identity
  assert schedule.selected_cases[0]["state_at_start"] == "inputs_only"
