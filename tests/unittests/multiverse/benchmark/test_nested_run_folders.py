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

"""Tests that a task setting is saved in the folder of its evaluation."""

# The runner is run on a run named `my-model/ST` with its real file writers.
# The model and the containers are replaced: a worker writes a scored result
# into the private staging of its task, as a container and the scorer would.

from contextlib import ExitStack
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import eval_lock
from multiverse.benchmark import runner as runner_mod
from multiverse.benchmark import scheduler as scheduler_mod
from multiverse.benchmark import worker as worker_mod
from multiverse.benchmark.worker import WorkerOutcome
from multiverse.results import csv_report
from multiverse.results import metadata as metadata_mod
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.paths import result_path
from multiverse.results.paths import RUN_TS_ENV
from multiverse.verification.result_preparation import save_inference_result

MODEL = "gemini_3_1_pro_high"
# The resolved name of the model, which a result records as its model.
MODEL_NAME = "model"
SAMPLES = ("00001_first", "00002_second")
FIRST_RUN_TS = "20261128_100000_000000-aaaaaaaa"
SECOND_RUN_TS = "20261128_110000_000000-bbbbbbbb"
THIRD_RUN_TS = "20261128_120000_000000-cccccccc"


def _records(*run_timestamps):
  """The records that the invocations of a finished run leave in its folder."""
  return sorted([
      "result_summary.csv",
      "run_metadata.json",
      "run_metadata.lock",
      "scoring_disagreements.json",
      *(
          f"{record}.{ts}.{suffix}"
          for ts in run_timestamps
          for record, suffix in (
              ("outcome_report", "json"),
              ("run_metadata", "json"),
              ("skip_report", "md"),
          )
      ),
  ])


def _scored_result(task, model_name):
  """What the container and the scorer leave in the staging of one task."""
  votes = task.scoring_identity["scoring_semantics"]["number_of_verifier_votes"]
  return {
      "sample_id": task.sample_id,
      "model_name": model_name,
      "query": "Complete the test task.",
      "trajectory": [{"type": "ai", "data": {"content": "done"}}],
      "termination_reason": "completed",
      "final_assertion_verdict": True,
      "scored_at": "2026-11-28T10:00:00Z",
      "verifier_model": task.verifier_model,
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
          for ordinal in range(1, votes + 1)
      ],
      INFERENCE_IDENTITY_FIELD: task.inference_identity,
      SCORING_IDENTITY_FIELD: task.scoring_identity,
  }


