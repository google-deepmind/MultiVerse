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

"""Tests for the packaged evaluation-worker entrypoint.

The worker is the inference-only container entrypoint: it runs the model and
persists a results .json with the eval *inputs*. LLM scoring runs host-side
afterwards via the benchmark runner. We exercise the module via runpy with the heavy
dependencies (start_evaluation, save_inference_result, sample JSON I/O)
mocked out. The goal is path coverage of the argparse + error-routing logic.
"""

from contextlib import redirect_stdout
import io
import json
import os
import runpy
import sys
import tempfile
import types
import unittest
from unittest.mock import MagicMock
from unittest.mock import mock_open
from unittest.mock import patch

# Import the module non-running to test the module-level patched_freeze_time.
from multiverse.exceptions import DBInitializationError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import MaxToolLimitExceeded
from multiverse.exceptions import OtherError
from multiverse.execution import worker as main_module
from multiverse.execution.record import ExecutionRecord
from multiverse.harnesses.opencode.backend import OpenCodeProtocolError


class TestPatchedFreezeTime(unittest.TestCase):
  """Keep external client clocks real without unfreezing simulation APIs."""

  def test_adds_default_ignore_list(self):
    """No-ignore kwarg → still gets the four defaults."""
    with patch.object(main_module, "_real_freeze_time") as mock_freeze:
      main_module.patched_freeze_time("2024-01-01")
      # The shim calls _real_freeze_time(*args, ignore=[...], **kwargs)
      args, kwargs = mock_freeze.call_args
      self.assertEqual(args, ("2024-01-01",))
      ignore = set(kwargs["ignore"])
      for must in ("google.", "grpc", "requests", "httpx"):
        self.assertIn(must, ignore)
      self.assertNotIn("google", ignore)

  def test_preserves_caller_supplied_ignore(self):
    """Caller's ignore list is merged with the defaults, not replaced."""
    with patch.object(main_module, "_real_freeze_time") as mock_freeze:
      main_module.patched_freeze_time(
          "2024-01-01", ignore=["my_pkg", "another"]
      )
      ignore = set(mock_freeze.call_args.kwargs["ignore"])
      self.assertIn("my_pkg", ignore)
      self.assertIn("another", ignore)
      self.assertIn("google.", ignore)  # external namespace still present

  def test_passes_other_kwargs_through(self):
    with patch.object(main_module, "_real_freeze_time") as mock_freeze:
      main_module.patched_freeze_time("2024-01-01", tick=True)
      self.assertTrue(mock_freeze.call_args.kwargs.get("tick"))

  def test_connector_clock_is_frozen_but_external_sdk_clock_is_real(
      self,
  ):
    """A module that only starts with `google` is frozen; `google.genai` is not."""

    def clock_probe(module_name):
      module = types.ModuleType(module_name)
      exec(  # pylint: disable=exec-used
          "from datetime import datetime, timezone\n"
          "def now():\n"
          "  return datetime.now(timezone.utc)\n",
          module.__dict__,
      )
      sys.modules[module_name] = module
      self.addCleanup(sys.modules.pop, module_name, None)
      return module

    connector = clock_probe("google_prefixed_connector._multiverse_clock_probe")
    external = clock_probe("google.genai._multiverse_clock_probe")
    real_before = external.now().replace(tzinfo=None)
    with main_module.patched_freeze_time("2025-12-12 01:38:00"):
      self.assertEqual(connector.now().isoformat(), "2025-12-12T01:38:00+00:00")
      external_now = external.now().replace(tzinfo=None)
      self.assertLess(abs((external_now - real_before).total_seconds()), 5)


def _make_sample_task() -> dict:
  return {
      "task_id": "test-sample-001",
  }


def _run_main(
    argv,
    sample_task=None,
    start_eval_side_effect=None,
    start_eval_return=None,
    persist_return="results/test/model/sample.json",
):
  """Execute the worker module's ``__main__`` block under controlled mocks.

  Returns (exit_code, mocks).
  """
  sample_task = sample_task or _make_sample_task()
  sample_json = json.dumps(sample_task)

  with tempfile.TemporaryDirectory() as tmp:
    # The worker creates CONTENT_DIR; use a real path so the
    # mkdir() / sys.path.append() calls don't error out.
    project_root_patch = patch("multiverse.config.PROJECT_ROOT", tmp)
    content_dir_patch = patch(
        "multiverse.config.CONTENT_DIR",
        os.path.join(tmp, "content"),
    )
    metadata_path = os.path.join(tmp, "tool_use_metadata.json")
    with open(metadata_path, "w") as f:
      f.write(sample_json)

    mocks = {
        "start_evaluation": MagicMock(
            side_effect=start_eval_side_effect,
            return_value=(
                start_eval_return
                if start_eval_return is not None
                else ExecutionRecord({
                    "sample_id": sample_task.get(
                        "sample_id", sample_task.get("task_id", "")
                    ),
                    "model_logs": [],
                })
            ),
        ),
        "save_inference_result": MagicMock(return_value=persist_return),
    }

    with (
        project_root_patch,
        content_dir_patch,
        patch.dict(os.environ, {}, clear=False),
        patch(
            "multiverse.execution.engine.start_evaluation",
            mocks["start_evaluation"],
        ),
        patch(
            "multiverse.verification.result_preparation.save_inference_result",
            mocks["save_inference_result"],
        ),
        patch.object(sys, "argv", ["multiverse.execution.worker"] + argv),
        patch.object(sys, "path", sys.path[:]),
    ):

      exit_code = 0
      try:
        runpy.run_path(main_module.__file__, run_name="__main__")
      except SystemExit as e:
        exit_code = e.code if isinstance(e.code, int) else 1
      return exit_code, mocks


