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

"""Registry-only startup and the pinned request and catalog projections."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse.benchmark import runner
from multiverse.benchmark.run_plan import RunPlan
from multiverse.harnesses.opencode.backend import setup_opencode_container
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.utils.model_utils import make_opencode_reasoning_options

FIXTURES = Path(__file__).parent / "fixtures"
BASELINE = json.loads((FIXTURES / "runtime_catalog_baseline.json").read_text())


def test_catalog_completion_does_not_opt_into_request_defaults():
  record = ModelRegistration(
      alias="metadata_only",
      name="example-google",
      provider="google",
      capabilities=ModelCapabilities(
          context_window=200000, max_output_tokens=32000
      ),
  )

  copied = replace(record, alias="other_alias")
  assert (
      copied.to_model_info().provider_contract_version
      == record.to_model_info().provider_contract_version
      == 1
  )
  assert make_opencode_reasoning_options(
      "google/example-google", model_info=copied.to_model_info()
  ) == make_opencode_reasoning_options(
      "google/example-google", model_info=record.to_model_info()
  )


def test_hermes_policy_allows_json_only_additions(tmp_path, monkeypatch):
  candidate = tmp_path / "future-model.json"
  candidate.write_text(
      json.dumps({
          "alias": "future_example",
          "name": "future-example",
          "provider": "anthropic",
          "capabilities": {
              "context_window": 200000,
              "max_output_tokens": 32000,
              "supports_thinking": True,
              "supports_sampling": True,
              "thinking_contract": "adaptive",
              "thinking_efforts": ["low", "medium", "high"],
          },
          "generation": {"thinking_level": "HIGH"},
      })
  )
  info = _load_model_registrations(tmp_path)[0][1].to_model_info()
  monkeypatch.setattr(
      ModelConfig,
      "MODEL_CONFIGS",
      {**ModelConfig.MODEL_CONFIGS, "future_example": info},
  )
  actual = build_hermes_policy()
  assert actual["version"] == 1
  assert actual["model_contracts"][info.name]["contract"] == "adaptive"
  selected = replace(
      get_model_configuration("claude_haiku_4_5"), thinking_budget_tokens=44000
  )
  assert (
      build_hermes_policy(selected_model=selected)["model_contracts"][
          selected.name
      ]["budget_tokens"]
      == 44000
  )


@pytest.mark.parametrize("alias", BASELINE)
def test_every_baseline_alias_matches_its_pinned_catalog(alias):
  info = get_model_configuration(alias)
  catalog = build_opencode_catalog(selected_model=info)
  assert catalog[info.provider]["models"][info.name] == BASELINE[alias]


@pytest.mark.parametrize("reference", BASELINE)
def test_current_run_resumes_only_with_unchanged_model_settings(
    reference, tmp_path
):
  plan = RunPlan(
      eval_name="resume-current-config",
      input_path="/datasets/tasks.parquet",
      sample_selector="50",
      agent="bare_harness_agent",
      harness=None,
      action_models=(reference,),
      user_simulator_model="gemini_3_8_flash",
      verifier_model="gemini_3_8_flash",
      image_name="eval-image",
      tool_version="test-version",
  )
  current = runner._model_behavior_identity(reference, vllm_profile=None)
  metadata = {
      **plan.metadata_identity(),
      "model_behavior_identities": runner._model_behavior_identities(plan),
  }
  identity = runner._resume_inference_identity_projection(
      metadata, plan, reference, current["name"]
  )
  result = tmp_path / "result.json"

  def validate(stored_behavior):
    result.write_text(
        json.dumps({
            INFERENCE_IDENTITY_FIELD: {
                **identity,
                "action_model_behavior": stored_behavior,
            }
        })
    )
    return runner._validate_resume_source_identity(
        str(result),
        reference,
        plan=plan,
        current_metadata=metadata,
        resolved_model_name=current["name"],
    )

  valid, reason = validate(current)
  assert valid, reason
  for key, value in (
      ("max_tokens", 123),
      ("supports_thinking", not current["supports_thinking"]),
      ("context_window", 123),
      ("opencode_catalog", {"name": "other-catalog-metadata"}),
      ("unexpected_setting", True),
  ):
    valid, reason = validate({**current, key: value})
    assert not valid, key
    assert "action_model_behavior" in reason
  missing = {k: v for k, v in current.items() if k != "supports_sampling"}
  valid, reason = validate(missing)
  assert not valid
  assert "action_model_behavior" in reason


def test_runtime_catalog_preserves_pinned_auxiliary_choices():
  # The pinned upstream getSmallModel algorithm selects the first matching ID.
  priorities = [
      "claude-haiku-4-5",
      "claude-haiku-4.5",
      "3-5-haiku",
      "3.5-haiku",
      "gemini-3-flash",
      "gemini-2.5-flash",
      "gpt-5-nano",
  ]
  catalog = json.loads(json.dumps(build_opencode_catalog(), sort_keys=True))
  actual = {
      provider: next(
          name
          for prefix in priorities
          for name in data["models"]
          if prefix in name
      )
      for provider, data in catalog.items()
  }
  assert actual == {
      "openai": "gpt-5-nano",
      "anthropic": "claude-haiku-4-5-20251001",
      "google": "gemini-3-flash-preview",
      "openrouter": "anthropic/claude-haiku-4.5",
  }


def test_launcher_delivers_isolated_read_only_catalogs(tmp_path):
  info = get_model_configuration("gemini_3_1_pro_low")
  selections = (info, replace(info, thinking_level="HIGH"))

  def launch(index):
    selected = selections[index]
    workspace = tmp_path / str(index)
    workspace.mkdir()
    setup_opencode_container(
        container_name=f"test-model-catalog-{index}",
        port=7102 + index,
        mcp_url="http://localhost:7101/mcp",
        model=f"{selected.provider}/{selected.name}",
        model_info=selected,
        workspace=str(workspace),
        resolved_image_id="sha256:" + "a" * 64,
        provider_environment={},
        log_progress=False,
    )

  with patch("multiverse.harnesses.opencode.backend.subprocess.run") as run:
    run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    with ThreadPoolExecutor(max_workers=2) as pool:
      list(pool.map(launch, range(2)))
  for index, selected in enumerate(selections):
    workspace = tmp_path / str(index)
    argv = next(
        call.args[0]
        for call in run.call_args_list
        if call.args[0][:2] == ["docker", "run"]
        and f"test-model-catalog-{index}" in call.args[0]
    )
    assert "OPENCODE_DISABLE_MODELS_FETCH=true" in argv
    assert (
        "OPENCODE_MODELS_PATH=/workspace/.multiverse-runtime/models.json"
        in argv
    )
    assert (
        f"{workspace}/.multiverse-runtime:/workspace/.multiverse-runtime:ro"
        in argv
    )
    row = json.loads(
        (workspace / ".multiverse-runtime/models.json").read_text()
    )
    assert selected.name in row[selected.provider]["models"]
    options = json.loads((workspace / "opencode.json").read_text())["provider"][
        selected.provider
    ]["models"][selected.name]["options"]
    assert (
        options["thinkingConfig"]["thinkingLevel"]
        == selected.thinking_level.lower()
    )
  assert (tmp_path / "0/.multiverse-runtime/models.json").is_file()