class NestedRun:
  """Runs the runner on temporary results, logs and staging directories."""

  def __init__(self, root: Path):
    self.root = root
    self.results = root / "output" / "results"
    self.logs = root / "output" / "logs"
    self.output = root / "output"
    self.locks = root / "locks"
    self.locks.mkdir()
    self.sample_dir = root / "samples"
    self.sample_dir.mkdir()
    self.schedules = []
    self.started = []
    self.lock_files = []
    self.stage_roots = []
    self.staged_results = []

  def _worker(self, task_queue, results_queue, _worker_id, names, **options):
    while True:
      task = task_queue.get()
      try:
        if task is None:
          return
        self.started.append((task.sample_id, task.do_inference))
        self.lock_files.append(sorted(os.listdir(self.locks)))
        staged = Path(task.publication.stage_result_path)
        self.stage_roots.append(
            os.path.relpath(task.publication.stage_dir, self.output)
        )
        self.staged_results.append(
            os.path.relpath(staged, task.publication.stage_dir)
        )
        if task.do_inference:
          staged.parent.mkdir(parents=True, exist_ok=True)
          staged.write_text(
              json.dumps(_scored_result(task, names[task.action_model]))
          )
        log = Path(task.publication.stage_log_dir) / f"{task.sample_id}.log"
        log.write_text("task log")
        outcome = WorkerOutcome(
            "success", task.sample_id, task.action_model, str(log)
        )
        options["on_task_completed"](outcome)
        results_queue.put(outcome)
      finally:
        task_queue.task_done()

  def _write_sample(self, _directory, sample, overwrite=True):
    path = self.sample_dir / f"{sample['sample_id']}.json"
    path.write_text(json.dumps(sample))
    return str(path)

  def run(self, eval_name, run_ts, **flags):
    """Run one invocation; return its exit status (0 when it finished).

    `model_name` is the resolved name of the action model, and
    `context_window` a setting of it that does not change that name.
    """
    hermes = flags.get("hermes_self_improving", False)
    model_name = flags.get("model_name", MODEL_NAME)
    args = SimpleNamespace(
        agent="end_user_harness_agent" if hermes else "bare_harness_agent",
        harness="hermes" if hermes else None,
        input="/datasets/tasks.parquet",
        eval_name=eval_name,
        action_model=MODEL,
        user_simulator_model=MODEL,
        verifier_model=MODEL,
        samples=flags.get("samples"),
        image_name="sha256:" + "e" * 64,
        force=flags.get("force", False),
        force_score=flags.get("force_score", False),
        limit=None,
        hermes_self_improving=hermes,
        hermes_curator_cadence="per_eval" if hermes else None,
        hermes_persistent_skills=None,
        max_concurrency=4,
    )
    snapshot = SimpleNamespace(
        credential_values=(), value=MagicMock(return_value=None)
    )
    run_metadata = {
        "dataset_sha256": "d" * 64,
        "git_commit": "f" * 40,
        "git_dirty": False,
        "model_behavior_identities": {
            MODEL: {
                "name": model_name,
                "context_window": flags.get("context_window", 1048576),
            }
        },
        "model_scoring_route_fingerprints": {MODEL: "1" * 64},
    }

    def write_run_metadata(plan, **options):
      metadata = {**plan.metadata_identity(), **run_metadata}
      if options.get("harness_execution") is not None:
        metadata["harness_execution"] = options["harness_execution"]
      metadata_mod.update_run_snapshot(
          str(self.results), plan.eval_name, run_ts, metadata
      )
      return metadata

    real_build_schedule = scheduler_mod.build_schedule

    def build_schedule(*positional, **options):
      schedule = real_build_schedule(*positional, **options)
      self.schedules.append(schedule)
      return schedule

    samples = [
        {"sample_id": sample_id, "task_id": sample_id.split("_", 1)[1]}
        for sample_id in SAMPLES
    ]
    contexts = [
        patch.object(
            runner_mod.sample_extraction,
            "resolve_input_reference",
            return_value=args.input,
        ),
        patch.object(runner_mod, "_preflight_sample_selection"),
        patch.object(
            runner_mod, "create_credential_snapshot", return_value=snapshot
        ),
        patch.object(runner_mod, "install_credential_snapshot"),
        patch.object(runner_mod, "_model_route_fingerprints", return_value={}),
        patch.object(
            runner_mod, "_model_scoring_route_fingerprints", return_value={}
        ),
        patch.object(runner_mod, "preflight_selected_vllm", return_value=None),
        patch.object(
            runner_mod, "_freeze_primary_runtime_images", return_value={}
        ),
        patch.object(runner_mod, "cleanup_orphan_containers"),
        patch.object(runner_mod, "configure_runtime_images"),
        patch.object(
            runner_mod, "_write_run_metadata", side_effect=write_run_metadata
        ),
        patch.object(runner_mod, "_print_api_key_for_model"),
        patch.object(runner_mod, "load_dataset_tasks", return_value=samples),
        patch.object(runner_mod.sample_extraction, "assign_sample_ids"),
        patch.object(
            runner_mod.sample_extraction,
            "write_sample",
            side_effect=self._write_sample,
        ),
        patch.object(
            runner_mod, "canonical_model_name", return_value=model_name
        ),
        patch.object(runner_mod, "build_schedule", side_effect=build_schedule),
        patch.object(runner_mod, "run_task_worker", side_effect=self._worker),
        patch.object(
            runner_mod, "run_docker", return_value=MagicMock(returncode=0)
        ),
        patch.object(runner_mod, "RUN_TIMESTAMP", run_ts),
        patch.object(multiverse_config, "RESULTS_DIR", str(self.results)),
        patch.object(multiverse_config, "OUTPUT_DIR", str(self.output)),
        patch.object(multiverse_config, "LOGS_DIR", str(self.logs)),
        patch.object(
            multiverse_config, "SAMPLES_DIR", str(self.root / "sample-root")
        ),
        patch.object(multiverse_config, "RESULTS_DIR", str(self.results)),
        patch.object(runner_mod, "_TERMINATION_SIGNAL", None),
        patch.object(
            eval_lock.tempfile, "gettempdir", return_value=str(self.locks)
        ),
    ]
    with ExitStack() as stack:
      for context in contexts:
        stack.enter_context(context)
      try:
        runner_mod.main(args)
      except SystemExit as stopped:
        return stopped.code
    return 0

  def tree(self, directory: Path) -> list[str]:
    """Every file and empty folder below a directory, as relative paths."""
    listed = []
    for folder, folders, files in os.walk(directory):
      relative = os.path.relpath(folder, directory)
      for name in files:
        listed.append(os.path.normpath(os.path.join(relative, name)))
      if not folders and not files:
        listed.append(os.path.normpath(relative) + os.sep)
    return sorted(listed)


