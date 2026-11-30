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

"""Tests for multiverse.benchmark.runner."""

import ast
from contextlib import ExitStack
from contextlib import nullcontext
from dataclasses import replace
import functools
import hashlib
import inspect
from itertools import product
import json
import os
import pathlib
from queue import Empty
from queue import Queue
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import call
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse_cli.release import APPROVED_TOOL_VERSION

from multiverse import config as multiverse_config
from multiverse.benchmark import runner as runner_mod
from multiverse.benchmark import worker as worker_mod
from multiverse.benchmark.run_plan import RunPlan
from multiverse.benchmark.runner import _attach_runner_log_to_unlogged_failures
from multiverse.benchmark.runner import _cleanup_interrupted_worker_pool
from multiverse.benchmark.runner import _reconcile_interrupted_publication_accounting
from multiverse.benchmark.runner import _remove_private_stage_tree
from multiverse.benchmark.runner import filter_samples
from multiverse.benchmark.runner import main
from multiverse.benchmark.worker import run_docker_for_sample
from multiverse.benchmark.worker import run_task_worker
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.task_preparation import prepare_task
from multiverse.harnesses.common import lifecycle as harness_lifecycle
from multiverse.harnesses.common.lifecycle import _write_harness_bootstrap_secret
from multiverse.harnesses.common.lifecycle import _write_harness_runtime_sample
from multiverse.harnesses.common.lifecycle import build_harness_eval_runtime
from multiverse.harnesses.common.lifecycle import start_harness_containers
from multiverse.providers import provider_capacity
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.paths import result_filename
from multiverse.results.publication import PublicationPlan
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION


def _run_plan(eval_name="eval", action_models=("model",)):
  return RunPlan(
      eval_name=eval_name,
      input_path="/datasets/tasks.parquet",
      sample_selector=None,
      agent="end_user_harness_agent",
      harness="openclaw",
      action_models=tuple(action_models),
      user_simulator_model="framework",
      verifier_model="verifier",
      image_name="eval-image",
      tool_version=APPROVED_TOOL_VERSION,
  )


def _publication_plan(stage_dir="/tmp/test-stage"):
  return PublicationPlan(
      stage_dir=stage_dir,
      stage_results_dir=f"{stage_dir}/results",
      stage_log_dir=f"{stage_dir}/logs",
      stage_result_path=f"{stage_dir}/results/result.json",
      final_result_path="/tmp/public-result.json",
  )


def _scored_payload(
    sample_id="sample",
    model_name="model",
    *,
    verifier_model="verifier",
    scoring_identity=None,
):
  identity = scoring_identity or {
      "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
      "verifier_model": verifier_model,
      "scoring_semantics": {
          "schema_version": SCORING_SEMANTICS_VERSION,
          "number_of_verifier_votes": 3,
      },
  }
  return {
      "sample_id": sample_id,
      "model_name": model_name,
      "scored_at": "2026-08-09T00:00:00Z",
      "verifier_model": verifier_model,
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
      "multiverse_scoring_identity": identity,
      "trajectory": [{"type": "ai"}],
  }