def _marker_records(output: str, prefix: str) -> list[dict]:
  """Parse exact worker-owned JSON marker lines from captured stdout."""
  return [
      json.loads(line.partition(":")[2].strip())
      for line in output.splitlines()
      if line.startswith(prefix)
  ]


class TestMainHappyPath(unittest.TestCase):

  def test_runs_to_completion(self):
    exit_code, mocks = _run_main([
        "--action_model",
        "gemini_3_1_pro_high",
        "--eval_name",
        "test-run",
    ])
    self.assertEqual(exit_code, 0)
    mocks["start_evaluation"].assert_called_once()
    mocks["save_inference_result"].assert_called_once()

  def test_persists_canonical_scheduler_sample_identity(self):
    sample_task = {
        "sample_id": "00000_shared-notebook.ipynb",
        "task_id": "shared-notebook.ipynb",
    }
    stale_record = ExecutionRecord({
        "sample_id": "shared-notebook.ipynb",
        "model_logs": [],
    })

    exit_code, mocks = _run_main(
        [
            "--action_model",
            "gemini_3_1_pro_high",
            "--eval_name",
            "test-run",
        ],
        sample_task=sample_task,
        start_eval_return=stale_record,
    )

    self.assertEqual(exit_code, 0)
    saved = mocks["save_inference_result"].call_args.args[2]
    self.assertEqual(saved["sample_id"], "00000_shared-notebook")

  def test_passes_agent_type_to_start_evaluation(self):
    _, mocks = _run_main([
        "--action_model",
        "x",
        "--eval_name",
        "test",
        "--agent",
        "end_user_harness_agent",
    ])
    call_kwargs = mocks["start_evaluation"].call_args.kwargs
    self.assertEqual(call_kwargs.get("agent_type"), "end_user_harness_agent")
    persist_kwargs = mocks["save_inference_result"].call_args.kwargs
    self.assertEqual(persist_kwargs.get("agent_type"), "end_user_harness_agent")

  def test_exits_setup_infra_when_persist_returns_none(self):
    exit_code, _ = _run_main(
        ["--action_model", "x", "--eval_name", "y"],
        persist_return=None,
    )
    self.assertEqual(exit_code, 70)

  def test_vllm_profile_and_fingerprint_bind_saved_result_identity(self):
    fingerprint = "a" * 64
    result_model_name = "vllm_local_CaseSensitive-Model__aaaaaaaaaaaa"
    exit_code, mocks = _run_main([
        "--action_model",
        "vllm/CaseSensitive-Model",
        "--eval_name",
        "test",
        "--vllm_profile",
        "local",
        "--vllm_routing_fingerprint",
        fingerprint,
        "--result_model_name",
        result_model_name,
    ])

    self.assertEqual(exit_code, 0)
    self.assertEqual(
        mocks["save_inference_result"].call_args.args[1], result_model_name
    )

  def test_vllm_result_identity_mismatch_is_rejected_before_inference(self):
    exit_code, mocks = _run_main([
        "--action_model",
        "vllm/model",
        "--eval_name",
        "test",
        "--vllm_profile",
        "hosted",
        "--vllm_routing_fingerprint",
        "b" * 64,
        "--result_model_name",
        "vllm_local_model__bbbbbbbbbbbb",
    ])

    self.assertEqual(exit_code, 2)
    mocks["start_evaluation"].assert_not_called()
    mocks["save_inference_result"].assert_not_called()

  def test_persists_detailed_skip_then_emits_matching_nonzero_marker(self):
    skipped = ExecutionRecord({
        "sample_id": "test-sample-001",
        "model_logs": [{"type": "ai", "data": {"content": "partial"}}],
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
    })
    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          [
              "--action_model",
              "gemini_3_1_pro_high",
              "--eval_name",
              "test-run",
          ],
          start_eval_return=skipped,
      )

    self.assertEqual(exit_code, 71)
    mocks["save_inference_result"].assert_called_once()
    saved = mocks["save_inference_result"].call_args.args[2]
    self.assertEqual(saved["model_logs"], skipped.to_dict()["model_logs"])
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_DISPOSITION_JSON:"),
        [skipped.to_dict()["failure_disposition"]],
    )

  def test_persisted_security_skip_emits_retained_diagnostic(self):
    diagnostic = {
        "error_kind": "native_parent_invalid",
        "evidence": {"harness": "openclaw", "record_id": "record-1"},
    }
    skipped = ExecutionRecord({
        "sample_id": "test-sample-001",
        "model_logs": [],
        "skipped": True,
        "skip_kind": "security_failure",
        "failure_disposition": {
            "disposition": "security_failure",
            "error_kind": "native_parent_invalid",
            "phase": "harness_security",
        },
        "security_diagnostic": diagnostic,
        "termination_reason": "security_failure",
    })
    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, _ = _run_main(
          [
              "--action_model",
              "gemini_3_1_pro_high",
              "--eval_name",
              "test-run",
          ],
          start_eval_return=skipped,
      )

    self.assertEqual(exit_code, 72)
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_SECURITY_DIAGNOSTIC_JSON:"),
        [diagnostic],
    )


