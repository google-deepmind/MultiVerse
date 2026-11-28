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

"""Regressions for selected model policy across runtime and result boundaries."""

from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse.benchmark import runner
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.harnesses.openhands.backend import _open_hands_selected_info
from multiverse.harnesses.openhands.backend import build_openhands_eval_environment
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row
from multiverse.model_registry.model_config import capture_model_catalog_snapshot
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import MODEL_CATALOG_SNAPSHOT_ENV
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.providers.messages import HumanMessage
from multiverse.providers.model_factory import ModelFactory
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config


def _new_flash():
  return ModelRegistration(
      alias="gemini_test_future_flash",
      name="gemini-test-future-flash",
      provider="google",
      capabilities=ModelCapabilities(
          supports_sampling=False,
          context_window=1_048_576,
          max_output_tokens=65_536,
          supports_thinking=True,
          thinking_efforts=("low", "medium", "high"),
      ),
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
  ).to_model_info()


def test_new_model_catalog_limits_reach_runtime_without_overlay_rebuild():
  info = _new_flash()
  config = build_opencode_config(
      model="google/gemini-test-future-flash",
      mcp_url="http://localhost:7019/mcp",
      model_info=info,
  )
  row = config["provider"]["google"]["models"][info.name]
  assert row["limit"] == {"context": 1_048_576, "output": 65_536}
  assert row["reasoning"] is True
  assert row["temperature"] is False
  assert row["options"]["thinkingConfig"]["thinkingLevel"] == "high"


def test_new_model_without_context_and_output_limits_fails_setup():
  info = replace(_new_flash(), context_window=None, max_tokens=None)
  with pytest.raises(ValueError, match="capabilities.context_window"):
    build_opencode_config(
        model="google/gemini-test-future-flash",
        mcp_url="http://localhost:7019/mcp",
        model_info=info,
    )


def test_existing_opencode_row_gets_only_declared_runtime_overrides():
  info = _new_flash()
  row = selected_opencode_catalog_row(info)
  assert row["limit"] == {"context": 1_048_576, "output": 65_536}
  assert row["reasoning"] is True
  assert row["temperature"] is False
  assert row["modalities"] == {"input": ["text"], "output": ["text"]}


def test_existing_opencode_row_keeps_catalog_caps_distinct_from_app_caps():
  info = ModelRegistration(
      alias="gemini_catalog_caps",
      name="gemini-catalog-caps",
      provider="google",
      capabilities=ModelCapabilities(
          context_window=1_048_576,
          max_output_tokens=131_072,
          input_modalities=("text", "image"),
          supports_thinking=True,
      ),
      generation=ModelGeneration(thinking_level="HIGH"),
      advanced=ModelAdvanced(
          opencode={"catalog": {"experimental": {"mode": "catalog-only"}}}
      ),
  ).to_model_info()
  row = selected_opencode_catalog_row(info)

  assert info.max_tokens == 131_072
  assert row["limit"] == {"context": 1_048_576, "output": 131_072}
  assert row["modalities"] == {"input": ["text", "image"], "output": ["text"]}
  # The runtime schema accepts a boolean here, not catalog mode metadata.
  assert "experimental" not in row
  assert info.opencode_catalog["experimental"] == {"mode": "catalog-only"}


def test_opencode_catalog_rejects_an_explicit_id_mismatch():
  info = replace(_new_flash(), opencode_catalog={"id": "different-model"})
  with pytest.raises(ValueError, match="id .* does not match"):
    selected_opencode_catalog_row(info)