class TestHarnessRuntimeSample(unittest.TestCase):

  def test_projection_excludes_gold_verification_and_prior_results(self):
    sample = {
        "environment_config": {
            "available_services": [
                {"connector": "gridwell_mail", "tool": "send"},
                {"connector": "slick", "tool": "post"},
            ],
            "initialization": {"setup_code": "seed()"},
            "unexpected_secret": "must-not-cross-boundary",
        },
        "user_simulation_metadata": {
            "global_context_variables": (
                "context-secret-must-not-cross-boundary\n"
                "/// CURRENT DATETIME ///\n"
                "2026-02-22T05:46:00+13:00"
            )
        },
        "gold_trajectories": [
            {"steps": [{"function_call": {"name": "gridwell_mail_send_email"}}]}
        ],
        "verification": {"answer": "gold-secret"},
        "private_scores": {"score": 1},
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json") as source:
      json.dump(sample, source)
      source.flush()
      runtime_dir, runtime_path = _write_harness_runtime_sample(source.name)
    try:
      with open(runtime_path, encoding="utf-8") as file:
        payload = json.load(file)
      self.assertEqual(
          set(payload),
          {
              "runtime_payload_version",
              "simulation_local_datetime",
              "environment_config",
          },
      )
      self.assertEqual(payload["runtime_payload_version"], 2)
      self.assertEqual(
          payload["simulation_local_datetime"],
          "2026-02-22T05:46:00+13:00",
      )
      self.assertEqual(
          set(payload["environment_config"]),
          {"available_services", "initialization"},
      )
      self.assertEqual(
          payload["environment_config"]["available_services"],
          [
              {"connector": "gridwell_mail", "tool": "send"},
              {"connector": "slick", "tool": "post"},
          ],
      )
      serialized = json.dumps(payload)
      self.assertNotIn("gold-secret", serialized)
      self.assertNotIn("must-not-cross-boundary", serialized)
      self.assertNotIn("context-secret-must-not-cross-boundary", serialized)
      self.assertNotIn("private_scores", serialized)
    finally:
      import shutil

      shutil.rmtree(runtime_dir, ignore_errors=True)

  def test_bootstrap_secret_is_private_and_contains_only_the_value(self):
    with tempfile.TemporaryDirectory() as runtime_dir:
      path = _write_harness_bootstrap_secret(
          runtime_dir, "control.key", "a" * 32
      )
      self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
      with open(path, encoding="utf-8") as file:
        self.assertEqual(file.read(), "a" * 32)


class TestStructuredFailureHandoff(unittest.TestCase):

  def test_pre_container_failure_links_to_redacted_runner_log(self):
    with tempfile.TemporaryDirectory() as directory:
      runner_log = os.path.join(directory, "runner.log")
      with open(runner_log, "w", encoding="utf-8") as file:
        file.write("redacted startup traceback")
      tasks = [
          {"worker_status": "error", "log_path": None},
          {"worker_status": "error", "log_path": "/logs/sample.log"},
          {"worker_status": "success", "log_path": None},
      ]

      _attach_runner_log_to_unlogged_failures(tasks, runner_log)

    self.assertEqual(tasks[0]["log_path"], runner_log)
    self.assertEqual(tasks[0]["diagnostic_log_path"], runner_log)
    self.assertEqual(tasks[1]["log_path"], "/logs/sample.log")
    self.assertNotIn("diagnostic_log_path", tasks[1])
    self.assertIsNone(tasks[2]["log_path"])

  def test_exit_code_and_disposition_must_agree(self):
    from multiverse.benchmark import runner as runner_mod

    forged = (
        'OUTPUT_DISPOSITION_JSON: {"disposition":"security_failure",'
        '"error_kind":"trace_mismatch"}'
    )
    bound = worker_mod._bind_container_failure_disposition(1, forged)
    self.assertIsNone(worker_mod._parse_failure_disposition_marker(bound))
    self.assertEqual(
        worker_mod._parse_unresolved_failure_marker(bound),
        {
            "error_kind": "container_exit_unclassified",
            "phase": "evaluation_container",
        },
    )
    self.assertIn("Container exited with unclassified code 1", bound)
    # The mismatched security claim remains diagnostic text only; the first,
    # authoritative marker is the conservative unresolved fallback.
    self.assertIn(forged, bound)

  def test_matching_security_exit_code_preserves_typed_record(self):
    from multiverse.benchmark import runner as runner_mod

    marker = {
        "disposition": "security_failure",
        "error_kind": "trace_mismatch",
        "phase": "trace_reconciliation",
    }
    bound = worker_mod._bind_container_failure_disposition(
        72, "OUTPUT_DISPOSITION_JSON: " + json.dumps(marker)
    )
    self.assertEqual(
        worker_mod._parse_failure_disposition_marker(bound), marker
    )

  def test_matching_security_exit_preserves_non_authoritative_diagnostic(self):
    marker = {
        "disposition": "security_failure",
        "error_kind": "native_parent_invalid",
        "phase": "harness_boundary",
    }
    diagnostic = {
        "version": 1,
        "error_kind": "native_parent_invalid",
        "evidence": {"record_id": "record-2", "parent_id": "record-1"},
    }
    raw = (
        "OUTPUT_DISPOSITION_JSON: "
        + json.dumps(marker)
        + "\nOUTPUT_SECURITY_DIAGNOSTIC_JSON: "
        + json.dumps(diagnostic)
    )

    bound = worker_mod._bind_container_failure_disposition(72, raw)

    self.assertEqual(
        worker_mod._parse_failure_disposition_marker(bound), marker
    )
    self.assertIn("OUTPUT_SECURITY_DIAGNOSTIC_JSON:", bound)
    self.assertIn('"record_id": "record-2"', bound)
    self.assertEqual(
        worker_mod._parse_security_diagnostic_marker(
            bound, error_kind="native_parent_invalid"
        ),
        diagnostic,
    )

  def test_security_skeleton_retains_structured_diagnostic(self):
    marker = {
        "disposition": "security_failure",
        "error_kind": "native_parent_invalid",
        "phase": "harness_boundary",
    }
    diagnostic = {
        "version": 1,
        "error_kind": "native_parent_invalid",
        "evidence": {"record_id": "record-2", "parent_id": "record-1"},
    }
    error_detail = (
        "OUTPUT_DISPOSITION_JSON: "
        + json.dumps(marker)
        + "\nOUTPUT_SECURITY_DIAGNOSTIC_JSON: "
        + json.dumps(diagnostic)
    )

    with tempfile.TemporaryDirectory() as td:
      sample = os.path.join(td, "sample.json")
      with open(sample, "w", encoding="utf-8") as file:
        json.dump({"query": "q"}, file)
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        self.assertTrue(
            worker_mod._write_skeleton_result(
                "ev",
                "model",
                "sample-id",
                sample,
                error_detail,
                {"model": "model"},
            )
        )
      result_path = next(
          os.path.join(root, name)
          for root, _dirs, files in os.walk(os.path.join(td, "ev"))
          for name in files
          if name.endswith(".json")
      )
      with open(result_path, encoding="utf-8") as file:
        result = json.load(file)

    self.assertEqual(result["security_diagnostic"], diagnostic)

  def test_matching_unresolved_exit_preserves_bounded_reason(self):
    marker = {
        "error_kind": "terminal_finish_unknown",
        "phase": "opencode_harness",
    }
    bound = worker_mod._bind_container_failure_disposition(
        73,
        "OUTPUT_UNRESOLVED_JSON: "
        + json.dumps(marker)
        + "\nprivate diagnostic",
    )

    self.assertIsNone(worker_mod._parse_failure_disposition_marker(bound))
    self.assertEqual(worker_mod._parse_unresolved_failure_marker(bound), marker)
    self.assertIn("private diagnostic", bound)

  def test_malformed_or_extra_disposition_fields_are_rejected(self):
    from multiverse.benchmark import runner as runner_mod

    marker = {
        "disposition": "transient_infra",
        "error_kind": "rate_limit",
        "model_controlled": "yes",
    }
    bound = worker_mod._bind_container_failure_disposition(
        71, "OUTPUT_DISPOSITION_JSON: " + json.dumps(marker)
    )
    self.assertIsNone(worker_mod._parse_failure_disposition_marker(bound))
    self.assertEqual(
        worker_mod._parse_unresolved_failure_marker(bound),
        {
            "error_kind": "container_exit_unclassified",
            "phase": "evaluation_container",
        },
    )

  def test_container_disposition_survives_into_skeleton(self):
    from multiverse.benchmark import runner as runner_mod

    marker = {
        "disposition": "transient_infra",
        "provider": "gemini",
        "error_kind": "rate_limit",
        "http_status": 429,
        "phase": "model_call",
    }
    with tempfile.TemporaryDirectory() as td:
      sample = os.path.join(td, "sample.json")
      with open(sample, "w", encoding="utf-8") as file:
        json.dump({"query": "q"}, file)
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        worker_mod._write_skeleton_result(
            "ev",
            "gemini_3_5_flash",
            "sample-id",
            sample,
            "OUTPUT_DISPOSITION_JSON: "
            + json.dumps(marker)
            + "\nprivate diagnostic text",
            {"gemini_3_5_flash": "gemini-3.5-flash"},
            agent_type="end_user_harness_agent",
        )
      result_paths = []
      for root, _dirs, files in os.walk(os.path.join(td, "ev")):
        result_paths.extend(
            os.path.join(root, name) for name in files if name.endswith(".json")
        )
      self.assertEqual(len(result_paths), 1)
      with open(result_paths[0], encoding="utf-8") as file:
        result = json.load(file)
      self.assertEqual(result["failure_disposition"], marker)
      self.assertEqual(result["skip_kind"], "transient_infra")
      self.assertEqual(result["api_version"], APPROVED_TOOL_VERSION)
      self.assertEqual(result["agent"], "end_user_harness_agent")

  def test_skeleton_redacts_credentials_from_persisted_diagnostic(self):
    marker = {
        "disposition": "setup_infra",
        "provider": "openrouter",
        "error_kind": "authentication",
        "http_status": 401,
        "phase": "model_call",
    }
    secret = "sk-or-test-secret-value"
    with tempfile.TemporaryDirectory() as td:
      sample = os.path.join(td, "sample.json")
      with open(sample, "w", encoding="utf-8") as file:
        json.dump({"query": "q"}, file)
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        worker_mod._write_skeleton_result(
            "ev",
            "model",
            "sample-id",
            sample,
            "OUTPUT_DISPOSITION_JSON: "
            + json.dumps(marker)
            + f"\nprovider echoed {secret}",
            {"model": "model"},
            credential_values=(secret,),
        )
      result_path = next(
          path
          for root, _dirs, files in os.walk(os.path.join(td, "ev"))
          for name in files
          if name.endswith(".json")
          for path in [os.path.join(root, name)]
      )
      with open(result_path, encoding="utf-8") as file:
        serialized = file.read()
      self.assertNotIn(secret, serialized)
      self.assertIn("[REDACTED_CREDENTIAL]", serialized)

  def test_log_extractor_prefers_structured_marker(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.NamedTemporaryFile("w", delete=False) as log:
      log.write("earlier model text\n")
      log.write(
          'OUTPUT_DISPOSITION_JSON: {"disposition":"security_failure",'
          '"error_kind":"trace_mismatch"}\n'
      )
      path = log.name
    try:
      extracted = worker_mod._extract_error_from_log(path)
    finally:
      os.unlink(path)
    self.assertTrue(extracted.startswith("OUTPUT_DISPOSITION_JSON:"))
    self.assertNotIn("earlier model text", extracted)

  def test_log_extractor_preserves_bounded_raw_tail_without_traceback(self):
    with tempfile.NamedTemporaryFile("w", delete=False) as log:
      log.write("plain docker failure without traceback\n")
      path = log.name
    try:
      extracted = worker_mod._extract_error_from_log(path)
    finally:
      os.unlink(path)
    self.assertEqual(extracted, "plain docker failure without traceback")

  def test_security_prose_cannot_create_any_skeleton(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      sample = os.path.join(td, "sample.json")
      with open(sample, "w", encoding="utf-8") as file:
        json.dump({"query": "q"}, file)
      with patch.object(multiverse_config, "RESULTS_DIR", td):
        wrote = worker_mod._write_skeleton_result(
            "ev",
            "model",
            "sample-id",
            sample,
            "OUTPUT_SECURITY_INVALID: model-authored fake marker",
            {"model": "model"},
        )
      self.assertFalse(wrote)
      self.assertFalse(
          any(
              name.endswith(".json")
              for root, _dirs, files in os.walk(os.path.join(td, "ev"))
              for name in files
          )
      )


class TestOutcomeAccounting(unittest.TestCase):

  def _write_case(self, root, sample_id, model_dir, payload):
    path = os.path.join(root, f"{sample_id}.json")
    with open(path, "w", encoding="utf-8") as file:
      json.dump(
          {
              "sample_id": sample_id,
              "model_name": model_dir,
              **payload,
          },
          file,
      )
    return {
        "sample_id": sample_id,
        "action_model": model_dir,
        "model_dir": model_dir,
        "expected_result_path": path,
    }

  def test_terminal_categories_reconcile_exactly(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      tasks = [
          self._write_case(
              td,
              "scored",
              "model",
              {
                  **_scored_payload(sample_id="scored"),
                  "sample_id": "scored",
                  "model_name": "model",
                  "skipped": False,
              },
          )
      ]
      for sample_id, disposition, kind in (
          ("security", "security_failure", "trace_mismatch"),
          ("setup", "setup_infra", "invalid_api_key"),
          ("transient", "transient_infra", "rate_limit"),
      ):
        tasks.append(
            self._write_case(
                td,
                sample_id,
                "model",
                {
                    "skipped": True,
                    "skip_kind": disposition,
                    "failure_disposition": {
                        "disposition": disposition,
                        "error_kind": kind,
                    },
                },
            )
        )
      report = runner_mod._write_outcome_accounting(td, "eval", "run", tasks)
    self.assertEqual(report["attempted"], 4)
    self.assertEqual(report["scored"], 1)
    self.assertEqual(report["ordinary_model_outcome"], 1)
    self.assertEqual(report["security_invalid"], 1)
    self.assertEqual(report["setup_infra"], 1)
    self.assertEqual(report["transient_infra"], 1)
    self.assertEqual(report["unresolved"], 0)
    self.assertTrue(report["reconciled"])
    self.assertFalse(report["aggregate_complete"])
    self.assertFalse(report["publication_gate_passed"])

  def test_missing_result_blocks_publication(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      report = runner_mod._write_outcome_accounting(
          td,
          "eval",
          "run",
          [{
              "sample_id": "missing",
              "action_model": "model",
              "model_dir": "model",
              "expected_result_path": os.path.join(td, "missing.json"),
          }],
      )
    self.assertEqual(report["unresolved"], 1)
    self.assertFalse(report["publication_gate_passed"])
    self.assertEqual(report["cases"][0]["reason"], "result_missing")

  def test_worker_owned_unresolved_reason_is_reported_without_a_skip(self):
    from multiverse.benchmark import runner as runner_mod

    task = {
        "sample_id": "sample",
        "action_model": "model",
        "model_dir": "model",
        "expected_result_path": "/does/not/exist.json",
        "publication_status": "not_attempted",
        "worker_status": "error",
        "error_message": (
            "OUTPUT_UNRESOLVED_JSON: "
            '{"error_kind":"worker_exception","phase":"host_worker"}'
            "\nprivate diagnostic"
        ),
    }
    with tempfile.TemporaryDirectory() as td:
      report = runner_mod._write_outcome_accounting(td, "eval", "run", [task])

    self.assertEqual(report["attempted"], 1)
    self.assertEqual(report["scored"], 0)
    self.assertEqual(report["unresolved"], 1)
    self.assertEqual(report["security_invalid"], 0)
    self.assertEqual(report["setup_infra"], 0)
    self.assertEqual(report["transient_infra"], 0)
    self.assertEqual(
        report["cases"][0]["unresolved_failure"],
        {"error_kind": "worker_exception", "phase": "host_worker"},
    )
    self.assertEqual(report["cases"][0]["reason"], "worker_exception")
    self.assertFalse(report["publication_gate_passed"])

  def test_scorer_failure_is_typed_on_exact_unresolved_case(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      task = self._write_case(
          td,
          "sample",
          "action-model",
          {
              "trajectory": [{"type": "ai", "data": {"content": "x"}}],
              "verifier_dimension_status": {"dblevel": "error"},
          },
      )
      task.update({
          "eval_name": "eval",
          "verifier_model": "gemini-3.1-pro-preview",
          "harness": "openclaw",
          "agent": "end_user_harness_agent",
          "scorer_failure": {
              "error_kind": "authentication",
              "provider": "google",
              "http_status": 401,
              "reason": "verifier provider failure (authentication, HTTP 401)",
          },
      })
      report = runner_mod._write_outcome_accounting(td, "eval", "run", [task])

    self.assertFalse(report["publication_gate_passed"])
    case = report["cases"][0]
    self.assertEqual(case["category"], "unresolved")
    self.assertEqual(case["reason"], "scorer_failure")
    self.assertEqual(case["verifier_model"], "gemini-3.1-pro-preview")
    self.assertEqual(case["scorer_failure"]["sample_id"], "sample")
    self.assertEqual(case["scorer_failure"]["eval_name"], "eval")
    self.assertEqual(case["scorer_failure"]["provider"], "google")
    self.assertEqual(case["scorer_failure"]["http_status"], 401)


class TestRunPlanPreflight(unittest.TestCase):

  def _run_preworker_interrupt(
      self,
      *,
      interrupt_phase: str,
      fail_stage_cleanup: bool = False,
  ) -> tuple[dict, list[str]]:
    from pathlib import Path

    harness = "hermes" if interrupt_phase == "hermes_baseline" else None
    plan = RunPlan(
        eval_name="preworker-interrupt",
        input_path="/datasets/tasks.parquet",
        sample_selector=None,
        agent="end_user_harness_agent" if harness else "bare_harness_agent",
        harness=harness,
        action_models=("gemini_3_1_pro_high",),
        user_simulator_model="gemini_3_1_pro_high",
        verifier_model="gemini_3_1_pro_high",
        image_name="eval-image",
        tool_version=APPROVED_TOOL_VERSION,
    )
    args = SimpleNamespace(
        harness=harness,
        input=plan.input_path,
        eval_name=plan.eval_name,
        action_model=plan.action_models[0],
        user_simulator_model=plan.user_simulator_model,
        verifier_model=plan.verifier_model,
        samples=None,
        image_name=plan.image_name,
        force=interrupt_phase == "force_schedule",
        force_score=False,
        limit=None,
        hermes_self_improving=harness == "hermes",
        hermes_curator_cadence="per_eval" if harness == "hermes" else None,
        hermes_persistent_skills=None,
        max_concurrency=4,
    )
    snapshot = SimpleNamespace(
        credential_values=("preworker-secret",),
        value=MagicMock(return_value=None),
    )
    selected_case = {
        "sample_id": "sample",
        "action_model": "gemini_3_1_pro_high",
        "model_dir": "gemini-3.1-pro-preview",
        "harness": harness,
        "agent": plan.agent,
        "scheduled": True,
        "do_inference": True,
        "state_at_start": "missing",
        "selection_ordinal": 1,
    }
    schedule = SimpleNamespace(
        tasks=(),
        cases=(selected_case,),
        selected_cases=(selected_case,),
        skipped_count=0,
    )

    with tempfile.TemporaryDirectory() as td:
      root = Path(td)
      results_dir = root / "results"
      output_dir = root / "output"
      logs_dir = root / "logs"
      sample_path = root / "sample.json"
      sample_path.write_text("{}", encoding="utf-8")
      run_metadata = {
          "dataset_sha256": "d" * 64,
          "git_commit": "f" * 40,
          "git_dirty": False,
      }
      contexts = [
          patch.object(
              runner_mod.sample_extraction,
              "resolve_input_reference",
              return_value=plan.input_path,
          ),
          patch.object(
              runner_mod, "validate_vllm_selection", return_value=None
          ),
          patch.object(runner_mod, "_preflight_sample_selection"),
          patch.object(runner_mod.RunPlan, "from_args", return_value=plan),
          patch.object(
              runner_mod, "create_credential_snapshot", return_value=snapshot
          ),
          patch.object(runner_mod, "install_credential_snapshot"),
          patch.object(
              runner_mod, "_model_route_fingerprints", return_value={}
          ),
          patch.object(
              runner_mod, "preflight_selected_vllm", return_value=None
          ),
          patch.object(
              runner_mod, "_freeze_primary_runtime_images", return_value={}
          ),
          patch.object(runner_mod, "cleanup_orphan_containers"),
          patch.object(runner_mod, "configure_runtime_images"),
          patch.object(
              runner_mod, "_write_run_metadata", return_value=run_metadata
          ),
          patch.object(
              runner_mod,
              "_persisted_run_input_evidence_complete",
              return_value=True,
          ),
          patch.object(runner_mod, "_print_api_key_for_model"),
          patch.object(runner_mod, "load_dataset_tasks", return_value=[{}]),
          patch.object(runner_mod.sample_extraction, "assign_sample_ids"),
          patch.object(
              runner_mod,
              "filter_samples",
              return_value=[{"sample_id": "sample"}],
          ),
          patch.object(
              runner_mod.sample_extraction,
              "dataset_dir",
              return_value=str(root / "samples"),
          ),
          patch.object(runner_mod, "_record_dataset_sample_dir"),
          patch.object(
              runner_mod.sample_extraction,
              "write_sample",
              return_value=str(sample_path),
          ),
          patch.object(
              runner_mod,
              "canonical_model_name",
              return_value="gemini-3.1-pro-preview",
          ),
          patch.object(runner_mod, "_update_run_snapshot"),
          patch.object(multiverse_config, "RESULTS_DIR", str(results_dir)),
          patch.object(multiverse_config, "OUTPUT_DIR", str(output_dir)),
          patch.object(multiverse_config, "LOGS_DIR", str(logs_dir)),
          patch.object(
              multiverse_config, "SAMPLES_DIR", str(root / "samples-root")
          ),
          patch.object(runner_mod, "_TERMINATION_SIGNAL", None),
      ]
      if interrupt_phase == "force_schedule":
        contexts.append(
            patch.object(
                runner_mod, "build_schedule", side_effect=KeyboardInterrupt
            )
        )
      else:
        contexts.extend([
            patch.object(runner_mod, "build_schedule", return_value=schedule),
            patch.object(
                runner_mod,
                "_snapshot_hermes_skill_files",
                side_effect=KeyboardInterrupt,
            ),
        ])
      if fail_stage_cleanup:
        contexts.append(
            patch.object(
                runner_mod,
                "_remove_private_stage_tree",
                side_effect=PermissionError(
                    "cannot remove preworker-secret private stage"
                ),
            )
        )

      with ExitStack() as stack:
        for context in contexts:
          stack.enter_context(context)
        with self.assertRaises(SystemExit) as raised:
          runner_mod.main(args)

      self.assertEqual(raised.exception.code, 130)
      report_path = (
          results_dir
          / plan.eval_name
          / f"outcome_report.{runner_mod.RUN_TIMESTAMP}.json"
      )
      report = json.loads(report_path.read_text(encoding="utf-8"))
      staged = [
          str(path) for path in (output_dir / ".staging").glob("**/*-p*-*")
      ]
      return report, staged

  def test_force_schedule_interrupt_records_failed_private_stage_cleanup(self):
    report, staged = self._run_preworker_interrupt(
        interrupt_phase="force_schedule", fail_stage_cleanup=True
    )

    self.assertEqual(
        report["publication_gate_state"], "interrupted_cleanup_failed"
    )
    self.assertEqual(report["interruption"]["cleanup_status"], "failed")
    self.assertNotIn(
        "preworker-secret",
        report["interruption"]["cleanup_failure_reason"],
    )
    self.assertTrue(staged)

  def test_hermes_baseline_interrupt_records_exact_cases_and_removes_stage(
      self,
  ):
    report, staged = self._run_preworker_interrupt(
        interrupt_phase="hermes_baseline"
    )

    self.assertEqual(report["publication_gate_state"], "interrupted")
    self.assertEqual(report["interruption"]["cleanup_status"], "complete")
    self.assertEqual(len(report["cases"]), 1)
    self.assertEqual(report["cases"][0]["sample_id"], "sample")
    self.assertFalse(staged)

  def test_runner_rejects_force_and_force_score_before_other_preflight(self):
    from multiverse.benchmark import runner as runner_mod

    with self.assertRaisesRegex(SystemExit, "mutually exclusive"):
      runner_mod.main(SimpleNamespace(force=True, force_score=True))

  def test_host_key_resolution_log_contains_no_secret_derived_data(self):
    from multiverse.benchmark import runner as runner_mod

    secret = "credential-with-unique-tail-Q8w6"
    with (
        patch.object(
            runner_mod,
            "get_model_configuration",
            return_value=SimpleNamespace(api_key_env="GEMINI_API_KEY"),
        ),
        patch.object(runner_mod, "get_model_api_key", return_value=secret),
        patch("builtins.print") as printer,
    ):
      runner_mod._print_api_key_for_model("verifier", "gemini-test")

    printer.assert_called_once_with(
        "[api_key:verifier] gemini-test: env_var=GEMINI_API_KEY → configured"
    )
    rendered = str(printer.call_args)
    self.assertNotIn(secret, rendered)
    self.assertNotIn(secret[-4:], rendered)
    self.assertNotIn(str(len(secret)), rendered)

  def test_curator_usage_accounting_sums_reported_calls_and_marks_gaps(self):
    from multiverse.benchmark import runner as runner_mod

    reported = {
        "schema_version": 1,
        "status": "reported",
        "source": "hermes_state_db_profile_delta",
        **{field: 0 for field in runner_mod._CURATOR_USAGE_FIELDS},
    }
    reported.update({
        "input_tokens": 20,
        "output_tokens": 5,
        "uncached_input_tokens": 20,
        "api_call_count": 1,
        "message_count": 2,
        "total_tokens": 25,
        "model_calls": 1,
    })
    report = runner_mod._curator_usage_accounting(
        [
            {"cadence": "per_n_samples", "usage": reported},
            {
                "cadence": "per_eval",
                "usage": {
                    "schema_version": 1,
                    "status": "unavailable",
                    "source": "hermes_state_db_profile_delta",
                    "reason": "state_db_unreadable",
                },
            },
        ],
        applicable=True,
    )

    self.assertEqual(report["status"], "partial")
    self.assertEqual(report["event_count"], 2)
    self.assertEqual(report["reported_event_count"], 1)
    self.assertEqual(report["totals"]["total_tokens"], 25)
    self.assertEqual(report["totals"]["model_calls"], 1)
    self.assertEqual(report["events"][1]["usage"]["status"], "unavailable")

  def test_failed_per_eval_curator_durably_blocks_csv_publication(self):
    from dataclasses import replace
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    plan = replace(
        _run_plan(action_models=("claude_sonnet_5",)), harness="hermes"
    )
    args = SimpleNamespace(
        harness="hermes",
        input=plan.input_path,
        eval_name=plan.eval_name,
        action_model=plan.action_models[0],
        user_simulator_model=plan.user_simulator_model,
        verifier_model=plan.verifier_model,
        samples=None,
        image_name=plan.image_name,
        force=False,
        force_score=False,
        limit=None,
        hermes_self_improving=True,
        hermes_curator_cadence="per_eval",
        hermes_persistent_skills=None,
        max_concurrency=4,
    )
    snapshot = SimpleNamespace(
        credential_values=("curator-secret",),
        value=MagicMock(return_value=None),
        view_for_model=MagicMock(
            return_value=SimpleNamespace(env_file="/tmp/model.env")
        ),
    )
    declared = {
        "fully_scored": True,
        "current_input_identity_attested": True,
        "semantic_input_compatibility_attested": True,
        "scoring_input_compatibility_attested": True,
        "exact_current_input_identity_attested": True,
        "mixed_inference_provenance": False,
        "model_deployment_attested": True,
        "publication_compatible": True,
        "certified": True,
    }
    selected_case = {
        "sample_id": "sample",
        "action_model": "model",
        "model_dir": "model",
        "scheduled": False,
        "do_inference": False,
        "state_at_start": "scored",
        "result_path_at_start": "/public/sample.json",
        "selection_ordinal": 1,
    }
    snapshot_updates = []

    with tempfile.TemporaryDirectory() as td:
      outcome_path = Path(td) / "outcome.json"

      def write_outcome(*_args, **kwargs):
        payload = {
            "schema_version": 1,
            "eval_name": plan.eval_name,
            "run_ts": runner_mod.RUN_TIMESTAMP,
            "attempted": 0,
            "scored": 0,
            "ordinary_model_outcome": 0,
            "security_invalid": 0,
            "setup_infra": 0,
            "transient_infra": 0,
            "unresolved": 0,
            "worker_failed": 0,
            "terminal_total": 0,
            "reconciled": True,
            "aggregate_complete": False,
            "scheduled_publication_gate_passed": False,
            "publication_gate_passed": False,
            "publication_gate_state": "provisional",
            "cells": [],
            "cases": [],
            "curator_finalization": dict(kwargs["curator_finalization"]),
        }
        outcome_path.write_text(json.dumps(payload), encoding="utf-8")
        return {**payload, "path": str(outcome_path)}

      run_metadata = {
          "dataset_sha256": "d" * 64,
          "git_commit": "f" * 40,
          "git_dirty": False,
      }
      schedule = SimpleNamespace(
          tasks=(),
          cases=(),
          selected_cases=(selected_case,),
          skipped_count=1,
      )
      contexts = [
          patch.object(
              runner_mod.sample_extraction,
              "resolve_input_reference",
              return_value=plan.input_path,
          ),
          patch.object(runner_mod, "_preflight_sample_selection"),
          patch.object(runner_mod.RunPlan, "from_args", return_value=plan),
          patch.object(
              runner_mod,
              "create_credential_snapshot",
              return_value=snapshot,
          ),
          patch.object(runner_mod, "install_credential_snapshot"),
          patch.object(
              runner_mod,
              "preflight_selected_vllm",
              return_value=None,
          ),
          patch.object(
              runner_mod, "_freeze_primary_runtime_images", return_value={}
          ),
          patch.object(runner_mod, "cleanup_orphan_containers"),
          patch.object(runner_mod, "configure_runtime_images"),
          patch.object(
              runner_mod, "_write_run_metadata", return_value=run_metadata
          ),
          patch.object(
              runner_mod, "_run_input_evidence_complete", return_value=True
          ),
          patch.object(
              runner_mod,
              "_persisted_run_input_evidence_complete",
              return_value=True,
          ),
          patch.object(runner_mod, "_print_api_key_for_model"),
          patch.object(runner_mod, "load_dataset_tasks", return_value=[{}]),
          patch.object(runner_mod.sample_extraction, "assign_sample_ids"),
          patch.object(runner_mod, "filter_samples", return_value=[{}]),
          patch.object(
              runner_mod.sample_extraction,
              "dataset_dir",
              return_value=str(Path(td) / "samples"),
          ),
          patch.object(runner_mod, "_record_dataset_sample_dir"),
          patch.object(
              runner_mod.sample_extraction,
              "write_sample",
              return_value=str(Path(td) / "sample.json"),
          ),
          patch.object(
              runner_mod, "canonical_model_name", return_value="model"
          ),
          patch.object(runner_mod, "build_schedule", return_value=schedule),
          patch.object(
              runner_mod,
              "_finalize_staged_tasks",
              return_value={"published": 0, "failed": 0},
          ),
          patch.object(runner_mod, "_attach_runner_log_to_unlogged_failures"),
          patch.object(
              runner_mod,
              "run_docker",
              return_value=MagicMock(returncode=0),
          ),
          patch.object(runner_mod, "write_skip_report", return_value=None),
          patch.object(
              runner_mod,
              "_write_outcome_accounting",
              side_effect=write_outcome,
          ),
          patch.object(
              runner_mod,
              "_declared_matrix_certification",
              return_value=declared,
          ),
          patch.object(
              runner_mod,
              "_persisted_run_certification_matches",
              return_value=False,
          ),
          patch.object(
              runner_mod,
              "_update_run_snapshot",
              side_effect=lambda *a: snapshot_updates.append(a[3]),
          ),
          patch.object(runner_mod, "_record_run_timing"),
          patch.object(
              multiverse_config, "RESULTS_DIR", str(Path(td) / "results")
          ),
          patch.object(
              multiverse_config, "OUTPUT_DIR", str(Path(td) / "output")
          ),
          patch.object(multiverse_config, "LOGS_DIR", str(Path(td) / "logs")),
          patch.object(
              multiverse_config, "SAMPLES_DIR", str(Path(td) / "samples-root")
          ),
          patch.object(runner_mod.tqdm, "write"),
      ]
      with ExitStack() as stack:
        run_curator = stack.enter_context(
            patch(
                "multiverse.harnesses.hermes.backend.run_persistent_curator_pass",
                side_effect=RuntimeError("provider echoed curator-secret"),
            )
        )
        for context in contexts:
          stack.enter_context(context)
        generate_csv = stack.enter_context(
            patch.object(runner_mod, "_generate_csv_for_pending_gate")
        )
        stack.enter_context(self.assertRaises(SystemExit))
        runner_mod.main(args)

      generate_csv.assert_not_called()
      run_curator.assert_called_once()
      curator_call = run_curator.call_args.kwargs
      self.assertEqual(curator_call["model"], "anthropic/claude-sonnet-5")
      self.assertEqual(
          curator_call["model_info"],
          runner_mod.get_model_configuration("claude_sonnet_5"),
      )
      self.assertEqual(curator_call["env_file"], "/tmp/model.env")
      snapshot.view_for_model.assert_called_once_with("claude_sonnet_5")
      persisted = json.loads(outcome_path.read_text(encoding="utf-8"))
      finalization = persisted["curator_finalization"]
      self.assertEqual(finalization["status"], "failed")
      self.assertEqual(
          finalization["scope"], "curator_process_and_llm_completion"
      )
      self.assertEqual(finalization["usage"]["status"], "partial")
      self.assertEqual(finalization["usage"]["event_count"], 1)
      self.assertEqual(
          finalization["usage"]["events"][0]["usage"]["status"],
          "unavailable",
      )
      self.assertNotIn("curator-secret", finalization["reason"])
      self.assertFalse(persisted["publication_gate_passed"])
      certifications = [
          update["certification"]
          for update in snapshot_updates
          if "certification" in update
      ]
      self.assertTrue(certifications)
      self.assertEqual(certifications[-1]["curator_finalization"], finalization)
      self.assertFalse(
          certifications[-1]["criteria"]["aggregate_publication_gate_passed"]
      )

  def _run_with_one_vllm_skip(self, second_endpoint_check):
    """Runs the runner over three waiting cases and one reported vLLM skip.

    The workers are mocks, so no case is taken from the queue. The endpoint
    check passes at the start of the run; `second_endpoint_check` is what it
    does when the runner repeats it after the skip.

    Returns the exit status, the task queue, the endpoint check mock and the
    lines the runner wrote.
    """
    plan = replace(
        _run_plan(action_models=("claude_sonnet_5",)),
        harness=None,
        agent="bare_harness_agent",
    )
    args = SimpleNamespace(
        harness=None,
        input=plan.input_path,
        eval_name=plan.eval_name,
        action_model=plan.action_models[0],
        user_simulator_model=plan.user_simulator_model,
        verifier_model=plan.verifier_model,
        samples=None,
        image_name=plan.image_name,
        force=False,
        force_score=False,
        limit=None,
        hermes_self_improving=False,
        hermes_curator_cadence=None,
        hermes_persistent_skills=None,
        max_concurrency=4,
    )
    snapshot = SimpleNamespace(
        credential_values=(),
        value=MagicMock(return_value=None),
        view_for_model=MagicMock(
            return_value=SimpleNamespace(env_file="/tmp/model.env")
        ),
    )
    routing = {
        "schema_version": 1,
        "provider": "vllm",
        "profile": "local",
        "trust": "user_managed_unattested",
        "configured_models": ["served-model"],
        "endpoints": [],
        "fingerprint": "a" * 64,
    }
    declared = {
        "fully_scored": False,
        "current_input_identity_attested": True,
        "semantic_input_compatibility_attested": True,
        "scoring_input_compatibility_attested": True,
        "exact_current_input_identity_attested": True,
        "mixed_inference_provenance": False,
        "model_deployment_attested": False,
        "publication_compatible": False,
        "certified": False,
    }
    cases = tuple(
        {
            "sample_id": f"sample-{index}",
            "action_model": "claude_sonnet_5",
            "model_dir": "model",
            "scheduled": True,
            "do_inference": True,
            "state_at_start": "missing",
            "result_path_at_start": None,
            "selection_ordinal": index,
        }
        for index in range(3)
    )
    waiting = tuple(
        SimpleNamespace(sample_id=case["sample_id"]) for case in cases
    )
    schedule = SimpleNamespace(
        tasks=waiting, cases=cases, selected_cases=cases, skipped_count=0
    )
    task_queue = Queue()
    results_queue = Queue()
    failed_case = worker_mod.WorkerOutcome(
        "error",
        "sample-0",
        "claude_sonnet_5",
        None,
        "OUTPUT_DISPOSITION_JSON: "
        + json.dumps(
            {
                "disposition": "transient_infra",
                "error_kind": "upstream_5xx",
                "http_status": 500,
                "phase": "model_call",
                "provider": "vllm",
            },
            sort_keys=True,
        ),
    )
    worker_thread = MagicMock()
    worker_thread.is_alive.return_value = False

    def make_thread(*_args, kwargs=None, **_options):
      # The first worker ran the failed case. As the real worker does, it
      # checkpoints the case before it reports it and before it would take
      # another one. Every other thread of the runner does nothing.
      checkpoint = (kwargs or {}).get("on_task_completed")
      if checkpoint is not None and worker_thread.start.side_effect is None:

        def run_failed_case():
          worker_thread.start.side_effect = lambda: None
          checkpoint(failed_case)
          results_queue.put(failed_case)

        worker_thread.start.side_effect = run_failed_case
      return worker_thread

    with tempfile.TemporaryDirectory() as td:
      outcome_path = os.path.join(td, "outcome.json")

      def write_outcome(*_args, **_kwargs):
        payload = {
            "schema_version": 1,
            "eval_name": plan.eval_name,
            "run_ts": runner_mod.RUN_TIMESTAMP,
            "attempted": 0,
            "scored": 0,
            "ordinary_model_outcome": 0,
            "security_invalid": 0,
            "setup_infra": 0,
            "transient_infra": 0,
            "unresolved": 3,
            "worker_failed": 3,
            "terminal_total": 0,
            "reconciled": True,
            "aggregate_complete": False,
            "scheduled_publication_gate_passed": False,
            "publication_gate_passed": False,
            "publication_gate_state": "provisional",
            "cells": [],
            "cases": [],
        }
        with open(outcome_path, "w", encoding="utf-8") as handle:
          json.dump(payload, handle)
        return {**payload, "path": outcome_path}

      contexts = [
          patch.object(
              runner_mod.sample_extraction,
              "resolve_input_reference",
              return_value=plan.input_path,
          ),
          patch.object(runner_mod, "_preflight_sample_selection"),
          patch.object(runner_mod.RunPlan, "from_args", return_value=plan),
          patch.object(
              runner_mod, "create_credential_snapshot", return_value=snapshot
          ),
          patch.object(runner_mod, "install_credential_snapshot"),
          patch.object(
              runner_mod, "_freeze_primary_runtime_images", return_value={}
          ),
          patch.object(runner_mod, "cleanup_orphan_containers"),
          patch.object(runner_mod, "configure_runtime_images"),
          patch.object(
              runner_mod,
              "_write_run_metadata",
              return_value={
                  "dataset_sha256": "d" * 64,
                  "git_commit": "f" * 40,
                  "git_dirty": False,
              },
          ),
          patch.object(
              runner_mod, "_run_input_evidence_complete", return_value=True
          ),
          patch.object(
              runner_mod,
              "_persisted_run_input_evidence_complete",
              return_value=True,
          ),
          patch.object(runner_mod, "_print_api_key_for_model"),
          patch.object(runner_mod, "load_dataset_tasks", return_value=[{}]),
          patch.object(runner_mod.sample_extraction, "assign_sample_ids"),
          patch.object(runner_mod, "filter_samples", return_value=[{}]),
          patch.object(
              runner_mod.sample_extraction,
              "dataset_dir",
              return_value=os.path.join(td, "samples"),
          ),
          patch.object(runner_mod, "_record_dataset_sample_dir"),
          patch.object(
              runner_mod.sample_extraction,
              "write_sample",
              return_value=os.path.join(td, "sample.json"),
          ),
          patch.object(
              runner_mod, "canonical_model_name", return_value="model"
          ),
          patch.object(runner_mod, "build_schedule", return_value=schedule),
          patch.object(
              runner_mod,
              "_finalize_staged_tasks",
              return_value={"published": 0, "failed": 3},
          ),
          patch.object(runner_mod, "_attach_runner_log_to_unlogged_failures"),
          patch.object(
              runner_mod, "run_docker", return_value=MagicMock(returncode=0)
          ),
          patch.object(runner_mod, "write_skip_report", return_value=None),
          patch.object(
              runner_mod, "_write_outcome_accounting", side_effect=write_outcome
          ),
          patch.object(
              runner_mod,
              "_declared_matrix_certification",
              return_value=declared,
          ),
          patch.object(
              runner_mod,
              "_persisted_run_certification_matches",
              return_value=True,
          ),
          patch.object(
              runner_mod,
              "_finalize_outcome_accounting",
              side_effect=lambda outcome_report, *_a, **_k: outcome_report,
          ),
          patch.object(runner_mod, "_update_run_snapshot"),
          patch.object(runner_mod, "_record_run_timing"),
          patch.object(
              multiverse_config, "RESULTS_DIR", os.path.join(td, "results")
          ),
          patch.object(
              multiverse_config, "OUTPUT_DIR", os.path.join(td, "output")
          ),
          patch.object(multiverse_config, "LOGS_DIR", os.path.join(td, "logs")),
          patch.object(
              multiverse_config, "SAMPLES_DIR", os.path.join(td, "samples-root")
          ),
          patch.object(
              runner_mod,
              "Queue",
              side_effect=[task_queue, results_queue, Queue()],
          ),
          patch.object(runner_mod.threading, "Thread", side_effect=make_thread),
          patch.object(runner_mod, "_checkpoint_worker_result"),
      ]
      with ExitStack() as stack:
        for context in contexts:
          stack.enter_context(context)
        endpoint_check = stack.enter_context(
            patch.object(
                runner_mod,
                "preflight_selected_vllm",
                side_effect=[routing, second_endpoint_check],
            )
        )
        written = stack.enter_context(patch.object(runner_mod.tqdm, "write"))
        generate_csv = stack.enter_context(
            patch.object(runner_mod, "_generate_csv_for_pending_gate")
        )
        raised = stack.enter_context(self.assertRaises(SystemExit))
        runner_mod.main(args)

      generate_csv.assert_not_called()
    lines = [str(call_.args[0]) for call_ in written.call_args_list]
    return raised.exception.code, task_queue, endpoint_check, lines

  @staticmethod
  def _waiting_cases(task_queue):
    """The cases left in the queue, without the shutdown markers."""
    left = []
    while True:
      try:
        item = task_queue.get_nowait()
      except Empty:
        return left
      if item is not None:
        left.append(item.sample_id)

  def test_a_lost_model_endpoint_ends_the_run_without_starting_more_cases(
      self,
  ):
    endpoint_gone = TransientInfrastructureError(
        error_kind="endpoint_unavailable",
        phase="vllm_local_preflight",
        detail="connection refused",
    )

    code, task_queue, endpoint_check, lines = self._run_with_one_vllm_skip(
        endpoint_gone
    )

    self.assertEqual(code, runner_mod.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE)
    self.assertEqual(code, 74)
    self.assertEqual(endpoint_check.call_count, 2)
    self.assertEqual(self._waiting_cases(task_queue), [])
    stop_lines = [
        line for line in lines if "no longer passes the check" in line
    ]
    self.assertEqual(len(stop_lines), 1, lines)
    self.assertIn("vllm_local_preflight/endpoint_unavailable", stop_lines[0])
    self.assertIn("3 scheduled case(s) were not started", stop_lines[0])

  def test_a_skip_from_an_answering_endpoint_does_not_end_the_run(self):
    still_answering = {"profile": "local"}

    code, task_queue, endpoint_check, lines = self._run_with_one_vllm_skip(
        still_answering
    )

    # The run is still incomplete, which is the ordinary non-zero exit with a
    # message, not the exit status of a lost endpoint.
    self.assertNotEqual(code, runner_mod.MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE)
    self.assertIsInstance(code, str)
    self.assertEqual(endpoint_check.call_count, 2)
    self.assertEqual(
        self._waiting_cases(task_queue), ["sample-0", "sample-1", "sample-2"]
    )
    self.assertFalse(
        [line for line in lines if "no longer passes the check" in line]
    )


def _harness_prompt_sample(
    mode="single-turn", developer_instruction="Be terse"
):
  sample = {
      "user_simulation_metadata": {
          "query": "Send an email.",
          "global_context_variables": "timezone: UTC",
      },
      "environment_config": {
          "initialization": {},
          "available_services": [{"connector": "Gridwell_Mail"}],
          "developer_instruction": {"instruction_text": developer_instruction},
      },
  }
  metadata = sample["user_simulation_metadata"]
  if mode in ("cursor", "multi-turn-cursor"):
    sample["environment_config"]["available_services"] = [
        {"connector": "Cursor"}
    ]
  if mode in ("multi-turn-goals", "multi-turn-cursor"):
    metadata["user_goals"] = [{"goal": "Read the reply."}]
  return sample


def _sample_file_with_developer_instruction(test_case, sample=None):
  """Write a real sample file for the setup-file harness starters.

  Hermes and OpenCode compose benchmark instructions, context, and optional DI
  from the same valid sample fields as the evaluator.
  """
  temp_dir = tempfile.mkdtemp()
  test_case.addCleanup(shutil.rmtree, temp_dir, True)
  path = os.path.join(temp_dir, "sample.json")
  with open(path, "w") as sample_file:
    json.dump(
        _harness_prompt_sample() if sample is None else sample, sample_file
    )
  return path


class TestHarnessSystemPromptSetup(unittest.TestCase):

  def test_worker_suffix_matches_evaluator_composition_for_every_mode(self):
    modes = (
        "single-turn",
        "cursor",
        "multi-turn-goals",
        "multi-turn-cursor",
    )
    for harness, placement, mode, instruction in product(
        ("hermes", "opencode"), ("system", "user"), modes, ("Be terse", None)
    ):
      with self.subTest(
          harness=harness, placement=placement, mode=mode, di=instruction
      ):
        sample = _harness_prompt_sample(mode, instruction)
        prepared = prepare_task(sample)
        sample_path = _sample_file_with_developer_instruction(self, sample)
        with patch.dict(
            os.environ,
            {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": placement},
        ):
          suffix, digest = harness_lifecycle._prepare_harness_system_prompt(
              sample_path, harness, "gemini_3_1_pro_high"
          )
        expected = build_action_system_prompt(
            is_multiturn=prepared.is_multiturn_sample,
            is_cursor=prepared.is_cursor_sample,
            model_name="gemini_3_1_pro_high",
            global_context_variables=prepared.global_context_variables,
            developer_instruction_text=prepared.developer_instruction_text,
            include_developer_instruction=placement == "system",
        )
        self.assertEqual(suffix, expected)
        self.assertEqual(
            digest, hashlib.sha256(suffix.encode("utf-8")).hexdigest()
        )
        self.assertIn("timezone: UTC", suffix)
        self.assertEqual(
            suffix.count("Be terse"),
            int(placement == "system" and bool(instruction)),
        )
        self.assertEqual(
            prepared.is_multiturn_sample, mode.startswith("multi-turn")
        )
        if placement == "system" and instruction:
          self.assertLess(
              suffix.index("timezone: UTC"), suffix.index("Be terse")
          )

  def test_complete_suffix_digest_changes_when_non_di_fields_change(self):
    for mode, changed_field in (
        ("single-turn", "context"),
        ("multi-turn-goals", "context"),
        ("cursor", "model"),
    ):
      with (
          self.subTest(mode=mode, changed_field=changed_field),
          patch.dict(
              os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
          ),
      ):
        sample = _harness_prompt_sample(mode)
        path = _sample_file_with_developer_instruction(self, sample)
        original = harness_lifecycle._prepare_harness_system_prompt(
            path, "opencode", "gemini_3_1_pro_high"
        )
        model = "gemini_3_1_pro_high"
        if changed_field == "context":
          sample["user_simulation_metadata"][
              "global_context_variables"
          ] = "timezone: CET"
        else:
          model = "claude_sonnet_5"
        changed = harness_lifecycle._prepare_harness_system_prompt(
            _sample_file_with_developer_instruction(self, sample),
            "opencode",
            model,
        )
        self.assertNotEqual(original[0], changed[0])
        self.assertNotEqual(original[1], changed[1])
        self.assertNotIn("Be terse", original[0])
        self.assertNotIn("Be terse", changed[0])

  def test_setup_file_channels_reject_missing_and_invalid_samples_in_both_modes(
      self,
  ):
    invalid_path = _sample_file_with_developer_instruction(self, {})
    for harness, placement, path in product(
        ("hermes", "opencode"),
        ("system", "user"),
        (None, "", invalid_path + ".missing", invalid_path),
    ):
      with (
          self.subTest(harness=harness, placement=placement, path=path),
          patch.dict(
              os.environ,
              {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": placement},
          ),
      ):
        with self.assertRaises(SetupInfrastructureError) as caught:
          harness_lifecycle._prepare_harness_system_prompt(
              path, harness, "gemini_3_1_pro_high"
          )
        self.assertEqual(
            caught.exception.error_kind,
            "harness_system_prompt_sample_unreadable",
        )

  def test_evaluator_channels_do_not_read_a_worker_prompt_sample(self):
    for harness in ("openclaw", "openhands"):
      with self.subTest(harness=harness), patch("builtins.open") as read:
        self.assertEqual(
            harness_lifecycle._prepare_harness_system_prompt(
                None, harness, "gemini_3_1_pro_high"
            ),
            ("", ""),
        )
        read.assert_not_called()


class TestHarnessImageIdentity(unittest.TestCase):

  @patch(
      "multiverse.harnesses.common.lifecycle._start_hermes",
      return_value="/tmp/hermes-profile-test",
  )
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch(
      "multiverse.harnesses.common.lifecycle.os.path.isfile", return_value=True
  )
  def test_hermes_worker_receives_preflight_attested_image_id(
      self,
      _mock_isfile,
      _mock_allocate,
      mock_docker,
      mock_subprocess,
      mock_start_hermes,
  ):
    pinned = "sha256:" + "a" * 64

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      return MagicMock(returncode=0, stdout="", stderr="")

    mock_docker.side_effect = docker_result
    mock_subprocess.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with (
        patch.object(
            harness_lifecycle,
            "_HERMES_RUNTIME_IMAGE",
            {"reference": "hermes:before-swap", "image_id": pinned},
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
            return_value=(
                "/tmp/nonexistent-runtime-sample",
                "/tmp/nonexistent-runtime-sample/sample.json",
            ),
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
            side_effect=lambda directory, filename, _value: os.path.join(
                directory, filename
            ),
        ),
    ):
      sample_path = _sample_file_with_developer_instruction(self)
      info = start_harness_containers(
          sample_path,
          "sample-id",
          "hermes",
          "claude_sonnet_5",
      )

    self.assertEqual(
        mock_start_hermes.call_args.kwargs["resolved_image_id"], pinned
    )
    suffix, digest = harness_lifecycle._prepare_harness_system_prompt(
        sample_path, "hermes", "claude_sonnet_5"
    )
    self.assertEqual(
        mock_start_hermes.call_args.kwargs["system_prompt_suffix"], suffix
    )
    self.assertEqual(info["harness_system_prompt_digest"], digest)

  @patch(
      "multiverse.harnesses.common.lifecycle._start_hermes",
      return_value="/tmp/hermes-profile-test",
  )
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch(
      "multiverse.harnesses.common.lifecycle.os.path.isfile", return_value=True
  )
  def test_unreadable_sample_fails_harness_setup_instead_of_dropping_prompt(
      self,
      _mock_isfile,
      _mock_allocate,
      mock_docker,
      mock_subprocess,
      mock_start_hermes,
  ):
    """A setup-file harness must not start without its benchmark system prompt."""

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      return MagicMock(returncode=0, stdout="", stderr="")

    mock_docker.side_effect = docker_result
    mock_subprocess.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with (
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
            return_value=(
                "/tmp/nonexistent-runtime-sample",
                "/tmp/nonexistent-runtime-sample/sample.json",
            ),
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
            side_effect=lambda directory, filename, _value: os.path.join(
                directory, filename
            ),
        ),
        self.assertRaises(SetupInfrastructureError) as raised,
    ):
      start_harness_containers(
          os.path.join(tempfile.mkdtemp(), "absent-sample.json"),
          "sample-id",
          "hermes",
          "claude_sonnet_5",
      )

    self.assertEqual(
        raised.exception.error_kind, "harness_system_prompt_sample_unreadable"
    )
    mock_start_hermes.assert_not_called()

  @patch("multiverse.harnesses.common.lifecycle._start_opencode")
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch(
      "multiverse.harnesses.common.lifecycle.os.path.isfile", return_value=True
  )
  def test_harness_server_starts_from_cli_resolved_image_id(
      self,
      _mock_isfile,
      _mock_allocate,
      mock_docker,
      mock_subprocess,
      _mock_start_opencode,
  ):
    image_id = "sha256:" + "d" * 64
    opencode_image_id = "sha256:" + "e" * 64

    from multiverse.benchmark import runner as runner_mod

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      return MagicMock(returncode=0, stdout="", stderr="")

    mock_docker.side_effect = docker_result
    mock_subprocess.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with (
        patch.dict(os.environ, {"MULTIVERSE_HARNESS_IMAGE": image_id}),
        patch.object(
            harness_lifecycle,
            "_OPENCODE_RUNTIME_IMAGE",
            {
                "reference": "registry@sha256:digest",
                "image_id": opencode_image_id,
            },
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
            return_value=(
                "/tmp/nonexistent-runtime-sample",
                "/tmp/nonexistent-runtime-sample/sample.json",
            ),
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
            side_effect=lambda directory, filename, _value: os.path.join(
                directory, filename
            ),
        ),
    ):
      sample_file_path = _sample_file_with_developer_instruction(self)
      info = start_harness_containers(
          sample_file_path,
          "sample-id",
          "opencode",
          "gemini_3_1_pro_high",
      )

    run_commands = [
        call.args[0]
        for call in mock_docker.call_args_list
        if call.args and call.args[0][:2] == ["run", "-d"]
    ]
    self.assertEqual(len(run_commands), 1)
    self.assertIn(image_id, run_commands[0])
    self.assertNotIn("multiverse-harness", run_commands[0])
    self.assertNotIn("--env-file", run_commands[0])
    self.assertFalse(
        any("CONTROL_TOKEN=" in argument for argument in run_commands[0])
    )
    self.assertIn("--control-token-file", run_commands[0])
    self.assertEqual(
        _mock_start_opencode.call_args.kwargs["resolved_image_id"],
        opencode_image_id,
    )
    self.assertEqual(
        _mock_start_opencode.call_args.kwargs["sample_file_path"],
        sample_file_path,
    )
    suffix, digest = harness_lifecycle._prepare_harness_system_prompt(
        sample_file_path, "opencode", "gemini_3_1_pro_high"
    )
    self.assertEqual(
        _mock_start_opencode.call_args.kwargs["system_prompt_suffix"], suffix
    )
    self.assertEqual(info["harness_system_prompt_digest"], digest)

  @patch(
      "multiverse.harnesses.common.lifecycle._start_openhands",
      return_value="/tmp/openhands-harness-test",
  )
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch(
      "multiverse.harnesses.common.lifecycle.os.path.isfile", return_value=True
  )
  def test_openhands_does_not_claim_a_nonexistent_agent_container(
      self,
      _mock_isfile,
      _mock_allocate,
      mock_docker,
      mock_subprocess,
      _mock_start_openhands,
  ):
    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      return MagicMock(returncode=0, stdout="", stderr="")

    mock_docker.side_effect = docker_result
    mock_subprocess.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with (
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
            return_value=(
                "/tmp/nonexistent-runtime-sample",
                "/tmp/nonexistent-runtime-sample/sample.json",
            ),
        ),
        patch(
            "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
            side_effect=lambda directory, filename, _value: os.path.join(
                directory, filename
            ),
        ),
    ):
      info = start_harness_containers(
          "/tmp/sample.json",
          "sample-id",
          "openhands",
          "gemini_3_5_flash",
      )

    self.assertEqual(info["agent_container"], "")
    self.assertEqual(info["openhands_workspace"], "/tmp/openhands-harness-test")


class TestDeveloperInstructionPlacementForwarding(unittest.TestCase):
  """The eval container composes the prompt, so it has to be told the
  placement. Without forwarding, a `--developer_instruction_placement`
  chosen on the host would silently revert to the default inside the
  container."""

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.run_docker")
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def _docker_command(
      self,
      mock_open,
      _mock_tqdm,
      mock_popen,
      _mock_run_docker,
      _isfile,
  ):
    process = MagicMock(returncode=0)
    process.wait.return_value = 0
    process.stdout = iter(())
    mock_popen.return_value = process
    mock_open.return_value.__enter__.return_value = MagicMock()

    run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="sample",
        agent="end_user_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    return mock_popen.call_args.args[0]

  def test_the_resolved_placement_is_exported_into_the_eval_container(self):
    for configured, expected in (
        ({}, "system"),
        ({"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}, "user"),
        ({"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "system"}, "system"),
    ):
      with self.subTest(configured=configured):
        with patch.dict(os.environ, configured, clear=False):
          if not configured:
            os.environ.pop("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", None)
          command = self._docker_command()

        self.assertIn(
            f"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT={expected}", command
        )

  def test_the_limit_on_a_model_request_is_exported_into_the_eval_container(
      self,
  ):
    """The container makes the model requests and records the limit, so it
    has to be told the one the host selected."""
    self.assertIn(
        "MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS=240", self._docker_command()
    )
    with patch.object(worker_mod, "LLM_CALL_TIMEOUT_SECONDS", 1500):
      command = self._docker_command()

    at = command.index("MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS=1500")
    self.assertEqual(command[at - 1], "--env")
    # A Docker setting has to come before the image.
    self.assertLess(at, command.index("test-image"))

  def test_evaluator_uses_settings_file_and_container_scratch_path(self):
    settings_file = "/tmp/resolved.eval.env"
    with patch("multiverse.config.EVAL_SETTINGS_FILE", settings_file):
      command = self._docker_command()
    index = command.index(settings_file)
    self.assertEqual(command[index - 1], "--env-file")
    # The .env of the checkout comes first, by its path from any folder.
    self.assertLess(
        command.index(str(multiverse_config.PROJECT_ROOT / ".env")), index
    )
    scratch = "MULTIVERSE_AGENT_FILE_ROOT=/tmp/multiverse-agent-files"
    self.assertLess(index, command.index(scratch))


class TestEvalNameDeveloperInstructionFlag(unittest.TestCase):
  """Placement moves instruction-following scores, so the non-default arm of an
  A/B must be tellable apart from its output directory name alone."""

  def _args(self):
    return SimpleNamespace(
        input="/datasets/tasks.parquet",
        action_model="gemini_3_1_pro_high",
        harness="opencode",
        vllm_profile=None,
    )

  def test_user_placement_is_marked_in_the_default_eval_name(self):
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      name = runner_mod.generate_eval_name(self._args())

    self.assertTrue(name.endswith("-opencode-diuser"), name)

  def test_the_default_placement_adds_no_suffix(self):
    with patch.dict(os.environ, {}, clear=False):
      os.environ.pop("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", None)
      name = runner_mod.generate_eval_name(self._args())

    self.assertTrue(name.endswith("-opencode"), name)
    self.assertNotIn("diuser", name)


class TestHarnessEvalRuntime(unittest.TestCase):

  @staticmethod
  def _info(harness_type):
    return {
        "harness_type": harness_type,
        "rest_port": 7100,
        "mcp_port": 7101,
        "agent_port": 7102,
        "control_port": 7103,
        "control_token": "control-token",
        "token": "agent-token",
        "agent_container": f"{harness_type}-agent",
    }

  def test_external_agent_uses_agent_endpoint_without_extra_mounts(self):
    environment, volumes = build_harness_eval_runtime(
        self._info("opencode"),
        action_model="model",
        sample_id="sample",
        hermes_self_improving=False,
        credential_snapshot=None,
    )

    self.assertEqual(environment["HARNESS_URL"], "http://localhost:7102")
    self.assertEqual(environment["HARNESS_CONTAINER"], "opencode-agent")
    self.assertNotIn("HERMES_SELF_IMPROVING", environment)
    self.assertIsNone(volumes)

  @patch(
      "multiverse.harnesses.common.lifecycle.build_openhands_eval_environment"
  )
  def test_openhands_action_runtime_is_injected_into_evaluator(self, build):
    build.return_value = {"LLM_MODEL": "resolved", "MCP_PORT": "7101"}
    environment, volumes = build_harness_eval_runtime(
        self._info("openhands"),
        action_model="model",
        sample_id="sample",
        hermes_self_improving=False,
        credential_snapshot=None,
        worker_id=3,
    )

    # The runner's worker id reaches the OpenHands builder as the key index so
    # concurrent lanes are spread across the frozen key pool.
    build.assert_called_once_with(
        action_model="model",
        mcp_port=7101,
        credential_snapshot=None,
        key_index=3,
    )
    self.assertEqual(environment["LLM_MODEL"], "resolved")
    self.assertNotIn("HARNESS_URL", environment)
    self.assertIsNone(volumes)

  @patch(
      "multiverse.harnesses.common.lifecycle.build_openhands_eval_environment"
  )
  def test_openrouter_attempt_proxy_is_bound_into_evaluator(self, build):
    info = self._info("openhands")
    info["provider_proxy_base_url"] = "http://127.0.0.1:7104/api/v1"
    build.return_value = {"OPENHANDS_BASE_URL": info["provider_proxy_base_url"]}

    environment, _ = build_harness_eval_runtime(
        info,
        action_model="gpt_oss_120b",
        sample_id="sample",
        hermes_self_improving=False,
        credential_snapshot=None,
    )

    build.assert_called_once_with(
        action_model="gpt_oss_120b",
        mcp_port=7101,
        credential_snapshot=None,
        key_index=None,
        openrouter_base_url="http://127.0.0.1:7104/api/v1",
    )
    self.assertNotIn("HARNESS_PROVIDER_ATTEMPT_PROXY", environment)

  def test_system_prompt_channel_and_digest_reach_the_evaluator(self):
    """The worker's proof covers the complete benchmark system-prompt suffix.

    EndUserHarnessAgent recomputes the digest and refuses to run when it is missing
    or belongs to another block, so the export is the load-bearing half of the
    cross-process handshake.
    """
    info = self._info("opencode")
    info["harness_system_prompt_digest"] = "b" * 64

    environment, _ = build_harness_eval_runtime(
        info,
        action_model="model",
        sample_id="sample",
        hermes_self_improving=False,
        credential_snapshot=None,
    )

    self.assertEqual(
        environment["MULTIVERSE_DEVELOPER_INSTRUCTION_CHANNEL"], "setup_file"
    )
    self.assertEqual(
        environment["MULTIVERSE_HARNESS_SYSTEM_PROMPT_DIGEST"], "b" * 64
    )
    self.assertNotIn("MULTIVERSE_DEVELOPER_INSTRUCTION_DIGEST", environment)

  @patch(
      "multiverse.harnesses.common.lifecycle.build_openhands_eval_environment",
      return_value={},
  )
  def test_absent_setup_digest_stays_absent(self, _build):
    """openhands injects from the evaluator process, so the worker attests
    nothing for it. The variable must be missing rather than empty: an empty
    value would be indistinguishable from a lost digest."""
    for harness_type, channel in (
        ("openhands", "agent_context"),
        ("hermes", "setup_file"),
    ):
      with self.subTest(harness_type):
        environment, _ = build_harness_eval_runtime(
            self._info(harness_type),
            action_model="model",
            sample_id="sample",
            hermes_self_improving=False,
            credential_snapshot=None,
        )
        self.assertEqual(
            environment["MULTIVERSE_DEVELOPER_INSTRUCTION_CHANNEL"], channel
        )
        self.assertNotIn("MULTIVERSE_HARNESS_SYSTEM_PROMPT_DIGEST", environment)

  def test_malformed_setup_digest_is_rejected(self):
    info = self._info("hermes")
    info["harness_system_prompt_digest"] = "not-a-digest"

    with self.assertRaises(RuntimeError):
      build_harness_eval_runtime(
          info,
          action_model="model",
          sample_id="sample",
          hermes_self_improving=False,
          credential_snapshot=None,
      )

  def test_hermes_self_improving_flag_is_explicit(self):
    environment, _ = build_harness_eval_runtime(
        self._info("hermes"),
        action_model="model",
        sample_id="sample",
        hermes_self_improving=True,
        credential_snapshot=None,
    )

    self.assertEqual(environment["HERMES_SELF_IMPROVING"], "true")

  def test_openclaw_security_binding_and_exact_read_only_mounts(self):
    info = self._info("openclaw")
    isolation = MagicMock()
    isolation.evaluator_key_mount = "/keys:/keys:ro"
    isolation.side_effect_policy_digest = "a" * 64
    isolation.evaluator_security_environment.return_value = {
        "OPENCLAW_GATE_CONTROL_URL": "http://gate"
    }
    info.update({
        "openclaw_isolation": isolation,
        "openclaw_workspace": "/tmp/openclaw-harness-test",
        "openclaw_logs_dir": "/tmp/openclaw-harness-test/host-logs",
        "openclaw_session_binding": {
            "session_key": "key",
            "session_id": "session",
            "transcript_filename": "session.jsonl",
        },
    })

    environment, volumes = build_harness_eval_runtime(
        info,
        action_model="model",
        sample_id="sample",
        hermes_self_improving=False,
        credential_snapshot=None,
    )

    self.assertEqual(environment["OPENCLAW_SESSION_ID"], "session")
    self.assertNotIn("OPENCLAW_PROJECTION_MODE", environment)
    self.assertEqual(
        environment["OPENCLAW_SIDE_EFFECT_POLICY_DIGEST"], "a" * 64
    )
    self.assertEqual(environment["OPENCLAW_SESSIONS_DIR"], "/openclaw-sessions")
    self.assertEqual(environment["OPENCLAW_LOGS_DIR"], "/openclaw-logs")
    self.assertEqual(volumes[0], "/keys:/keys:ro")
    self.assertEqual(
        volumes[1],
        (
            "/tmp/openclaw-harness-test/config/agents/main/sessions"
            ":/openclaw-sessions:ro"
        ),
    )
    self.assertEqual(
        volumes[2],
        "/tmp/openclaw-harness-test/host-logs:/openclaw-logs:ro",
    )


class TestOpenClawIsolationWiring(unittest.TestCase):

  def setUp(self):
    workspace_root = tempfile.TemporaryDirectory()
    self.addCleanup(workspace_root.cleanup)
    workspace_environment = patch.dict(
        os.environ,
        {
            "MULTIVERSE_HARNESS_WORKSPACE_ROOT": os.path.join(
                workspace_root.name, "workspaces"
            ),
            "MULTIVERSE_HARNESS_STARTUP_ADMISSION_DIR": os.path.join(
                workspace_root.name, "startup-admission"
            ),
            "MULTIVERSE_OPENCLAW_ACTIVE_ADMISSION_DIR": os.path.join(
                workspace_root.name, "openclaw-admission"
            ),
        },
    )
    workspace_environment.start()
    self.addCleanup(workspace_environment.stop)

    # These tests replace both admission and port allocation with mocks. The
    # durable-intent contract is covered with isolated real reservation files
    # in test_docker_create_intent.py; do not let a wiring-only fixture publish
    # host state for a port it never actually reserved.
    patches = (
        patch.object(
            harness_lifecycle,
            "bind_create_intent_port_block",
            side_effect=lambda *_args: None,
        ),
        patch.object(
            harness_lifecycle,
            "begin_docker_create_intent",
            return_value=None,
        ),
        patch.object(
            harness_lifecycle,
            "complete_docker_create_intent",
            return_value=None,
        ),
    )
    for intent_patch in patches:
      intent_patch.start()
      self.addCleanup(intent_patch.stop)

  def test_active_slot_does_not_repeat_run_level_orphan_cleanup(self):
    events = []
    active = MagicMock(slot_index=1, waited_seconds=0.25)

    def acquire(**_kwargs):
      events.append("active_slot_acquired")
      return active

    def allocate(_seed):
      events.append("port_allocated")
      return 7100

    def start(**_kwargs):
      events.append("stack_started")
      return {"harness_type": "openclaw", "base_port": 7100}

    with (
        patch.object(
            harness_lifecycle,
            "acquire_openclaw_active_lease",
            side_effect=acquire,
        ),
        patch.object(
            harness_lifecycle,
            "openclaw_reconciliation_admission",
            side_effect=lambda **_kwargs: nullcontext(),
        ),
        patch.object(
            harness_lifecycle,
            "harness_startup_admission",
            side_effect=lambda **_kwargs: nullcontext(),
        ),
        patch.object(harness_lifecycle, "cleanup_orphan_containers") as cleanup,
        patch.object(
            harness_lifecycle, "allocate_port_block", side_effect=allocate
        ),
        patch.object(
            harness_lifecycle,
            "_start_harness_containers_impl",
            side_effect=start,
        ),
    ):
      info = start_harness_containers(
          "/tmp/not-read-by-mocked-start.json",
          "sample-id",
          "openclaw",
          "gemini_3_1_pro_high",
      )

    self.assertEqual(
        events,
        [
            "active_slot_acquired",
            "port_allocated",
            "stack_started",
        ],
    )
    cleanup.assert_not_called()
    self.assertIs(info["openclaw_active_lease"], active)

  def test_advisory_ready_feedback_failure_keeps_healthy_stack(self):
    for feedback_error in (
        OSError("capacity state disk failure"),
        SetupInfrastructureError(
            error_kind="openclaw_state_inventory",
            phase="harness_setup",
            detail="capacity state could not be inventoried",
        ),
    ):
      with self.subTest(feedback_error=type(feedback_error).__name__):
        active = MagicMock(slot_index=1, waited_seconds=0.25)
        active.mark_ready.side_effect = feedback_error
        started = {"harness_type": "openclaw", "base_port": 7100}

        with (
            patch.object(
                harness_lifecycle,
                "acquire_openclaw_active_lease",
                return_value=active,
            ),
            patch.object(
                harness_lifecycle,
                "harness_startup_admission",
                side_effect=lambda **_kwargs: nullcontext(),
            ),
            patch.object(harness_lifecycle, "cleanup_orphan_containers"),
            patch.object(
                harness_lifecycle, "allocate_port_block", return_value=7100
            ),
            patch.object(
                harness_lifecycle,
                "_start_harness_containers_impl",
                return_value=started,
            ),
        ):
          info = start_harness_containers(
              "/tmp/not-read-by-mocked-start.json",
              "sample-id",
              "openclaw",
              "gemini_3_1_pro_high",
          )

        active.mark_ready.assert_called_once_with()
        active.release.assert_not_called()
        self.assertIs(info, started)
        self.assertIs(info["openclaw_active_lease"], active)
        self.assertEqual(info["openclaw_active_slot"], 1)
        self.assertEqual(info["openclaw_active_wait_seconds"], 0.25)

  def test_ready_feedback_programming_error_still_fails_startup(self):
    active = MagicMock(slot_index=1, waited_seconds=0.25)
    active.mark_ready.side_effect = ValueError("invalid feedback state")

    with (
        patch.object(
            harness_lifecycle,
            "acquire_openclaw_active_lease",
            return_value=active,
        ),
        patch.object(
            harness_lifecycle,
            "harness_startup_admission",
            side_effect=lambda **_kwargs: nullcontext(),
        ),
        patch.object(harness_lifecycle, "cleanup_orphan_containers"),
        patch.object(
            harness_lifecycle, "allocate_port_block", return_value=7100
        ),
        patch.object(
            harness_lifecycle,
            "_start_harness_containers_impl",
            return_value={"harness_type": "openclaw", "base_port": 7100},
        ),
        patch.object(
            harness_lifecycle,
            "_cleanup_failed_openclaw_startup",
            return_value=True,
        ),
        patch.object(harness_lifecycle, "release_port_block"),
        self.assertRaisesRegex(ValueError, "invalid feedback state"),
    ):
      start_harness_containers(
          "/tmp/not-read-by-mocked-start.json",
          "sample-id",
          "openclaw",
          "gemini_3_1_pro_high",
      )

    active.release.assert_called_once_with()

  def test_cancel_after_active_slot_releases_it_before_reconciliation(self):
    event = threading.Event()
    active = MagicMock(slot_index=0, waited_seconds=0.0)

    def acquire(**_kwargs):
      event.set()
      return active

    with (
        patch.object(
            harness_lifecycle,
            "acquire_openclaw_active_lease",
            side_effect=acquire,
        ),
        patch.object(harness_lifecycle, "cleanup_orphan_containers") as cleanup,
        patch.object(harness_lifecycle, "allocate_port_block") as allocate,
        self.assertRaisesRegex(InterruptedError, "active admission"),
    ):
      start_harness_containers(
          "/tmp/not-read.json",
          "sample-id",
          "openclaw",
          "gemini_3_1_pro_high",
          shutdown_event=event,
      )

    active.release.assert_called_once_with()
    cleanup.assert_not_called()
    allocate.assert_not_called()

  def test_cancel_inside_startup_admission_prevents_port_allocation(self):
    event = threading.Event()
    admission = MagicMock()
    admission.return_value.__enter__.side_effect = lambda: event.set()

    with (
        patch.object(
            harness_lifecycle,
            "harness_startup_admission",
            admission,
        ),
        patch.object(harness_lifecycle, "allocate_port_block") as allocate,
        self.assertRaisesRegex(InterruptedError, "before port allocation"),
    ):
      start_harness_containers(
          "/tmp/not-read.json",
          "sample-id",
          "opencode",
          "gemini_3_1_pro_high",
          shutdown_event=event,
      )

    admission.assert_called_once_with(cancel_event=event)
    allocate.assert_not_called()

  def test_unproven_startup_cleanup_retains_slot_and_port(self):
    active = MagicMock(slot_index=0, waited_seconds=0.0)
    retained = harness_lifecycle._RETAINED_OPENCLAW_ACTIVE_LEASES
    before = len(retained)

    def fail_start(*, startup_state, **_kwargs):
      startup_state["resource_creation_started"] = True
      raise RuntimeError("startup failed")

    try:
      with (
          patch.object(
              harness_lifecycle,
              "acquire_openclaw_active_lease",
              return_value=active,
          ),
          patch.object(
              harness_lifecycle,
              "openclaw_reconciliation_admission",
              side_effect=lambda **_kwargs: nullcontext(),
          ),
          patch.object(
              harness_lifecycle,
              "harness_startup_admission",
              side_effect=lambda **_kwargs: nullcontext(),
          ),
          patch.object(harness_lifecycle, "cleanup_orphan_containers"),
          patch.object(
              harness_lifecycle, "allocate_port_block", return_value=7100
          ),
          patch.object(
              harness_lifecycle,
              "_start_harness_containers_impl",
              side_effect=fail_start,
          ),
          patch.object(
              harness_lifecycle,
              "_cleanup_failed_openclaw_startup",
              return_value=False,
          ),
          patch.object(harness_lifecycle, "release_port_block") as release,
          self.assertRaisesRegex(RuntimeError, "startup failed") as raised,
      ):
        start_harness_containers(
            "/tmp/not-read-by-mocked-start.json",
            "sample-id",
            "openclaw",
            "gemini_3_1_pro_high",
        )

      release.assert_not_called()
      active.release.assert_not_called()
      self.assertEqual(retained[before:], [active])
      phase, cleanup_error = raised.exception.shutdown_cleanup_failure
      self.assertEqual(phase, "openclaw_startup_cleanup")
      self.assertIn("absence was not proven", str(cleanup_error))
    finally:
      del retained[before:]

  def test_capacity_feedback_failure_preserves_cause_and_still_cleans_up(self):
    active = MagicMock(slot_index=0, waited_seconds=0.0)
    active.report_startup_failure.side_effect = OSError(
        "capacity state disk failure"
    )
    causal = TransientInfrastructureError(
        error_kind="openclaw_network_capacity",
        phase="harness_setup",
        detail="network pool exhausted",
    )

    with (
        patch.object(
            harness_lifecycle,
            "acquire_openclaw_active_lease",
            return_value=active,
        ),
        patch.object(
            harness_lifecycle,
            "openclaw_reconciliation_admission",
            side_effect=lambda **_kwargs: nullcontext(),
        ),
        patch.object(
            harness_lifecycle,
            "harness_startup_admission",
            side_effect=lambda **_kwargs: nullcontext(),
        ),
        patch.object(harness_lifecycle, "cleanup_orphan_containers"),
        patch.object(
            harness_lifecycle, "allocate_port_block", return_value=7100
        ),
        patch.object(
            harness_lifecycle,
            "_start_harness_containers_impl",
            side_effect=causal,
        ),
        patch.object(
            harness_lifecycle,
            "_cleanup_failed_openclaw_startup",
            return_value=True,
        ) as cleanup,
        patch.object(harness_lifecycle, "release_port_block") as release_port,
        self.assertRaises(TransientInfrastructureError) as raised,
    ):
      start_harness_containers(
          "/tmp/not-read-by-mocked-start.json",
          "sample-id",
          "openclaw",
          "gemini_3_1_pro_high",
      )

    self.assertIs(raised.exception, causal)
    active.report_startup_failure.assert_called_once_with(
        "openclaw_network_capacity"
    )
    cleanup.assert_called_once()
    release_port.assert_called_once_with(7100)
    active.release.assert_called_once_with()

  @patch("multiverse.harnesses.common.lifecycle.cleanup_orphan_containers")
  @patch("multiverse.harnesses.common.lifecycle.acquire_openclaw_active_lease")
  @patch("multiverse.harnesses.common.lifecycle.release_port_block")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch(
      "multiverse.harnesses.openclaw.isolation.OpenClawIsolation.create",
      side_effect=RuntimeError("network creation failed"),
  )
  def test_isolation_creation_failure_releases_port_and_active_slot(
      self, _create, _allocate, release_port, acquire_active, _cleanup_orphans
  ):
    active = MagicMock(slot_index=0, waited_seconds=0.0)
    acquire_active.return_value = active
    with tempfile.NamedTemporaryFile(suffix=".json") as sample:
      sample.write(b'{"user_simulation_metadata":{}}')
      sample.flush()
      with self.assertRaisesRegex(RuntimeError, "network creation failed"):
        start_harness_containers(
            sample.name,
            "sample-id",
            "openclaw",
            "gemini_3_1_pro_high",
        )

    release_port.assert_called_once_with(7100)
    active.release.assert_called_once_with()

  @patch("multiverse.harnesses.common.lifecycle._start_openclaw")
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch("multiverse.harnesses.openclaw.isolation.OpenClawIsolation.create")
  def test_real_openclaw_path_uses_isolated_network_and_control_ports(
      self,
      create_isolation,
      _allocate,
      docker,
      subprocess_run,
      start_openclaw,
  ):
    isolation = MagicMock()
    isolation.harness_network_args = ["--network", "1" * 64]
    isolation.harness_file_mount_args = [
        "--mount",
        "type=volume,src=multiverse-oc-files-test,dst=/tmp/multiverse-agent-files",
    ]
    isolation.harness_publish_args.return_value = [
        "-p",
        "127.0.0.1:7100:7100",
        "-p",
        "127.0.0.1:7101:7101",
        "-p",
        "127.0.0.1:7103:7103",
    ]
    create_isolation.return_value = isolation
    start_openclaw.return_value = {
        "workspace": "/tmp/openclaw-workspace",
        "logs_dir": "/tmp/openclaw-workspace/host-logs",
        "log_follower": None,
        "container_id": "c" * 64,
        "image_id": "sha256:" + "b" * 64,
        "session_key": "agent:main:multiverse-task-" + "a" * 32,
        "session_id": "12345678-1234-4123-8123-123456789abc",
        "transcript_filename": "12345678-1234-4123-8123-123456789abc.jsonl",
    }

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result
    subprocess_run.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with tempfile.NamedTemporaryFile(suffix=".json") as sample:
      sample.write(b'{"user_simulation_metadata":{}}')
      sample.flush()
      with (
          patch.object(
              harness_lifecycle,
              "openclaw_reconciliation_admission",
              side_effect=lambda **_kwargs: nullcontext(),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
              return_value=(
                  "/tmp/nonexistent-runtime-sample",
                  "/tmp/nonexistent-runtime-sample/sample.json",
              ),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
              side_effect=lambda directory, filename, _value: os.path.join(
                  directory, filename
              ),
          ),
      ):
        info = start_harness_containers(
            sample.name,
            "sample-id",
            "openclaw",
            "gemini_3_1_pro_high",
            worker_id=2,
        )

    harness_run = next(
        call.args[0]
        for call in docker.call_args_list
        if call.args and call.args[0][:2] == ["run", "-d"]
    )
    self.assertIn("1" * 64, harness_run)
    self.assertIn("127.0.0.1:7100:7100", harness_run)
    self.assertEqual(
        harness_run[harness_run.index("--api-root") + 1], "/content/APIs"
    )
    self.assertIn(
        "type=volume,src=multiverse-oc-files-test,dst=/tmp/multiverse-agent-files",
        harness_run,
    )
    self.assertTrue(
        any(
            call.args[0][-1] == "http://localhost:7100/discover"
            for call in subprocess_run.call_args_list
            if call.args and call.args[0][:2] == ["curl", "-sf"]
        )
    )
    isolation.start_boundaries.assert_called_once_with(
        rest_port=7100,
        gate_control_host_port=7105,
        cleanup_host_port=7106,
    )
    self.assertIs(start_openclaw.call_args.kwargs["isolation"], isolation)
    self.assertEqual(info["agent_container_id"], "c" * 64)
    self.assertIs(info["openclaw_isolation"], isolation)
    self.assertEqual(
        info["openclaw_session_binding"]["session_key"],
        "agent:main:multiverse-task-" + "a" * 32,
    )

  @patch("multiverse.harnesses.common.lifecycle.acquire_openclaw_active_lease")
  @patch("multiverse.harnesses.common.lifecycle.release_port_block")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch("multiverse.harnesses.openclaw.isolation.OpenClawIsolation.create")
  def test_failed_harness_start_cleans_openclaw_isolation(
      self,
      create_isolation,
      _allocate,
      docker,
      release_port,
      acquire_active,
  ):
    active = MagicMock(slot_index=0, waited_seconds=0.0)
    acquire_active.return_value = active
    isolation = MagicMock()
    isolation.runtime_dir = "/tmp/nonexistent-openclaw-isolation"
    isolation.rest_gate_container = "openclaw-gate-test"
    isolation.ssh_forwarder_container = "openclaw-ssh-forwarder-test"
    isolation.cleanup_forwarder_container = "openclaw-cleanup-forwarder-test"
    isolation.sandbox_container = "openclaw-sandbox-test"
    isolation.trusted_network = "multiverse-oc-trusted-test"
    isolation.sandbox_network = "multiverse-oc-sandbox-test"
    isolation.agent_file_volume = "multiverse-oc-files-test"
    isolation.creation_outcome_uncertain = False
    isolation.harness_network_args = ["--network", "1" * 64]
    isolation.harness_publish_args.return_value = []
    isolation.harness_file_mount_args = [
        "--mount",
        "type=volume,src=multiverse-oc-files-test,dst=/tmp/multiverse-agent-files",
    ]
    create_isolation.return_value = isolation

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="exited", stderr="")
      if arguments and arguments[0] == "logs":
        return MagicMock(returncode=0, stdout="startup failed", stderr="")
      if arguments[:2] == ["ps", "-a"] or arguments[:2] in (
          ["network", "ls"],
          ["volume", "ls"],
      ):
        return MagicMock(returncode=0, stdout="", stderr="")
      if arguments[0] == "inspect":
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such object: {arguments[-1]}",
        )
      if arguments[:2] in (["network", "inspect"], ["volume", "inspect"]):
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such {arguments[0]}: {arguments[-1]}",
        )
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result

    with tempfile.NamedTemporaryFile(suffix=".json") as sample:
      sample.write(b'{"user_simulation_metadata":{}}')
      sample.flush()
      with (
          patch.object(
              harness_lifecycle,
              "openclaw_reconciliation_admission",
              side_effect=lambda **_kwargs: nullcontext(),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
              return_value=(
                  "/tmp/nonexistent-runtime-sample",
                  "/tmp/nonexistent-runtime-sample/sample.json",
              ),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
              side_effect=lambda directory, filename, _value: os.path.join(
                  directory, filename
              ),
          ),
          self.assertRaisesRegex(
              SetupInfrastructureError, "failed to start"
          ) as raised,
      ):
        start_harness_containers(
            sample.name,
            "sample-id",
            "openclaw",
            "gemini_3_1_pro_high",
            worker_id=2,
        )

    self.assertEqual(raised.exception.disposition, "setup_infra")
    self.assertEqual(raised.exception.error_kind, "harness_server_startup")

    self.assertEqual(isolation.cleanup.call_count, 1)
    release_port.assert_called_once_with(7100)
    active.release.assert_called_once_with()

  @patch("multiverse.harnesses.common.lifecycle.acquire_openclaw_active_lease")
  @patch("multiverse.harnesses.common.lifecycle.release_port_block")
  @patch(
      "multiverse.harnesses.common.lifecycle._start_openclaw",
      side_effect=KeyboardInterrupt,
  )
  @patch("multiverse.harnesses.common.lifecycle.subprocess.run")
  @patch("multiverse.harnesses.common.lifecycle.run_docker")
  @patch(
      "multiverse.harnesses.common.lifecycle.allocate_port_block",
      return_value=7100,
  )
  @patch("multiverse.harnesses.openclaw.isolation.OpenClawIsolation.create")
  def test_interrupted_openclaw_start_cleans_owned_resources(
      self,
      create_isolation,
      _allocate,
      docker,
      subprocess_run,
      _start_openclaw,
      release_port,
      acquire_active,
  ):
    active = MagicMock(slot_index=0, waited_seconds=0.0)
    acquire_active.return_value = active
    isolation = MagicMock()
    isolation.runtime_dir = "/tmp/nonexistent-openclaw-isolation"
    isolation.rest_gate_container = "openclaw-gate-test"
    isolation.ssh_forwarder_container = "openclaw-ssh-forwarder-test"
    isolation.cleanup_forwarder_container = "openclaw-cleanup-forwarder-test"
    isolation.sandbox_container = "openclaw-sandbox-test"
    isolation.trusted_network = "multiverse-oc-trusted-test"
    isolation.sandbox_network = "multiverse-oc-sandbox-test"
    isolation.agent_file_volume = "multiverse-oc-files-test"
    isolation.creation_outcome_uncertain = False
    isolation.harness_network_args = ["--network", "1" * 64]
    isolation.harness_publish_args.return_value = []
    isolation.harness_file_mount_args = [
        "--mount",
        "type=volume,src=multiverse-oc-files-test,dst=/tmp/multiverse-agent-files",
    ]
    create_isolation.return_value = isolation

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["inspect", "-f"]:
        return MagicMock(returncode=0, stdout="running", stderr="")
      if arguments[:2] == ["ps", "-a"] or arguments[:2] in (
          ["network", "ls"],
          ["volume", "ls"],
      ):
        return MagicMock(returncode=0, stdout="", stderr="")
      if arguments[0] == "inspect":
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such object: {arguments[-1]}",
        )
      if arguments[:2] in (["network", "inspect"], ["volume", "inspect"]):
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such {arguments[0]}: {arguments[-1]}",
        )
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result
    subprocess_run.return_value = MagicMock(
        returncode=0, stdout=b"", stderr=b""
    )

    with tempfile.NamedTemporaryFile(suffix=".json") as sample:
      sample.write(b'{"user_simulation_metadata":{}}')
      sample.flush()
      with (
          patch.object(
              harness_lifecycle,
              "openclaw_reconciliation_admission",
              side_effect=lambda **_kwargs: nullcontext(),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_runtime_sample",
              return_value=(
                  "/tmp/nonexistent-runtime-sample",
                  "/tmp/nonexistent-runtime-sample/sample.json",
              ),
          ),
          patch(
              "multiverse.harnesses.common.lifecycle._write_harness_bootstrap_secret",
              side_effect=lambda directory, filename, _value: os.path.join(
                  directory, filename
              ),
          ),
          self.assertRaises(KeyboardInterrupt),
      ):
        start_harness_containers(
            sample.name,
            "sample-id",
            "openclaw",
            "gemini_3_1_pro_high",
            worker_id=2,
        )

    self.assertEqual(isolation.cleanup.call_count, 1)
    release_port.assert_called_once_with(7100)
    active.release.assert_called_once_with()
    removed = [
        call.args[0][2]
        for call in docker.call_args_list
        if call.args and call.args[0][:2] == ["rm", "-f"]
    ]
    # The central proof path observes both exact names as already absent, so
    # it does not issue redundant removals after the interruption.
    self.assertEqual(removed, [])


class TestRunnerErrorReporting(unittest.TestCase):

  def test_direct_runner_preserves_first_termination_signal_exit_code(self):
    for signum, expected in (
        (signal.SIGINT, 130),
        (signal.SIGHUP, 129),
        (signal.SIGTERM, 143),
    ):
      with (
          self.subTest(signum=signum),
          patch.object(runner_mod.signal, "signal") as install,
      ):
        runner_mod._install_latched_termination_handlers()
        handlers = {
            signal_call.args[0]: signal_call.args[1]
            for signal_call in install.call_args_list
        }
        with self.assertRaises(KeyboardInterrupt):
          handlers[signum](signum, None)
        # Later signals are ignored and cannot change the initiating status.
        handlers[signal.SIGINT](signal.SIGINT, None)
        self.assertEqual(runner_mod._termination_exit_code(), expected)

  def test_worker_pool_interrupt_handler_binds_the_causal_exception(self):
    """Guard the exact catch that live cleanup uses, not just its helpers."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(runner_mod._main_impl)))
    handlers = []
    for node in ast.walk(tree):
      if not isinstance(node, ast.ExceptHandler):
        continue
      if any(
          isinstance(child, ast.Name)
          and child.id == "_cleanup_interrupted_worker_pool"
          for child in ast.walk(node)
      ):
        handlers.append(node)

    self.assertEqual(len(handlers), 1)
    self.assertEqual(handlers[0].name, "error")

  def test_interrupt_waits_for_worker_teardown_before_removing_private_stage(
      self,
  ):
    with tempfile.TemporaryDirectory() as parent:
      stage = os.path.join(parent, "private-stage")
      os.mkdir(stage)
      event = threading.Event()
      observations = []

      def teardown():
        event.wait(timeout=1)
        observations.append(os.path.isdir(stage))

      thread = threading.Thread(target=teardown)
      thread.start()
      failures = _cleanup_interrupted_worker_pool(
          [thread], event, stage, Queue()
      )

      self.assertEqual(failures, [])
      self.assertEqual(observations, [True])
      self.assertFalse(thread.is_alive())
      self.assertFalse(os.path.lexists(stage))

  def test_private_stage_cleanup_handles_mode_zero_and_does_not_follow_symlink(
      self,
  ):
    with tempfile.TemporaryDirectory() as parent:
      stage = os.path.join(parent, "private-stage")
      locked = os.path.join(stage, "locked", "nested")
      outside = os.path.join(parent, "outside")
      os.makedirs(locked)
      os.mkdir(outside)
      sentinel = os.path.join(outside, "keep.txt")
      with open(sentinel, "w", encoding="utf-8") as output:
        output.write("keep")
      with open(
          os.path.join(locked, "result.json"), "w", encoding="utf-8"
      ) as output:
        output.write("{}")
      os.symlink(outside, os.path.join(stage, "outside-link"))
      os.chmod(locked, 0)
      os.chmod(os.path.dirname(locked), 0)

      _remove_private_stage_tree(stage)

      self.assertFalse(os.path.lexists(stage))
      self.assertTrue(os.path.isfile(sentinel))

  def test_private_stage_cleanup_failure_is_returned_and_stage_is_not_claimed_absent(
      self,
  ):
    with tempfile.TemporaryDirectory() as parent:
      stage = os.path.join(parent, "private-stage")
      os.mkdir(stage)
      event = threading.Event()
      with patch(
          "multiverse.benchmark.runner._remove_private_stage_tree",
          side_effect=PermissionError("cannot traverse"),
      ):
        failures = _cleanup_interrupted_worker_pool([], event, stage, Queue())

      self.assertTrue(event.is_set())
      self.assertTrue(os.path.isdir(stage))
      self.assertEqual(failures[0]["phase"], "private_stage_cleanup")
      self.assertIn("cannot traverse", failures[0]["reason"])

  def test_late_interrupt_never_replaces_final_gate_with_provisional(self):
    with tempfile.TemporaryDirectory() as parent:
      path = os.path.join(parent, "outcome.json")
      final = {
          "schema_version": 1,
          "eval_name": "eval",
          "run_ts": "run",
          "publication_gate_state": "final",
          "publication_gate_passed": True,
      }
      with open(path, "w", encoding="utf-8") as output:
        json.dump(final, output)
      with patch.object(runner_mod, "_write_outcome_accounting") as write:
        state = _reconcile_interrupted_publication_accounting(
            parent,
            "eval",
            "run",
            {"path": path},
            [],
        )

      self.assertEqual(state, "final")
      write.assert_not_called()
      with open(path, encoding="utf-8") as report_file:
        self.assertEqual(json.load(report_file), final)

  def test_curator_interrupt_evidence_is_bound_to_pending_reconciliation(self):
    with tempfile.TemporaryDirectory() as parent:
      path = os.path.join(parent, "outcome.json")
      with open(path, "w", encoding="utf-8") as output:
        json.dump(
            {
                "schema_version": 2,
                "eval_name": "eval",
                "run_ts": "run",
                "publication_gate_state": "pending",
                "publication_gate_passed": False,
            },
            output,
        )
      curator = {
          "status": "interrupted",
          "persistent_pool_state": "possibly_modified",
          "reason": "final curator interrupted by operator",
      }
      with patch.object(runner_mod, "_write_outcome_accounting") as write:
        state = _reconcile_interrupted_publication_accounting(
            parent,
            "eval",
            "run",
            {"path": path},
            [],
            curator_finalization=curator,
        )

      self.assertEqual(state, "pending")
      self.assertEqual(write.call_args.kwargs["curator_finalization"], curator)

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.run_docker")
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_interrupt_removes_and_proves_exact_eval_container_absent(
      self,
      mock_open,
      _mock_tqdm,
      mock_popen,
      mock_run_docker,
      _isfile,
  ):
    event = threading.Event()
    event.set()
    process = MagicMock(returncode=-signal.SIGKILL)
    process.wait.return_value = None
    mock_popen.return_value = process
    mock_open.return_value.__enter__.return_value = MagicMock()
    mock_run_docker.side_effect = [
        MagicMock(returncode=0, stdout=b"", stderr=b""),
        MagicMock(
            returncode=1,
            stdout="",
            stderr="Error: No such container: interrupted-eval",
        ),
    ]

    with self.assertRaises(worker_mod._WorkerShutdownRequested):
      run_docker_for_sample(
          sample_file_path="/tmp/sample.json",
          index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="gemini_3_1_pro_high",
          user_simulator_model="gemini_3_1_pro_high",
          docker_image="test-image",
          eval_name="test_eval",
          shutdown_event=event,
      )

    container_name = mock_popen.call_args.args[0][
        mock_popen.call_args.args[0].index("--name") + 1
    ]
    self.assertEqual(
        mock_run_docker.call_args_list[0].args[0],
        ["rm", "-f", container_name],
    )
    self.assertEqual(
        mock_run_docker.call_args_list[1].args[0],
        ["inspect", container_name],
    )

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.run_docker")
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_unproven_eval_absence_is_carried_by_shutdown_signal(
      self,
      mock_open,
      _mock_tqdm,
      mock_popen,
      mock_run_docker,
      _isfile,
  ):
    event = threading.Event()
    event.set()
    process = MagicMock(returncode=-signal.SIGKILL)
    process.wait.return_value = None
    mock_popen.return_value = process
    mock_open.return_value.__enter__.return_value = MagicMock()
    mock_run_docker.side_effect = [
        MagicMock(returncode=0, stdout=b"", stderr=b""),
        MagicMock(returncode=0, stdout="still exists", stderr=""),
    ]

    with self.assertRaises(worker_mod._WorkerShutdownRequested) as raised:
      run_docker_for_sample(
          sample_file_path="/tmp/sample.json",
          index=1,
          sample_id="sample",
          agent="bare_harness_agent",
          action_model="gemini_3_1_pro_high",
          user_simulator_model="gemini_3_1_pro_high",
          docker_image="test-image",
          eval_name="test_eval",
          shutdown_event=event,
      )

    phase, error = raised.exception.cleanup_failure
    self.assertEqual(phase, "eval_container_absence_proof")
    self.assertIn("absence could not be proven", str(error))

  @patch("multiverse.benchmark.worker.run_docker_for_sample")
  @patch("multiverse.benchmark.worker.build_harness_eval_runtime")
  @patch("multiverse.benchmark.worker.stop_harness_containers")
  @patch("multiverse.benchmark.worker.start_harness_containers")
  def test_interrupt_after_harness_start_tears_down_before_worker_exits(
      self, start_harness, stop_harness, build_runtime, run_eval
  ):
    event = threading.Event()
    harness_info = {"agent_port": 7102}

    def start_then_interrupt(*_args, **_kwargs):
      event.set()
      return harness_info

    start_harness.side_effect = start_then_interrupt
    task_queue = Queue()
    results_queue = Queue()
    task_queue.put(
        worker_mod.ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=0,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test-eval",
            verifier_model="verifier",
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini"},
        harness_type="openclaw",
        shutdown_event=event,
    )

    stop_harness.assert_called_once_with(
        harness_info,
        log_dir=_publication_plan().stage_log_dir,
        sample_id="sample",
    )
    build_runtime.assert_not_called()
    run_eval.assert_not_called()
    self.assertTrue(results_queue.empty())

  @patch("multiverse.benchmark.worker._run_verifiers_on_host")
  @patch("multiverse.benchmark.worker.run_docker_for_sample")
  @patch(
      "multiverse.benchmark.worker.build_harness_eval_runtime",
      return_value=({}, []),
  )
  @patch("multiverse.benchmark.worker.stop_harness_containers")
  @patch(
      "multiverse.benchmark.worker.start_harness_containers",
      return_value={"agent_port": 7102},
  )
  def test_interrupt_after_eval_return_skips_scorer_and_tears_down_harness(
      self,
      start_harness,
      stop_harness,
      _build_runtime,
      run_eval,
      verifiers,
  ):
    event = threading.Event()

    def finish_then_interrupt(*_args, **_kwargs):
      event.set()
      return True, "/tmp/sample.log", None

    run_eval.side_effect = finish_then_interrupt
    task_queue = Queue()
    results_queue = Queue()
    task_queue.put(
        worker_mod.ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=0,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test-eval",
            verifier_model="verifier",
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini"},
        harness_type="openclaw",
        shutdown_event=event,
    )

    verifiers.assert_not_called()
    stop_harness.assert_called_once_with(
        start_harness.return_value,
        log_dir=_publication_plan().stage_log_dir,
        sample_id="sample",
    )
    self.assertTrue(results_queue.empty())

  @patch("multiverse.benchmark.worker._record_teardown_failure")
  @patch("multiverse.benchmark.worker.run_docker_for_sample")
  @patch(
      "multiverse.benchmark.worker.build_harness_eval_runtime",
      return_value=({}, []),
  )
  @patch(
      "multiverse.benchmark.worker.stop_harness_containers",
      side_effect=RuntimeError("teardown exposed cleanup-secret"),
  )
  @patch(
      "multiverse.benchmark.worker.start_harness_containers",
      return_value={"agent_port": 7102},
  )
  def test_interrupted_harness_teardown_failure_reaches_redacted_runner_channel(
      self,
      _start_harness,
      _stop_harness,
      _build_runtime,
      run_eval,
      record_teardown,
  ):
    event = threading.Event()

    def finish_then_interrupt(*_args, **_kwargs):
      event.set()
      return True, "/tmp/sample.log", None

    run_eval.side_effect = finish_then_interrupt
    task_queue = Queue()
    results_queue = Queue()
    cleanup_failures = Queue()
    task_queue.put(
        worker_mod.ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=0,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test-eval",
            verifier_model="verifier",
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini"},
        harness_type="openclaw",
        shutdown_event=event,
        shutdown_cleanup_failures=cleanup_failures,
        credential_snapshot=SimpleNamespace(
            credential_values=("cleanup-secret",)
        ),
    )

    failure = cleanup_failures.get_nowait()
    self.assertEqual(failure["phase"], "harness_teardown")
    self.assertNotIn("cleanup-secret", failure["reason"])
    record_teardown.assert_called_once()
    self.assertTrue(results_queue.empty())

  @patch("multiverse.benchmark.worker.start_harness_containers")
  def test_unproven_cancelled_startup_reaches_runner_cleanup_channel(
      self, start_harness
  ):
    event = threading.Event()
    cleanup_error = RuntimeError("startup absence unproven")
    startup_error = InterruptedError("startup cancelled")
    startup_error.shutdown_cleanup_failure = (
        "openclaw_startup_cleanup",
        cleanup_error,
    )

    def cancel_start(*_args, **_kwargs):
      event.set()
      raise startup_error

    start_harness.side_effect = cancel_start
    task_queue = Queue()
    results_queue = Queue()
    cleanup_failures = Queue()
    task_queue.put(
        worker_mod.ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=0,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test-eval",
            verifier_model="verifier",
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini"},
        harness_type="openclaw",
        shutdown_event=event,
        shutdown_cleanup_failures=cleanup_failures,
    )

    failure = cleanup_failures.get_nowait()
    self.assertEqual(failure["phase"], "openclaw_startup_cleanup")
    self.assertIn("absence unproven", failure["reason"])
    self.assertTrue(results_queue.empty())

  def test_public_main_routes_late_keyboard_interrupt_through_active_finisher(
      self,
  ):
    finisher = MagicMock(side_effect=SystemExit(130))
    interrupt = KeyboardInterrupt()
    interrupt.shutdown_cleanup_failure = (
        "hermes_final_curator_cleanup",
        RuntimeError("curator cleanup unproven"),
    )

    def interrupt_late(_args):
      runner_mod._ACTIVE_INTERRUPT_FINISHER = finisher
      raise interrupt

    with (
        patch.object(runner_mod, "_main_impl", side_effect=interrupt_late),
        self.assertRaises(SystemExit) as raised,
    ):
      main(SimpleNamespace())

    self.assertEqual(raised.exception.code, 130)
    self.assertIs(finisher.call_args.args[0], interrupt)
    self.assertIsNone(runner_mod._ACTIVE_INTERRUPT_FINISHER)

  def test_final_curator_interrupt_cleanup_failure_closes_gate_as_failed(self):
    with tempfile.TemporaryDirectory() as parent:
      report = runner_mod._write_pending_outcome_accounting(
          parent,
          "eval",
          "run",
          [{
              "sample_id": "sample",
              "selection_ordinal": 1,
              "action_model": "model",
              "model_dir": "model",
              "scheduled": True,
          }],
      )
      interrupt = KeyboardInterrupt()
      interrupt.shutdown_cleanup_failure = (
          "hermes_final_curator_cleanup",
          RuntimeError("docker rm failed with gate-secret"),
      )
      failure = runner_mod._attached_shutdown_cleanup_failure(interrupt)
      reason = runner_mod._bounded_shutdown_cleanup_reason(
          [failure], ("gate-secret",)
      )
      persisted = runner_mod._write_interrupted_outcome_accounting(
          report, cleanup_failure_reason=reason
      )

    self.assertEqual(
        persisted["publication_gate_state"], "interrupted_cleanup_failed"
    )
    self.assertEqual(persisted["interruption"]["cleanup_status"], "failed")
    self.assertIn(
        "hermes_final_curator_cleanup",
        persisted["interruption"]["cleanup_failure_reason"],
    )
    self.assertNotIn(
        "gate-secret", persisted["interruption"]["cleanup_failure_reason"]
    )

  # isfile is mocked True so we exercise the docker-failure path; without it
  # the missing-file guard would short-circuit before Popen is reached.
  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_run_docker_for_sample_returns_sample_id_on_error(
      self, mock_open, mock_tqdm, mock_popen, mock_isfile
  ):
    mock_process = MagicMock()
    mock_process.returncode = 1
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process

    mock_file = MagicMock()
    mock_open.return_value.__enter__.return_value = mock_file

    success, log_path, error_detail = run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=5,
        sample_id="USER_SIMULATION_MT_SAMPLE_Agent-185",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    self.assertFalse(success)
    self.assertIsNotNone(log_path)
    self.assertIsNotNone(error_detail)

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker._extract_error_from_log", return_value="")
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_sighup_exit_is_not_mislabeled_as_container_timeout(
      self, mock_open, _mock_tqdm, mock_popen, _extract, _isfile
  ):
    mock_process = MagicMock(returncode=-1)
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process
    mock_open.return_value.__enter__.return_value = MagicMock()

    success, _log_path, error_detail = run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="sample",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    self.assertFalse(success)
    self.assertEqual(
        worker_mod._parse_unresolved_failure_marker(error_detail),
        {
            "error_kind": "container_exit_unclassified",
            "phase": "evaluation_container",
        },
    )
    self.assertNotIn("container_timeout", error_detail)

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch(
      "multiverse.benchmark.worker.time.monotonic",
      side_effect=[0.0, float("inf")],
  )
  @patch("multiverse.benchmark.worker.run_docker")
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_real_timeout_stays_typed_when_cleanup_leaves_negative_signal(
      self,
      mock_open,
      _mock_tqdm,
      mock_popen,
      mock_run_docker,
      _monotonic,
      _isfile,
  ):
    mock_process = MagicMock(returncode=-signal.SIGKILL)
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process
    mock_open.return_value.__enter__.return_value = MagicMock()

    success, _log_path, error_detail = run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="sample",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    self.assertFalse(success)
    self.assertEqual(
        worker_mod._parse_failure_disposition_marker(error_detail),
        {
            "disposition": "transient_infra",
            "error_kind": "container_timeout",
            "phase": "container",
        },
    )
    self.assertIsNone(worker_mod._parse_unresolved_failure_marker(error_detail))
    mock_run_docker.assert_called_once()

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_sample_mount_is_read_only(
      self, mock_open, mock_tqdm, mock_popen, mock_isfile
  ):
    """The canonical sample JSON mount must be read-only.
    It is shared across runs, and agent-executed code must not mutate the
    source. The results mount remains writable."""
    mock_process = MagicMock()
    mock_process.returncode = 0
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process
    mock_open.return_value.__enter__.return_value = MagicMock()

    run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="S1",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    cmd = mock_popen.call_args[0][0]
    abs_sample = os.path.abspath("/tmp/sample.json")
    sample_mount = f"{abs_sample}:/content/tool_use_metadata.json:ro"
    self.assertIn(sample_mount, cmd)
    # the results mount must remain writable (no :ro)
    results_mounts = [
        c for c in cmd if isinstance(c, str) and c.endswith(":/content/results")
    ]
    self.assertTrue(results_mounts, "results mount should be present and rw")
    self.assertIn(
        "MULTIVERSE_PROVIDER_CAPACITY_DIR=/tmp/multiverse-provider-capacity",
        cmd,
    )
    self.assertIn(
        provider_capacity.resolve_capacity_directory()
        + ":"
        + provider_capacity.CONTAINER_CAPACITY_DIRECTORY,
        cmd,
    )
    self.assertIn(
        f"{harness_lifecycle.MULTIVERSE_RUN_LABEL}={harness_lifecycle.MULTIVERSE_RUN_PID}",
        cmd,
    )
    self.assertIn(
        "multiverse-run-owner-version=1",
        cmd,
    )
    self.assertIn(
        f"multiverse-run-starttime={harness_lifecycle.MULTIVERSE_RUN_STARTTIME}",
        cmd,
    )
    self.assertIn(
        f"multiverse-run-nonce={harness_lifecycle.MULTIVERSE_RUN_NONCE}",
        cmd,
    )

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_vertex_names_are_blanked_in_evaluator_container(
      self, mock_open, mock_tqdm, mock_popen, mock_isfile
  ):
    """Vertex/ADC/project names are blanked in the evaluator container so
    a public Gemini client cannot inherit Vertex routing or GCP credential
    state. This holds even though the same names stay set in the host's
    own os.environ."""
    mock_process = MagicMock()
    mock_process.returncode = 0
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process
    mock_open.return_value.__enter__.return_value = MagicMock()

    run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="S1",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    cmd = mock_popen.call_args[0][0]
    for name in VERTEX_RUNTIME_SETTING_NAMES:
      self.assertIn(f"{name}=", cmd)

  @patch("multiverse.benchmark.worker.os.path.isfile", return_value=True)
  @patch("multiverse.benchmark.worker.subprocess.Popen")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.open")
  def test_vllm_route_identity_reaches_evaluation_container(
      self, mock_open, mock_tqdm, mock_popen, mock_isfile
  ):
    mock_process = MagicMock(returncode=0)
    mock_process.wait.return_value = None
    mock_popen.return_value = mock_process
    mock_open.return_value.__enter__.return_value = MagicMock()
    fingerprint = "a" * 64
    result_model_name = "vllm_local_CaseSensitive-Model__aaaaaaaaaaaa"

    run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="S1",
        agent="bare_harness_agent",
        action_model="vllm/CaseSensitive-Model",
        user_simulator_model="gemini_3_1_pro_low",
        docker_image="test-image",
        eval_name="test_eval",
        result_model_name=result_model_name,
        vllm_profile="local",
        vllm_routing_fingerprint=fingerprint,
    )

    cmd = mock_popen.call_args.args[0]
    self.assertIn("MULTIVERSE_VLLM_PROFILE=local", cmd)
    self.assertEqual(cmd[cmd.index("--vllm_profile") + 1], "local")
    self.assertEqual(
        cmd[cmd.index("--vllm_routing_fingerprint") + 1], fingerprint
    )
    self.assertEqual(
        cmd[cmd.index("--result_model_name") + 1], result_model_name
    )

  def test_vllm_route_identity_is_required_as_a_complete_pair(self):
    common = {
        "sample_file_path": "/tmp/sample.json",
        "index": 1,
        "sample_id": "S1",
        "agent": "bare_harness_agent",
        "action_model": "vllm/model",
        "user_simulator_model": "gemini_3_1_pro_low",
        "docker_image": "test-image",
        "eval_name": "test_eval",
    }
    with self.assertRaisesRegex(ValueError, "requires a preflight"):
      run_docker_for_sample(**common, vllm_profile="local")
    with self.assertRaisesRegex(ValueError, "requires a vLLM profile"):
      run_docker_for_sample(**common, vllm_routing_fingerprint="a" * 64)

  @patch("multiverse.benchmark.worker.tqdm")
  def test_run_docker_for_sample_missing_file_returns_error(self, mock_tqdm):
    # A missing sample file must be reported as a failed sample (error tuple),
    # not raise and not let Docker create a root-owned dir at the mount source.
    success, log_path, error_detail = run_docker_for_sample(
        sample_file_path="/tmp/multiverse_definitely_missing_sample_xyz.json",
        index=2,
        sample_id="USER_SIMULATION_MT_SAMPLE_Agent-185",
        agent="bare_harness_agent",
        action_model="gemini_3_1_pro_high",
        user_simulator_model="gemini_3_1_pro_high",
        docker_image="test-image",
        eval_name="test_eval",
    )

    self.assertFalse(success)
    self.assertIsNotNone(log_path)
    self.assertIn("missing", error_detail.lower())

  @patch("multiverse.benchmark.worker._write_skeleton_result")
  @patch("multiverse.benchmark.worker.run_docker_for_sample")
  @patch("multiverse.benchmark.worker.tqdm")
  @patch("multiverse.benchmark.worker.logger")
  def test_worker_puts_sample_id_in_results_queue(
      self, mock_logger, mock_tqdm, mock_run_docker, _write_skeleton
  ):
    task_queue = Queue()
    results_queue = Queue()

    mock_run_docker.return_value = (
        False,
        "/tmp/logs/sample.log",
        "OUTPUT_SKIPPED: Error occurred",
    )

    from multiverse.benchmark.scheduler import ScheduledTask

    task_queue.put(
        ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=3,
            sample_id="USER_SIMULATION_ST_SAMPLE_notes_0",
            agent="bare_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test_eval",
            verifier_model=None,
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )
    task_queue.put(None)

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "resolved-model-name"},
        vllm_profile="local",
        vllm_routing_fingerprint="a" * 64,
    )

    result = results_queue.get()
    self.assertEqual(result[0], "error")
    self.assertEqual(result[1], "USER_SIMULATION_ST_SAMPLE_notes_0")
    self.assertEqual(result[2], "gemini_3_1_pro_high")
    self.assertEqual(result[3], "/tmp/logs/sample.log")
    self.assertEqual(result[4], "OUTPUT_SKIPPED: Error occurred")
    self.assertEqual(
        mock_run_docker.call_args.kwargs["result_model_name"],
        "resolved-model-name",
    )
    self.assertEqual(mock_run_docker.call_args.kwargs["vllm_profile"], "local")
    self.assertEqual(
        mock_run_docker.call_args.kwargs["vllm_routing_fingerprint"],
        "a" * 64,
    )

  @patch("multiverse.benchmark.worker._write_skeleton_result")
  @patch("multiverse.benchmark.worker.start_harness_containers")
  def test_worker_passes_v4_to_harness_startup(
      self, start_harness, _write_skeleton
  ):
    from multiverse.benchmark.scheduler import ScheduledTask
    from multiverse.exceptions import HarnessSecurityError

    start_harness.side_effect = HarnessSecurityError(
        "tool_surface_manifest_mismatch"
    )
    task_queue = Queue()
    results_queue = Queue()
    task_queue.put(
        ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=3,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test_eval",
            verifier_model=None,
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )
    task_queue.put(None)

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini-3.1-pro-preview"},
        harness_type="openclaw",
    )

  @patch("multiverse.benchmark.worker._write_skeleton_result")
  @patch("multiverse.benchmark.worker.start_harness_containers")
  def test_worker_preserves_structured_harness_security_failure(
      self, start_harness, _write_skeleton
  ):
    from multiverse.benchmark.scheduler import ScheduledTask
    from multiverse.exceptions import HarnessSecurityError

    start_harness.side_effect = HarnessSecurityError(
        "tool_surface_manifest_mismatch",
        diagnostic={"harness": "opencode", "status": "manifest_changed"},
    )
    task_queue = Queue()
    results_queue = Queue()
    task_queue.put(
        ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=3,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test_eval",
            verifier_model=None,
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )
    task_queue.put(None)

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini-3.1-pro-preview"},
        harness_type="opencode",
    )

    result = results_queue.get()
    record = json.loads(result[4].splitlines()[0].partition(":")[2])
    self.assertEqual(record["disposition"], "security_failure")
    self.assertEqual(record["error_kind"], "tool_surface_manifest_mismatch")
    diagnostic = worker_mod._parse_security_diagnostic_marker(
        result[4], error_kind="tool_surface_manifest_mismatch"
    )
    self.assertEqual(
        diagnostic,
        {
            "version": 1,
            "error_kind": "tool_surface_manifest_mismatch",
            "evidence": {
                "harness": "opencode",
                "status": "manifest_changed",
            },
        },
    )

  @patch("multiverse.benchmark.worker._write_skeleton_result")
  @patch("multiverse.benchmark.worker.start_harness_containers")
  def test_unknown_host_worker_exception_is_unresolved_without_skeleton(
      self, start_harness, write_skeleton
  ):
    from multiverse.benchmark.scheduler import ScheduledTask

    start_harness.side_effect = RuntimeError("new host-side failure")
    task_queue = Queue()
    results_queue = Queue()
    task_queue.put(
        ScheduledTask(
            sample_file="/tmp/sample.json",
            sample_index=3,
            sample_id="sample",
            agent="end_user_harness_agent",
            action_model="gemini_3_1_pro_high",
            user_simulator_model="gemini_3_1_pro_high",
            image_name="test-image",
            eval_name="test_eval",
            verifier_model=None,
            do_inference=True,
            source_result_path=None,
            publication=_publication_plan(),
        )
    )
    task_queue.put(None)

    run_task_worker(
        task_queue,
        results_queue,
        0,
        {"gemini_3_1_pro_high": "gemini-3.1-pro-preview"},
        harness_type="opencode",
    )

    result = results_queue.get()
    self.assertEqual(result[:3], ("error", "sample", "gemini_3_1_pro_high"))
    self.assertEqual(
        worker_mod._parse_unresolved_failure_marker(result[4]),
        {"error_kind": "worker_exception", "phase": "host_worker"},
    )
    self.assertIn("new host-side failure", result[4])
    write_skeleton.assert_not_called()


class TestFilterSamples(unittest.TestCase):

  def test_filter_samples_single_id(self):
    samples = [
        {"task_id": "sample_1"},
        {"task_id": "sample_2"},
        {"task_id": "sample_3"},
    ]
    result = filter_samples(samples, "sample_2")
    self.assertEqual(len(result), 1)
    self.assertEqual(result[0]["task_id"], "sample_2")

  @patch("multiverse.benchmark.runner.logger")
  def test_filter_samples_comma_separated(self, mock_logger):
    samples = [
        {"task_id": "sample_1"},
        {"task_id": "sample_2"},
        {"task_id": "sample_3"},
        {"task_id": "sample_4"},
    ]
    result = filter_samples(samples, "sample_1,sample_3,sample_4")
    self.assertEqual(len(result), 3)
    ids = [s["task_id"] for s in result]
    self.assertIn("sample_1", ids)
    self.assertIn("sample_3", ids)
    self.assertIn("sample_4", ids)

  @patch("multiverse.benchmark.runner.logger")
  def test_filter_samples_comma_separated_with_spaces(self, mock_logger):
    samples = [
        {"task_id": "sample_1"},
        {"task_id": "sample_2"},
    ]
    result = filter_samples(samples, "sample_1 , sample_2")
    self.assertEqual(len(result), 2)

  @patch("multiverse.benchmark.runner.logger")
  def test_filter_samples_partial_match_raises(self, mock_logger):
    """A mix of valid and invalid ids must FAIL, not silently run the subset.

    Returning only the matched sample would let a typo in a multi-id
    selector quietly shrink the cohort. Partial selection is opt-in at the
    resolver level.
    """
    samples = [
        {"task_id": "sample_1"},
        {"task_id": "sample_2"},
    ]
    with self.assertRaises(ValueError) as ctx:
      filter_samples(samples, "sample_1,sample_missing")
    self.assertIn("sample_missing", str(ctx.exception))

  @patch("multiverse.benchmark.runner.logger")
  def test_filter_samples_zero_match_raises(self, mock_logger):
    samples = [{"task_id": "sample_1"}]
    with self.assertRaises(ValueError):
      filter_samples(samples, "nope_not_here")

  def test_resolver_allows_partial_only_when_opted_in(self):
    """The shared resolver can still return a subset, but only explicitly."""
    from multiverse.benchmark import tasks as sample_extraction

    samples = [{"task_id": "sample_1"}, {"task_id": "sample_2"}]
    selected = sample_extraction.resolve_sample_selection(
        samples, "sample_1,sample_missing", allow_partial=True
    )
    self.assertEqual([s["task_id"] for s in selected], ["sample_1"])

  def test_resolver_error_carries_missing_and_matched(self):
    from multiverse.benchmark import tasks as sample_extraction

    samples = [{"task_id": "sample_1"}]
    with self.assertRaises(sample_extraction.SampleSelectionError) as ctx:
      sample_extraction.resolve_sample_selection(
          samples, "sample_1,missing_a,missing_b"
      )
    self.assertEqual(sorted(ctx.exception.missing), ["missing_a", "missing_b"])
    self.assertEqual(ctx.exception.matched, ["sample_1"])

  def test_generated_eval_name_distinguishes_vllm_profile(self):
    from multiverse.benchmark import runner

    base = {
        "input": "/datasets/tasks.parquet",
        "action_model": "vllm/model",
        "harness": None,
    }
    local = runner.generate_eval_name(
        SimpleNamespace(**base, vllm_profile="local")
    )
    hosted = runner.generate_eval_name(
        SimpleNamespace(**base, vllm_profile="hosted")
    )

    self.assertNotEqual(local, hosted)
    # Without an end-user harness the name says the bare harness.
    self.assertTrue(local.endswith("-bare-vllm-local"))
    self.assertTrue(hosted.endswith("-bare-vllm-hosted"))

  def test_duplicate_sample_ids_are_scheduled_once(self):
    from multiverse.benchmark import tasks as sample_extraction

    selected = sample_extraction.resolve_sample_selection(
        [{"task_id": "sample_1"}], "sample_1,sample_1"
    )
    self.assertEqual(len(selected), 1)


class TestSamplesCliOverride(unittest.TestCase):

  @staticmethod
  def _runner_cwd():
    from multiverse.config import PROJECT_ROOT

    return str(PROJECT_ROOT)

  @staticmethod
  def _runner_command():
    return [sys.executable, "-m", "multiverse.benchmark.runner"]

  def test_approved_version_matches_runtime_surface_policy(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.harnesses.openclaw.policy import get_api_version as policy_api_version

    self.assertEqual(runner_mod.get_api_version(), policy_api_version())

  def test_sample_extraction_requires_explicit_input(self):
    from multiverse.benchmark import tasks as sample_extraction

    self.assertEqual(
        sample_extraction.resolve_input_reference("data/ST"), "data/ST"
    )
    reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"
    self.assertEqual(
        sample_extraction.resolve_input_reference(reference), reference
    )
    with self.assertRaisesRegex(ValueError, "bundled default dataset"):
      sample_extraction.resolve_input_reference(None)

  def test_direct_runner_uses_explicit_debranded_input(self):
    from multiverse.benchmark import runner as runner_mod

    args = SimpleNamespace(
        action_model="gemini_3_flash",
        user_simulator_model="gemini_3_1_pro_high",
        verifier_model=None,
        vllm_profile=None,
        input="/datasets/tasks.parquet",
        harness="openhands",
        eval_name="paper-openhands",
    )
    with (
        patch.object(
            runner_mod.sample_extraction,
            "resolve_input_reference",
            return_value="/datasets/tasks.parquet",
        ) as resolve,
        patch.object(
            runner_mod,
            "_preflight_sample_selection",
            side_effect=RuntimeError("reached shared preflight"),
        ) as preflight,
        self.assertRaisesRegex(RuntimeError, "reached shared preflight"),
    ):
      runner_mod.main(args)
    resolve.assert_called_once_with(
        "/datasets/tasks.parquet", runner_mod.PROJECT_ROOT
    )
    preflight.assert_called_once_with(args)

  @patch(
      "multiverse.benchmark.runner._finalize_outcome_accounting",
      side_effect=lambda report, *_args, **_kwargs: report,
  )
  @patch(
      "multiverse.benchmark.runner._write_outcome_accounting",
      return_value={
          "publication_gate_passed": True,
          "reconciled": True,
          "attempted": 1,
          "scored": 1,
          "declared_attempted": 1,
          "declared_scored": 1,
          "path": "/tmp/outcome-report.json",
      },
  )
  @patch("multiverse.benchmark.runner.write_skip_report", return_value={})
  @patch("multiverse.benchmark.runner._generate_csv_for_pending_gate")
  @patch("multiverse.benchmark.runner.summarize_results_from_csv")
  @patch("multiverse.benchmark.runner.cleanup_orphan_containers")
  @patch("multiverse.benchmark.runner.filter_samples")
  @patch("multiverse.benchmark.runner.load_dataset_tasks")
  @patch("multiverse.benchmark.runner.EnvConfig")
  @patch("multiverse.benchmark.runner.Queue")
  @patch("multiverse.benchmark.runner.threading.Thread")
  @patch("multiverse.benchmark.runner.tqdm")
  def test_cli_samples_overrides_env_var(
      self,
      mock_tqdm,
      mock_thread,
      mock_queue,
      mock_env_config,
      mock_load_tasks,
      mock_filter_samples,
      mock_cleanup,
      mock_summarize,
      mock_generate_csv,
      mock_write_skip_report,
      _mock_outcome_accounting,
      _mock_finalize_outcome,
  ):
    mock_load_tasks.return_value = [{"task_id": "sample_1"}]
    # filter_samples returns the same dicts main() already stamped with
    # sample_id (runner stamps every sample before filtering), so the mock
    # must carry sample_id or the per-sample file-write loop KeyErrors.
    mock_filter_samples.return_value = [
        {"task_id": "sample_1", "sample_id": "00000_sample_1"}
    ]

    mock_task_queue = MagicMock()
    mock_results_queue = MagicMock()
    mock_curator_usage_queue = MagicMock()
    mock_curator_usage_queue.get_nowait.side_effect = Empty
    mock_queue.side_effect = [
        mock_task_queue,
        mock_results_queue,
        mock_curator_usage_queue,
    ]
    mock_results_queue.empty.return_value = True
    mock_results_queue.get.side_effect = Exception("No results")

    mock_join_thread = MagicMock()
    mock_join_thread.is_alive.return_value = False
    mock_thread.return_value = mock_join_thread

    mock_args = MagicMock()
    mock_args.samples = "sample_1"
    mock_args.action_model = "gemini_3_1_pro_high"
    mock_args.limit = None
    mock_args.max_concurrency = 4
    mock_args.force = False
    mock_args.force_score = False
    mock_args.eval_name = "test_eval"
    mock_args.agent = "bare_harness_agent"
    mock_args.harness = None
    mock_args.user_simulator_model = "gemini_3_1_pro_high"
    mock_args.verifier_model = None
    mock_args.verifier_votes = 3
    mock_args.image_name = "sha256:" + "a" * 64
    # As the argument parser leaves them when no vLLM address is given.
    mock_args.vllm_host = None
    mock_args.vllm_port = None
    # load_dataset_tasks is mocked, but main() still digests the dataset to
    # name the content-addressed sample dir. Point --input at a real file and
    # redirect SAMPLES_DIR so the written sample lands in a temp dir.
    with tempfile.TemporaryDirectory() as tmpdir:
      dataset_path = os.path.join(tmpdir, "test.parquet")
      with open(dataset_path, "wb") as dataset_file:
        dataset_file.write(b"test-dataset")
        mock_args.input = dataset_path
        with (
            patch.dict(
                os.environ,
                {"GEMINI_API_KEY": "unit-test-gemini-key"},
            ),
            patch(
                "multiverse.benchmark.runner.env_path",
                os.path.join(tmpdir, "empty.env"),
            ),
            patch("multiverse.benchmark.runner._validate_runtime_api_image"),
            patch("multiverse.config.SAMPLES_DIR", tmpdir),
            patch("multiverse.config.RESULTS_DIR", tmpdir),
            patch(
                "multiverse.benchmark.runner.sample_extraction."
                "preflight_exact_sample_selection"
            ),
            patch(
                "multiverse.benchmark.runner._finalize_staged_tasks",
                return_value={
                    "published": 1,
                    "security_invalid": 0,
                    "failed": 0,
                },
            ),
            patch(
                "multiverse.benchmark.runner."
                "_consume_runtime_build_attestation_from_environment",
                return_value=(
                    {
                        "schema_version": 1,
                        "evaluation_runtime_image_id": "sha256:" + "a" * 64,
                        "harness_server_runtime_image_id": None,
                        "cli_built_runtime_image_ids": {},
                    },
                    "",
                ),
            ),
        ):
          main(mock_args)

    mock_cleanup.assert_called_once_with()
    # filter_samples gets the --samples value.
    mock_filter_samples.assert_called_once()
    self.assertEqual(mock_filter_samples.call_args[0][1], "sample_1")
    report_tasks = mock_write_skip_report.call_args[0][3]
    self.assertEqual(len(report_tasks), 1)
    self.assertEqual(report_tasks[0]["sample_id"], "00000_sample_1")
    self.assertEqual(report_tasks[0]["sample_index"], 0)
    self.assertEqual(report_tasks[0]["action_model"], "gemini_3_1_pro_high")
    self.assertEqual(report_tasks[0]["model_dir"], "gemini-3.1-pro-preview")
    from multiverse.benchmark import runner as runner_mod

    self.assertTrue(
        report_tasks[0]["publication"].final_result_path.endswith(
            result_filename("00000_sample_1", runner_mod.RUN_TIMESTAMP)
        )
    )
    self.assertEqual(_mock_finalize_outcome.call_count, 2)
    self.assertEqual(
        _mock_finalize_outcome.call_args_list[0].kwargs,
        {
            "publication_gate_passed": False,
            "publication_gate_state": "summary_pending",
        },
    )
    self.assertEqual(
        _mock_finalize_outcome.call_args_list[1].kwargs,
        {
            "publication_gate_passed": True,
            "publication_gate_state": "final",
        },
    )
    mock_generate_csv.assert_called_once_with(
        "test_eval", "/tmp/outcome-report.json"
    )

  @patch(
      "multiverse.benchmark.runner._finalize_outcome_accounting",
      side_effect=lambda report, *_args, **_kwargs: report,
  )
  @patch(
      "multiverse.benchmark.runner._write_outcome_accounting",
      return_value={
          "publication_gate_passed": True,
          "reconciled": True,
          "attempted": 1,
          "scored": 1,
          "declared_attempted": 1,
          "declared_scored": 1,
          "path": "/tmp/outcome-report.json",
      },
  )
  @patch("multiverse.benchmark.runner.write_skip_report", return_value={})
  @patch("multiverse.benchmark.runner._generate_csv_for_pending_gate")
  @patch("multiverse.benchmark.runner.summarize_results_from_csv")
  @patch("multiverse.benchmark.runner.cleanup_orphan_containers")
  @patch("multiverse.benchmark.runner.filter_samples")
  @patch("multiverse.benchmark.runner.load_dataset_tasks")
  @patch("multiverse.benchmark.runner.EnvConfig")
  @patch("multiverse.benchmark.runner.Queue")
  @patch("multiverse.benchmark.runner.threading.Thread")
  @patch("multiverse.benchmark.runner.tqdm")
  def test_no_samples_option_selects_every_task(
      self,
      mock_tqdm,
      mock_thread,
      mock_queue,
      mock_env_config,
      mock_load_tasks,
      mock_filter_samples,
      mock_cleanup,
      mock_summarize,
      mock_generate_csv,
      mock_write_skip_report,
      _mock_outcome_accounting,
      _mock_finalize_outcome,
  ):
    mock_load_tasks.return_value = [{"task_id": "sample_1"}]
    # filter_samples returns the same dicts main() already stamped with
    # sample_id (runner stamps every sample before filtering), so the mock
    # must carry sample_id or the per-sample file-write loop KeyErrors.
    mock_filter_samples.return_value = [
        {"task_id": "sample_1", "sample_id": "00000_sample_1"}
    ]

    mock_task_queue = MagicMock()
    mock_results_queue = MagicMock()
    mock_curator_usage_queue = MagicMock()
    mock_curator_usage_queue.get_nowait.side_effect = Empty
    mock_queue.side_effect = [
        mock_task_queue,
        mock_results_queue,
        mock_curator_usage_queue,
    ]
    mock_results_queue.empty.return_value = True
    mock_results_queue.get.side_effect = Exception("No results")

    mock_join_thread = MagicMock()
    mock_join_thread.is_alive.return_value = False
    mock_thread.return_value = mock_join_thread

    mock_args = MagicMock()
    mock_args.samples = None
    mock_args.action_model = "gemini_3_1_pro_high"
    mock_args.limit = None
    mock_args.max_concurrency = 4
    mock_args.force = False
    mock_args.force_score = False
    mock_args.eval_name = "test_eval"
    mock_args.agent = "bare_harness_agent"
    mock_args.harness = None
    mock_args.user_simulator_model = "gemini_3_1_pro_high"
    mock_args.verifier_model = None
    mock_args.verifier_votes = 3
    mock_args.image_name = "sha256:" + "a" * 64
    # As the argument parser leaves them when no vLLM address is given.
    mock_args.vllm_host = None
    mock_args.vllm_port = None
    # load_dataset_tasks is mocked, but main() still digests the dataset to
    # name the content-addressed sample dir. Point --input at a real file and
    # redirect SAMPLES_DIR so the written sample lands in a temp dir.
    with tempfile.TemporaryDirectory() as tmpdir:
      dataset_path = os.path.join(tmpdir, "test.parquet")
      with open(dataset_path, "wb") as dataset_file:
        dataset_file.write(b"test-dataset")
      mock_args.input = dataset_path
      with (
          patch.dict(
              os.environ,
              {"GEMINI_API_KEY": "unit-test-gemini-key"},
          ),
          patch(
              "multiverse.benchmark.runner.env_path",
              os.path.join(tmpdir, "empty.env"),
          ),
          patch("multiverse.benchmark.runner._validate_runtime_api_image"),
          patch("multiverse.config.SAMPLES_DIR", tmpdir),
          patch("multiverse.config.RESULTS_DIR", tmpdir),
          patch(
              "multiverse.benchmark.runner."
              "_consume_runtime_build_attestation_from_environment",
              return_value=(
                  {
                      "schema_version": 1,
                      "evaluation_runtime_image_id": "sha256:" + "a" * 64,
                      "harness_server_runtime_image_id": None,
                      "cli_built_runtime_image_ids": {},
                  },
                  "",
              ),
          ),
      ):
        main(mock_args)

    mock_cleanup.assert_called_once_with()
    # No --samples: filter_samples is asked for every task.
    mock_filter_samples.assert_called_once()
    self.assertIsNone(mock_filter_samples.call_args[0][1])


class _ReachedCredentialSnapshot(Exception):
  """Stops a scripted run at the point where it resolves its credentials."""


class TestLocalVllmAddressArguments(unittest.TestCase):
  """The address of the user's own vLLM server is two runner arguments."""

  def _run_to_credential_snapshot(self, *, environment=None, **arguments):
    """Run the runner until it asks for its credential snapshot.

    Returns the stand-in for `create_credential_snapshot`, which ends the run
    when it is called, and the error that ended the run.
    """
    args = SimpleNamespace(
        action_model="vllm/served-model",
        user_simulator_model="gemini_3_1_pro_high",
        verifier_model="gemini_3_1_pro_high",
        input="/datasets/tasks.parquet",
        agent="bare_harness_agent",
        harness=None,
        eval_name="vllm-address-test",
        image_name="sha256:" + "a" * 64,
        samples=None,
        limit=None,
        force=False,
        force_score=False,
        **arguments,
    )
    with (
        tempfile.TemporaryDirectory() as results_dir,
        patch.dict(os.environ, environment or {}),
        patch.object(
            runner_mod.sample_extraction,
            "resolve_input_reference",
            return_value=args.input,
        ),
        patch.object(runner_mod, "_preflight_sample_selection"),
        patch.object(runner_mod, "_hold_eval_run_lock"),
        patch.object(multiverse_config, "RESULTS_DIR", results_dir),
        patch.object(
            runner_mod,
            "create_credential_snapshot",
            side_effect=_ReachedCredentialSnapshot(),
        ) as create,
        patch.object(runner_mod, "install_credential_snapshot") as install,
    ):
      try:
        runner_mod.main(args)
      except (Exception, SystemExit) as error:  # pylint: disable=broad-except
        # Nothing of a run follows the snapshot that was never made.
        install.assert_not_called()
        return create, error
    raise AssertionError("the runner went past its credential snapshot")

  def _credential_snapshot_call(self, **options):
    create, error = self._run_to_credential_snapshot(**options)
    self.assertIsInstance(error, _ReachedCredentialSnapshot, repr(error))
    create.assert_called_once()
    return create.call_args

  def test_runner_gives_the_address_of_its_arguments_to_the_snapshot(self):
    from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE

    cases = (
        ({}, DEFAULT_LOCAL_VLLM_BASE),
        ({"vllm_host": None, "vllm_port": None}, DEFAULT_LOCAL_VLLM_BASE),
        (
            {"vllm_host": "gpu.example", "vllm_port": 31255},
            "http://gpu.example:31255/v1",
        ),
        (
            {"vllm_host": "203.0.113.5", "vllm_port": None},
            "http://203.0.113.5:8777/v1",
        ),
        (
            {"vllm_host": None, "vllm_port": 18777},
            "http://127.0.0.1:18777/v1",
        ),
        (
            {"vllm_host": "2001:db8::5", "vllm_port": 8777},
            "http://[2001:db8::5]:8777/v1",
        ),
    )
    for arguments, expected in cases:
      with self.subTest(arguments=arguments):
        snapshot_call = self._credential_snapshot_call(**arguments)
        self.assertEqual(
            snapshot_call.args,
            (
                (
                    "vllm/served-model",
                    "gemini_3_1_pro_high",
                ),
            ),
        )
        self.assertEqual(
            snapshot_call.kwargs,
            {
                "env_path": runner_mod.env_path,
                "vllm_profile": "local",
                "local_vllm_base": expected,
            },
        )

  def test_runner_takes_the_address_from_its_arguments_and_not_the_shell(self):
    """The name that carries the address to workers is no input of a run."""
    from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
    from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING

    shell = {LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:18002/v1"}
    for arguments, expected in (
        ({}, DEFAULT_LOCAL_VLLM_BASE),
        (
            {"vllm_host": "gpu.example", "vllm_port": 31255},
            "http://gpu.example:31255/v1",
        ),
    ):
      with self.subTest(arguments=arguments):
        snapshot_call = self._credential_snapshot_call(
            environment=shell, **arguments
        )
        self.assertEqual(snapshot_call.kwargs["local_vllm_base"], expected)

  def test_runner_refuses_an_address_that_is_not_a_host_and_a_port(self):
    for arguments, message in (
        ({"vllm_host": "http://x"}, "the vLLM host must be a host name"),
        ({"vllm_host": "host:1"}, "the vLLM host must be a host name"),
        ({"vllm_host": "beef:1"}, "the vLLM host must be a host name"),
        ({"vllm_port": 0}, "the vLLM port must be between 1 and 65535"),
        ({"vllm_port": 65536}, "the vLLM port must be between 1 and 65535"),
    ):
      with self.subTest(arguments=arguments):
        create, error = self._run_to_credential_snapshot(**arguments)
        self.assertIsInstance(error, (ValueError, SystemExit), repr(error))
        self.assertIn(message, str(error))
        # No credential is resolved for an address that is refused.
        create.assert_not_called()

  def test_key_report_of_a_keyless_local_server_names_no_loopback(self):
    """The user's own server may be on any host, so the report of a run
    without a key says only that the server is called without one."""
    for key, expected in (
        (
            "",
            (
                "[api_key:action] vllm/served-model: optional"
                " LOCAL_VLLM_API_KEY is not set; calling the vLLM server"
                " without a key"
            ),
        ),
        (
            "local-key",
            (
                "[api_key:action] vllm/served-model:"
                " env_var=LOCAL_VLLM_API_KEY → configured"
            ),
        ),
    ):
      with (
          self.subTest(key=bool(key)),
          patch.object(runner_mod, "get_model_api_key", return_value=key),
          patch("builtins.print") as printer,
      ):
        runner_mod._print_api_key_for_model(
            "action", "vllm/served-model", vllm_profile="local"
        )
      # The report is the last line; resolving the model may print before it.
      self.assertEqual(printer.call_args_list[-1], call(expected))
      self.assertEqual(
          [
              printed
              for printed in printer.call_args_list
              if "[api_key:" in str(printed)
          ],
          [call(expected)],
      )
      self.assertNotIn("loopback", str(printer.call_args_list))

  def test_runner_parser_takes_a_host_and_a_numeric_port(self):
    """Every call ends in --help, so the parser is all that ever runs."""
    command = [sys.executable, "-m", "multiverse.benchmark.runner"]
    accepted = subprocess.run(
        [
            *command,
            "--vllm_host",
            "gpu.example",
            "--vllm_port",
            "31255",
            "--help",
        ],
        cwd=str(runner_mod.PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    self.assertEqual(accepted.returncode, 0, accepted.stderr)
    help_text = " ".join(accepted.stdout.split())
    self.assertIn("--vllm_host VLLM_HOST", help_text)
    self.assertIn("--vllm_port VLLM_PORT", help_text)
    self.assertIn("(default 127.0.0.1)", help_text)
    self.assertIn("(default 8777)", help_text)

    refused = subprocess.run(
        [*command, "--vllm_port", "http", "--help"],
        cwd=str(runner_mod.PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    self.assertEqual(refused.returncode, 2, refused.stdout)
    self.assertIn("argument --vllm_port: invalid int value", refused.stderr)


class TestCorruptedResultRetryLimit(unittest.TestCase):
  """Corrupted JSON results should be re-run once, then permanently skipped."""

  def setUp(self):
    self.tmpdir = os.path.join("/tmp", "test_runner_retry")
    os.makedirs(self.tmpdir, exist_ok=True)

  def tearDown(self):
    import shutil

    shutil.rmtree(self.tmpdir, ignore_errors=True)

  def _write_corrupted(self, path):
    with open(path, "w") as f:
      f.write("{corrupted json")

  def test_first_corruption_creates_retry_marker_and_reruns(self):
    """First corrupted result: create .retry marker, schedule re-run."""
    result_path = os.path.join(self.tmpdir, "sample.json")
    retry_marker = result_path + ".retry"
    self._write_corrupted(result_path)

    # Simulate the logic from runner.py's main loop
    should_rerun = False
    should_skip = False
    try:
      with open(result_path, "r") as f:
        json.load(f)
    except (json.JSONDecodeError, OSError):
      if os.path.exists(retry_marker):
        should_skip = True
      else:
        open(retry_marker, "w").close()
        should_rerun = True

    self.assertTrue(should_rerun)
    self.assertFalse(should_skip)
    self.assertTrue(os.path.exists(retry_marker))

  def test_second_corruption_skips_permanently(self):
    """Second corrupted result (retry marker exists): skip permanently."""
    result_path = os.path.join(self.tmpdir, "sample.json")
    retry_marker = result_path + ".retry"
    self._write_corrupted(result_path)
    # Pre-create retry marker (simulates first corruption already happened)
    open(retry_marker, "w").close()

    should_rerun = False
    should_skip = False
    try:
      with open(result_path, "r") as f:
        json.load(f)
    except (json.JSONDecodeError, OSError):
      if os.path.exists(retry_marker):
        should_skip = True
      else:
        open(retry_marker, "w").close()
        should_rerun = True

    self.assertTrue(should_skip)
    self.assertFalse(should_rerun)

  def test_valid_result_no_marker(self):
    """Valid JSON result: no retry marker created."""
    result_path = os.path.join(self.tmpdir, "sample.json")
    retry_marker = result_path + ".retry"
    with open(result_path, "w") as f:
      json.dump({"skipped": False, "sample_id": "test"}, f)

    should_rerun = False
    try:
      with open(result_path, "r") as f:
        existing = json.load(f)
      if existing.get("skipped"):
        should_rerun = True
    except (json.JSONDecodeError, OSError):
      should_rerun = True

    self.assertFalse(should_rerun)
    self.assertFalse(os.path.exists(retry_marker))


class TestUpdateRunSnapshot(unittest.TestCase):
  """An unreadable EXISTING snapshot must be left alone (skipping the
  best-effort update), never rewritten with only the update fields."""

  def test_unreadable_snapshot_not_clobbered(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.results.metadata import run_snapshot_path

    with tempfile.TemporaryDirectory() as td:
      snap_path = run_snapshot_path(td, "ev", runner_mod.RUN_TIMESTAMP)
      os.makedirs(os.path.dirname(snap_path), exist_ok=True)
      with open(snap_path, "w") as f:
        f.write("not json {")
      runner_mod._update_run_snapshot(
          td, "ev", runner_mod.RUN_TIMESTAMP, {"dataset_sample_dir": "/x"}
      )
      with open(snap_path) as f:
        self.assertEqual(f.read(), "not json {")

  def test_missing_snapshot_created_with_updates(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.results.metadata import run_snapshot_path

    with tempfile.TemporaryDirectory() as td:
      runner_mod._update_run_snapshot(
          td, "ev", runner_mod.RUN_TIMESTAMP, {"dataset_sample_dir": "/x"}
      )
      with open(run_snapshot_path(td, "ev", runner_mod.RUN_TIMESTAMP)) as f:
        snap = json.load(f)
      self.assertEqual(snap["dataset_sample_dir"], "/x")
      self.assertEqual(snap["eval_name"], "ev")

  def test_openclaw_runtime_image_ids_are_persisted(self):
    from multiverse.benchmark import runner as runner_mod

    bundle = {
        "gateway": {"reference": "registry@sha256:digest", "image_id": "g"},
        "boundary": {"reference": "boundary:dev", "image_id": "b"},
        "sandbox": {"reference": "sandbox:dev", "image_id": "s"},
    }
    with (
        patch.dict(
            os.environ,
            {
                "MULTIVERSE_DB_STATE_TIMEOUT_SECONDS": "51",
                "OPENAI_API_KEY": "private",
                "SLACK_WEBHOOK_URL": "private",
            },
        ),
        patch.object(
            runner_mod,
            "runtime_image_metadata",
            return_value={"openclaw_runtime_images": bundle},
        ),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      runner_mod._write_run_metadata(_run_plan())

    settings = update.call_args.args[3]["eval_settings"]
    self.assertEqual(settings["MULTIVERSE_DB_STATE_TIMEOUT_SECONDS"], "51")
    self.assertNotIn("OPENAI_API_KEY", settings)
    self.assertNotIn("SLACK_WEBHOOK_URL", settings)
    self.assertEqual(
        update.call_args.args[3]["openclaw_runtime_images"], bundle
    )
    self.assertEqual(
        update.call_args.args[3]["tool_version"],
        runner_mod.get_api_version(),
    )

  def test_resource_admission_is_recorded_but_not_resume_identity(self):
    from multiverse.benchmark import runner as runner_mod

    policy = {
        "startup_max_in_flight": 4,
        "startup_wait_seconds": 1800.0,
        "openclaw_max_active": 4,
        "openclaw_current_capacity": 2,
        "openclaw_active_wait_seconds": 900.0,
    }
    with (
        patch.object(runner_mod, "runtime_image_metadata", return_value={}),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      metadata = runner_mod._write_run_metadata(
          _run_plan(), resource_admission=policy
      )

    self.assertEqual(update.call_args.args[3]["resource_admission"], policy)
    projection = runner_mod._run_input_evidence_projection(
        metadata, _run_plan()
    )
    self.assertNotIn("resource_admission", projection)

  def test_opencode_runtime_image_id_is_persisted(self):
    from multiverse.benchmark import runner as runner_mod

    image = {
        "reference": "ghcr.io/opencode@sha256:digest",
        "image_id": "sha256:" + "f" * 64,
    }
    with (
        patch.object(
            runner_mod,
            "runtime_image_metadata",
            return_value={"opencode_runtime_image": image},
        ),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      runner_mod._write_run_metadata(_run_plan())

    self.assertEqual(update.call_args.args[3]["opencode_runtime_image"], image)

  def test_evaluation_and_harness_server_image_ids_are_explicit(self):
    from multiverse.benchmark import runner as runner_mod

    evaluation_image = "sha256:" + "a" * 64
    harness_image = "sha256:" + "b" * 64
    plan = RunPlan(**{
        **_run_plan().__dict__,
        "image_name": evaluation_image,
    })
    with (
        patch.dict(os.environ, {"MULTIVERSE_HARNESS_IMAGE": harness_image}),
        patch.object(runner_mod, "runtime_image_metadata", return_value={}),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      runner_mod._write_run_metadata(plan)

    metadata = update.call_args.args[3]
    self.assertEqual(
        metadata["evaluation_runtime_image"],
        {"reference": evaluation_image, "image_id": evaluation_image},
    )
    self.assertEqual(
        metadata["harness_server_runtime_image"],
        {"reference": harness_image, "image_id": harness_image},
    )

  def test_mutable_image_reference_is_not_reported_as_an_exact_id(self):
    from multiverse.benchmark import runner as runner_mod

    with (
        patch.object(runner_mod, "runtime_image_metadata", return_value={}),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      runner_mod._write_run_metadata(_run_plan())

    self.assertEqual(
        update.call_args.args[3]["evaluation_runtime_image"],
        {"reference": "eval-image", "image_id": None},
    )

  def test_openhands_runtime_is_bound_to_the_evaluation_image(self):
    from multiverse.benchmark import runner as runner_mod

    evaluation_image = "sha256:" + "c" * 64
    plan = RunPlan(**{
        **_run_plan().__dict__,
        "harness": "openhands",
        "image_name": evaluation_image,
    })
    with (
        patch.object(runner_mod, "runtime_image_metadata", return_value={}),
        patch.object(
            runner_mod,
            "_git_head_info",
            return_value={"git_commit": "c", "git_dirty": False},
        ),
        patch.object(runner_mod, "_update_run_snapshot") as update,
    ):
      runner_mod._write_run_metadata(plan)

    self.assertEqual(
        update.call_args.args[3]["openhands_runtime_image"],
        {
            "execution_location": "evaluation_runtime_image",
            "image_id": evaluation_image,
        },
    )

  def test_resume_uses_semantic_identity_and_keeps_full_provenance_for_audit(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD

    def image(char):
      return {
          "reference": f"image-{char}",
          "image_id": "sha256:" + char * 64,
      }

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "dataset_sha256": "d" * 64,
        "evaluation_runtime_image": image("a"),
        "harness_server_runtime_image": image("b"),
        "openclaw_runtime_images": {
            "gateway": image("c"),
            "boundary": image("d"),
            "sandbox": image("e"),
        },
        "harness_execution": None,
        "max_model_calls_allowed": 320,
        "model_behavior_identities": {
            "model": {
                "name": "wire-model",
                "provider": "provider",
                "transport": "native",
                "default_temperature": 1.0,
            },
            "framework": {
                "name": "wire-framework",
                "provider": "google",
                "transport": "native",
                "default_temperature": 1.0,
            },
        },
        "model_route_fingerprints": {
            "model": "1" * 64,
            "framework": "2" * 64,
        },
    }
    identity = runner_mod._resume_inference_identity_projection(
        metadata, plan, "model", "model-dir"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump({INFERENCE_IDENTITY_FIELD: identity}, result_file)

      narrowed_plan = replace(
          plan,
          input_path="/another/path/with-the-same-bytes.parquet",
          sample_selector="one-full-task-id",
          action_models=("model",),
          verifier_model="another-verifier",
      )
      narrowed_metadata = {
          **metadata,
          **narrowed_plan.metadata_identity(),
          "dataset_sha256": metadata["dataset_sha256"],
          "evaluation_runtime_image": {
              "reference": "another-tag",
              "image_id": image("a")["image_id"],
          },
      }
      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=narrowed_metadata,
          resolved_model_name="model-dir",
      )
      self.assertTrue(valid, reason)

      for field, value, identity_field in (
          ("harness", "hermes", "harness"),
          ("agent", "different-agent", "agent"),
          (
              "user_simulator_model",
              "different-framework",
              "user_simulator_model",
          ),
          (
              "model_behavior_identities",
              {
                  **metadata["model_behavior_identities"],
                  "model": {
                      **metadata["model_behavior_identities"]["model"],
                      "default_temperature": 0.0,
                  },
              },
              "action_model_behavior",
          ),
          (
              "harness_execution",
              {"self_improving": True},
              "harness_execution",
          ),
          ("max_model_calls_allowed", 319, "max_model_calls_allowed"),
      ):
        with self.subTest(field=field):
          changed = {**narrowed_metadata, field: value}
          valid, reason = runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata=changed,
              resolved_model_name="model-dir",
          )
          self.assertFalse(valid)
          self.assertIn(identity_field, reason)

      changed_tool_version = {
          **narrowed_metadata,
          "tool_version": "v1.0.0",
      }
      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=changed_tool_version,
          resolved_model_name="model-dir",
      )
      self.assertFalse(valid)
      self.assertIn("tool_version", reason)
      score_only_valid, score_only_reason = (
          runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata=changed_tool_version,
              resolved_model_name="model-dir",
              score_only=True,
          )
      )
      self.assertFalse(score_only_valid)
      self.assertIn("tool_version", score_only_reason)

      changed_provenance = {
          **narrowed_metadata,
          "evaluation_runtime_image": image("f"),
      }
      valid, reason, retained_identity = (
          runner_mod._read_validated_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata=changed_provenance,
              resolved_model_name="model-dir",
          )
      )
      self.assertTrue(valid, reason)
      self.assertEqual(retained_identity, identity)
      self.assertEqual(
          retained_identity["runtime_images"]["evaluation"],
          image("a")["image_id"],
      )

      for provenance_update in (
          {"evaluation_runtime_image": image("f")},
          {"harness_server_runtime_image": image("f")},
          {
              "openclaw_runtime_images": {
                  **narrowed_metadata["openclaw_runtime_images"],
                  "gateway": image("f"),
              }
          },
          {
              "openclaw_runtime_images": {
                  **narrowed_metadata["openclaw_runtime_images"],
                  "boundary": image("f"),
              }
          },
          {
              "openclaw_runtime_images": {
                  **narrowed_metadata["openclaw_runtime_images"],
                  "sandbox": image("f"),
              }
          },
      ):
        with self.subTest(provenance_update=provenance_update):
          valid, reason = runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata={**narrowed_metadata, **provenance_update},
              resolved_model_name="model-dir",
          )
          self.assertTrue(valid, reason)

      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=changed_provenance,
          resolved_model_name="model-dir",
      )
      self.assertTrue(valid, reason)

      score_only_valid, score_only_reason = (
          runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata={
                  **changed_provenance,
                  "user_simulator_model": "new-framework-for-rerating",
              },
              resolved_model_name="model-dir",
              score_only=True,
          )
      )
      self.assertTrue(score_only_valid, score_only_reason)

      score_only_valid, score_only_reason = (
          runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata={
                  **changed_provenance,
                  "dataset_sha256": "f" * 64,
              },
              resolved_model_name="model-dir",
              score_only=True,
          )
      )
      self.assertTrue(score_only_valid, score_only_reason)

      score_only_valid, score_only_reason = (
          runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata={**changed_provenance, "harness": "hermes"},
              resolved_model_name="model-dir",
              score_only=True,
          )
      )
      self.assertFalse(score_only_valid)
      self.assertIn("harness", score_only_reason)

      with open(result_path, encoding="utf-8") as result_file:
        payload = json.load(result_file)
      payload[INFERENCE_IDENTITY_FIELD] = {
          **identity,
          "unexpected_identity_field": "must-not-be-silently-ignored",
      }
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(payload, result_file)
      score_only_valid, score_only_reason = (
          runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata=changed_provenance,
              resolved_model_name="model-dir",
              score_only=True,
          )
      )
      self.assertFalse(score_only_valid)
      self.assertIn("unexpected_identity_field", score_only_reason)
      payload[INFERENCE_IDENTITY_FIELD] = identity
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(payload, result_file)

      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=narrowed_metadata,
          resolved_model_name="different-route",
      )
      self.assertFalse(valid)
      self.assertIn("resolved_model_name", reason)

      changed_route = {
          **narrowed_metadata,
          "model_route_fingerprints": {
              **narrowed_metadata["model_route_fingerprints"],
              "model": "3" * 64,
          },
      }
      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=changed_route,
          resolved_model_name="model-dir",
      )
      self.assertTrue(valid, reason)

      changed_framework_route = {
          **narrowed_metadata,
          "model_route_fingerprints": {
              **narrowed_metadata["model_route_fingerprints"],
              "framework": "4" * 64,
          },
      }
      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=narrowed_plan,
          current_metadata=changed_framework_route,
          resolved_model_name="model-dir",
      )
      self.assertTrue(valid, reason)

      for provenance_update in (
          {"dataset_sha256": "f" * 64},
          {
              "vllm_routing": {
                  "provider": "vllm",
                  "profile": "hosted",
                  "fingerprint": "f" * 64,
              }
          },
      ):
        with self.subTest(provenance_update=provenance_update):
          valid, reason, retained_identity = (
              runner_mod._read_validated_resume_source_identity(
                  result_path,
                  "model",
                  plan=narrowed_plan,
                  current_metadata={
                      **narrowed_metadata,
                      **provenance_update,
                  },
                  resolved_model_name="model-dir",
              )
          )
          self.assertTrue(valid, reason)
          self.assertEqual(retained_identity, identity)

      for missing_field in ("harness_execution", "runtime_images"):
        with self.subTest(missing_field=missing_field):
          incomplete_identity = dict(identity)
          incomplete_identity.pop(missing_field)
          with open(result_path, "w", encoding="utf-8") as result_file:
            json.dump(
                {INFERENCE_IDENTITY_FIELD: incomplete_identity}, result_file
            )
          valid, reason = runner_mod._validate_resume_source_identity(
              result_path,
              "model",
              plan=narrowed_plan,
              current_metadata=narrowed_metadata,
              resolved_model_name="model-dir",
          )
          self.assertFalse(valid)
          self.assertIn(missing_field, reason)

  def test_force_score_does_not_compare_harness_execution(self):
    source_identity = {
        "schema_version": 3,
        "harness": "hermes",
        "agent": "end_user_harness_agent",
        "action_model": "model",
        "resolved_model_name": "model-dir",
        "harness_execution": {"reasoning_effort": "high"},
    }
    current_identity = {
        **source_identity,
        "harness_execution": {"reasoning_effort": "low"},
    }

    with (
        patch.object(
            runner_mod,
            "read_inference_identity",
            return_value=source_identity,
        ),
        patch.object(
            runner_mod,
            "_resume_inference_identity_projection",
            return_value=current_identity,
        ),
    ):
      valid, reason, retained = (
          runner_mod._read_validated_resume_source_identity(
              "/unchanged/source.json",
              "model",
              plan=_run_plan(),
              current_metadata={},
              resolved_model_name="model-dir",
              score_only=True,
          )
      )

    self.assertTrue(valid, reason)
    self.assertEqual(retained, source_identity)

  def test_per_sample_digest_rejects_only_changed_task_inputs(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {},
    }
    original_digest = "a" * 64
    current_digest = "b" * 64
    identity = runner_mod._resume_inference_identity_projection(
        metadata,
        plan,
        "model",
        "model-dir",
        sample_inference_sha256=original_digest,
    )

    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump({INFERENCE_IDENTITY_FIELD: identity}, result_file)

      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=plan,
          current_metadata=metadata,
          resolved_model_name="model-dir",
          sample_inference_sha256=current_digest,
      )
      self.assertFalse(valid)
      self.assertIn("sample_inference_sha256", reason)

      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=plan,
          current_metadata=metadata,
          resolved_model_name="model-dir",
          sample_inference_sha256=original_digest,
      )
      self.assertTrue(valid, reason)
      self.assertTrue(
          runner_mod._resume_source_matches_exact_current_identity(
              result_path,
              "model",
              plan=plan,
              current_metadata=metadata,
              resolved_model_name="model-dir",
              sample_inference_sha256=original_digest,
          )
      )
      self.assertTrue(
          runner_mod._resume_source_semantic_input_attested(
              result_path,
              sample_inference_sha256=original_digest,
          )
      )

  def test_identity_without_sample_digest_is_rerun(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {},
    }
    identity = runner_mod._resume_inference_identity_projection(
        metadata, plan, "model", "model-dir"
    )

    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump({INFERENCE_IDENTITY_FIELD: identity}, result_file)

      valid, reason = runner_mod._validate_resume_source_identity(
          result_path,
          "model",
          plan=plan,
          current_metadata=metadata,
          resolved_model_name="model-dir",
          sample_inference_sha256="a" * 64,
      )
      self.assertFalse(valid)
      self.assertIn("sample_inference_sha256", reason)
      self.assertFalse(
          runner_mod._resume_source_semantic_input_attested(
              result_path,
              sample_inference_sha256="a" * 64,
          )
      )

  def test_scoring_identity_detects_verifier_or_rubric_drift(self):
    from multiverse.benchmark import runner as runner_mod

    expected = {
        "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
        "verifier_model": "verifier",
        "sample_scoring_sha256": "a" * 64,
    }
    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(
            {
                "multiverse_scoring_identity": {
                    **expected,
                    "sample_scoring_sha256": "b" * 64,
                }
            },
            result_file,
        )

      valid, reason, present = (
          runner_mod._read_validated_scoring_source_identity(
              result_path, expected=expected
          )
      )

    self.assertFalse(valid)
    self.assertTrue(present)
    self.assertIn("sample_scoring_sha256", reason)

  def test_scoring_source_validates_without_rewriting(self):
    from multiverse.benchmark import runner as runner_mod

    payload = _scored_payload()
    expected = payload["multiverse_scoring_identity"]
    original = json.dumps(payload)
    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        result_file.write(original)
      self.assertEqual(
          runner_mod._read_validated_scoring_source_identity(
              result_path, expected=expected
          ),
          (True, "", True),
      )
      with open(result_path, encoding="utf-8") as result_file:
        self.assertEqual(result_file.read(), original)

  def test_matching_scoring_identity_rejects_scalar_without_votes(self):
    from multiverse.benchmark import runner as runner_mod

    expected = {
        "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
        "verifier_model": "verifier",
        "scoring_semantics": {
            "schema_version": SCORING_SEMANTICS_VERSION,
            "number_of_verifier_votes": 3,
        },
        "sample_scoring_sha256": "a" * 64,
    }
    payload = _scored_payload(scoring_identity=expected)
    payload.pop("verifier_votes")
    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(payload, result_file)

      valid, reason, present = (
          runner_mod._read_validated_scoring_source_identity(
              result_path, expected=expected
          )
      )

    self.assertFalse(valid)
    self.assertTrue(present)
    self.assertIn("scoring stamp is invalid", reason)
    self.assertIn("votes", reason)

  def test_scoring_semantics_bump_rejects_prior_verdicts(self):
    from multiverse.benchmark import runner as runner_mod

    previous = {
        "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
        "verifier_model": "verifier",
        "scoring_semantics": {
            "schema_version": SCORING_SEMANTICS_VERSION - 1,
            "number_of_verifier_votes": 3,
        },
        "sample_scoring_sha256": "a" * 64,
    }
    current = {
        **previous,
        "scoring_semantics": {
            "schema_version": SCORING_SEMANTICS_VERSION,
            "number_of_verifier_votes": 3,
        },
    }
    payload = _scored_payload(scoring_identity=previous)

    with tempfile.TemporaryDirectory() as tmpdir:
      result_path = os.path.join(tmpdir, "result.json")
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(payload, result_file)

      valid, reason, present = (
          runner_mod._read_validated_scoring_source_identity(
              result_path, expected=current
          )
      )

    self.assertFalse(valid)
    self.assertTrue(present)
    self.assertIn("scoring_semantics", reason)

  def test_vote_count_changes_only_the_scoring_identity(self):
    from multiverse.benchmark import runner as runner_mod
    from multiverse.verification import scoring as scoring_mod

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {},
    }
    current = runner_mod._scoring_identity_projection(
        metadata, plan, "model", "model-dir"
    )

    self.assertEqual(scoring_mod.NUMBER_OF_VERIFIER_VOTES, 1)
    self.assertEqual(
        current["scoring_semantics"],
        {
            "schema_version": SCORING_SEMANTICS_VERSION,
            "number_of_verifier_votes": 1,
        },
    )
    three_votes = replace(plan, number_of_verifier_votes=3)
    three_metadata = {**metadata, **three_votes.metadata_identity()}
    changed = runner_mod._scoring_identity_projection(
        three_metadata, three_votes, "model", "model-dir"
    )
    self.assertEqual(
        changed,
        {
            **current,
            "scoring_semantics": {
                **current["scoring_semantics"],
                "number_of_verifier_votes": 3,
            },
        },
    )
    self.assertEqual(
        runner_mod._resume_inference_identity_projection(
            three_metadata, three_votes, "model", "model-dir"
        ),
        runner_mod._resume_inference_identity_projection(
            metadata, plan, "model", "model-dir"
        ),
    )

  def test_scoring_identity_binds_semantic_vllm_verifier_deployment_only(self):
    from multiverse.benchmark import runner as runner_mod

    plan = replace(
        _run_plan(action_models=("model",)),
        verifier_model="vllm/verifier",
        vllm_profile="hosted",
    )
    deployment = {
        "schema_version": 1,
        "policy_version": "1",
        "profile_id": "verifier-profile",
        "profile_hash": "a" * 64,
        "served_model_name": "verifier",
        "model_revision": "b" * 40,
        "image_digest": "sha256:" + "c" * 64,
        "status": "passed",
    }
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {
            "vllm/verifier": {
                "name": "verifier",
                "provider": "vllm",
                "transport": "vllm",
            }
        },
        "model_route_fingerprints": {"vllm/verifier": "1" * 64},
        "vllm_routing": {
            "provider": "vllm",
            "profile": "hosted",
            "trust": "smoke_certified_attested",
            "configured_models": ["verifier"],
            "deployment": deployment,
            "fingerprint": "2" * 64,
        },
    }
    current = runner_mod._scoring_identity_projection(
        metadata, plan, "model", "model-dir"
    )
    regional_route_change = runner_mod._scoring_identity_projection(
        {
            **metadata,
            "model_route_fingerprints": {"vllm/verifier": "3" * 64},
        },
        plan,
        "model",
        "model-dir",
    )
    changed_deployment = runner_mod._scoring_identity_projection(
        {
            **metadata,
            "vllm_routing": {
                **metadata["vllm_routing"],
                "deployment": {
                    **deployment,
                    "image_digest": "sha256:" + "d" * 64,
                },
                "fingerprint": "4" * 64,
            },
        },
        plan,
        "model",
        "model-dir",
    )

    self.assertEqual(current, regional_route_change)
    self.assertNotEqual(current, changed_deployment)
    self.assertEqual(
        current["verifier_vllm_deployment"]["deployment"], deployment
    )

  def test_native_verifier_route_changes_scoring_identity(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {
            "verifier": {
                "name": "verifier",
                "provider": "google",
                "transport": "native",
            }
        },
        "model_scoring_route_fingerprints": {"verifier": "1" * 64},
    }
    public_api_route = runner_mod._scoring_identity_projection(
        metadata, plan, "model", "model-dir"
    )
    vertex_project_route = runner_mod._scoring_identity_projection(
        {
            **metadata,
            "model_scoring_route_fingerprints": {"verifier": "2" * 64},
        },
        plan,
        "model",
        "model-dir",
    )

    self.assertNotEqual(public_api_route, vertex_project_route)
    self.assertEqual(public_api_route["verifier_route"], "1" * 64)
    self.assertEqual(vertex_project_route["verifier_route"], "2" * 64)
    self.assertNotIn("verifier_vllm_deployment", public_api_route)

  def test_native_verifier_public_vertex_project_and_transport_are_bound(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan(action_models=("model",))

    def identity(*, route, transport="native"):
      return runner_mod._scoring_identity_projection(
          {
              **plan.metadata_identity(),
              "model_behavior_identities": {
                  "verifier": {
                      "name": "verifier",
                      "provider": "google",
                      "transport": transport,
                  }
              },
              "model_scoring_route_fingerprints": {"verifier": route},
          },
          plan,
          "model",
          "model-dir",
      )

    public_api = identity(route=None)
    vertex_project_a = identity(route="1" * 64)
    vertex_project_b = identity(route="2" * 64)
    translated_transport = identity(route=None, transport="litellm")

    self.assertNotEqual(public_api, vertex_project_a)
    self.assertNotEqual(vertex_project_a, vertex_project_b)
    self.assertNotEqual(public_api, translated_transport)

  def test_native_verifier_missing_route_record_fails_closed(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan(action_models=("model",))
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {
            "verifier": {
                "name": "verifier",
                "provider": "openai",
                "transport": "native",
            }
        },
        "model_scoring_route_fingerprints": {},
    }

    with self.assertRaisesRegex(RuntimeError, "route identity is unavailable"):
      runner_mod._scoring_identity_projection(
          metadata, plan, "model", "model-dir"
      )

  def test_local_vllm_verifier_uses_only_its_specific_route_identity(self):
    from multiverse.benchmark import runner as runner_mod

    plan = replace(
        _run_plan(action_models=("model",)),
        verifier_model="vllm/verifier",
        vllm_profile="local",
    )
    metadata = {
        **plan.metadata_identity(),
        "model_behavior_identities": {
            "vllm/verifier": {
                "name": "verifier",
                "provider": "vllm",
                "transport": "vllm",
            }
        },
        "model_route_fingerprints": {"vllm/verifier": "1" * 64},
        "vllm_routing": {
            "provider": "vllm",
            "profile": "local",
            "trust": "user_managed_unattested",
            "configured_models": ["verifier", "unrelated-action"],
            "fingerprint": "2" * 64,
        },
    }
    current = runner_mod._scoring_identity_projection(
        metadata, plan, "model", "model-dir"
    )
    unrelated_global_change = runner_mod._scoring_identity_projection(
        {
            **metadata,
            "vllm_routing": {
                **metadata["vllm_routing"],
                "configured_models": ["verifier", "another-action"],
                "fingerprint": "3" * 64,
            },
        },
        plan,
        "model",
        "model-dir",
    )
    verifier_route_change = runner_mod._scoring_identity_projection(
        {
            **metadata,
            "model_route_fingerprints": {"vllm/verifier": "4" * 64},
        },
        plan,
        "model",
        "model-dir",
    )

    self.assertEqual(current, unrelated_global_change)
    self.assertNotEqual(current, verifier_route_change)

  def test_hermes_reasoning_effort_identity_matches_runtime_normalization(self):
    from multiverse.benchmark import runner as runner_mod

    self.assertEqual(
        runner_mod._effective_hermes_reasoning_effort({}), "model_default"
    )
    self.assertEqual(
        runner_mod._effective_hermes_reasoning_effort(
            {"MULTIVERSE_REASONING_EFFORT": " XHIGH "}
        ),
        "xhigh",
    )
    self.assertEqual(
        runner_mod._effective_hermes_reasoning_effort(
            {"MULTIVERSE_REASONING_EFFORT": "passthrough"}
        ),
        "passthrough",
    )
    # An unknown effort is rejected, never recorded (or run) as "high".
    with self.assertRaisesRegex(ValueError, "not an effort level"):
      runner_mod._effective_hermes_reasoning_effort(
          {"MULTIVERSE_REASONING_EFFORT": "unsupported"}
      )

  def test_reasoning_effort_override_is_refused_outside_hermes(self):
    import types

    from multiverse.benchmark import runner as runner_mod

    env = {"MULTIVERSE_REASONING_EFFORT": "high"}
    for harness in (None, "openhands", "opencode", "openclaw"):
      with self.subTest(harness=harness):
        plan = types.SimpleNamespace(
            harness=harness, action_models=("gemini_4_argon",)
        )
        with self.assertRaisesRegex(ValueError, "honored only by the Hermes"):
          runner_mod._validate_reasoning_effort_override(plan, env)
    # Unset is always fine.
    runner_mod._validate_reasoning_effort_override(
        types.SimpleNamespace(harness="openhands", action_models=("x",)), {}
    )

  def test_hermes_effort_override_is_checked_against_each_model_at_preflight(
      self,
  ):
    import types

    from multiverse.benchmark import runner as runner_mod

    plan = types.SimpleNamespace(
        harness="hermes", action_models=("gemini_4_argon", "gpt_6_1_sol")
    )
    runner_mod._validate_reasoning_effort_override(
        plan, {"MULTIVERSE_REASONING_EFFORT": "low"}
    )
    for effort in ("minimal", "xhigh", "bogus"):
      with self.subTest(effort=effort):
        with self.assertRaises(ValueError):
          runner_mod._validate_reasoning_effort_override(
              plan, {"MULTIVERSE_REASONING_EFFORT": effort}
          )
    non_thinking = types.SimpleNamespace(
        harness="hermes",
        action_models=("gemini_4_argon", "openrouter_claude_haiku_4_5"),
    )
    for effort in ("high", "passthrough"):
      with self.subTest(non_thinking_effort=effort):
        with self.assertRaisesRegex(ValueError, "non-thinking model"):
          runner_mod._validate_reasoning_effort_override(
              non_thinking, {"MULTIVERSE_REASONING_EFFORT": effort}
          )
    runner_mod._validate_reasoning_effort_override(
        non_thinking, {"MULTIVERSE_REASONING_EFFORT": "disabled"}
    )

  def test_openrouter_request_routing_is_bound_into_behavior_identity(self):
    from multiverse.benchmark import runner as runner_mod

    identity = runner_mod._model_behavior_identity("glm_5_2", vllm_profile=None)

    self.assertEqual(
        identity["openrouter_provider_routing"],
        {
            "only": ["z-ai"],
            "ignore": ["DekaLLM"],
        },
    )

  def test_identity_of_a_model_without_a_file_holds_the_settings_it_runs_with(
      self,
  ):
    """Such a model runs with the default settings and what the check request
    found, under the bare harness and under a harness alike. A result is
    reused only for the settings it was produced with."""
    from multiverse.benchmark import runner as runner_mod
    from multiverse.model_registry import model_config

    name = "openai/a-model-without-a-file"

    def identities(harness):
      model_config.get_model_configuration.cache_clear()
      plan = SimpleNamespace(
          action_models=(name,),
          user_simulator_model="gemini_3_5_flash",
          verifier_model="gemini_3_1_pro_high",
          vllm_profile=None,
          harness=harness,
      )
      return runner_mod._model_behavior_identities(plan)

    with patch.dict(os.environ, {}, clear=False):
      os.environ.pop(model_config.RESOLVED_DEFAULT_SETTINGS_ENV, None)
      built_in = identities(None)
      under_harness = identities("openhands")
      os.environ[model_config.RESOLVED_DEFAULT_SETTINGS_ENV] = json.dumps(
          {name: {"send_temperature": False}}
      )
      without_temperature = identities(None)
    model_config.get_model_configuration.cache_clear()

    self.assertIs(built_in[name]["supports_thinking"], True)
    self.assertEqual(built_in[name]["thinking_level"], "HIGH")
    self.assertEqual(built_in[name]["default_temperature"], 1.0)
    # One record for every caller.
    self.assertEqual(built_in, under_harness)
    self.assertIsNone(without_temperature[name]["default_temperature"])
    self.assertNotEqual(built_in[name], without_temperature[name])

  def test_model_route_identity_is_hashed_without_persisting_the_url(self):
    from multiverse.benchmark import runner as runner_mod

    snapshot = MagicMock()
    snapshot.api_base_for_model.return_value = (
        "https://route.example/v1?credential=must-not-persist"
    )
    identity = runner_mod._model_route_fingerprints(snapshot, ("model",))

    self.assertRegex(identity["model"], r"^[0-9a-f]{64}$")
    self.assertNotIn("route.example", json.dumps(identity))
    self.assertNotIn("must-not-persist", json.dumps(identity))

  def test_declared_matrix_combines_resumed_and_current_scores(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as tmpdir:
      resumed_path = os.path.join(tmpdir, "resumed.json")
      with open(resumed_path, "w", encoding="utf-8") as result_file:
        json.dump(_scored_payload(sample_id="resumed"), result_file)
      selected = [
          {
              "sample_id": "resumed",
              "action_model": "model",
              "model_dir": "model",
              "scheduled": False,
              "state_at_start": "scored",
              "do_inference": False,
              "result_path_at_start": resumed_path,
              "source_input_identity_attested": True,
              "source_semantic_input_attested": True,
              "source_scoring_input_attested": True,
              "sample_file": os.path.join(tmpdir, "sample.json"),
          },
          {
              "scheduled": True,
              "state_at_start": "retry_required",
              "do_inference": True,
          },
          {
              "scheduled": True,
              "state_at_start": "retry_required",
              "do_inference": True,
          },
      ]
      certification = runner_mod._declared_matrix_certification(
          selected,
          {"scored": 2},
          runtime_build_attested=True,
          model_deployment_attested=True,
          resume_source_validator=lambda _path, _model, _sample: (True, ""),
          semantic_source_validator=lambda _path, _sample: True,
          scoring_source_validator=lambda _path, _model, _sample: (
              True,
              "",
              True,
          ),
          exact_resume_source_validator=lambda _path, _model, _sample: True,
      )

    self.assertEqual(certification["declared_case_count"], 3)
    self.assertEqual(certification["scheduled_case_count"], 2)
    self.assertEqual(certification["resumed_scored_case_count"], 1)
    self.assertEqual(certification["scored_case_count"], 3)
    self.assertTrue(certification["fully_scored"])
    self.assertTrue(certification["semantic_input_compatibility_attested"])
    self.assertTrue(certification["exact_current_input_identity_attested"])
    self.assertFalse(certification["mixed_inference_provenance"])
    self.assertTrue(certification["current_input_identity_attested"])
    self.assertTrue(certification["certified"])

  def test_declared_matrix_exposes_incomplete_current_outcome(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as tmpdir:
      resumed_path = os.path.join(tmpdir, "resumed.json")
      with open(resumed_path, "w", encoding="utf-8") as result_file:
        json.dump(_scored_payload(sample_id="resumed"), result_file)
      selected = [
          {
              "sample_id": "resumed",
              "action_model": "model",
              "model_dir": "model",
              "scheduled": False,
              "state_at_start": "scored",
              "do_inference": False,
              "result_path_at_start": resumed_path,
          },
          {
              "scheduled": True,
              "state_at_start": "retry_required",
              "do_inference": True,
          },
      ]
      certification = runner_mod._declared_matrix_certification(
          selected,
          {"scored": 0},
          runtime_build_attested=True,
          model_deployment_attested=True,
      )

    self.assertEqual(certification["scored_case_count"], 1)
    self.assertFalse(certification["fully_scored"])

  def test_declared_matrix_certifies_compatible_mixed_provenance_honestly(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as tmpdir:
      resumed_path = os.path.join(tmpdir, "resumed.json")
      with open(resumed_path, "w", encoding="utf-8") as result_file:
        json.dump(_scored_payload(sample_id="resumed"), result_file)
      selected = [{
          "sample_id": "resumed",
          "action_model": "model",
          "model_dir": "model",
          "scheduled": False,
          "state_at_start": "scored",
          "do_inference": False,
          "result_path_at_start": resumed_path,
          "source_input_identity_attested": True,
          "source_semantic_input_attested": True,
          "source_scoring_input_attested": True,
          "sample_file": os.path.join(tmpdir, "sample.json"),
      }]
      certification = runner_mod._declared_matrix_certification(
          selected,
          {"scored": 0},
          runtime_build_attested=True,
          model_deployment_attested=True,
          resume_source_validator=lambda _path, _model, _sample: (True, ""),
          semantic_source_validator=lambda _path, _sample: True,
          scoring_source_validator=lambda _path, _model, _sample: (
              True,
              "",
              True,
          ),
          exact_resume_source_validator=lambda _path, _model, _sample: False,
      )

    self.assertTrue(certification["fully_scored"])
    self.assertTrue(certification["semantic_input_compatibility_attested"])
    self.assertFalse(certification["exact_current_input_identity_attested"])
    self.assertTrue(certification["mixed_inference_provenance"])
    self.assertFalse(certification["current_input_identity_attested"])
    self.assertTrue(certification["resume_compatible"])
    self.assertTrue(certification["publication_compatible"])
    self.assertFalse(certification["release_certified"])
    self.assertFalse(certification["certified"])

  def test_declared_matrix_rechecks_resumed_result_at_publication(self):
    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as tmpdir:
      missing_path = os.path.join(tmpdir, "deleted.json")
      selected = [{
          "sample_id": "resumed",
          "action_model": "model",
          "model_dir": "model",
          "scheduled": False,
          "state_at_start": "scored",
          "do_inference": False,
          "result_path_at_start": missing_path,
      }]
      certification = runner_mod._declared_matrix_certification(
          selected,
          {"scored": 0},
          runtime_build_attested=True,
          model_deployment_attested=True,
      )

    self.assertEqual(certification["resumed_scored_case_count"], 0)
    self.assertEqual(certification["resumed_invalid_case_count"], 1)
    self.assertFalse(certification["fully_scored"])

  def test_fresh_declared_matrix_can_be_certified(self):
    from multiverse.benchmark import runner as runner_mod

    selected = [
        {
            "scheduled": True,
            "state_at_start": "retry_required",
            "do_inference": True,
        },
        {
            "scheduled": True,
            "state_at_start": "retry_required",
            "do_inference": True,
        },
    ]
    certification = runner_mod._declared_matrix_certification(
        selected,
        {"scored": 2},
        runtime_build_attested=True,
        model_deployment_attested=True,
    )

    self.assertTrue(certification["fully_scored"])
    self.assertTrue(certification["current_input_identity_attested"])
    self.assertTrue(certification["publication_compatible"])
    self.assertTrue(certification["certified"])

  def test_force_score_assertion_patch_can_publish_as_assertion_recheck(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod

    selected = [{
        "scheduled": True,
        "state_at_start": "inputs_only",
        "do_inference": False,
        "recheck_assertion": True,
    }]
    certification = runner_mod._declared_matrix_certification(
        selected,
        {"scored": 1},
        runtime_build_attested=True,
        model_deployment_attested=True,
    )

    self.assertTrue(certification["fully_scored"])
    self.assertEqual(certification["reused_inference_case_count"], 1)
    self.assertEqual(certification["assertion_rechecked_case_count"], 1)
    self.assertEqual(
        certification["reused_inference_identity_invalid_case_count"], 1
    )
    self.assertEqual(
        certification["reused_inference_semantic_input_invalid_case_count"], 1
    )
    self.assertFalse(certification["semantic_input_compatibility_attested"])
    self.assertFalse(certification["current_input_identity_attested"])
    self.assertFalse(certification["resume_compatible"])
    self.assertTrue(certification["publication_compatible"])
    self.assertTrue(certification["historical_recheck_publication_compatible"])
    self.assertTrue(certification["mixed_inference_provenance"])
    self.assertFalse(certification["release_certified"])
    self.assertFalse(certification["certified"])

  def test_partial_assertion_recheck_matrix_cannot_publish_as_recheck(self):
    from multiverse.benchmark import runner as runner_mod

    selected = [
        {
            "scheduled": True,
            "state_at_start": "inputs_only",
            "do_inference": False,
            "recheck_assertion": True,
        },
        {
            "scheduled": True,
            "state_at_start": "retry_required",
            "do_inference": True,
        },
    ]
    certification = runner_mod._declared_matrix_certification(
        selected,
        {"scored": 2},
        runtime_build_attested=True,
        model_deployment_attested=True,
    )

    self.assertTrue(certification["fully_scored"])
    self.assertEqual(certification["assertion_rechecked_case_count"], 1)
    self.assertFalse(certification["historical_recheck_publication_compatible"])
    self.assertFalse(certification["resume_compatible"])
    self.assertFalse(certification["publication_compatible"])
    self.assertFalse(certification["release_certified"])
    self.assertFalse(certification["certified"])

  def test_unattested_custom_runtime_keeps_scores_and_can_publish(self):
    from multiverse.benchmark import runner as runner_mod

    selected = [{
        "scheduled": True,
        "state_at_start": "retry_required",
        "do_inference": True,
    }]
    certification = runner_mod._declared_matrix_certification(
        selected,
        {"scored": 1},
        runtime_build_attested=False,
        model_deployment_attested=True,
    )

    self.assertTrue(certification["fully_scored"])
    self.assertTrue(certification["resume_compatible"])
    self.assertFalse(certification["runtime_build_attested"])
    self.assertTrue(certification["publication_compatible"])
    self.assertFalse(certification["release_certified"])
    self.assertFalse(certification["certified"])
    publishable, complete = runner_mod._aggregate_publication_allowed(
        [{"sample_id": "sample", "action_model": "model"}],
        {
            "attempted": 1,
            "scored": 1,
            "scheduled_publication_gate_passed": True,
        },
        certification,
    )
    self.assertTrue(complete)
    self.assertTrue(publishable)

  def test_local_vllm_remains_resume_compatible_but_blocks_release(self):
    from multiverse.benchmark import runner as runner_mod

    selected = [{
        "scheduled": True,
        "state_at_start": "retry_required",
        "do_inference": True,
    }]
    certification = runner_mod._declared_matrix_certification(
        selected,
        {"scored": 1},
        runtime_build_attested=True,
        model_deployment_attested=False,
    )

    self.assertTrue(certification["fully_scored"])
    self.assertTrue(certification["resume_compatible"])
    self.assertFalse(certification["model_deployment_attested"])
    self.assertTrue(certification["publication_compatible"])
    self.assertFalse(certification["release_certified"])
    self.assertFalse(certification["certified"])

  def test_only_validated_vllm_provenance_is_release_attested(self):
    from multiverse.benchmark import runner as runner_mod

    base_plan = _run_plan()
    local_plan = RunPlan(**{
        **base_plan.__dict__,
        "action_models": ("vllm/verifier",),
        "vllm_profile": "local",
    })
    local_routing = {
        "provider": "vllm",
        "profile": "local",
        "trust": "user_managed_unattested",
        "configured_models": ["verifier"],
        "fingerprint": "1" * 64,
    }
    self.assertFalse(
        runner_mod._model_deployment_provenance_attested(
            {"vllm_routing": local_routing}, local_plan
        )
    )

    hosted_plan = replace(local_plan, vllm_profile="hosted")
    deployment = {
        "schema_version": 1,
        "policy_version": "1",
        "profile_id": "verifier-profile",
        "profile_hash": "a" * 64,
        "served_model_name": "verifier",
        "model_revision": "b" * 40,
        "image_digest": "sha256:" + "c" * 64,
        "status": "passed",
    }
    hosted_routing = {
        "provider": "vllm",
        "profile": "hosted",
        "trust": "smoke_certified_attested",
        "configured_models": ["verifier"],
        "deployment": deployment,
        "fingerprint": "2" * 64,
    }
    self.assertTrue(
        runner_mod._model_deployment_provenance_attested(
            {"vllm_routing": hosted_routing}, hosted_plan
        )
    )
    future_attested_local = {**hosted_routing, "profile": "local"}
    self.assertTrue(
        runner_mod._model_deployment_provenance_attested(
            {"vllm_routing": future_attested_local}, local_plan
        )
    )
    self.assertFalse(
        runner_mod._model_deployment_provenance_attested(
            {
                "vllm_routing": {
                    **hosted_routing,
                    "deployment": {
                        **deployment,
                        "image_digest": "unvalidated-image",
                    },
                }
            },
            hosted_plan,
        )
    )

  def test_run_input_evidence_requires_dataset_and_every_runtime_image(self):
    from multiverse.benchmark import runner as runner_mod

    def image(char):
      return {
          "reference": f"image-{char}",
          "image_id": "sha256:" + char * 64,
      }

    metadata = {
        "harness": "openclaw",
        "dataset_sha256": "d" * 64,
        "evaluation_runtime_image": image("a"),
        "harness_server_runtime_image": image("b"),
        "runtime_build_attestation": {
            "schema_version": 1,
            "attested": True,
            "source": "same_invocation_multiverse_eval_build",
            "evaluation_runtime_image_id": image("a")["image_id"],
            "harness_server_runtime_image_id": image("b")["image_id"],
            "auxiliary_runtime_image_ids": {
                "gateway": image("c")["image_id"],
                "boundary": image("d")["image_id"],
                "sandbox": image("e")["image_id"],
            },
        },
        "openclaw_runtime_images": {
            "gateway": {
                **image("c"),
                "configuration_source": "repository_default",
            },
            "boundary": {
                **image("d"),
                "configuration_source": "repository_default",
            },
            "sandbox": {
                **image("e"),
                "configuration_source": "repository_default",
            },
        },
    }

    self.assertTrue(
        runner_mod._run_input_evidence_complete(metadata, _run_plan())
    )
    unattested = {
        **metadata,
        "runtime_build_attestation": {
            "schema_version": 1,
            "attested": False,
            "source": "same_invocation_multiverse_eval_build",
            "reason": "same_invocation_build_record_missing",
        },
    }
    self.assertTrue(
        runner_mod._run_input_evidence_complete(unattested, _run_plan())
    )
    metadata["openclaw_runtime_images"]["sandbox"]["image_id"] = None
    self.assertFalse(
        runner_mod._run_input_evidence_complete(metadata, _run_plan())
    )

  def test_persisted_input_must_equal_this_invocations_evidence(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan()

    def image(char):
      return {
          "reference": f"image-{char}",
          "image_id": "sha256:" + char * 64,
      }

    expected = {
        **plan.metadata_identity(),
        "dataset_sha256": "d" * 64,
        "evaluation_runtime_image": image("a"),
        "harness_server_runtime_image": image("b"),
        "openclaw_runtime_images": {
            "gateway": image("c"),
            "boundary": image("d"),
            "sandbox": image("e"),
        },
        "git_commit": "f" * 40,
        "git_dirty": False,
    }
    stale = {**expected, "dataset_sha256": "e" * 64}
    with (
        tempfile.TemporaryDirectory() as results_dir,
        patch.object(multiverse_config, "RESULTS_DIR", results_dir),
    ):
      runner_mod._update_run_snapshot(
          results_dir,
          plan.eval_name,
          runner_mod.RUN_TIMESTAMP,
          stale,
      )
      self.assertFalse(
          runner_mod._persisted_run_input_evidence_complete(plan, expected)
      )

  def test_persisted_metadata_does_not_require_immutable_audit_evidence(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan()
    metadata = {
        **plan.metadata_identity(),
        "dataset_sha256": None,
        "evaluation_runtime_image": {
            "reference": "mutable-eval-tag",
            "image_id": None,
        },
        "harness_server_runtime_image": {
            "reference": "mutable-harness-tag",
            "image_id": None,
        },
        "openclaw_runtime_images": {},
        "git_commit": None,
        "git_dirty": True,
    }
    with (
        tempfile.TemporaryDirectory() as results_dir,
        patch.object(multiverse_config, "RESULTS_DIR", results_dir),
    ):
      runner_mod._update_run_snapshot(
          results_dir,
          plan.eval_name,
          runner_mod.RUN_TIMESTAMP,
          metadata,
      )
      self.assertTrue(
          runner_mod._persisted_run_input_evidence_complete(plan, metadata)
      )

  def test_final_certification_requires_exact_declared_selection(self):
    from multiverse.benchmark import runner as runner_mod

    plan = _run_plan()

    def image(char):
      return {
          "reference": f"image-{char}",
          "image_id": "sha256:" + char * 64,
      }

    metadata = {
        **plan.metadata_identity(),
        "dataset_sha256": "d" * 64,
        "evaluation_runtime_image": image("a"),
        "harness_server_runtime_image": image("b"),
        "openclaw_runtime_images": {
            "gateway": image("c"),
            "boundary": image("d"),
            "sandbox": image("e"),
        },
        "git_commit": "f" * 40,
        "git_dirty": False,
    }
    selected = [{
        "sample_id": "sample",
        "action_model": "model",
        "scheduled": True,
        "do_inference": True,
    }]
    certification = {"status": "certified_publishable"}
    with (
        tempfile.TemporaryDirectory() as results_dir,
        patch.object(multiverse_config, "RESULTS_DIR", results_dir),
    ):
      runner_mod._update_run_snapshot(
          results_dir,
          plan.eval_name,
          runner_mod.RUN_TIMESTAMP,
          {
              **metadata,
              "certification": certification,
              "declared_case_count": 1,
              "declared_cases": [{
                  **selected[0],
                  "sample_id": "different-sample",
              }],
          },
      )
      self.assertFalse(
          runner_mod._persisted_run_certification_matches(
              plan, certification, metadata, selected
          )
      )
      runner_mod._update_run_snapshot(
          results_dir,
          plan.eval_name,
          runner_mod.RUN_TIMESTAMP,
          {"declared_cases": selected},
      )
      self.assertTrue(
          runner_mod._persisted_run_certification_matches(
              plan, certification, metadata, selected
          )
      )

  def test_partial_declared_denominator_blocks_aggregate(self):
    from multiverse.benchmark import runner as runner_mod

    publishable, current_complete = runner_mod._aggregate_publication_allowed(
        [{"sample_id": "one"}],
        {"publication_gate_passed": True, "attempted": 1, "scored": 1},
        {"fully_scored": False},
    )

    self.assertTrue(current_complete)
    self.assertFalse(publishable)

  def test_curator_failure_closes_an_otherwise_complete_aggregate_gate(self):
    from multiverse.benchmark import runner as runner_mod

    publishable, current_complete = runner_mod._aggregate_publication_allowed(
        [{"sample_id": "one"}],
        {"publication_gate_passed": True, "attempted": 1, "scored": 1},
        {"fully_scored": True},
        curator_finalization={
            "scope": "curator_process_and_llm_completion",
            "cadence": "per_eval",
            "required": True,
            "status": "failed",
            "reason": "RuntimeError: curator failed",
        },
    )

    self.assertTrue(current_complete)
    self.assertFalse(publishable)

  def test_skill_provenance_failure_closes_aggregate_even_if_curator_succeeded(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod

    publishable, current_complete = runner_mod._aggregate_publication_allowed(
        [{"sample_id": "one"}],
        {"publication_gate_passed": True, "attempted": 1, "scored": 1},
        {"fully_scored": True},
        curator_finalization={
            "scope": "curator_process_and_llm_completion",
            "cadence": "per_eval",
            "required": True,
            "status": "succeeded",
            "skill_provenance": {
                "scope": "new_skill_files_created_by_current_invocation",
                "status": "failed",
            },
        },
    )

    self.assertTrue(current_complete)
    self.assertFalse(publishable)

  def test_curator_failure_reason_is_bounded_and_redacted(self):
    from multiverse.benchmark import runner as runner_mod

    secret = "curator-secret-value"
    reason = runner_mod._bounded_curator_gate_reason(
        RuntimeError(secret + "-" + "x" * 5000), (secret,)
    )

    self.assertNotIn(secret, reason)
    self.assertIn("[REDACTED_CREDENTIAL]", reason)
    self.assertLessEqual(len(reason.encode("utf-8")), 2048)

  def test_shared_hermes_si_pool_forces_one_worker(self):
    from multiverse.benchmark import runner as runner_mod

    self.assertEqual(
        runner_mod._effective_worker_count(
            9,
            4,
            harness="hermes",
            hermes_self_improving=True,
            persistent_skills_dir="/shared/skills",
        ),
        1,
    )
    self.assertEqual(
        runner_mod._effective_worker_count(
            9,
            4,
            harness="hermes",
            hermes_self_improving=False,
            persistent_skills_dir="/shared/skills",
        ),
        4,
    )

  def test_the_worker_count_is_the_number_of_tasks_to_run_at_once(self):
    from multiverse.benchmark import runner as runner_mod

    count = functools.partial(
        runner_mod._effective_worker_count,
        harness=None,
        hermes_self_improving=False,
        persistent_skills_dir=None,
    )

    self.assertEqual(count(100, 2), 2)
    # Never more workers than tasks.
    self.assertEqual(count(3, 8), 3)
    self.assertEqual(runner_mod.DEFAULT_MAX_CONCURRENCY, 4)

  def test_openclaw_worker_count_is_not_capped_by_host_wide_capacity(self):
    """Every requested OpenClaw worker exists so it can claim host-wide
    active-lease capacity whenever it becomes available; only the shared
    admission ledger (startup_admission.py / openclaw_capacity.py) gates
    how many actually run concurrently, and that capacity can grow during
    the run. Sizing the pool to a capacity snapshot would permanently
    strand threads if capacity later rose.
    """
    from multiverse.benchmark import runner as runner_mod

    self.assertEqual(
        runner_mod._effective_worker_count(
            143,
            25,
            harness="openclaw",
            hermes_self_improving=False,
            persistent_skills_dir=None,
        ),
        25,
    )

  def test_hermes_si_accepts_completed_prefix_and_new_inference_suffix(self):
    from multiverse.benchmark import runner as runner_mod

    plan = replace(_run_plan(), harness="hermes")
    runner_mod._validate_hermes_si_causal_preflight(
        plan,
        hermes_self_improving=True,
        selected_cases=[
            {"selection_ordinal": 1, "do_inference": False},
            {"selection_ordinal": 2, "do_inference": False},
            {"selection_ordinal": 3, "do_inference": True},
            {"selection_ordinal": 4, "do_inference": True},
        ],
    )

  def test_hermes_si_accepts_run_with_no_new_inference(self):
    from multiverse.benchmark import runner as runner_mod

    plan = replace(_run_plan(), harness="hermes")
    runner_mod._validate_hermes_si_causal_preflight(
        plan,
        hermes_self_improving=True,
        selected_cases=[
            {"selection_ordinal": 1, "do_inference": False},
            {"selection_ordinal": 2, "do_inference": False},
        ],
    )

  def test_hermes_si_rejects_reused_result_after_new_inference(self):
    from multiverse.benchmark import runner as runner_mod

    plan = replace(_run_plan(), harness="hermes")
    with self.assertRaisesRegex(
        ValueError, "not a contiguous inference suffix"
    ) as ctx:
      runner_mod._validate_hermes_si_causal_preflight(
          plan,
          hermes_self_improving=True,
          selected_cases=[
              {"selection_ordinal": 1, "do_inference": False},
              {"selection_ordinal": 2, "do_inference": True},
              {"selection_ordinal": 3, "do_inference": False},
          ],
      )
    self.assertIn("fresh skills pool", str(ctx.exception))
    self.assertIn("--force alone", str(ctx.exception))

  def test_rejected_post_schedule_preflight_releases_private_resources(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    original_descriptor = runner_mod.tqdm.__dict__["write"]
    restored_write = MagicMock(name="restored_tqdm_write")
    with tempfile.TemporaryDirectory() as parent:
      stage_root = Path(parent) / "private-stage"
      stage_root.mkdir()
      (stage_root / "partial.json").write_text("private", encoding="utf-8")
      log_path = Path(parent) / "runner.log"
      runner_log = open(log_path, "a", encoding="utf-8")
      runner_mod.tqdm.write = MagicMock(name="temporary_tee")
      try:
        runner_mod._cleanup_rejected_preworker_schedule(
            str(stage_root), runner_log, restored_write
        )
        self.assertTrue(runner_log.closed)
        self.assertFalse(stage_root.exists())
        self.assertIs(runner_mod.tqdm.__dict__["write"], restored_write)
      finally:
        if not runner_log.closed:
          runner_log.close()
        runner_mod.tqdm.write = original_descriptor

  def test_hermes_si_provenance_allows_legitimate_no_new_skill(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      skill = Path(td) / "manual" / "SKILL.md"
      skill.parent.mkdir()
      skill.write_text(
          "---\nname: manual\ndescription: manual\n---\nInstructions.\n",
          encoding="utf-8",
      )
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "succeeded")
    self.assertEqual(report["new_skill_count"], 0)
    self.assertEqual(report["managed_new_skill_count"], 0)

  def test_hermes_si_provenance_rejects_corrupt_existing_usage_store(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      (Path(td) / ".usage.json").mkdir()
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "failed")
    self.assertIn("non-regular", report["reason"])

  def test_hermes_si_provenance_accepts_registered_new_skill(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      skill = Path(td) / "category" / "new-skill" / "SKILL.md"
      skill.parent.mkdir(parents=True)
      skill.write_text(
          "---\nname: new-skill\ndescription: reusable\n---\nInstructions.\n",
          encoding="utf-8",
      )
      (Path(td) / ".usage.json").write_text(
          json.dumps({"new-skill": {"created_by": "agent"}}),
          encoding="utf-8",
      )
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "succeeded")
    self.assertEqual(report["new_skill_count"], 1)
    self.assertEqual(report["managed_new_skill_count"], 1)

  def test_hermes_si_provenance_does_not_claim_manual_baseline_skill(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      manual = Path(td) / "manual" / "SKILL.md"
      manual.parent.mkdir()
      manual.write_text(
          "---\nname: manual\ndescription: manual\n---\nInstructions.\n",
          encoding="utf-8",
      )
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      new_skill = Path(td) / "new-skill" / "SKILL.md"
      new_skill.parent.mkdir()
      new_skill.write_text(
          "---\nname: new-skill\ndescription: reusable\n---\nInstructions.\n",
          encoding="utf-8",
      )
      (Path(td) / ".usage.json").write_text(
          json.dumps({"new-skill": {"created_by": "agent"}}),
          encoding="utf-8",
      )
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "succeeded")
    self.assertEqual(report["new_skill_count"], 1)
    self.assertEqual(report["managed_new_skill_count"], 1)

  def test_hermes_si_provenance_rejects_missing_ownership_record(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      skill = Path(td) / "new-skill" / "SKILL.md"
      skill.parent.mkdir()
      skill.write_text(
          "---\nname: new-skill\ndescription: reusable\n---\nInstructions.\n",
          encoding="utf-8",
      )
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "failed")
    self.assertIn(".usage.json", report["reason"])

  def test_hermes_si_provenance_rejects_candidate_name_split(self):
    from pathlib import Path

    from multiverse.benchmark import runner as runner_mod

    with tempfile.TemporaryDirectory() as td:
      baseline = runner_mod._snapshot_hermes_skill_files(td)
      skill = Path(td) / "directory-name" / "SKILL.md"
      skill.parent.mkdir()
      skill.write_text(
          "---\nname: other-name\ndescription: reusable\n---\nInstructions.\n",
          encoding="utf-8",
      )
      (Path(td) / ".usage.json").write_text(
          json.dumps({"directory-name": {"created_by": "agent"}}),
          encoding="utf-8",
      )
      report = runner_mod._attest_new_hermes_skill_provenance(td, baseline)

    self.assertEqual(report["status"], "failed")
    self.assertIn("frontmatter_name_mismatch", report["mismatches"][0])

  def test_hermes_si_skill_snapshot_propagates_unreadable_tree_error(self):
    from multiverse.benchmark import runner as runner_mod

    def unreadable_walk(*_args, onerror=None, **_kwargs):
      self.assertIsNotNone(onerror)
      onerror(PermissionError("unreadable skill directory"))
      return ()

    with (
        tempfile.TemporaryDirectory() as td,
        patch.object(runner_mod.os, "walk", side_effect=unreadable_walk),
        self.assertRaisesRegex(PermissionError, "unreadable skill directory"),
    ):
      runner_mod._snapshot_hermes_skill_files(td)

  def test_hermes_si_pool_handback_is_checked_and_fail_closed(self):
    from multiverse.benchmark import runner as runner_mod

    with (
        patch.object(
            runner_mod,
            "run_docker",
            side_effect=RuntimeError("docker chown failed"),
        ) as run_docker,
        self.assertRaisesRegex(RuntimeError, "ownership hand-back failed"),
    ):
      runner_mod._hand_back_hermes_skills_pool("/shared/skills")

    self.assertTrue(run_docker.call_args.kwargs["check"])
    self.assertIn("/shared/skills:/pool", run_docker.call_args.args[0])

  def test_resumed_only_full_denominator_requires_identity_certification(self):
    from multiverse.benchmark import runner as runner_mod

    publishable, current_complete = runner_mod._aggregate_publication_allowed(
        [],
        {"publication_gate_passed": False, "attempted": 0, "scored": 0},
        {"fully_scored": True, "certified": False},
        curator_finalization={
            "scope": "curator_process_and_llm_completion",
            "cadence": "per_eval",
            "required": True,
            "status": "succeeded",
        },
    )

    self.assertTrue(current_complete)
    self.assertFalse(publishable)

    publishable, current_complete = runner_mod._aggregate_publication_allowed(
        [],
        {"publication_gate_passed": False, "attempted": 0, "scored": 0},
        {"fully_scored": True, "certified": True},
        curator_finalization={
            "scope": "curator_process_and_llm_completion",
            "cadence": "per_eval",
            "required": True,
            "status": "succeeded",
        },
    )
    self.assertTrue(current_complete)
    self.assertTrue(publishable)

  def test_fully_scored_incompatible_input_message_does_not_claim_missing_cases(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod

    message = runner_mod._aggregate_publication_block_message({
        "fully_scored": True,
        "certified": False,
        "resume_compatible": True,
        "reused_inference_provenance_mismatch_case_count": 3,
    })

    self.assertIn("fully scored", message)
    self.assertIn("incompatible inference or scoring inputs", message)
    self.assertNotIn("missing cases", message)

  def test_outcome_gate_stays_provisional_when_certification_readback_fails(
      self,
  ):
    from multiverse.benchmark import runner as runner_mod

    with (
        patch.object(
            runner_mod,
            "_persisted_run_certification_matches",
            return_value=False,
        ),
        patch.object(runner_mod, "_finalize_outcome_accounting") as finalize,
        self.assertRaises(SystemExit),
    ):
      runner_mod._finalize_outcome_gate_after_certification(
          _run_plan(),
          {"status": "publishable_runtime_identity_recorded"},
          {},
          [],
          {"publication_gate_passed": False},
          {"fully_scored": True},
          aggregate_publishable=True,
      )

    finalize.assert_not_called()

  def test_clean_host_commit_is_only_recorded_as_an_observation(self):
    from multiverse.benchmark import runner as runner_mod

    self.assertTrue(
        runner_mod._host_checkout_clean_commit_recorded({
            "git_commit": "a" * 40,
            "git_dirty": False,
        })
    )
    self.assertFalse(
        runner_mod._host_checkout_clean_commit_recorded({
            "git_commit": "a" * 40,
            "git_dirty": True,
        })
    )


class TestPrimaryRuntimeImageResolution(unittest.TestCase):

  def test_consumes_same_invocation_build_record_from_anonymous_pipe(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    payload = {
        "schema_version": 1,
        "evaluation_runtime_image_id": eval_id,
        "harness_server_runtime_image_id": harness_id,
        "cli_built_runtime_image_ids": {},
    }
    read_fd, write_fd = os.pipe()
    try:
      os.write(write_fd, json.dumps(payload).encode("ascii"))
      os.close(write_fd)
      write_fd = -1
      with patch.dict(
          os.environ,
          {runner_mod._RUNTIME_BUILD_ATTESTATION_FD_ENV: str(read_fd)},
      ):
        actual, error = (
            runner_mod._consume_runtime_build_attestation_from_environment()
        )
      read_fd = -1
    finally:
      for descriptor in (read_fd, write_fd):
        if descriptor >= 0:
          os.close(descriptor)

    self.assertEqual(actual, payload)
    self.assertEqual(error, "")
    self.assertNotIn(runner_mod._RUNTIME_BUILD_ATTESTATION_FD_ENV, os.environ)

  def test_direct_or_mismatched_image_is_runnable_but_unattested(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    primary = {
        "evaluation_runtime_image": {"image_id": eval_id},
        "harness_server_runtime_image": {"image_id": harness_id},
    }
    mismatched_record = {
        "schema_version": 1,
        "evaluation_runtime_image_id": "sha256:" + "c" * 64,
        "harness_server_runtime_image_id": harness_id,
        "cli_built_runtime_image_ids": {},
    }
    matched_record = {
        "schema_version": 1,
        "evaluation_runtime_image_id": eval_id,
        "harness_server_runtime_image_id": harness_id,
        "cli_built_runtime_image_ids": {},
    }
    missing = runner_mod._runtime_build_attestation_evidence(
        None,
        "same_invocation_build_record_missing",
        primary,
        harness="openhands",
        harness_runtime_images={},
    )
    mismatched = runner_mod._runtime_build_attestation_evidence(
        mismatched_record,
        "",
        primary,
        harness="openhands",
        harness_runtime_images={},
    )
    matched = runner_mod._runtime_build_attestation_evidence(
        matched_record,
        "",
        primary,
        harness="openhands",
        harness_runtime_images={},
    )

    self.assertFalse(missing["attested"])
    self.assertEqual(missing["reason"], "same_invocation_build_record_missing")
    self.assertFalse(mismatched["attested"])
    self.assertEqual(
        mismatched["reason"], "evaluation_image_not_same_invocation_build"
    )
    self.assertTrue(matched["attested"])

  def test_primary_images_do_not_require_api_archive_labels(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    record = {
        "schema_version": 1,
        "evaluation_runtime_image_id": eval_id,
        "harness_server_runtime_image_id": harness_id,
        "cli_built_runtime_image_ids": {},
    }
    evidence = runner_mod._runtime_build_attestation_evidence(
        record,
        "",
        {
            "evaluation_runtime_image": {
                "image_id": eval_id,
            },
            "harness_server_runtime_image": {
                "image_id": harness_id,
            },
        },
        harness="openhands",
        harness_runtime_images={},
    )

    self.assertTrue(evidence["attested"])
    self.assertEqual(evidence["evaluation_runtime_image_id"], eval_id)
    self.assertEqual(evidence["harness_server_runtime_image_id"], harness_id)

  def test_auxiliary_harness_images_must_be_same_invocation_builds(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    auxiliary_id = "sha256:" + "c" * 64
    primary = {
        "evaluation_runtime_image": {"image_id": eval_id},
        "harness_server_runtime_image": {"image_id": harness_id},
    }

    for harness in ("opencode", "hermes"):
      with self.subTest(harness=harness):
        runtime_images = {
            f"{harness}_runtime_image": {"image_id": auxiliary_id}
        }
        base_record = {
            "schema_version": 1,
            "evaluation_runtime_image_id": eval_id,
            "harness_server_runtime_image_id": harness_id,
        }
        built_record = {
            **base_record,
            "cli_built_runtime_image_ids": {harness: auxiliary_id},
        }
        prebuilt_record = {**base_record, "cli_built_runtime_image_ids": {}}
        built = runner_mod._runtime_build_attestation_evidence(
            built_record,
            "",
            primary,
            harness=harness,
            harness_runtime_images=runtime_images,
        )
        prebuilt = runner_mod._runtime_build_attestation_evidence(
            prebuilt_record,
            "",
            primary,
            harness=harness,
            harness_runtime_images=runtime_images,
        )

        self.assertTrue(built["attested"])
        self.assertEqual(
            built["auxiliary_runtime_image_ids"], {harness: auxiliary_id}
        )
        self.assertFalse(prebuilt["attested"])
        self.assertEqual(
            prebuilt["reason"], f"{harness}_image_not_same_invocation_build"
        )

  def test_openclaw_auxiliary_defaults_are_attested_but_overrides_are_not(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    primary = {
        "evaluation_runtime_image": {"image_id": eval_id},
        "harness_server_runtime_image": {"image_id": harness_id},
    }
    record = {
        "schema_version": 1,
        "evaluation_runtime_image_id": eval_id,
        "harness_server_runtime_image_id": harness_id,
        "cli_built_runtime_image_ids": {},
    }
    openclaw_images = {
        role: {
            "image_id": "sha256:" + char * 64,
            "configuration_source": "repository_default",
        }
        for role, char in zip(
            ("gateway", "boundary", "sandbox"), ("c", "d", "e")
        )
    }
    defaults = runner_mod._runtime_build_attestation_evidence(
        record,
        "",
        primary,
        harness="openclaw",
        harness_runtime_images={"openclaw_runtime_images": openclaw_images},
    )
    overridden = runner_mod._runtime_build_attestation_evidence(
        record,
        "",
        primary,
        harness="openclaw",
        harness_runtime_images={
            "openclaw_runtime_images": {
                **openclaw_images,
                "sandbox": {
                    **openclaw_images["sandbox"],
                    "configuration_source": "environment_override",
                },
            }
        },
    )

    self.assertTrue(defaults["attested"])
    self.assertEqual(
        defaults["auxiliary_runtime_image_ids"],
        {role: image["image_id"] for role, image in openclaw_images.items()},
    )
    self.assertFalse(overridden["attested"])
    self.assertEqual(
        overridden["reason"],
        "openclaw_sandbox_image_not_same_invocation_build",
    )

  def test_direct_runner_resolves_mutable_eval_and_harness_tags_once(self):
    from multiverse.benchmark import runner as runner_mod

    args = SimpleNamespace(image_name="model-eval-runner", harness="opencode")
    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    with (
        patch.dict(
            os.environ,
            {"MULTIVERSE_HARNESS_IMAGE": "multiverse-harness"},
        ),
        patch.object(
            runner_mod,
            "_resolve_docker_image_id",
            side_effect=[eval_id, harness_id],
        ) as resolve,
        patch.object(runner_mod, "_validate_runtime_api_image") as validate_api,
    ):
      frozen = runner_mod._freeze_primary_runtime_images(args)
      frozen_harness = os.environ["MULTIVERSE_HARNESS_IMAGE"]

    self.assertEqual(args.image_name, eval_id)
    self.assertEqual(frozen_harness, harness_id)
    self.assertEqual(
        frozen,
        {
            "evaluation_runtime_image": {
                "reference": "model-eval-runner",
                "image_id": eval_id,
            },
            "harness_server_runtime_image": {
                "reference": "multiverse-harness",
                "image_id": harness_id,
            },
        },
    )
    self.assertEqual(
        resolve.call_args_list,
        [call("model-eval-runner"), call("multiverse-harness")],
    )

  def test_cli_supplied_exact_ids_still_validate_api_release(self):
    from multiverse.benchmark import runner as runner_mod

    eval_id = "sha256:" + "a" * 64
    harness_id = "sha256:" + "b" * 64
    args = SimpleNamespace(image_name=eval_id, harness="opencode")
    with (
        patch.dict(os.environ, {"MULTIVERSE_HARNESS_IMAGE": harness_id}),
        patch.object(runner_mod, "_resolve_docker_image_id") as resolve,
        patch.object(runner_mod.subprocess, "run") as docker_command,
        patch.object(runner_mod, "_validate_runtime_api_image") as validate_api,
    ):
      frozen = runner_mod._freeze_primary_runtime_images(args)

    resolve.assert_not_called()
    docker_command.assert_not_called()
    self.assertEqual(
        validate_api.call_args_list,
        [
            call(eval_id, runner_mod.get_api_version()),
            call(harness_id, runner_mod.get_api_version()),
        ],
    )
    self.assertEqual(
        frozen["evaluation_runtime_image"],
        {"reference": eval_id, "image_id": eval_id},
    )
    self.assertEqual(
        frozen["harness_server_runtime_image"],
        {"reference": harness_id, "image_id": harness_id},
    )


class TestDatasetExecutionBinding(unittest.TestCase):

  def test_selected_sample_rewrite_repairs_stale_cache_bytes(self):
    from multiverse.benchmark import tasks as sample_extraction

    sample = {"sample_id": "00000_sample", "query": "trusted"}
    with tempfile.TemporaryDirectory() as sample_dir:
      sample_path = os.path.join(sample_dir, "00000_sample.json")
      with open(sample_path, "w", encoding="utf-8") as sample_file:
        sample_file.write('{"query":"stale"}\n')

      written_path = sample_extraction.write_sample(
          sample_dir, sample, overwrite=True
      )

      self.assertEqual(written_path, sample_path)
      with open(sample_path, encoding="utf-8") as sample_file:
        self.assertEqual(
            sample_file.read(), sample_extraction.canonical_dumps(sample)
        )


class TestOpenClawRuntimeImages(unittest.TestCase):

  def test_resolves_each_runtime_image_exactly_once(self):
    from multiverse.benchmark import runner as runner_mod

    with (
        patch(
            "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
            return_value="sha256:" + "a" * 64,
        ) as gateway,
        patch(
            "multiverse.harnesses.openclaw.backend.OPENCLAW_IMAGE",
            "multiverse-openclaw:dev",
        ),
        patch(
            "multiverse.harnesses.openclaw.backend.OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT",
            True,
        ),
        patch(
            "multiverse.harnesses.openclaw.isolation._resolve_local_image_id",
            side_effect=["sha256:" + "b" * 64, "sha256:" + "c" * 64],
        ) as support,
    ):
      bundle = harness_lifecycle._resolve_openclaw_runtime_images()

    gateway.assert_called_once()
    gateway.assert_called_once_with(
        "multiverse-openclaw:dev",
        repository_owned_default=True,
    )
    self.assertEqual(support.call_count, 2)
    self.assertEqual(bundle["gateway"]["image_id"], "sha256:" + "a" * 64)
    self.assertEqual(
        bundle["gateway"]["configuration_source"], "repository_default"
    )
    self.assertEqual(bundle["boundary"]["image_id"], "sha256:" + "b" * 64)
    self.assertEqual(
        bundle["boundary"]["configuration_source"], "repository_default"
    )
    self.assertEqual(bundle["sandbox"]["image_id"], "sha256:" + "c" * 64)
    self.assertEqual(
        bundle["sandbox"]["configuration_source"], "repository_default"
    )

  def test_explicit_same_named_gateway_is_not_treated_as_repository_default(
      self,
  ):
    with (
        patch(
            "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
            return_value="sha256:" + "a" * 64,
        ) as gateway,
        patch(
            "multiverse.harnesses.openclaw.backend.OPENCLAW_IMAGE",
            "multiverse-openclaw:dev",
        ),
        patch(
            "multiverse.harnesses.openclaw.backend.OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT",
            False,
        ),
        patch(
            "multiverse.harnesses.openclaw.isolation._resolve_local_image_id",
            side_effect=["sha256:" + "b" * 64, "sha256:" + "c" * 64],
        ),
    ):
      bundle = harness_lifecycle._resolve_openclaw_runtime_images()

    gateway.assert_called_once_with(
        "multiverse-openclaw:dev", repository_owned_default=False
    )
    self.assertEqual(
        bundle["gateway"]["configuration_source"], "environment_override"
    )

  def test_support_image_override_is_recorded_as_caller_owned(self):
    with (
        patch(
            "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
            return_value="sha256:" + "a" * 64,
        ),
        patch(
            "multiverse.harnesses.openclaw.isolation.OPENCLAW_BOUNDARY_IMAGE",
            "custom-boundary@sha256:digest",
        ),
        patch(
            "multiverse.harnesses.openclaw.isolation._resolve_local_image_id",
            side_effect=["sha256:" + "b" * 64, "sha256:" + "c" * 64],
        ),
    ):
      bundle = harness_lifecycle._resolve_openclaw_runtime_images()

    self.assertEqual(
        bundle["boundary"]["configuration_source"], "environment_override"
    )
    self.assertEqual(
        bundle["sandbox"]["configuration_source"], "repository_default"
    )


class TestOpenCodeRuntimeImage(unittest.TestCase):

  def test_resolves_runtime_image_once(self):
    from multiverse.benchmark import runner as runner_mod

    image_id = "sha256:" + "f" * 64
    with (
        patch(
            "multiverse.harnesses.opencode.backend._resolve_opencode_image_id",
            return_value=image_id,
        ) as resolve,
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE",
            "registry@sha256:digest",
        ),
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE_CALLER_OWNED",
            True,
        ),
    ):
      image = harness_lifecycle._resolve_opencode_runtime_image()

    resolve.assert_called_once_with(
        "registry@sha256:digest", repository_owned_default=False
    )
    self.assertEqual(
        image,
        {"reference": "registry@sha256:digest", "image_id": image_id},
    )

  def test_default_spelled_override_remains_caller_owned(self):
    image_id = "sha256:" + "e" * 64
    with (
        patch(
            "multiverse.harnesses.opencode.backend._resolve_opencode_image_id",
            return_value=image_id,
        ) as resolve,
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE",
            "multiverse-opencode:dev",
        ),
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE_CALLER_OWNED",
            True,
        ),
    ):
      image = harness_lifecycle._resolve_opencode_runtime_image()

    resolve.assert_called_once_with(
        "multiverse-opencode:dev", repository_owned_default=False
    )
    self.assertEqual(image["image_id"], image_id)


class TestHermesRuntimeImage(unittest.TestCase):

  def test_attested_runtime_image_is_persisted(self):
    image_id = "sha256:" + "e" * 64
    with (
        patch(
            "multiverse.harnesses.hermes.backend.HERMES_IMAGE",
            "hermes:configured",
        ),
        patch(
            "multiverse.harnesses.hermes.backend.attest_hermes_image_lockdown",
            return_value=image_id,
        ) as attest,
    ):
      harness_lifecycle.configure_runtime_images(
          "hermes", hermes_self_improving=True
      )
      metadata = harness_lifecycle.runtime_image_metadata()

    attest.assert_called_once_with(
        image_ref="hermes:configured", self_improving=True
    )
    self.assertEqual(
        metadata["hermes_runtime_image"],
        {"reference": "hermes:configured", "image_id": image_id},
    )
    harness_lifecycle.configure_runtime_images(None)


class TestGitHeadInfo(unittest.TestCase):

  def test_in_repo_returns_sha_and_dirty_flag(self):
    """Reports HEAD's SHA and a dirty flag inside a Git checkout."""
    from multiverse.benchmark import runner

    # A release archive or a folder export has no Git commit to report. Ask
    # git directly rather than the function under test, so a broken
    # _git_head_info still fails in a real checkout.
    try:
      head = subprocess.run(
          [
              "git",
              "-C",
              str(runner.PROJECT_ROOT),
              "rev-parse",
              "--verify",
              "HEAD",
          ],
          capture_output=True,
          check=False,
      )
    except OSError:
      head = None
    if head is None or head.returncode != 0:
      self.skipTest("needs a Git checkout of the repository")
    info = runner._git_head_info(runner.PROJECT_ROOT)
    self.assertRegex(info["git_commit"], r"^[0-9a-f]{40}$")
    self.assertIsInstance(info["git_dirty"], bool)

  def test_git_unavailable_returns_nones(self):
    from multiverse.benchmark import runner

    with patch(
        "multiverse.results.metadata.subprocess.run",
        side_effect=OSError("no git"),
    ):
      info = runner._git_head_info(runner.PROJECT_ROOT)
    self.assertEqual(
        info,
        {
            "git_commit": None,
            "git_dirty": None,
            "git_dirty_stat": None,
            "git_new_model_files": None,
        },
    )

  def _head_info_of_a_checkout(self, tmp, change):
    """`git_head_info` of a small repository after `change(root)`."""
    from multiverse.results.metadata import git_head_info

    root = pathlib.Path(tmp)
    configs = root / "multiverse" / "model_registry" / "configs"
    configs.mkdir(parents=True)
    (configs / "_default.json").write_text("{}\n")
    (configs / "shipped.json").write_text("{}\n")
    git = [
        "git",
        "-C",
        str(root),
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@example.com",
    ]
    for arguments in (
        ["init", "-q"],
        ["add", "-A"],
        ["commit", "-q", "-m", "first"],
    ):
      subprocess.run([*git, *arguments], check=True, capture_output=True)
    change(configs)
    return git_head_info(root)

  def test_a_new_model_file_is_not_an_uncommitted_code_change(self):
    """The file of a user's own model is input of the run: the run records
    the settings it resolves to, so the user need not commit it."""
    with tempfile.TemporaryDirectory() as tmp:
      info = self._head_info_of_a_checkout(
          tmp, lambda configs: (configs / "my-model.json").write_text("{}\n")
      )

    self.assertIs(info["git_dirty"], False)
    self.assertIsNone(info["git_dirty_stat"])
    self.assertEqual(
        info["git_new_model_files"],
        ["multiverse/model_registry/configs/my-model.json"],
    )

  def test_other_uncommitted_changes_still_count(self):
    changes = {
        "a shipped model file": (
            lambda configs: (configs / "shipped.json").write_text(
                '{"changed": true}\n'
            )
        ),
        "the default settings": (
            lambda configs: (configs / "_default.json").write_text(
                '{"changed": true}\n'
            )
        ),
        "a new default settings file": (
            lambda configs: (configs / "_other_default.json").write_text("{}\n")
        ),
        "a new file in a subfolder": lambda configs: (
            (configs / "examples").mkdir(),
            (configs / "examples" / "new.json").write_text("{}\n"),
        ),
        "a new file of code": (
            lambda configs: (configs.parent / "new_module.py").write_text(
                "x = 1\n"
            )
        ),
    }
    for name, change in changes.items():
      with self.subTest(change=name):
        with tempfile.TemporaryDirectory() as tmp:
          info = self._head_info_of_a_checkout(tmp, change)
        self.assertIs(info["git_dirty"], True)
        self.assertEqual(info["git_new_model_files"], [])


if __name__ == "__main__":
  unittest.main()


class TestDockerOps(unittest.TestCase):
  """run_docker must bound every docker CLI call's wall clock."""

  def test_passthrough(self):
    from multiverse.benchmark.docker import run_docker

    with patch("multiverse.benchmark.docker.subprocess.run") as mock_run:
      mock_run.return_value = MagicMock(returncode=0)
      r = run_docker(["ps", "-q"], capture_output=True, text=True)
    self.assertEqual(r.returncode, 0)
    args, kwargs = mock_run.call_args
    self.assertEqual(args[0][:2], ["docker", "ps"])
    self.assertIn("timeout", kwargs)

  def test_timeout_returns_synthetic_failure(self):
    import subprocess as sp

    from multiverse.benchmark.docker import run_docker

    with patch(
        "multiverse.benchmark.docker.subprocess.run",
        side_effect=sp.TimeoutExpired(cmd="docker", timeout=1),
    ):
      r = run_docker(
          ["inspect", "x"], timeout=1, capture_output=True, text=True
      )
    self.assertEqual(r.returncode, 124)
    self.assertIn("timed out", r.stderr)

  def test_timeout_with_check_raises(self):
    import subprocess as sp

    from multiverse.benchmark.docker import run_docker

    with patch(
        "multiverse.benchmark.docker.subprocess.run",
        side_effect=sp.TimeoutExpired(cmd="docker", timeout=1),
    ):
      with self.assertRaises(sp.CalledProcessError):
        run_docker(["run", "-d", "img"], timeout=1, check=True)
