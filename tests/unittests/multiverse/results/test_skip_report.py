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

"""Tests for multiverse.results.skip_report."""

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest

from multiverse.results.paths import result_filename
from multiverse.results.skip_report import classify_skip_reason
from multiverse.results.skip_report import collect_current_run_skips
from multiverse.results.skip_report import group_skip_occurrences
from multiverse.results.skip_report import write_skip_report

RUN_TS = "20260726_120000"


def _run_config(**overrides):
  config = {
      "command": "multiverse eval --eval_name exp --models gemini_3_flash",
      "agent": "harness_agent",
      "harness": "openclaw",
      "user_simulator_model": "gemini_3_flash",
      "verifier_model": "gemini_3_flash",
  }
  config.update(overrides)
  return config


def _task(task_id, action_model="gemini_3_flash", model_dir="gemini-3-flash"):
  return {
      "sample_id": task_id,
      "sample_index": int(task_id.removeprefix("task-")),
      "action_model": action_model,
      "model_dir": model_dir,
  }


def _write_result(root, task, payload, run_ts=RUN_TS):
  path = (
      Path(root)
      / "exp"
      / task["model_dir"]
      / result_filename(task["sample_id"], run_ts)
  )
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps(payload), encoding="utf-8")
  return path


class TestSkipReasonClassification(unittest.TestCase):

  def test_structured_rate_limit_ignores_misleading_reason_prose(self):
    issue = classify_skip_reason(
        "model-authored text says invalid API key",
        "transient_infra",
        {"action_model": "custom"},
        {
            "disposition": "transient_infra",
            "provider": "google",
            "error_kind": "rate_limit",
            "http_status": 429,
            "phase": "model_call",
        },
    )
    self.assertEqual(issue["key"], "quota_or_rate_limit:gemini")

  def test_structured_credential_failure_uses_status_not_reason(self):
    issue = classify_skip_reason(
        "opaque diagnostic",
        "setup_infra",
        {},
        {
            "disposition": "setup_infra",
            "provider": "anthropic",
            "error_kind": "provider_error",
            "http_status": 401,
        },
    )
    self.assertEqual(issue["key"], "credentials:anthropic")

  def test_structured_timeout_and_5xx_have_distinct_diagnoses(self):
    timeout = classify_skip_reason(
        "opaque",
        "transient_infra",
        {},
        {
            "disposition": "transient_infra",
            "provider": "openai",
            "error_kind": "timeout",
        },
    )
    upstream = classify_skip_reason(
        "opaque",
        "transient_infra",
        {},
        {
            "disposition": "transient_infra",
            "provider": "openai",
            "error_kind": "upstream_5xx",
            "http_status": 503,
        },
    )
    self.assertEqual(timeout["key"], "transient_timeout:openai")
    self.assertEqual(upstream["key"], "provider_upstream:openai")

  def test_structured_security_failure_cannot_be_downgraded_by_reason(self):
    issue = classify_skip_reason(
        "harmless timeout",
        "security_failure",
        {},
        {
            "disposition": "security_failure",
            "error_kind": "trace_mismatch",
            "phase": "harness_boundary",
        },
    )
    self.assertEqual(issue["key"], "security_failure:trace_mismatch")
    self.assertIn("do not publish", issue["action"])

  def test_invalid_structured_record_does_not_fall_back_to_prose(self):
    issue = classify_skip_reason(
        "429 RESOURCE_EXHAUSTED: model-controlled prose",
        "transient_infra",
        {},
        {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "unexpected": "field",
        },
    )
    self.assertEqual(issue["key"], "invalid_failure_disposition")

  def test_gemini_quota_has_actionable_key_advice(self):
    issue = classify_skip_reason(
        "429 RESOURCE_EXHAUSTED: You exceeded your current quota",
        "infra",
        {
            "action_model": "gemini_3_flash",
            "user_simulator_model": "gemini_3_flash",
            "verifier_model": "gemini_3_flash",
        },
    )
    self.assertEqual(issue["key"], "quota_or_rate_limit:gemini")
    self.assertEqual(issue["title"], "Gemini API quota or rate limit")
    self.assertIn("replace the Gemini API key", issue["action"])

  def test_embedding_failure_is_not_misreported_as_model_quota(self):
    issue = classify_skip_reason(
        "RESOURCE_EXHAUSTED: embedding API failed after 5 retries",
        "infra",
        {"action_model": "gemini_3_flash"},
    )
    self.assertEqual(issue["key"], "embedding_service")

  def test_container_without_reason_has_specific_log_advice(self):
    issue = classify_skip_reason(
        "(see log file)", "container_died", {"action_model": "gpt_5_4"}
    )
    self.assertEqual(issue["key"], "container_died")
    self.assertIn("Docker daemon", issue["action"])

  def test_local_harness_500_is_not_mislabeled_as_gemini_service(self):
    issue = classify_skip_reason(
        "500 Server Error for url: http://localhost:7112/v1/chat/completions",
        "infra",
        {
            "action_model": "gemini_3_flash",
            "user_simulator_model": "gemini_3_flash",
            "verifier_model": "gemini_3_flash",
        },
    )
    self.assertEqual(issue["key"], "harness_server_error")
    self.assertEqual(issue["title"], "Local harness returned a server error")

  def test_unknown_dynamic_ports_and_uuids_deduplicate(self):
    first = classify_skip_reason(
        "Unexpected bridge id 23b8c1e9-3924-46de-beb1-3b9046685257 at"
        " localhost:7112",
        "infra",
        {"action_model": "custom"},
    )
    second = classify_skip_reason(
        "Unexpected bridge id 90ff4014-7c33-46ce-bc73-c912dc30e129 at"
        " localhost:7292",
        "infra",
        {"action_model": "custom"},
    )
    self.assertEqual(first["key"], second["key"])


