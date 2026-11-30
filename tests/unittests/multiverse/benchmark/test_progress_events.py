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

"""Tests of the progress events a run reports to `multiverse eval`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import threading

import pandas as pd
import pytest

from multiverse.benchmark import progress_events
from multiverse.benchmark import runner
from multiverse.benchmark import worker
from multiverse.benchmark.endpoint_watch import endpoint_unreachable_message
from multiverse.benchmark.progress_events import ProgressEvents
from multiverse.benchmark.worker import WorkerOutcome
from multiverse.exceptions import TransientInfrastructureError
from multiverse.results import csv_report
from multiverse.results import summary
from multiverse.results.accounting import write_outcome_accounting
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION
from tests.unittests.multiverse.benchmark import test_runner
from tests.unittests.multiverse.benchmark import test_worker_checkpoint
from tests.unittests.multiverse.benchmark.test_worker_checkpoint import worker_case  # pylint: disable=unused-import

_MODEL = "model"


@pytest.fixture(name="pipe")
def _pipe():
  """A pipe whose ends are closed after the test, if they are still open."""
  read_fd, write_fd = os.pipe()
  yield read_fd, write_fd
  for descriptor in (read_fd, write_fd):
    with contextlib.suppress(OSError):
      os.close(descriptor)


def _reporter(write_fd: int) -> ProgressEvents:
  return ProgressEvents.from_environment(
      {progress_events.PROGRESS_FD_ENV: str(write_fd)}
  )


def _lines(read_fd: int) -> list[dict]:
  """The events written so far; the write end stays open."""
  os.set_blocking(read_fd, False)
  data = b""
  with contextlib.suppress(BlockingIOError):
    while chunk := os.read(read_fd, 65536):
      data += chunk
  return [json.loads(line) for line in data.splitlines()]


def _result(sample_id: str, **changes) -> dict:
  """A result file that the outcome accounting counts as scored."""
  result = {
      "sample_id": sample_id,
      "query": f"query of {sample_id}",
      "model_name": _MODEL,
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
  result.update(changes)
  return result


def _status(**statuses) -> dict:
  return {
      "dblevel": "scored",
      "final_response": "not_applicable",
      "instruction": "not_applicable",
      **statuses,
  }


# Each result with the verdict the display has to show for it.
_VERDICT_CASES = {
    "passes": (
        {},
        True,
        {"final_assertion": True, "db_state": True},
    ),
    "assertion_fails": (
        {"final_assertion_verdict": False},
        False,
        {"final_assertion": False, "db_state": True},
    ),
    "db_state_fails": (
        {"verifier_dblevel_verdict": False},
        False,
        {"final_assertion": True, "db_state": False},
    ),
    "final_response_fails": (
        {
            "verifier_dimension_status": _status(final_response="scored"),
            "verifier_final_response_verdict": False,
        },
        False,
        {"final_assertion": True, "db_state": True, "final_response": False},
    ),
    "instruction_passes": (
        {
            "verifier_dimension_status": _status(instruction="scored"),
            "verifier_instruction_verdict": True,
        },
        True,
        {"final_assertion": True, "db_state": True, "instruction": True},
    ),
    "all_four_pass": (
        {
            "verifier_dimension_status": _status(
                final_response="scored", instruction="scored"
            ),
            "verifier_final_response_verdict": True,
            "verifier_instruction_verdict": True,
        },
        True,
        {
            "final_assertion": True,
            "db_state": True,
            "final_response": True,
            "instruction": True,
        },
    ),
    "instruction_fails_after_three_passes": (
        {
            "verifier_dimension_status": _status(
                final_response="scored", instruction="scored"
            ),
            "verifier_final_response_verdict": True,
            "verifier_instruction_verdict": False,
        },
        False,
        {
            "final_assertion": True,
            "db_state": True,
            "final_response": True,
            "instruction": False,
        },
    ),
    "skipped": (
        {"skipped": True, "skip_kind": "transient_infra"},
        None,
        {},
    ),
    "a_check_ended_with_an_error": (
        {"verifier_dimension_status": _status(instruction="error")},
        None,
        {},
    ),
    "assertion_did_not_run": (
        {"final_assertion_verdict": None},
        None,
        {},
    ),
}


def _expected_checks(checks: dict) -> dict:
  return {name: checks.get(name) for name in progress_events.SUMMARY_CHECKS}


def test_without_the_variable_nothing_is_reported_or_computed(monkeypatch):
  def unexpected(*_args, **_kwargs):
    raise AssertionError("a run without a display must not do this work")

  monkeypatch.setattr(progress_events, "scheduled_case_outcome", unexpected)
  monkeypatch.setattr(progress_events, "model_statistics", unexpected)
  monkeypatch.setattr(progress_events.os, "write", unexpected)
  environment = {"OTHER": "1"}

  events = ProgressEvents.from_environment(environment)

  assert not events.enabled
  assert environment == {"OTHER": "1"}
  events.run_started(
      eval_name="run", action_models=["m"], scheduled=1, reused=0, workers=1
  )
  events.case_started("sample", "m")
  events.case_scoring("sample", "m")
  # The arguments are not looked at: None has none of their attributes.
  events.case_finished(None, None)
  events.notice("warning", "text")
  events.run_finished(None, None, None, summary_csv="/no/such.csv")


def test_the_reporter_takes_the_pipe_from_the_environment(pipe):
  _, write_fd = pipe
  os.set_inheritable(write_fd, True)
  environment = {progress_events.PROGRESS_FD_ENV: str(write_fd), "OTHER": "1"}

  events = ProgressEvents.from_environment(environment)

  assert events.enabled
  # Neither a container nor a helper process can report in the runner's name,
  # and a reader that stopped reading cannot hold up a worker.
  assert environment == {"OTHER": "1"}
  assert not os.get_inheritable(write_fd)
  assert not os.get_blocking(write_fd)


def test_a_descriptor_that_is_not_a_pipe_is_not_written_to(tmp_path):
  with open(tmp_path / "file", "wb") as regular_file:
    not_a_pipe = _reporter(regular_file.fileno())
    not_a_pipe.notice("warning", "text")
  read_fd, write_fd = os.pipe()
  os.close(read_fd)
  os.close(write_fd)

  assert not not_a_pipe.enabled
  assert (tmp_path / "file").read_bytes() == b""
  assert not _reporter(write_fd).enabled
  assert not ProgressEvents.from_environment(
      {progress_events.PROGRESS_FD_ENV: "not a number"}
  ).enabled


def test_every_event_is_one_versioned_json_line(pipe):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)

  events.run_started(
      eval_name="run-ST",
      action_models=("a", "b"),
      scheduled=7,
      reused=3,
      workers=4,
  )
  events.case_started("00001_task", "a")
  events.case_scoring("00001_task", "a")
  events.notice("warning", "The model endpoint no longer passes the check.")

  assert _lines(read_fd) == [
      {
          "v": 1,
          "event": "run_started",
          "eval_name": "run-ST",
          "action_models": ["a", "b"],
          "scheduled": 7,
          "reused": 3,
          "workers": 4,
      },
      {
          "v": 1,
          "event": "case_started",
          "sample_id": "00001_task",
          "action_model": "a",
      },
      {
          "v": 1,
          "event": "case_scoring",
          "sample_id": "00001_task",
          "action_model": "a",
      },
      {
          "v": 1,
          "event": "notice",
          "level": "warning",
          "text": "The model endpoint no longer passes the check.",
      },
  ]


def test_workers_report_from_their_threads_without_mixing_lines(pipe):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)
  received = []

  def read_all():
    with os.fdopen(read_fd, "rb", closefd=False) as stream:
      received.extend(stream.read().splitlines())

  def report(worker: int):
    for case in range(200):
      events.case_started(f"{worker:02d}-{case:03d}-{'x' * 40}", "model")

  reader = threading.Thread(target=read_all)
  reader.start()
  workers = [threading.Thread(target=report, args=(n,)) for n in range(8)]
  for worker in workers:
    worker.start()
  for worker in workers:
    worker.join()
  os.close(write_fd)
  reader.join(timeout=10)

  assert events.enabled
  samples = [json.loads(line)["sample_id"] for line in received]
  assert len(samples) == 1600
  assert len(set(samples)) == 1600


def test_a_reader_that_is_gone_ends_the_reporting_without_an_error(pipe):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)
  os.close(read_fd)

  events.case_started("sample", "model")

  assert not events.enabled
  events.case_started("sample", "model")


def test_a_reader_that_stopped_reading_cannot_block_a_worker(pipe):
  _, write_fd = pipe
  events = _reporter(write_fd)

  # Nothing reads the pipe. It fills, and the write that does not fit ends
  # the reporting where a blocking write would hang the worker forever.
  for _ in range(100_000):
    events.notice("warning", "x" * 1000)
    if not events.enabled:
      break

  assert not events.enabled


def test_an_event_that_cannot_be_built_ends_the_reporting(pipe):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)

  events.notice("warning", object())

  assert not events.enabled
  assert _lines(read_fd) == []


@pytest.mark.parametrize("name", _VERDICT_CASES)
def test_the_verdict_of_a_result(name):
  changes, passed, checks = _VERDICT_CASES[name]

  verdict = progress_events.result_verdict(_result("sample", **changes))

  assert verdict == {"passed": passed, "checks": _expected_checks(checks)}


def test_verdicts_add_up_to_the_counts_of_the_end_of_run_summary(tmp_path):
  """A case passes for the display exactly when the summary counts it."""
  run_dir = tmp_path / "run"
  run_dir.mkdir(parents=True)
  verdicts = []
  for position, (name, (changes, _, _)) in enumerate(_VERDICT_CASES.items()):
    sample_id = f"{position:05d}_{name}"
    result = _result(sample_id, **changes)
    (run_dir / f"{sample_id}.json").write_text(json.dumps(result))
    verdicts.append(progress_events.result_verdict(result))

  output = io.StringIO()
  with contextlib.redirect_stdout(output):
    csv_report.generate_csv("run", eval_dir=str(run_dir))
    csv_path = run_dir / "result_summary.csv"
    summary.summarize_results_from_csv(str(csv_path))
  counts = summary.model_statistics(pd.read_csv(csv_path))[_MODEL]

  scored = sum(verdict["passed"] is not None for verdict in verdicts)
  passed = sum(verdict["passed"] is True for verdict in verdicts)
  assert (scored, passed) == (7, 3)
  assert (counts["total"], counts["overall_pass"]) == (scored, passed)
  for name, key in progress_events.SUMMARY_CHECKS.items():
    applicable = [
        verdict["checks"][name]
        for verdict in verdicts
        if verdict["checks"][name] is not None
    ]
    assert counts[key]["total"] == len(applicable), name
    assert counts[key]["count"] == sum(applicable), name
  # The same two numbers are the line the user reads at the end of a run.
  printed = re.sub(r"\x1b\[[0-9;]*m", "", output.getvalue())
  assert re.search(
      rf"Pass Rate \(fully scored\)\s+{passed}/{scored} ", printed
  ), printed


def _task(result_path, sample_id: str, **fields) -> dict:
  return {
      "sample_id": sample_id,
      "action_model": "alias",
      "model_dir": _MODEL,
      "expected_result_path": str(result_path),
      **fields,
  }


def _write(path, result: dict):
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(result), encoding="utf-8")
  return path


def test_the_outcome_of_a_case_is_its_category_in_the_accounting(tmp_path):
  scored = _write(
      tmp_path / "scored.json",
      _result("scored", final_assertion_verdict=False),
  )
  skipped = _write(
      tmp_path / "skipped.json",
      _result(
          "skipped",
          skipped=True,
          skip_kind="transient_infra",
          failure_disposition={
              "disposition": "transient_infra",
              "error_kind": "provider_rate_limit",
          },
      ),
  )

  assert progress_events.case_outcome(_task(scored, "scored")) == {
      "outcome": "scored",
      "passed": False,
      "checks": _expected_checks({"final_assertion": False, "db_state": True}),
  }
  assert progress_events.case_outcome(_task(skipped, "skipped")) == {
      "outcome": "skipped",
      "reason": "provider_rate_limit",
      "passed": None,
      "checks": _expected_checks({}),
  }
  assert progress_events.case_outcome(
      _task(
          tmp_path / "missing.json",
          "failed",
          worker_status="error",
          publication_status="not_attempted",
      )
  ) == {
      "outcome": "failed",
      "reason": "worker_failed",
      "passed": None,
      "checks": _expected_checks({}),
  }


def test_case_finished_reports_the_published_result(pipe, tmp_path):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)
  task = _task(_write(tmp_path / "result.json", _result("sample")), "sample")

  events.case_started("sample", "alias")
  events.case_finished(
      WorkerOutcome("success", "sample", "alias"), {("sample", "alias"): task}
  )

  finished = _lines(read_fd)[-1]
  assert finished.pop("seconds") >= 0
  assert finished == {
      "v": 1,
      "event": "case_finished",
      "sample_id": "sample",
      "action_model": "alias",
      "outcome": "scored",
      "passed": True,
      "checks": _expected_checks({"final_assertion": True, "db_state": True}),
  }


def _selection(tmp_path):
  """A run with one reused case and four scheduled ones, one of each end."""
  eval_dir = tmp_path / "run"
  reused = _write(eval_dir / "reused.json", _result("reused"))
  scored = _write(
      eval_dir / "scored.json",
      _result("scored", final_assertion_verdict=False),
  )
  skipped = _write(
      eval_dir / "skipped.json",
      _result(
          "skipped",
          skipped=True,
          skip_kind="setup_infra",
          failure_disposition={
              "disposition": "setup_infra",
              "error_kind": "harness_server_startup",
          },
      ),
  )
  tasks = [
      _task(scored, "scored", worker_status="success"),
      _task(skipped, "skipped", worker_status="error"),
      _task(
          eval_dir / "failed.json",
          "failed",
          worker_status="error",
          publication_status="not_attempted",
      ),
      # No worker took this case: it has no worker status.
      _task(
          eval_dir / "waiting.json",
          "waiting",
          publication_status="not_attempted",
      ),
  ]
  selected_cases = [
      {
          "sample_id": "reused",
          "action_model": "alias",
          "model_dir": _MODEL,
          "scheduled": False,
          "state_at_start": "scored",
          "do_inference": False,
          "result_path_at_start": str(reused),
      },
      *[
          {
              "sample_id": task["sample_id"],
              "action_model": "alias",
              "model_dir": _MODEL,
              "scheduled": True,
              "state_at_start": "retry_required",
              "do_inference": True,
              "result_path_at_start": None,
          }
          for task in tasks
      ],
  ]
  with contextlib.redirect_stdout(io.StringIO()):
    outcome_report = write_outcome_accounting(
        str(tmp_path), "run", "20260727_000000_000000-abcdef12", tasks
    )
  declared_matrix = runner._declared_matrix_certification(
      selected_cases,
      outcome_report,
      runtime_build_attested=False,
      model_deployment_attested=False,
  )
  return selected_cases, outcome_report, declared_matrix


def test_the_totals_of_a_run_are_the_numbers_of_its_accounting(tmp_path):
  selected_cases, outcome_report, declared_matrix = _selection(tmp_path)

  totals = progress_events.run_totals(
      selected_cases, outcome_report, declared_matrix
  )

  # What the runner prints as scored/attempted, plus the reused case.
  assert outcome_report["scored"] == 1
  assert outcome_report["setup_infra"] == 1
  assert outcome_report["unresolved"] == 2
  assert totals == {
      "declared": 5,
      "scored": 2,
      "skipped": 1,
      "failed": 1,
      "not_started": 1,
  }


def test_an_incomplete_run_reports_its_accounting_and_no_summary(
    pipe, tmp_path
):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)

  events.run_finished(*_selection(tmp_path))

  assert _lines(read_fd) == [{
      "v": 1,
      "event": "run_finished",
      "declared": 5,
      "scored": 2,
      "skipped": 1,
      "failed": 1,
      "not_started": 1,
      "models": None,
  }]


def test_a_complete_run_reports_the_counts_of_its_summary(pipe, tmp_path):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)
  eval_dir = tmp_path / "run"
  scored_names = [
      name
      for name, (_, passed, _) in _VERDICT_CASES.items()
      if passed is not None
  ]
  selected_cases = []
  for position, name in enumerate(scored_names):
    sample_id = f"{position:05d}_{name}"
    path = _write(
        eval_dir / f"{sample_id}.json",
        _result(sample_id, **_VERDICT_CASES[name][0]),
    )
    selected_cases.append({
        "sample_id": sample_id,
        "action_model": "alias",
        "model_dir": _MODEL,
        "scheduled": False,
        "state_at_start": "scored",
        "do_inference": False,
        "result_path_at_start": str(path),
    })
  with contextlib.redirect_stdout(io.StringIO()):
    csv_report.generate_csv("run", eval_dir=str(eval_dir))
  csv_path = eval_dir / "result_summary.csv"
  counts = summary.model_statistics(pd.read_csv(csv_path))[_MODEL]

  events.run_finished(
      selected_cases,
      {"scored": 0},
      {"scored_case_count": len(scored_names)},
      summary_csv=str(csv_path),
  )

  finished = _lines(read_fd)[0]
  assert finished["declared"] == finished["scored"] == 7
  assert finished["models"] == [{
      # The summary names a model by its resolved name; the events name it as
      # the command did.
      "action_model": "alias",
      "scored": counts["total"],
      "passed": counts["overall_pass"],
      "checks": {
          "final_assertion": {"passed": 6, "total": 7},
          "db_state": {"passed": 6, "total": 7},
          "final_response": {"passed": 2, "total": 3},
          "instruction": {"passed": 2, "total": 3},
      },
  }]
  assert (finished["models"][0]["scored"], finished["models"][0]["passed"]) == (
      7,
      3,
  )


def test_a_summary_that_cannot_be_read_leaves_the_accounting(pipe, tmp_path):
  read_fd, write_fd = pipe
  events = _reporter(write_fd)

  events.run_finished(
      [], {}, {}, summary_csv=str(tmp_path / "result_summary.csv")
  )

  assert events.enabled
  assert _lines(read_fd)[0]["models"] is None


def test_a_worker_reports_the_start_of_a_case_and_of_its_verifiers(
    worker_case, pipe
):
  """The real worker, with the checkpoint and the publication of the runner."""
  read_fd, write_fd = pipe
  events = _reporter(write_fd)
  case = worker_case
  order = case.events

  def started(sample_id, action_model):
    order.append("started")
    events.case_started(sample_id, action_model)

  def scoring(sample_id, action_model):
    order.append("scoring")
    events.case_scoring(sample_id, action_model)

  case.tasks.put(case.spec)
  case.tasks.put(None)
  worker.run_task_worker(
      case.tasks,
      case.results,
      0,
      {"action": "model"},
      **test_worker_checkpoint._worker_kwargs(case),
      on_task_started=started,
      on_task_scoring=scoring,
  )
  # The result loop of the runner reports the case once it is published.
  events.case_finished(
      case.results.get_nowait(), {("sample", "action"): case.task}
  )

  assert order == [
      "started",
      "scoring",
      "scored",
      "teardown",
      "checkpoint",
      "queued",
  ]
  reported = _lines(read_fd)
  identity = {"sample_id": "sample", "action_model": "action"}
  assert reported[:2] == [
      {"v": 1, "event": "case_started", **identity},
      {"v": 1, "event": "case_scoring", **identity},
  ]
  assert reported[2].pop("seconds") >= 0
  assert reported[2] == {
      "v": 1,
      "event": "case_finished",
      **identity,
      "outcome": "scored",
      "passed": True,
      "checks": _expected_checks({"final_assertion": True, "db_state": True}),
  }


def test_a_worker_without_callbacks_runs_as_before(worker_case):
  test_worker_checkpoint._run(worker_case)

  assert worker_case.events == ["scored", "teardown", "checkpoint", "queued"]


def test_the_runner_reports_a_run_that_ends_on_a_lost_endpoint(
    pipe, monkeypatch
):
  """The real result loop and end of run, over the scripted run of the
  endpoint tests: three waiting cases, one of which ends as a vLLM skip."""
  read_fd, write_fd = pipe
  monkeypatch.setenv(progress_events.PROGRESS_FD_ENV, str(write_fd))
  scenario = test_runner.TestRunPlanPreflight(
      "test_a_lost_model_endpoint_ends_the_run_without_starting_more_cases"
  )

  code, _, _, written = scenario._run_with_one_vllm_skip(
      TransientInfrastructureError(
          error_kind="endpoint_unavailable",
          phase="vllm_local_preflight",
          detail="connection refused",
      )
  )

  assert code == 74
  reported = _lines(read_fd)
  assert [event["event"] for event in reported] == [
      "run_started",
      "notice",
      "case_finished",
      "run_finished",
  ]
  assert all(event["v"] == 1 for event in reported)
  started, notice, finished, ended = reported
  assert (started["scheduled"], started["reused"]) == (3, 0)
  assert started["action_models"] == ["claude_sonnet_5"]
  assert started["workers"] >= 1
  # The notice is the message the runner also writes, once.
  message = endpoint_unreachable_message(
      "vllm_local_preflight/endpoint_unavailable", 3
  )
  assert notice == {
      "v": 1,
      "event": "notice",
      "level": "warning",
      "text": message,
  }
  assert [line for line in written if "no longer passes" in line] == [
      "[Runner] " + message
  ]
  assert (finished["sample_id"], finished["outcome"]) == ("sample-0", "failed")
  assert finished["passed"] is None
  # The scripted accounting has three cases without a score and no summary.
  assert ended == {
      "v": 1,
      "event": "run_finished",
      "declared": 3,
      "scored": 0,
      "skipped": 0,
      "failed": 3,
      "not_started": 0,
      "models": None,
  }
  assert progress_events.PROGRESS_FD_ENV not in os.environ


def test_the_runner_reports_a_complete_run_after_its_summary(pipe, monkeypatch):
  """The real runner over the scripted complete run of the --samples tests."""
  read_fd, write_fd = pipe
  monkeypatch.setenv(progress_events.PROGRESS_FD_ENV, str(write_fd))
  scenario = test_runner.TestSamplesCliOverride(
      "test_cli_samples_overrides_env_var"
  )

  scenario.test_cli_samples_overrides_env_var()

  reported = _lines(read_fd)
  assert [event["event"] for event in reported] == [
      "run_started",
      "run_finished",
  ]
  assert reported[0]["eval_name"] == "test_eval"
  assert (reported[0]["scheduled"], reported[0]["reused"]) == (1, 0)
  # The scripted run writes no result_summary.csv, so the pass counts are
  # absent and the accounting is reported.
  assert reported[1] == {
      "v": 1,
      "event": "run_finished",
      "declared": 1,
      "scored": 1,
      "skipped": 0,
      "failed": 0,
      "not_started": 0,
      "models": None,
  }
