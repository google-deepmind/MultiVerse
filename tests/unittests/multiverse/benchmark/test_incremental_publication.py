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

"""Completed task output survives interruption without relaxing publication."""

import json
from pathlib import Path
from queue import Queue
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from multiverse.benchmark import runner
from multiverse.benchmark import scheduler
from multiverse.benchmark.run_plan import RunPlan
from multiverse.results.accounting import finalize_outcome_accounting
from multiverse.results.accounting import write_interrupted_outcome_accounting
from multiverse.results.accounting import write_outcome_accounting
from multiverse.results.accounting import write_pending_outcome_accounting
from multiverse.results.csv_report import generate_csv_for_pending_gate
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.publication import record_teardown_failure
from multiverse.results.summary import summarize_results_from_csv
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION


@pytest.fixture
def schedule_factory(tmp_path, monkeypatch):
  monkeypatch.setattr(
      scheduler, "get_provider_for_model_ref", lambda _model: "test-provider"
  )
  plan = RunPlan(
      eval_name="eval",
      input_path="dataset.parquet",
      sample_selector=None,
      agent="end_user_harness_agent",
      harness="opencode",
      action_models=("action",),
      user_simulator_model="framework",
      verifier_model="verifier",
      image_name="test-image",
      tool_version="v1.1.0",
  )
  inference = {
      "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
      "harness": "opencode",
      "test_identity": "current",
  }
  scoring = {
      "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
      "verifier_model": "verifier",
      "scoring_semantics": {
          "schema_version": SCORING_SEMANTICS_VERSION,
          "number_of_verifier_votes": 3,
      },
  }

  def make_schedule(count, timestamp="20260919_120000"):
    sample_files = []
    for index in range(count):
      path = tmp_path / f"{index:05d}_case.json"
      if not path.exists():
        path.write_text(json.dumps({"sample_id": path.stem}))
      sample_files.append(str(path))
    stage_root = tmp_path / "staging" / timestamp
    stage_root.mkdir(parents=True)
    schedule = scheduler.build_schedule(
        sample_files,
        plan,
        resolved_model_names={"action": "model"},
        results_dir=str(tmp_path / "results"),
        stage_run_root=str(stage_root),
        run_timestamp=timestamp,
        force=False,
        force_score=False,
        limit=None,
        inference_identities={"action": inference},
        scoring_identities={"action": scoring},
        resume_source_validator=lambda path, _model, _sample: (
            True,
            "",
            json.loads(Path(path).read_text())[INFERENCE_IDENTITY_FIELD],
        ),
        output=lambda _message: None,
    )
    return list(schedule.cases), schedule, stage_root

  return make_schedule


def _write_completed_result(task):
  publication = task["publication"]
  path = Path(publication.stage_result_path)
  path.parent.mkdir(parents=True, exist_ok=True)
  payload = {
      "sample_id": task["sample_id"],
      "model_name": task["model_dir"],
      "query": "Complete the test task.",
      "trajectory": [{"type": "ai", "data": {"content": "done"}}],
      "termination_reason": "completed",
      "final_assertion_verdict": True,
      "scored_at": "2026-09-19T12:00:00Z",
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
      INFERENCE_IDENTITY_FIELD: task["inference_identity"],
      SCORING_IDENTITY_FIELD: task["scoring_identity"],
  }
  path.write_text(json.dumps(payload))
  log = Path(publication.stage_log_dir) / f"{task['sample_id']}.log"
  log.write_text("completed task log")
  task.update(worker_status="success", log_path=str(log))
  return path, payload


def test_fifty_completed_results_survive_interrupt_and_resume_only_unfinished(
    tmp_path, schedule_factory
):
  tasks, _, stage_root = schedule_factory(51)
  older = tmp_path / "results" / "eval" / "00000_case.20260918_120000.json"
  older.parent.mkdir(parents=True)
  older.write_bytes(b'{"older": "published result"}')
  old_bytes = older.read_bytes()
  logs = tmp_path / "logs"
  for task in tasks[:50]:
    _write_completed_result(task)

  runner._checkpoint_completed_tasks(tasks, final_log_dir=str(logs))

  # The last task has not sent a terminal worker result. Even a fully formed
  # staged score must not be admitted before its teardown boundary.
  _write_completed_result(tasks[-1])
  tasks[-1].pop("worker_status")
  runner._checkpoint_completed_tasks(tasks, final_log_dir=str(logs))
  assert Path(tasks[-1]["publication"].stage_result_path).exists()
  assert not Path(tasks[-1]["publication"].final_result_path).exists()

  failures = runner._cleanup_interrupted_worker_pool(
      [], threading.Event(), str(stage_root), Queue()
  )

  assert failures == []
  assert not stage_root.exists()
  assert older.read_bytes() == old_bytes
  for task in tasks[:50]:
    assert Path(task["publication"].final_result_path).is_file()
    assert (
        logs / f"{task['sample_id']}.log"
    ).read_text() == "completed task log"
    assert task["publication_status"] == "published"

  report = write_outcome_accounting(
      str(tmp_path / "results"), "eval", "20260919_120000", tasks
  )
  assert report["attempted"] == 51
  assert report["scored"] == 50
  assert report["unresolved"] == 1
  assert report["scheduled_publication_gate_passed"] is False
  assert report["publication_gate_passed"] is False
  assert not (tmp_path / "results" / "eval" / "result_summary.csv").exists()

  _, resumed, _ = schedule_factory(51, "20260919_130000")
  assert resumed.skipped_count == 50
  assert len(resumed.tasks) == 1
  assert resumed.tasks[0].sample_id == tasks[-1]["sample_id"]
  assert resumed.tasks[0].do_inference is True