@pytest.fixture
def nested(tmp_path):
  return NestedRun(tmp_path)


def test_the_container_is_given_the_name_of_the_run(tmp_path):
  """The host starts the evaluation container with the name of the run as it
  is, and mounts the private results directory of the task as its results."""
  stage_results = tmp_path / "stage" / "results"
  process = MagicMock(returncode=0)
  process.wait.return_value = 0
  process.stdout = iter(())
  with (
      patch.object(worker_mod.os.path, "isfile", return_value=True),
      patch.object(worker_mod, "run_docker"),
      patch.object(worker_mod, "tqdm"),
      patch.object(worker_mod, "open", create=True),
      patch.object(
          worker_mod.subprocess, "Popen", return_value=process
      ) as popen,
  ):
    worker_mod.run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id=SAMPLES[0],
        agent="bare_harness_agent",
        action_model=MODEL,
        user_simulator_model=MODEL,
        docker_image="test-image",
        eval_name="my-model/ST",
        log_dir=str(tmp_path / "stage" / "logs"),
        results_dir=str(stage_results),
        result_model_name=MODEL_NAME,
    )

  command = popen.call_args.args[0]
  assert command[command.index("--eval_name") + 1] == "my-model/ST"
  assert f"{stage_results}:/content/results" in command
  # The name of the container does not come from the name of the run, in
  # which a slash would not be allowed.
  container_name = command[command.index("--name") + 1]
  assert "my-model" not in container_name
  assert "/" not in container_name


def test_the_container_saves_a_result_under_the_name_of_the_run(
    tmp_path, monkeypatch
):
  """The evaluation container gets the name of the run as `--eval_name` and
  writes the result of its case into the folder of the run, below its results
  directory."""
  monkeypatch.setenv(RUN_TS_ENV, FIRST_RUN_TS)
  results = tmp_path / "results"

  saved = save_inference_result(
      "my-model/ST",
      MODEL_NAME,
      {"sample_id": SAMPLES[0], "trajectory": []},
      results_dir=str(results),
  )

  expected = results / "my-model" / "ST" / f"{SAMPLES[0]}.{FIRST_RUN_TS}.json"
  assert saved == str(expected)
  record = json.loads(expected.read_text())
  assert record["sample_id"] == SAMPLES[0]
  # The model of the result is in the result, not in its path.
  assert record["model_name"] == MODEL_NAME
  # In the container the results directory is `results` in the working
  # directory.
  assert result_path("my-model/ST", SAMPLES[0]) == (
      "results/my-model/ST",
      f"results/my-model/ST/{SAMPLES[0]}.{FIRST_RUN_TS}.json",
  )
  assert result_path("flat-run", SAMPLES[0]) == (
      "results/flat-run",
      f"results/flat-run/{SAMPLES[0]}.{FIRST_RUN_TS}.json",
  )