class TestMainErrorRouting(unittest.TestCase):
  """The five except-branches plus the unknown-model branch."""

  def test_max_tool_limit_exits_setup_infra(self):
    exit_code, mocks = _run_main(
        ["--action_model", "x", "--eval_name", "y"],
        start_eval_side_effect=MaxToolLimitExceeded("hit cap"),
    )
    self.assertEqual(exit_code, 70)
    mocks["save_inference_result"].assert_not_called()

  def test_db_init_error_is_unscored_setup_infra(self):
    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          ["--action_model", "x", "--eval_name", "y"],
          start_eval_side_effect=DBInitializationError("bad db"),
      )
    self.assertEqual(exit_code, 70)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_DISPOSITION_JSON:"),
        [{
            "disposition": "setup_infra",
            "error_kind": "database_initialization",
            "phase": "setup",
        }],
    )

  def test_other_error_exits_setup_infra(self):
    exit_code, mocks = _run_main(
        ["--action_model", "x", "--eval_name", "y"],
        start_eval_side_effect=OtherError("other"),
    )
    self.assertEqual(exit_code, 70)
    mocks["save_inference_result"].assert_not_called()

  def test_unknown_exception_is_unresolved_without_result_or_self_skip(self):
    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          ["--action_model", "x", "--eval_name", "y"],
          start_eval_side_effect=RuntimeError(
              "model-controlled text says service unavailable"
          ),
      )
    self.assertEqual(exit_code, 73)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_UNRESOLVED_JSON:"),
        [{
            "error_kind": "unclassified_exception",
            "phase": "evaluation",
        }],
    )
    # The exception proves the turn failed, but its model-controlled wording
    # must not manufacture a setup/transient/security skip disposition.
    self.assertNotIn("OUTPUT_DISPOSITION_JSON:", output.getvalue())

  def test_opencode_protocol_error_is_unresolved_with_structured_reason(self):
    output = io.StringIO()
    error = OpenCodeProtocolError(
        "terminal_finish_unknown",
        "OpenCode returned a future terminal finish",
    )

    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          [
              "--action_model",
              "gemini_3_1_pro_high",
              "--eval_name",
              "test",
          ],
          start_eval_side_effect=error,
      )

    self.assertEqual(exit_code, 73)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_UNRESOLVED_JSON:"),
        [{
            "error_kind": "terminal_finish_unknown",
            "phase": "opencode_harness",
        }],
    )
    self.assertNotIn("OUTPUT_DISPOSITION_JSON:", output.getvalue())

  def test_openrouter_403_is_conservatively_unscored_at_worker_boundary(self):
    class PermissionDeniedError(RuntimeError):
      pass

    PermissionDeniedError.__module__ = "litellm.exceptions"
    error = PermissionDeniedError("provider-owned diagnostic")
    error.status_code = 403

    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          ["--action_model", "gpt_oss_120b", "--eval_name", "test"],
          start_eval_side_effect=error,
      )

    self.assertEqual(exit_code, 73)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_UNRESOLVED_JSON:"),
        [{
            "error_kind": "unclassified_exception",
            "phase": "evaluation",
        }],
    )
    self.assertNotIn("OUTPUT_DISPOSITION_JSON:", output.getvalue())

  def test_unknown_model_ref_does_not_grant_structural_fallback(self):
    class PermissionDeniedError(RuntimeError):
      pass

    PermissionDeniedError.__module__ = "litellm.exceptions"
    error = PermissionDeniedError("provider-owned diagnostic")
    error.status_code = 403

    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          ["--action_model", "future-model", "--eval_name", "test"],
          start_eval_side_effect=error,
      )

    self.assertEqual(exit_code, 73)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_UNRESOLVED_JSON:"),
        [{
            "error_kind": "unclassified_exception",
            "phase": "evaluation",
        }],
    )
    self.assertNotIn("OUTPUT_DISPOSITION_JSON:", output.getvalue())

  def test_known_model_local_http_failure_is_not_provider_infrastructure(self):
    import httpx

    error = httpx.ConnectError(
        "local harness control connection failed",
        request=httpx.Request("GET", "http://127.0.0.1/control"),
    )
    output = io.StringIO()
    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          [
              "--action_model",
              "gemini_3_1_pro_high",
              "--eval_name",
              "test",
          ],
          start_eval_side_effect=error,
      )

    self.assertEqual(exit_code, 73)
    mocks["save_inference_result"].assert_not_called()
    self.assertEqual(
        _marker_records(output.getvalue(), "OUTPUT_UNRESOLVED_JSON:"),
        [{
            "error_kind": "unclassified_exception",
            "phase": "evaluation",
        }],
    )
    self.assertNotIn("OUTPUT_DISPOSITION_JSON:", output.getvalue())

  def test_security_failure_emits_safe_diagnostic_after_typed_marker(self):
    output = io.StringIO()
    error = HarnessSecurityError(
        "native_parent_invalid",
        diagnostic={
            "harness": "openclaw",
            "record_id": "record-2",
            "parent_id": "record-1",
        },
    )

    with redirect_stdout(output):
      exit_code, mocks = _run_main(
          ["--action_model", "x", "--eval_name", "y"],
          start_eval_side_effect=error,
      )

    self.assertEqual(exit_code, 72)
    mocks["save_inference_result"].assert_not_called()
    lines = output.getvalue().splitlines()
    disposition_index = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("OUTPUT_DISPOSITION_JSON:")
    )
    diagnostic_index = next(
        index
        for index, line in enumerate(lines)
        if line.startswith("OUTPUT_SECURITY_DIAGNOSTIC_JSON:")
    )
    self.assertGreater(diagnostic_index, disposition_index)
    record = json.loads(lines[diagnostic_index].partition(":")[2])
    self.assertEqual(record["error_kind"], "native_parent_invalid")
    self.assertEqual(
        record["evidence"],
        {
            "harness": "openclaw",
            "parent_id": "record-1",
            "record_id": "record-2",
        },
    )

  def test_unknown_model_falls_back_and_proceeds(self):
    """canonical_model_name falls back to a sanitized raw name instead of
    validating. Unknown models therefore do not short-circuit at the entry:
    inference still runs (and writes a result of the raw name)."""
    exit_code, mocks = _run_main(
        ["--action_model", "not_a_model", "--eval_name", "y"],
    )
    self.assertEqual(exit_code, 0)
    mocks["start_evaluation"].assert_called_once()
    mocks["save_inference_result"].assert_called_once()