def test_hermes_runtime_policy_uses_selected_contract(monkeypatch):
  info = _new_flash()
  payload = build_hermes_policy(selected_model=info)
  assert info.name in payload["no_sampling_google_models"]
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_POLICY", json.dumps(payload))
  loader_path = (
      Path(__file__).resolve().parents[4]
      / "docker/patches/hermes/multiverse_hermes_patches/model_policy.py"
  )
  spec = importlib.util.spec_from_file_location(
      "test_hermes_model_policy", loader_path
  )
  module = importlib.util.module_from_spec(spec)
  sys.modules[spec.name] = module
  spec.loader.exec_module(module)
  assert info.name in module.policy_entries("no_sampling_google_models")
  assert module.policy_entries("trusted_openrouter_reasoning_models")
  monkeypatch.setenv(
      "MULTIVERSE_HERMES_MODEL_POLICY",
      json.dumps({**payload, "no_sampling_google_models": []}),
  )
  module._POLICY = module._load()
  assert module.policy_entries("no_sampling_google_models") == ()
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_POLICY", '{"version":2}')
  with pytest.raises(SystemExit, match="version 1"):
    module._load()


def test_missing_or_invalid_runtime_hermes_policy_fails_startup(monkeypatch):
  from multiverse_hermes_patches import model_policy

  monkeypatch.delenv("MULTIVERSE_HERMES_MODEL_POLICY", raising=False)
  with pytest.raises(
      SystemExit, match="Missing MULTIVERSE_HERMES_MODEL_POLICY"
  ):
    model_policy._load()
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_POLICY", '{"version":1}')
  with pytest.raises(
      SystemExit, match="Invalid MULTIVERSE_HERMES_MODEL_POLICY"
  ):
    model_policy._load()


def test_invalid_hermes_policy_fails_real_pth_startup(tmp_path):
  """site.py must not swallow a bad runtime override and continue startup."""
  root = Path(__file__).resolve().parents[4]
  site_dir = tmp_path / "hermes-site"
  site_dir.mkdir()
  pth_source = root / "docker/patches/hermes/multiverse_hermes_patches.pth"
  (site_dir / pth_source.name).write_text(
      pth_source.read_text(encoding="utf-8"), encoding="utf-8"
  )
  environment = os.environ.copy()
  environment["MULTIVERSE_HERMES_MODEL_POLICY"] = '{"version":2}'
  environment["PYTHONPATH"] = os.pathsep.join(
      filter(
          None,
          (
              str(root / "docker/patches/hermes"),
              environment.get("PYTHONPATH", ""),
          ),
      )
  )
  result = subprocess.run(
      [
          sys.executable,
          "-S",
          "-c",
          (
              "import site; "
              f"site.addsitedir({str(site_dir)!r}); "
              "print('site startup completed')"
          ),
      ],
      cwd=tmp_path,
      env=environment,
      capture_output=True,
      text=True,
      check=False,
  )

  assert result.returncode != 0
  assert "Invalid MULTIVERSE_HERMES_MODEL_POLICY" in result.stderr
  assert "site startup completed" not in result.stdout


def test_custom_model_contract_reaches_harness_request_builders(
    monkeypatch, tmp_path
):
  import multiverse.model_registry.model_config as config_module

  path = tmp_path / "models.json"
  path.write_text(
      json.dumps({
          "anthropic/claude-review": {
              "supports_thinking": True,
              "thinking_contract": "manual_budget",
              "thinking_budget_tokens": 2048,
              "max_tokens": 8192,
              "opencode_options": {
                  "thinking": {"type": "enabled", "budgetTokens": 2048}
              },
          }
      }),
      encoding="utf-8",
  )
  monkeypatch.setattr(config_module, "MODELS_JSON_PATH", path)
  get_model_configuration.cache_clear()
  try:
    info = get_model_configuration("anthropic/claude-review")
    opencode = make_opencode_reasoning_options(
        "anthropic/claude-review", model_info=info
    )
    openhands = make_openhands_chat_reasoning_overrides(
        "anthropic/claude-review", model_info=info
    )
    assert opencode["thinking"]["budgetTokens"] == 2048
    assert openhands["thinking"] == {"type": "enabled", "budget_tokens": 2048}
    assert openhands["max_tokens"] == 8192
    import multiverse.harnesses.openhands.backend as openhands_backend

    monkeypatch.setattr(
        openhands_backend, "get_model_api_key", lambda _model: "secret-test-key"
    )
    environment = build_openhands_eval_environment(
        action_model="anthropic/claude-review", mcp_port=7019
    )
    assert "secret-test-key" not in environment["OPENHANDS_MODEL_INFO"]
    monkeypatch.setenv(
        "OPENHANDS_MODEL_INFO", environment["OPENHANDS_MODEL_INFO"]
    )
    transported = _open_hands_selected_info(environment["OPENHANDS_MODEL"])
    assert transported.thinking_budget_tokens == 2048
  finally:
    get_model_configuration.cache_clear()


