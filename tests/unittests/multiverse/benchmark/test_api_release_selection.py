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

"""Selected public API releases stay bound across execution and resume."""

from dataclasses import replace
import json
from pathlib import Path
from types import SimpleNamespace

from multiverse_cli.release import api_content_path
from multiverse_cli.release import SUPPORTED_API_VERSIONS
from multiverse_cli.runtime import resolve_api_runtime_root
import pytest

from multiverse.benchmark import runner
from multiverse.benchmark import worker
from multiverse.benchmark.run_plan import RunPlan
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.openclaw import isolation
from multiverse.harnesses.openclaw.policy import validate_live_tool_surface
from multiverse.harnesses.openclaw.rest_gate import load_policy
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.tool_server import harness_server
from multiverse.verification.result_preparation import save_inference_result


def _image_environment(version):
  return [
      f"MULTIVERSE_IMAGE_API_VERSION={version}",
      f"MULTIVERSE_API_CONTENT_TAR={api_content_path(version)}",
  ]


def _plan(version):
  return RunPlan(
      eval_name="release-test",
      input_path="tasks.parquet",
      sample_selector=None,
      agent="bare_harness_agent",
      harness=None,
      action_models=("model",),
      user_simulator_model="framework",
      verifier_model="verifier",
      image_name="sha256:" + "a" * 64,
      tool_version=version,
  )


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_runner_checks_embedded_api_for_exact_image_ids(monkeypatch, version):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  seen = []

  def inspect(command, **kwargs):
    seen.append(command)
    return json.dumps(_image_environment(version))

  monkeypatch.setattr(runner.subprocess, "check_output", inspect)
  args = SimpleNamespace(
      image_name="sha256:" + "a" * 64, harness=None, api_version=version
  )
  frozen = runner._freeze_primary_runtime_images(args)
  assert frozen["evaluation_runtime_image"]["image_id"] == args.image_name
  assert len(seen) == 1
  other = next(v for v in SUPPORTED_API_VERSIONS if v != version)
  args.api_version = other
  with pytest.raises(SetupInfrastructureError, match="does not match"):
    runner._freeze_primary_runtime_images(args)


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_result_and_failure_provenance_uses_selected_release(
    monkeypatch, tmp_path, version
):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  result = save_inference_result(
      "release-test",
      "fixture-model",
      {"sample_id": "sample", "trajectory": []},
      results_dir=str(tmp_path),
  )
  assert json.loads(Path(result).read_text())["api_version"] == version
  sample = tmp_path / "source.json"
  sample.write_text('{"query": "fixture"}')
  failure = tmp_path / "failure.json"
  marker = {
      "disposition": "setup_infra",
      "error_kind": "fixture",
      "phase": "setup",
  }
  assert worker._write_skeleton_result(
      "release-test",
      "fixture-model",
      "sample",
      str(sample),
      "OUTPUT_DISPOSITION_JSON: " + json.dumps(marker),
      {},
      result_path=str(failure),
      results_dir=str(tmp_path),
  )
  assert json.loads(failure.read_text())["api_version"] == version


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
@pytest.mark.parametrize("score_only", [False, True])
def test_cross_release_resume_rejected_with_same_task_and_image(
    tmp_path, version, score_only
):
  plan = _plan(version)
  metadata = {**plan.metadata_identity(), "model_behavior_identities": {}}
  identity = runner._resume_inference_identity_projection(
      metadata, plan, "model", "model"
  )
  result = tmp_path / "result.json"
  result.write_text(json.dumps({INFERENCE_IDENTITY_FIELD: identity}))
  valid, reason = runner._validate_resume_source_identity(
      str(result),
      "model",
      plan=plan,
      current_metadata=metadata,
      resolved_model_name="model",
      score_only=score_only,
  )
  assert valid, reason
  other = next(v for v in SUPPORTED_API_VERSIONS if v != version)
  valid, reason = runner._validate_resume_source_identity(
      str(result),
      "model",
      plan=replace(plan, tool_version=other),
      current_metadata={**metadata, "tool_version": other},
      resolved_model_name="model",
      score_only=score_only,
  )
  assert not valid and "tool_version" in reason


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_gate_accepts_selected_release_and_rejects_other(
    monkeypatch, tmp_path, version
):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  registry = {
      "contacts": {
          "list_contacts": {"spec": {"parameters": {"type": "object"}}}
      }
  }
  policy = validate_live_tool_surface(registry)
  assert policy["tool_version"] == version
  path = tmp_path / "allowlist.json"
  path.write_text(json.dumps(policy))
  kwargs = dict(
      upstream_host="localhost", upstream_port=8000, control_key=b"x" * 32
  )
  load_policy(str(path), **kwargs)
  monkeypatch.setenv(
      "MULTIVERSE_API_VERSION",
      next(v for v in SUPPORTED_API_VERSIONS if v != version),
  )
  with pytest.raises(ValueError, match="tool version"):
    load_policy(str(path), **kwargs)


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_archived_api_surface_builds_policy_for_each_release(
    monkeypatch, version
):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  schemas = Path(resolve_api_runtime_root(version)) / "Schemas"
  registry = {
      path.stem: {
          tool["name"]: {"spec": tool} for tool in json.loads(path.read_text())
      }
      for path in schemas.glob("*.json")
  }
  assert registry
  policy = validate_live_tool_surface(registry)
  assert policy["tool_version"] == version
  assert len(policy["post"]) == sum(len(tools) for tools in registry.values())


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_rest_gate_container_receives_selected_api(monkeypatch, version):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  captured = []
  gate = SimpleNamespace(
      trusted_network_id="trusted",
      sandbox_network_id="sandbox",
      rest_gate_container="gate",
      resource_label_args=[],
      allowlist_file="allowlist.json",
      gate_control_key_file="key",
      boundary_image_id="sha256:" + "b" * 64,
      rest_gate_container_id="container-id",
      _run_tracked_container=lambda **kwargs: captured.append(kwargs),
  )
  monkeypatch.setattr(isolation, "run_docker", lambda *args, **kwargs: None)
  isolation.OpenClawIsolation._start_rest_gate(gate, 8000, 8001)
  assert f"MULTIVERSE_API_VERSION={version}" in captured[0]["arguments"]


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_harness_rejects_image_release_override(monkeypatch, version):
  monkeypatch.setenv("MULTIVERSE_API_VERSION", version)
  other = next(v for v in SUPPORTED_API_VERSIONS if v != version)
  monkeypatch.setenv("MULTIVERSE_IMAGE_API_VERSION", other)
  monkeypatch.setenv("MULTIVERSE_API_CONTENT_TAR", api_content_path(other))
  with pytest.raises(ValueError, match="does not match"):
    harness_server.resolve_api_root("/content/APIs")
