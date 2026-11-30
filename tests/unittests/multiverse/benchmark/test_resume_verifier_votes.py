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

"""Resume a saved trajectory through scheduling, scoring and publication."""

import dataclasses
import itertools
import json
from pathlib import Path
from queue import Queue

import pytest

from multiverse.benchmark import runner
from multiverse.benchmark import scheduler
from multiverse.benchmark import worker
from multiverse.benchmark.run_plan import RunPlan
from multiverse.leaderboard import submission_format as fmt
from multiverse.leaderboard.submit import load_reference
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.paths import result_filename
from multiverse.verification import scoring

TASK_ID = "abc00001"
SAMPLE_ID = f"00001_{TASK_ID}"
MODEL = "test-model"


@pytest.fixture
def saved_run(tmp_path, monkeypatch):
  sample = tmp_path / "task.json"
  sample.write_text(
      json.dumps({
          "sample_id": SAMPLE_ID,
          "user_simulation_metadata": {"query": "Finish the task"},
          "environment_config": {
              "initialization": {},
              "available_services": [],
          },
      })
  )
  base_plan = RunPlan(
      eval_name="eval",
      input_path=str(sample),
      sample_selector=None,
      agent="bare_harness_agent",
      harness=None,
      action_models=(MODEL,),
      user_simulator_model="gemini_3_5_flash",
      verifier_model="gemini_3_1_pro_high",
      image_name="image",
      tool_version="v1.1.0",
  )
  model_names = {MODEL: MODEL}
  results = tmp_path / "results"
  stage = tmp_path / "stage"
  stage.mkdir()
  folder = results / base_plan.eval_name
  folder.mkdir(parents=True)
  inference_digest, _ = sample_input_digests(sample)
  metadata = base_plan.metadata_identity()
  metadata["model_behavior_identities"] = {MODEL: {"name": MODEL}}
  inference_identity = runner._resume_inference_identity_projection(
      metadata,
      base_plan,
      MODEL,
      MODEL,
      sample_inference_sha256=inference_digest,
  )
  initial_result = folder / result_filename(SAMPLE_ID, "20261129_000000")
  initial_result.write_text(
      json.dumps({
          "schema_version": fmt.RESULT_SCHEMA_VERSION,
          "sample_id": SAMPLE_ID,
          "model_name": MODEL,
          "api_version": "v1.1.0",
          "user_simulator_model": base_plan.user_simulator_model,
          "trajectory": [{"type": "ai", "data": {"content": "done"}}],
          "termination_reason": "completed",
          "final_assertion_verdict": True,
          INFERENCE_IDENTITY_FIELD: inference_identity,
      })
  )

  calls = []

  def rate_round(data, _name, *, evaluator_model, **kwargs):
    calls.append(evaluator_model)
    verdict = len(calls) > 1
    result = "CORRECT_CHANGES" if verdict else "INCORRECT_CHANGES"
    data["verifier_dblevel_verdict"] = verdict
    data["verifier_dblevel_output_text"] = (
        f"Rationale from call {len(calls)}.\nEvaluation: {result}"
    )
    return True

  monkeypatch.setattr(scoring, "_run_verifiers_inplace", rate_round)
  invocation_numbers = itertools.count(1)

  def resume(
      votes,
      *,
      verifier=base_plan.verifier_model,
      force_score=False,
      expected_error=None,
  ):
    plan = dataclasses.replace(
        base_plan, number_of_verifier_votes=votes, verifier_model=verifier
    )
    schedule = scheduler.build_schedule(
        [str(sample)],
        plan,
        resolved_model_names=model_names,
        results_dir=str(results),
        stage_run_root=str(stage),
        run_timestamp=f"20261129_0000{next(invocation_numbers):02d}",
        force=False,
        force_score=force_score,
        limit=None,
        **runner._resume_checks(plan, metadata, model_names),
    )
    (task,) = schedule.tasks
    assert not task.do_inference
    queue = Queue()
    outcomes = Queue()
    queue.put(task)
    queue.put(None)
    worker.run_task_worker(queue, outcomes, 0, model_names)
    outcome = outcomes.get_nowait()
    (case,) = schedule.cases
    case.update(
        worker_status=outcome.status, error_message=outcome.error_message
    )
    counts = runner._finalize_staged_tasks(
        [case], final_log_dir=str(tmp_path / "logs")
    )
    path = Path(task.publication.final_result_path)
    if expected_error is not None:
      assert outcome.status == "error", outcome
      assert expected_error in outcome.error_message
      assert counts == {"published": 0, "failed": 1}
      assert not path.exists()
      return
    assert outcome.status == "success", outcome
    assert counts == {"published": 1, "failed": 0}
    return path, json.loads(path.read_bytes())

  return resume, calls