def test_custom_manual_budget_reaches_direct_litellm_request(
    monkeypatch, tmp_path
):
  import multiverse.model_registry.model_config as config_module

  path = tmp_path / "models.json"
  path.write_text(
      json.dumps({
          "anthropic/claude-sonnet-4-5-20250929": {
              "provider": "anthropic",
              "supports_thinking": True,
              "thinking_contract": "manual_budget",
              "thinking_budget_tokens": 2048,
              "max_tokens": 8192,
              "catalog_cost": {"input": 1.0},
          }
      }),
      encoding="utf-8",
  )
  monkeypatch.setattr(config_module, "MODELS_JSON_PATH", path)
  monkeypatch.delenv(MODEL_CATALOG_SNAPSHOT_ENV, raising=False)
  get_model_configuration.cache_clear()
  try:
    selected = get_model_configuration(
        "litellm/anthropic/claude-sonnet-4-5-20250929"
    )
    client = ModelFactory._create_llm(selected, ["test-only"])

    # ModelInfo is frozen only at the top level. The request-owning client
    # must have its own nested snapshot too.
    selected.catalog_cost["input"] = 99.0
    assert client.model_info.catalog_cost["input"] == 1.0

    with (
        patch(
            "multiverse.providers.litellm_client.litellm.completion",
            return_value=MagicMock(),
        ) as completion,
        patch(
            "multiverse.providers.litellm_client.parse_chat_response",
            return_value=MagicMock(),
        ),
    ):
      client.invoke([HumanMessage(content="review")])

    request = completion.call_args.kwargs
    assert request["thinking"] == {
        "type": "enabled",
        "budget_tokens": 2048,
    }
    assert request["max_tokens"] == 8192
  finally:
    get_model_configuration.cache_clear()


def test_selected_gemini_thinking_level_reaches_harness_configuration(
    monkeypatch,
):
  import multiverse.harnesses.openhands.backend as openhands_backend

  monkeypatch.setattr(
      openhands_backend, "get_model_api_key", lambda _model: "test-only"
  )
  for alias, expected_effort in (
      ("gemini_3_1_pro_low", "low"),
      ("gemini_3_1_pro_high", "high"),
      ("gemini_3_1_pro_low", "low"),
      ("gemini_3_1_pro_high", "high"),
  ):
    selected = get_model_configuration(alias)
    environment = build_openhands_eval_environment(
        action_model=alias, mcp_port=7019
    )
    payload = json.loads(environment["OPENHANDS_MODEL_INFO"])
    assert payload["version"] == 5
    assert payload["model_info"]["thinking_level"] == selected.thinking_level

    monkeypatch.setenv(
        "OPENHANDS_MODEL_INFO", environment["OPENHANDS_MODEL_INFO"]
    )
    transported = _open_hands_selected_info(environment["OPENHANDS_MODEL"])
    assert (
        make_openhands_reasoning_config(
            environment["OPENHANDS_MODEL"], model_info=transported
        )["reasoning_effort"]
        == expected_effort
    )

    options = make_opencode_reasoning_options(
        f"google/{selected.name}", model_info=selected
    )
    assert options["thinkingConfig"]["thinkingLevel"] == expected_effort

    config = build_opencode_config(
        model=f"google/{selected.name}",
        mcp_url="http://localhost:7019/mcp",
        model_info=selected,
    )
    assert (
        config["provider"]["google"]["models"][selected.name]["options"][
            "thinkingConfig"
        ]["thinkingLevel"]
        == expected_effort
    )