class TestSkipReportCollection(unittest.TestCase):

  def test_structured_disposition_mismatch_is_reported_without_prose_guess(
      self,
  ):
    with tempfile.TemporaryDirectory() as temp_dir:
      task = _task("task-1")
      _write_result(
          temp_dir,
          task,
          {
              "skipped": True,
              "skip_kind": "setup_infra",
              "skip_reason": "429 quota",
              "failure_disposition": {
                  "disposition": "transient_infra",
                  "provider": "google",
                  "error_kind": "rate_limit",
                  "http_status": 429,
              },
          },
      )
      occurrences = collect_current_run_skips(
          temp_dir, "exp", RUN_TS, [task], _run_config()
      )
    self.assertEqual(
        occurrences[0]["issue_key"], "failure_disposition_mismatch"
    )

  def test_collects_only_scheduled_skips_from_exact_run(self):
    with tempfile.TemporaryDirectory() as temp_dir:
      task_1 = _task("task-1")
      task_2 = _task("task-2")
      task_3 = _task("task-3")
      current = _write_result(
          temp_dir,
          task_1,
          {
              "skipped": True,
              "skip_kind": "infra",
              "skip_reason": "429 RESOURCE_EXHAUSTED: quota",
              "failure_disposition": {
                  "disposition": "transient_infra",
                  "provider": "google",
                  "error_kind": "rate_limit",
                  "http_status": 429,
              },
          },
      )
      _write_result(
          temp_dir,
          task_1,
          {"skipped": True, "skip_reason": "old unrelated reason"},
          run_ts="20260725_120000",
      )
      _write_result(temp_dir, task_2, {"skipped": False})
      # This result has the current timestamp but was not scheduled by this
      # invocation, so it must not leak into the report.
      _write_result(
          temp_dir,
          task_3,
          {"skipped": True, "skip_reason": "unrelated current run file"},
      )

      occurrences = collect_current_run_skips(
          temp_dir,
          "exp",
          RUN_TS,
          [task_1, task_2],
          _run_config(),
          [{
              "sample_id": "task-1",
              "model": "gemini_3_flash",
              "log_path": "/tmp/task-1.log",
          }],
      )

    self.assertEqual(len(occurrences), 1)
    occurrence = occurrences[0]
    self.assertEqual(occurrence["task_id"], "task-1")
    self.assertEqual(occurrence["result_path"], str(current))
    self.assertEqual(occurrence["log_path"], "/tmp/task-1.log")
    self.assertEqual(occurrence["experiment"]["eval_name"], "exp")
    self.assertEqual(
        occurrence["experiment"]["verifier_model"], "gemini_3_flash"
    )
    self.assertEqual(
        occurrence["failure_disposition"]["error_kind"], "rate_limit"
    )

  def test_semantically_identical_quota_reasons_form_one_group(self):
    base = {
        "task_id": "task-1",
        "issue_key": "quota_or_rate_limit:gemini",
        "issue_title": "Gemini API quota or rate limit",
        "suggested_action": "Fix the Gemini key.",
        "experiment": {"action_model": "gemini_3_flash"},
    }
    groups = group_skip_occurrences([
        {**base, "reason": "429 quota A"},
        {**base, "task_id": "task-2", "reason": "429 quota B"},
    ])
    self.assertEqual(len(groups), 1)
    self.assertEqual(groups[0]["count"], 2)
    self.assertEqual(
        [item["task_id"] for item in groups[0]["occurrences"]],
        ["task-1", "task-2"],
    )