def test_projecting_and_restoring_three_votes_preserves_the_original(
    saved_run, tmp_path
):
  resume, calls = saved_run
  original_path, original = resume(3)
  original_bytes = original_path.read_bytes()
  assert original["verifier_dblevel_verdict"] is True
  assert len(calls) == 3

  _, single = resume(1)
  assert len(calls) == 3
  assert single["verifier_votes"] == original["verifier_votes"][:1]
  assert single["verifier_dblevel_verdict"] is False
  assert single["verifier_dblevel_majority_vote_verdict_representer"] == 1

  member = fmt.trajectory_record(single, TASK_ID, "ST", {})
  data = fmt.canonical_json(member)
  archive = tmp_path / "one-vote.tar.gz"
  entry = "test-model-bare"
  fmt.write_archive(str(archive), entry, {TASK_ID: data})
  document = {
      "entry": {"id": entry},
      "run": {
          "number_of_verifier_votes": 1,
          "model_call_timeout_seconds": [
              fmt.DEFAULT_MODEL_CALL_TIMEOUT_SECONDS
          ],
          "action_model_behavior": [{"tasks": 1, "settings": {"name": MODEL}}],
      },
      "tasks": {TASK_ID: fmt.task_entry(member, "ST", data)},
  }
  with archive.open("rb") as stream:
    assert fmt.check_archive(document, stream, load_reference()) == []
  assert member["verifier_votes"] == original["verifier_votes"][:1]

  _, restored = resume(3)
  assert len(calls) == 3
  assert restored["verifier_votes"] == original["verifier_votes"]
  assert restored["verifier_dblevel_verdict"] is True
  assert original_path.read_bytes() == original_bytes


def test_upgrading_one_vote_runs_two_more_rounds(saved_run):
  resume, calls = saved_run
  _, single = resume(1)
  assert len(calls) == 1

  _, three = resume(3)
  assert len(calls) == 3
  assert three["verifier_votes"][0] == single["verifier_votes"][0]
  assert three["verifier_dblevel_majority_vote_verdict_representer"] == 2


def test_retry_after_a_failed_upgrade_keeps_the_single_vote(
    saved_run, monkeypatch
):
  resume, calls = saved_run
  source, single = resume(1)
  original_bytes = source.read_bytes()
  rate_round = scoring._run_verifiers_inplace

  def fail_on_last_round(data, name, **kwargs):
    if len(calls) == 2:
      kwargs["failure_details"].update(
          error_kind="scorer_exception", reason="temporary test failure"
      )
      return False
    return rate_round(data, name, **kwargs)

  with monkeypatch.context() as patch:
    patch.setattr(scoring, "_run_verifiers_inplace", fail_on_last_round)
    resume(3, expected_error="temporary test failure")
  assert len(calls) == 2
  assert source.read_bytes() == original_bytes

  _, three = resume(3)
  assert len(calls) == 4
  assert three["verifier_votes"][0] == single["verifier_votes"][0]


def test_worker_rejects_a_saved_ballot_that_changed_after_scheduling(
    saved_run, monkeypatch
):
  resume, calls = saved_run
  source, _ = resume(1)
  original_bytes = source.read_bytes()
  copy = worker._copy_result_into_staging

  def copy_altered_ballot(source_path, destination):
    copy(source_path, destination)
    path = Path(destination)
    result = json.loads(path.read_bytes())
    text = "Changed rationale.\nEvaluation: INCORRECT_CHANGES"
    result["verifier_votes"][0]["dblevel"]["output_text"] = text
    result["verifier_dblevel_output_text"] = text
    path.write_text(json.dumps(result))

  monkeypatch.setattr(worker, "_copy_result_into_staging", copy_altered_ballot)
  resume(3, expected_error="saved verifier result changed after scheduling")
  assert len(calls) == 1
  assert source.read_bytes() == original_bytes


@pytest.mark.parametrize(
    "force_score", [True, False], ids=["forced", "new-verifier"]
)
def test_fresh_scoring_never_extends_prior_votes(
    saved_run, monkeypatch, force_score
):
  resume, calls = saved_run
  _, one = resume(1)
  monkeypatch.setattr(
      worker, "_run_assertion_recheck_in_container", lambda *args: None
  )
  verifier = "gemini_3_1_pro_high" if force_score else "gemini_3_5_flash"
  _, three = resume(3, verifier=verifier, force_score=force_score)
  assert len(calls) == 4
  assert calls[1:] == [verifier] * 3
  assert three["verifier_votes"][0] != one["verifier_votes"][0]