def test_changed_thinking_budget_changes_resume_behavior_identity(monkeypatch):
  original = ModelConfig.MODEL_CONFIGS[
      next(
          member
          for member in ModelConfig.MODEL_CONFIGS
          if member.value == "claude_sonnet_4_5"
      )
  ]
  before = runner._model_behavior_identity(
      "claude_sonnet_4_5", vllm_profile=None
  )
  member = next(
      member
      for member in ModelConfig.MODEL_CONFIGS
      if member.value == "claude_sonnet_4_5"
  )
  monkeypatch.setitem(
      ModelConfig.MODEL_CONFIGS,
      member,
      replace(original, thinking_budget_tokens=1024),
  )
  get_model_configuration.cache_clear()
  try:
    after = runner._model_behavior_identity(
        "claude_sonnet_4_5", vllm_profile=None
    )
    assert before["thinking_budget_tokens"] == 48_000
    assert after["thinking_budget_tokens"] == 1024
    assert before != after
  finally:
    get_model_configuration.cache_clear()


def test_alias_thinking_level_is_bound_to_current_behavior_identity():
  low = runner._model_behavior_identity("gemini_3_1_pro_low", vllm_profile=None)
  high = runner._model_behavior_identity(
      "gemini_3_1_pro_high", vllm_profile=None
  )

  assert low["thinking_level"] == "LOW"
  assert high["thinking_level"] == "HIGH"
  assert low != high


def test_mutating_resolved_nested_options_cannot_poison_cached_record():
  first = get_model_configuration("gpt_6_astra")
  assert first.opencode_options is not None
  original = first.opencode_options["reasoningEffort"]
  first.opencode_options["reasoningEffort"] = "minimal"
  second = get_model_configuration("gpt_6_astra")
  assert second.opencode_options["reasoningEffort"] == original


def test_custom_catalog_is_frozen_for_one_run(monkeypatch, tmp_path):
  import multiverse.model_registry.model_config as config_module

  path = tmp_path / "models.json"
  path.write_text(
      json.dumps({
          "review": {
              "provider": "anthropic",
              "name": "claude-review",
              "thinking_budget_tokens": 2048,
          }
      }),
      encoding="utf-8",
  )
  monkeypatch.setattr(config_module, "MODELS_JSON_PATH", path)
  prior_snapshot = os.environ.get(MODEL_CATALOG_SNAPSHOT_ENV)
  try:
    first_snapshot = capture_model_catalog_snapshot()
    assert (
        json.loads(first_snapshot)["review"]["thinking_budget_tokens"] == 2048
    )
    assert get_model_configuration("review").thinking_budget_tokens == 2048
    path.write_text(
        json.dumps({
            "review": {
                "provider": "anthropic",
                "name": "claude-review",
                "thinking_budget_tokens": 1024,
            }
        }),
        encoding="utf-8",
    )
    get_model_configuration.cache_clear()
    assert get_model_configuration("review").thinking_budget_tokens == 2048
    second_snapshot = capture_model_catalog_snapshot()
    assert second_snapshot != first_snapshot
    assert get_model_configuration("review").thinking_budget_tokens == 1024
  finally:
    if prior_snapshot is None:
      os.environ.pop(MODEL_CATALOG_SNAPSHOT_ENV, None)
    else:
      os.environ[MODEL_CATALOG_SNAPSHOT_ENV] = prior_snapshot
    get_model_configuration.cache_clear()


def test_invalid_custom_catalog_cannot_start_a_run(monkeypatch, tmp_path):
  import multiverse.model_registry.model_config as config_module

  path = tmp_path / "models.json"
  path.write_text("{invalid", encoding="utf-8")
  monkeypatch.setattr(config_module, "MODELS_JSON_PATH", path)
  with pytest.raises(json.JSONDecodeError):
    capture_model_catalog_snapshot()