def test_every_file_of_a_nested_run_is_in_its_folder(nested, capsys):
  status = nested.run("my-model/ST", FIRST_RUN_TS)

  printed = capsys.readouterr().out
  assert status == 0, printed
  ts = FIRST_RUN_TS
  # The result files of the run and its records are in one folder.
  assert nested.tree(nested.results) == sorted([
      f"my-model/ST/{SAMPLES[0]}.{ts}.json",
      f"my-model/ST/{SAMPLES[1]}.{ts}.json",
      f"my-model/ST/outcome_report.{ts}.json",
      "my-model/ST/result_summary.csv",
      "my-model/ST/run_metadata.json",
      "my-model/ST/run_metadata.lock",
      f"my-model/ST/run_metadata.{ts}.json",
      "my-model/ST/scoring_disagreements.json",
      f"my-model/ST/skip_report.{ts}.md",
  ])
  # The log directory of the run is a folder of its own in the folder of the
  # evaluation, and the private staging of the run is gone.
  assert nested.tree(nested.logs) == sorted([
      f"my-model/ST_{ts}/{SAMPLES[0]}.log",
      f"my-model/ST_{ts}/{SAMPLES[1]}.log",
      f"my-model/ST_{ts}/runner.log",
  ])
  assert nested.tree(nested.output / ".staging") == ["my-model-ST/"]
  # While it ran, each task was staged below the staging folder of the run.
  assert len(nested.stage_roots) == 2
  for stage_dir in nested.stage_roots:
    parts = Path(stage_dir).parts
    assert parts[:2] == (".staging", "my-model-ST"), stage_dir
    assert parts[2].startswith(f"{ts}-p"), stage_dir
    assert len(parts) == 4, stage_dir
  # Inside the staging of a task, the container writes the result under the
  # name of the run, as it does under the results directory.
  assert sorted(nested.staged_results) == [
      f"results/my-model/ST/{sample}.{ts}.json" for sample in SAMPLES
  ]
  # Nothing was written beside the results and the logs.
  assert sorted(os.listdir(nested.output)) == [".staging", "logs", "results"]
  assert sorted(os.listdir(nested.results)) == ["my-model"]
  assert sorted(os.listdir(nested.results / "my-model")) == ["ST"]

  run_dir = nested.results / "my-model" / "ST"
  index = json.loads((run_dir / "run_metadata.json").read_text())
  assert index["eval_name"] == "my-model/ST"
  assert [run["run_ts"] for run in index["runs"]] == [ts]
  assert index["outcome_accounting"]["publication_gate_state"] == "final"
  assert index["outcome_accounting"]["path"] == str(
      run_dir / f"outcome_report.{ts}.json"
  )
  report = json.loads((run_dir / f"outcome_report.{ts}.json").read_text())
  assert report["eval_name"] == "my-model/ST"
  assert report["publication_gate_passed"] is True
  assert report["scored"] == report["attempted"] == 2
  assert sorted(
      case["result_artifact"]["identifier"] for case in report["declared_cases"]
  ) == [f"{sample}.{ts}.json" for sample in SAMPLES]
  # The records name the model of each case, which no folder does.
  assert {case["model_dir"] for case in report["declared_cases"]} == {
      MODEL_NAME
  }
  assert {case["model_dir"] for case in index["declared_cases"]} == {MODEL_NAME}
  skip_report = (run_dir / f"skip_report.{ts}.md").read_text()
  assert "- Evaluation: `my-model/ST`" in skip_report
  ledger = json.loads((run_dir / "scoring_disagreements.json").read_text())
  assert ledger["evaluation"] == "my-model/ST"
  summary = (run_dir / "result_summary.csv").read_text()
  assert all(sample in summary for sample in SAMPLES)
  assert "uv run multiverse view my-model/ST" in printed


def _result_files(run_dir: Path) -> list[str]:
  """The result files in the folder of a run, without its records."""
  return sorted(path.name for path in run_dir.glob("[0-9]*_*.json"))


def test_the_same_command_again_reuses_the_finished_cases(nested, capsys):
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0
  first = _result_files(nested.results / "my-model" / "ST")
  assert len(first) == 2

  status = nested.run("my-model/ST", SECOND_RUN_TS)

  assert status == 0, capsys.readouterr().out
  resumed = nested.schedules[-1]
  assert resumed.skipped_count == 2
  assert resumed.tasks == ()
  assert [case["state_at_start"] for case in resumed.selected_cases] == [
      "scored",
      "scored",
  ]
  # No case ran again, and no result file was added. The records of the two
  # invocations lie beside the result files and were not read as results.
  assert len(nested.started) == 2
  run_dir = nested.results / "my-model" / "ST"
  assert _result_files(run_dir) == first
  assert nested.tree(run_dir) == sorted(
      [*first, *_records(FIRST_RUN_TS, SECOND_RUN_TS)]
  )
  index = json.loads((run_dir / "run_metadata.json").read_text())
  assert [run["run_ts"] for run in index["runs"]] == [
      FIRST_RUN_TS,
      SECOND_RUN_TS,
  ]
  report = json.loads(
      (run_dir / f"outcome_report.{SECOND_RUN_TS}.json").read_text()
  )
  assert report["publication_gate_passed"] is True
  assert [case["execution_mode"] for case in report["declared_cases"]] == [
      "fully_resumed",
      "fully_resumed",
  ]
  assert sorted(os.listdir(nested.logs / "my-model")) == [
      f"ST_{FIRST_RUN_TS}",
      f"ST_{SECOND_RUN_TS}",
  ]