class TestMainArgparse(unittest.TestCase):

  def test_missing_action_model_fails(self):
    exit_code, _ = _run_main(["--eval_name", "y"])
    self.assertEqual(exit_code, 2)  # argparse error

  def test_missing_eval_name_fails(self):
    exit_code, _ = _run_main(["--action_model", "x"])
    self.assertEqual(exit_code, 2)

  def test_vllm_requires_explicit_profile_and_fingerprint(self):
    cases = (
        ["--action_model", "vllm/model", "--eval_name", "y"],
        [
            "--action_model",
            "vllm/model",
            "--eval_name",
            "y",
            "--vllm_profile",
            "local",
        ],
    )
    for argv in cases:
      with self.subTest(argv=argv):
        exit_code, mocks = _run_main(argv)
        self.assertEqual(exit_code, 2)
        mocks["start_evaluation"].assert_not_called()

  def test_local_vllm_model_prefix_is_rejected(self):
    exit_code, mocks = _run_main([
        "--action_model",
        "local_vllm/model",
        "--eval_name",
        "y",
    ])
    self.assertEqual(exit_code, 2)
    mocks["start_evaluation"].assert_not_called()

  def test_vllm_framework_fingerprint_binds_native_action_result(self):
    fingerprint = "c" * 64
    result_model_name = "openai_custom__vllm_local__cccccccccccc"
    exit_code, mocks = _run_main([
        "--action_model",
        "openai/custom",
        "--user_simulator_model",
        "vllm/user-simulator-model",
        "--eval_name",
        "y",
        "--vllm_profile",
        "local",
        "--vllm_routing_fingerprint",
        fingerprint,
        "--result_model_name",
        result_model_name,
    ])

    self.assertEqual(exit_code, 0)
    self.assertEqual(
        mocks["save_inference_result"].call_args.args[1], result_model_name
    )


if __name__ == "__main__":
  unittest.main()