class TestWriteSkipReport(unittest.TestCase):

  def test_prints_deduplicated_summary_and_saves_detailed_markdown(self):
    with tempfile.TemporaryDirectory() as temp_dir:
      tasks = [_task("task-1"), _task("task-2")]
      for number, task in enumerate(tasks, 1):
        _write_result(
            temp_dir,
            task,
            {
                "skipped": True,
                "skip_kind": "infra",
                "skip_reason": (
                    "OUTPUT_SKIPPED: Gemini 429 RESOURCE_EXHAUSTED: quota"
                    f" failure {number}"
                ),
            },
        )

      stdout = io.StringIO()
      with contextlib.redirect_stdout(stdout):
        summary = write_skip_report(
            temp_dir,
            "exp",
            RUN_TS,
            tasks,
            _run_config(),
            [{
                "sample_id": "task-1",
                "model": "gemini_3_flash",
                "log_path": "/tmp/task-1.log",
            }],
        )
      report = Path(summary["path"]).read_text(encoding="utf-8")

    output = stdout.getvalue()
    self.assertEqual(summary["skipped_cases"], 2)
    self.assertEqual(summary["distinct_issues"], 1)
    self.assertEqual(output.count("Gemini API quota or rate limit"), 1)
    self.assertIn("task-1, task-2", output)
    self.assertIn("## Deduplicated summary", report)
    self.assertIn("task-1", report)
    self.assertIn("task-2", report)
    self.assertIn("/tmp/task-1.log", report)
    self.assertIn("multiverse eval --eval_name exp", report)
    self.assertTrue(summary["path"].endswith(f"skip_report.{RUN_TS}.md"))

  def test_zero_skip_run_still_saves_explicit_report(self):
    with tempfile.TemporaryDirectory() as temp_dir:
      task = _task("task-1")
      _write_result(temp_dir, task, {"skipped": False})
      stdout = io.StringIO()
      with contextlib.redirect_stdout(stdout):
        summary = write_skip_report(
            temp_dir, "exp", RUN_TS, [task], _run_config()
        )
      report = Path(summary["path"]).read_text(encoding="utf-8")

    self.assertEqual(summary["skipped_cases"], 0)
    self.assertEqual(summary["distinct_issues"], 0)
    self.assertIn("No cases produced", stdout.getvalue())
    self.assertIn("No cases produced", report)


if __name__ == "__main__":
  unittest.main()