def test_samples_select_cases_of_a_nested_run(nested, capsys):
  assert nested.run("my-model/ST", FIRST_RUN_TS, samples="second") == 0
  run_dir = nested.results / "my-model" / "ST"
  assert _result_files(run_dir) == [f"{SAMPLES[1]}.{FIRST_RUN_TS}.json"]

  # The whole setting afterwards runs only the case that is left.
  status = nested.run("my-model/ST", SECOND_RUN_TS)

  assert status == 0, capsys.readouterr().out
  resumed = nested.schedules[-1]
  assert resumed.skipped_count == 1
  assert [task.sample_id for task in resumed.tasks] == [SAMPLES[0]]
  assert _result_files(run_dir) == [
      f"{SAMPLES[0]}.{SECOND_RUN_TS}.json",
      f"{SAMPLES[1]}.{FIRST_RUN_TS}.json",
  ]


def test_force_runs_the_cases_of_a_nested_run_again(nested, capsys):
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0
  run_dir = nested.results / "my-model" / "ST"
  first_records = {
      name: (run_dir / name).read_bytes()
      for name in (
          f"outcome_report.{FIRST_RUN_TS}.json",
          f"run_metadata.{FIRST_RUN_TS}.json",
          f"skip_report.{FIRST_RUN_TS}.md",
      )
  }

  status = nested.run("my-model/ST", SECOND_RUN_TS, force=True)

  assert status == 0, capsys.readouterr().out
  assert [task.do_inference for task in nested.schedules[-1].tasks] == [
      True,
      True,
  ]
  # --force removes the earlier result files of the cases it runs again, and
  # nothing else: the records of the first invocation are as it left them.
  assert nested.tree(run_dir) == sorted([
      *(f"{sample}.{SECOND_RUN_TS}.json" for sample in SAMPLES),
      *_records(FIRST_RUN_TS, SECOND_RUN_TS),
  ])
  for name, content in first_records.items():
    assert (run_dir / name).read_bytes() == content, name


def test_force_on_one_case_replaces_the_result_of_that_case_alone(
    nested, capsys
):
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0

  status = nested.run(
      "my-model/ST", SECOND_RUN_TS, force=True, samples="second"
  )

  assert status == 0, capsys.readouterr().out
  assert [task.sample_id for task in nested.schedules[-1].tasks] == [SAMPLES[1]]
  run_dir = nested.results / "my-model" / "ST"
  assert nested.tree(run_dir) == sorted([
      f"{SAMPLES[0]}.{FIRST_RUN_TS}.json",
      f"{SAMPLES[1]}.{SECOND_RUN_TS}.json",
      *_records(FIRST_RUN_TS, SECOND_RUN_TS),
  ])


def test_force_score_selects_the_results_of_a_nested_run(nested, capsys):
  """--force_score copies the newest result of each case and scores the copy.

  The worker of this test scores nothing, so the run ends as not completely
  scored. What is checked is which results the run selects and where the
  scored copies would be saved.
  """
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0

  status = nested.run("my-model/ST", SECOND_RUN_TS, force_score=True)

  capsys.readouterr()
  assert "not completely scored" in status
  tasks = nested.schedules[-1].tasks
  assert [task.do_inference for task in tasks] == [False, False]
  assert [task.recheck_assertion for task in tasks] == [True, True]
  run_dir = nested.results / "my-model" / "ST"
  assert [task.source_result_path for task in tasks] == [
      str(run_dir / f"{sample}.{FIRST_RUN_TS}.json") for sample in SAMPLES
  ]
  assert [task.publication.final_result_path for task in tasks] == [
      str(run_dir / f"{sample}.{SECOND_RUN_TS}.json") for sample in SAMPLES
  ]
  # The original result files are kept as they are.
  assert _result_files(run_dir) == [
      f"{sample}.{FIRST_RUN_TS}.json" for sample in SAMPLES
  ]