def test_checkpoint_does_not_republish_a_completed_task(
    tmp_path, schedule_factory, monkeypatch
):
  tasks, _, _ = schedule_factory(1)
  _write_completed_result(tasks[0])
  finalize = Mock(wraps=runner._finalize_staged_tasks)
  monkeypatch.setattr(runner, "_finalize_staged_tasks", finalize)

  runner._checkpoint_completed_tasks(
      tasks, final_log_dir=str(tmp_path / "logs")
  )
  before = Path(tasks[0]["publication"].final_result_path).read_bytes()
  runner._checkpoint_completed_tasks(
      tasks, final_log_dir=str(tmp_path / "logs")
  )

  assert finalize.call_count == 1
  assert tasks[0]["publication_status"] == "published"
  assert Path(tasks[0]["publication"].final_result_path).read_bytes() == before


def test_completed_batch_accounting_includes_all_checkpointed_results(
    tmp_path, schedule_factory
):
  tasks, _, stage_root = schedule_factory(3)
  for task in tasks:
    _write_completed_result(task)
    runner._checkpoint_completed_tasks(
        [task], final_log_dir=str(tmp_path / "logs")
    )

  runner._checkpoint_completed_tasks(
      tasks, final_log_dir=str(tmp_path / "logs")
  )
  runner._remove_private_stage_tree(str(stage_root))
  report = write_outcome_accounting(
      str(tmp_path / "results"), "eval", "20260919_120000", tasks
  )

  assert report["attempted"] == report["scored"] == 3
  assert report["unresolved"] == 0
  assert report["scheduled_publication_gate_passed"] is True
  # Task checkpoints do not bypass declared-matrix/runtime certification.
  assert report["publication_gate_passed"] is False


def test_resumed_interruption_preserves_full_declared_selection(
    tmp_path, schedule_factory
):
  prior, _, prior_stage = schedule_factory(100)
  for task in prior[:17]:
    _write_completed_result(task)
  runner._checkpoint_completed_tasks(
      prior, final_log_dir=str(tmp_path / "logs")
  )
  runner._cleanup_interrupted_worker_pool(
      [], threading.Event(), str(prior_stage), Queue()
  )
  tasks, resumed, stage_root = schedule_factory(100, "20260919_130000")
  assert resumed.skipped_count == 17
  assert len(tasks) == 83
  pending = write_pending_outcome_accounting(
      str(tmp_path / "results"),
      "eval",
      "20260919_130000",
      list(resumed.selected_cases),
  )
  declared = pending["declared_cases"]
  _write_completed_result(tasks[0])
  runner._checkpoint_completed_tasks(
      tasks, final_log_dir=str(tmp_path / "logs")
  )
  runner._cleanup_interrupted_worker_pool(
      [], threading.Event(), str(stage_root), Queue()
  )

  runner._reconcile_interrupted_publication_accounting(
      str(tmp_path / "results"), "eval", "20260919_130000", pending, tasks
  )
  report = write_interrupted_outcome_accounting(pending)
  persisted = json.loads(Path(report["path"]).read_text())

  assert persisted["declared_cases"] == declared
  assert persisted["declared_case_count"] == 100
  assert persisted["attempted"] == 83
  assert persisted["scored"] == 1
  assert persisted["unresolved"] == 82
  assert persisted["declared_matrix_fully_scored"] is False
  assert persisted["publication_gate_passed"] is False
  assert persisted["interruption"]["reason"] == "operator_interrupt"
  # The result files; the outcome reports of the two invocations lie beside
  # them.
  assert (
      len(list((tmp_path / "results" / "eval").glob("[0-9]*_case.*.json")))
      == 18
  )