def test_the_hermes_skill_pool_of_a_nested_run_is_beside_its_results(
    nested, capsys
):
  """Without --hermes_persistent_skills the pool of a self-improving run is
  kept in the folder of the run. The run is stopped where the pool is read
  for the first time, before a worker starts."""
  pools = []

  def stop_at_the_pool(pool):
    pools.append(pool)
    raise KeyboardInterrupt

  with patch.object(
      runner_mod, "_snapshot_hermes_skill_files", side_effect=stop_at_the_pool
  ):
    status = nested.run("my-model/ST", FIRST_RUN_TS, hermes_self_improving=True)

  capsys.readouterr()
  assert status == 130
  run_dir = nested.results / "my-model" / "ST"
  assert pools == [str(run_dir / "hermes_skills")]
  assert (run_dir / "hermes_skills").is_dir()
  index = json.loads((run_dir / "run_metadata.json").read_text())
  assert index["harness_execution"]["persistent_skills_dir"] == pools[0]
  # The interrupted run closed its outcome report and removed its staging.
  report = json.loads(
      (run_dir / f"outcome_report.{FIRST_RUN_TS}.json").read_text()
  )
  assert report["publication_gate_state"] == "interrupted"
  assert nested.tree(nested.output / ".staging") == ["my-model-ST/"]
  assert os.listdir(nested.locks) == []


def test_two_evaluations_do_not_share_the_lock_of_a_setting(nested, capsys):
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0
  assert nested.run("other-model/ST", SECOND_RUN_TS) == 0
  assert nested.run("my-model/IF", THIRD_RUN_TS) == 0

  capsys.readouterr()
  # The lock files that existed while the first task of each run was running:
  # one lock for each run, and no two runs used the same one.
  held = nested.lock_files[::2]
  assert all(len(files) == 1 for files in held), held
  assert len({files[0] for files in held}) == 3
  assert [files[0] for files in held] == [
      os.path.basename(eval_lock.eval_run_lock_path(str(nested.results / name)))
      for name in ("my-model/ST", "other-model/ST", "my-model/IF")
  ]
  # A finished run leaves no lock file behind.
  assert os.listdir(nested.locks) == []
  assert sorted(os.listdir(nested.results)) == ["my-model", "other-model"]
  assert sorted(os.listdir(nested.results / "my-model")) == ["IF", "ST"]


def test_a_setting_is_not_saved_inside_the_folder_of_a_run(nested, capsys):
  # A run made with --input was saved earlier under the name of the evaluation.
  assert nested.run("my-model", FIRST_RUN_TS) == 0
  before = nested.tree(nested.output)

  status = nested.run("my-model/ST", SECOND_RUN_TS)

  capsys.readouterr()
  assert isinstance(status, str)
  assert "Cannot save the run 'my-model/ST'" in status
  assert f"{nested.results / 'my-model'} is the folder of the run" in status
  assert "one run or a group of runs" in status
  # It stopped before anything was written.
  assert nested.tree(nested.output) == before
  assert os.listdir(nested.locks) == []
  assert len(nested.schedules) == 1


def test_a_run_is_not_saved_under_the_name_of_a_group(nested, capsys):
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0
  assert nested.run("my-model/MT", SECOND_RUN_TS) == 0
  before = nested.tree(nested.output)

  status = nested.run("my-model", THIRD_RUN_TS)

  capsys.readouterr()
  assert isinstance(status, str)
  assert "Cannot save the run 'my-model'" in status
  assert f"{nested.results / 'my-model'} is a group of runs" in status
  assert "(it holds my-model/MT, my-model/ST)" in status
  assert nested.tree(nested.output) == before
  assert os.listdir(nested.locks) == []
  assert len(nested.schedules) == 2


def test_a_run_and_a_setting_continue_under_their_own_names(nested, capsys):
  """The checks stop a new run only: a run and a setting that were started
  earlier are resumed under the same names."""
  assert nested.run("flat-run", FIRST_RUN_TS) == 0
  assert nested.run("my-model/ST", SECOND_RUN_TS) == 0

  assert nested.run("flat-run", THIRD_RUN_TS) == 0
  assert nested.schedules[-1].skipped_count == 2
  assert nested.run("my-model/ST", "20261128_130000_000000-dddddddd") == 0
  assert nested.schedules[-1].skipped_count == 2
  capsys.readouterr()