def test_real_csv_includes_resumed_and_newly_checkpointed_results(
    tmp_path, schedule_factory, capsys
):
  prior, _, prior_stage = schedule_factory(3)
  _write_completed_result(prior[0])
  runner._checkpoint_completed_tasks(
      prior, final_log_dir=str(tmp_path / "logs")
  )
  prior_result = Path(prior[0]["publication"].final_result_path)
  original = prior_result.read_bytes()
  runner._cleanup_interrupted_worker_pool(
      [], threading.Event(), str(prior_stage), Queue()
  )
  tasks, resumed, stage_root = schedule_factory(3, "20260919_130000")
  assert resumed.skipped_count == 1
  assert len(tasks) == 2
  for task in tasks:
    _write_completed_result(task)
    runner._checkpoint_completed_tasks(
        [task], final_log_dir=str(tmp_path / "logs")
    )
  runner._remove_private_stage_tree(str(stage_root))
  report = write_outcome_accounting(
      str(tmp_path / "results"), "eval", "20260919_130000", tasks
  )
  selected = list(resumed.selected_cases)
  declared = {"fully_scored": True, "scored_case_count": 3, "certified": True}
  pending = finalize_outcome_accounting(
      report,
      selected,
      declared,
      publication_gate_passed=False,
      publication_gate_state="summary_pending",
  )

  frame = generate_csv_for_pending_gate(
      "eval", pending["path"], eval_dir=str(tmp_path / "results" / "eval")
  )
  finalized = finalize_outcome_accounting(
      pending, selected, declared, publication_gate_passed=True
  )
  summarize_results_from_csv(
      str(tmp_path / "results" / "eval" / "result_summary.csv")
  )
  scored_line = next(
      line
      for line in capsys.readouterr().out.splitlines()
      if "Scored / Attempted" in line
  )

  assert "3/3" in scored_line
  assert len(frame) == 3
  assert set(frame["sample_id"]) == {task["sample_id"] for task in prior}
  assert finalized["attempted"] == finalized["scored"] == 2
  assert finalized["declared_attempted"] == finalized["declared_scored"] == 3
  assert finalized["publication_gate_passed"] is True
  assert [case["execution_mode"] for case in finalized["declared_cases"]] == [
      "fully_resumed",
      "fresh_inference",
      "fresh_inference",
  ]
  assert prior_result.read_bytes() == original


def test_checkpoint_callback_failure_is_redacted_and_not_retried(
    tmp_path, schedule_factory, monkeypatch, caplog
):
  tasks, _, _ = schedule_factory(1)
  task = tasks[0]
  _write_completed_result(task)
  secret = "checkpoint-credential-sentinel"
  finalize = Mock(side_effect=RuntimeError(f"publication failed: {secret}"))
  monkeypatch.setattr(runner, "_finalize_staged_tasks", finalize)
  snapshot = SimpleNamespace(credential_values=(secret,))

  runner._checkpoint_worker_result(
      runner.WorkerOutcome(
          "success", task["sample_id"], task["action_model"], task["log_path"]
      ),
      {(task["sample_id"], task["action_model"]): task},
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=snapshot,
  )
  runner._checkpoint_completed_tasks(
      tasks,
      final_log_dir=str(tmp_path / "logs"),
      credential_snapshot=snapshot,
  )

  assert task["publication_status"] == "publication_failed"
  assert "RuntimeError" in task["error_message"]
  assert secret not in task["error_message"]
  assert secret not in caplog.text
  assert finalize.call_count == 1
  assert not Path(task["publication"].final_result_path).exists()


@pytest.mark.parametrize(
    "invalid",
    ["scoring_identity", "incomplete_votes", "worker_error", "teardown"],
)
def test_checkpoint_retains_existing_publication_rejections(
    tmp_path, schedule_factory, invalid
):
  tasks, _, _ = schedule_factory(1)
  task = tasks[0]
  path, payload = _write_completed_result(task)
  if invalid == "scoring_identity":
    payload[SCORING_IDENTITY_FIELD] = {"schema_version": 0}
  elif invalid == "incomplete_votes":
    payload["verifier_votes"].pop()
  elif invalid == "worker_error":
    task["worker_status"] = "error"
    task["error_message"] = "worker failed before completing inference"
  else:
    record_teardown_failure(
        task["publication"].stage_dir, RuntimeError("teardown failed"), None
    )
  path.write_text(json.dumps(payload))

  runner._checkpoint_completed_tasks(
      tasks, final_log_dir=str(tmp_path / "logs")
  )

  assert not Path(task["publication"].final_result_path).exists()
  assert task["publication_status"] != "published"
  assert not Path(task["publication"].stage_dir).exists()