def test_a_run_folder_moved_into_the_folder_of_its_evaluation_continues(
    nested, capsys
):
  """A setting that was saved in a folder of its own, `my-model-ST`, is not
  found under the name `my-model/ST`. After its folder is moved there by
  hand, the finished cases are reused."""
  assert nested.run("my-model-ST", FIRST_RUN_TS) == 0
  (nested.results / "my-model").mkdir()
  os.rename(nested.results / "my-model-ST", nested.results / "my-model" / "ST")

  status = nested.run("my-model/ST", SECOND_RUN_TS)

  assert status == 0, capsys.readouterr().out
  assert nested.schedules[-1].skipped_count == 2
  assert len(nested.started) == 2
  index = json.loads(
      (nested.results / "my-model" / "ST" / "run_metadata.json").read_text()
  )
  # The index names the run by its folder; each invocation keeps the name it
  # ran under.
  assert index["eval_name"] == "my-model/ST"
  assert [run["eval_name"] for run in index["runs"]] == [
      "my-model-ST",
      "my-model/ST",
  ]


@pytest.mark.parametrize("eval_name", ("my-model/ST", "my-model/IF"))
def test_an_evaluation_is_not_continued_with_another_model(
    nested, capsys, eval_name
):
  """The setting that holds the results, and another setting of its name."""
  assert nested.run("my-model/ST", FIRST_RUN_TS) == 0
  before = nested.tree(nested.output)

  status = nested.run(eval_name, SECOND_RUN_TS, model_name="another-model")

  capsys.readouterr()
  assert status == (
      "The evaluation 'my-model' holds results of the model model, in"
      f" {nested.results / 'my-model' / 'ST'}. An evaluation is tied to one"
      " model. Use a different --eval_name to evaluate another-model."
  )
  # It stopped before anything was written: no run metadata, no outcome
  # report, no log folder and no staging.
  assert nested.tree(nested.output) == before
  assert os.listdir(nested.locks) == []
  assert len(nested.schedules) == 1
  assert len(nested.started) == 2
  # The model of the evaluation continues it, in the other setting as well.
  assert nested.run(eval_name, THIRD_RUN_TS) == 0


def test_a_run_of_an_input_dataset_is_not_continued_with_another_model(
    nested, capsys
):
  assert nested.run("flat-run", FIRST_RUN_TS) == 0
  before = nested.tree(nested.output)

  status = nested.run("flat-run", SECOND_RUN_TS, model_name="another-model")

  capsys.readouterr()
  assert status == (
      "The evaluation 'flat-run' holds results of the model model, in"
      f" {nested.results / 'flat-run'}. An evaluation is tied to one model."
      " Use a different --eval_name to evaluate another-model."
  )
  assert nested.tree(nested.output) == before
  # Under another name the other model is evaluated.
  assert nested.run("other-run", SECOND_RUN_TS, model_name="another-model") == 0


def test_the_same_model_with_another_setting_continues_in_its_folder(
    nested, capsys
):
  """A changed context window is not another model. The run continues in
  the same folder, and the results recorded under the other setting are not
  reused."""
  assert nested.run("my-model/ST", FIRST_RUN_TS, context_window=262144) == 0

  status = nested.run("my-model/ST", SECOND_RUN_TS, context_window=400000)

  assert status == 0, capsys.readouterr().out
  rerun = nested.schedules[-1]
  assert [task.do_inference for task in rerun.tasks] == [True, True]
  assert [case["state_at_start"] for case in rerun.selected_cases] == [
      "retry_required",
      "retry_required",
  ]
  run_dir = nested.results / "my-model" / "ST"
  assert _result_files(run_dir) == sorted(
      f"{sample}.{ts}.json"
      for sample in SAMPLES
      for ts in (FIRST_RUN_TS, SECOND_RUN_TS)
  )
  # The same setting again reuses what was recorded under it.
  assert nested.run("my-model/ST", THIRD_RUN_TS, context_window=400000) == 0
  assert nested.schedules[-1].skipped_count == 2
