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

"""OpenCode receives a complete catalog generated from model declarations."""

import json
from pathlib import Path
import subprocess

import pytest

from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row
from multiverse.model_registry.model_config import ModelConfig

_ROOT = Path(__file__).resolve().parents[4]


def _configured_models():
  configured = {}
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.transport == "vllm":
      continue  # vLLM catalogs belong to the selected endpoint only.
    configured.setdefault((info.provider, info.name), []).append(info)
  return configured


def test_catalog_contains_only_registered_supported_models():
  catalog = build_opencode_catalog()
  assert set(catalog) == {"openai", "anthropic", "google", "openrouter"}
  assert {
      (provider, name)
      for provider, row in catalog.items()
      for name in row["models"]
  } == set(_configured_models())


def test_image_has_no_frozen_catalog_or_online_refresh():
  dockerfile = (_ROOT / "docker/opencode.Dockerfile").read_text()
  assert "opencode-models-api" not in dockerfile
  assert "supported-model-overlay" not in dockerfile
  assert "ENV OPENCODE_DISABLE_MODELS_FETCH=true" in dockerfile
  assert "RUN echo '{}' > /tmp/models-dev-api.json" in dockerfile


def test_every_configured_opencode_model_has_complete_capability_metadata():
  """No selected model may fall through to OpenCode's zero-limit defaults."""

  catalog = build_opencode_catalog()
  for (provider_id, model_id), configurations in _configured_models().items():
    model = catalog[provider_id]["models"][model_id]
    assert model["id"] == model_id
    assert isinstance(model["name"], str) and model["name"].strip()
    assert isinstance(model["attachment"], bool)
    assert isinstance(model["reasoning"], bool)
    assert isinstance(model["temperature"], bool)
    assert model["tool_call"] is True
    assert model["limit"]["context"] > 0
    assert model["limit"]["output"] > 0
    assert "text" in model["modalities"]["input"]
    assert "text" in model["modalities"]["output"]

    for info in configurations:
      # Selected configurations replace the primary catalog entry at runtime,
      # including experimental settings promoted into a built-in registration.
      # Check the capabilities OpenCode receives for every alias, while the
      # assertions above continue to validate the untouched embedded catalog.
      selected = selected_opencode_catalog_row(info) or {}
      if info.supports_thinking:
        assert selected.get("reasoning", model["reasoning"]) is True, (
            provider_id,
            model_id,
        )

      # A route-specific ModelConfig context can conservatively compact sooner,
      # but it must never claim more than the provider catalog can accept.
      if info.context_window is not None:
        assert info.context_window <= model["limit"]["context"]


def test_kimi_output_limit_does_not_reuse_context_as_an_unadvertised_cap():
  """Use the smallest output limit among the pinned mxfp4 hosts."""

  overlay = build_opencode_catalog()
  kimi = overlay["openrouter"]["models"]["moonshotai/kimi-k3"]
  assert kimi["limit"] == {"context": 1048576, "output": 65535}


@pytest.mark.parametrize(
    "model_id", ["gemini-3.6-flash", "gemini-3.7-flash", "gemini-3.8-flash"]
)
def test_gemini_flash_metadata_disables_unsupported_sampling(model_id):
  model = build_opencode_catalog()["google"]["models"][model_id]
  assert model["limit"] == {"context": 1048576, "output": 65536}
  assert model["temperature"] is False
  assert model["reasoning"] is True
  assert model["tool_call"] is True

  from multiverse.harnesses.opencode.backend import build_opencode_config

  config = build_opencode_config(
      model=f"google/{model_id}", mcp_url="http://multiverse:8080/mcp"
  )
  options = config["provider"]["google"]["models"][model_id]["options"]
  assert options["thinkingConfig"] == {
      "thinkingLevel": "high",
      "includeThoughts": True,
  }


def test_glm_metadata_bounds_all_pinned_alibaba_fp8_routes():
  """Use route limits and a conservative cost bound, not aggregate values."""

  overlay = build_opencode_catalog()
  glm = overlay["openrouter"]["models"]["z-ai/glm-5.2"]
  assert glm["limit"] == {"context": 1000000, "output": 131072}
  assert glm["cost"] == {
      "cache_read": 0.462,
      "input": 2.31,
      "output": 7.26,
  }


@pytest.mark.parametrize(
    "alias", ["claude_sonnet_4_5", "deepseek_v4_flash", "gpt_4o"]
)
def test_selected_config_has_complete_limits_before_catalog_merge(alias):
  from multiverse.model_registry.model_config import get_model_configuration

  info = get_model_configuration(alias)
  row = selected_opencode_catalog_row(info)
  catalog = build_opencode_catalog(selected_model=info)
  assert row["limit"] == catalog[info.provider]["models"][info.name]["limit"]
  assert row["limit"]["context"] > 0
  assert row["limit"]["output"] > 0


def test_catalog_modes_are_not_sent_as_runtime_experimental_flag():
  from multiverse.model_registry.model_config import get_model_configuration

  info = get_model_configuration("gpt_5_6_sol")
  row = selected_opencode_catalog_row(info)
  assert "experimental" not in row
  assert info.opencode_catalog["experimental"]["modes"]["fast"]
  assert row["limit"] == {
      "context": info.context_window,
      "input": info.max_input_tokens,
      "output": info.max_tokens,
  }
  assert row["cost"] == info.opencode_catalog["cost"]
  overlay = build_opencode_catalog()
  assert overlay["openai"]["models"][info.name]["experimental"] == (
      info.opencode_catalog["experimental"]
  )


# --- runtime catalog load check -------------------------------------------


def _catalog_workspace(tmp_path, catalog):
  catalog_dir = tmp_path / ".multiverse-runtime"
  catalog_dir.mkdir()
  (catalog_dir / "models.json").write_text(
      json.dumps({
          provider: {"models": {name: {} for name in models}}
          for provider, models in catalog.items()
      }),
      encoding="utf-8",
  )
  # A config without the sampling plugin: nothing further to attest.
  (tmp_path / "opencode.json").write_text("{}", encoding="utf-8")
  return str(tmp_path)


def _provider_list(providers):
  return subprocess.CompletedProcess(
      args=[],
      returncode=0,
      stdout=json.dumps({
          "providers": [
              {"id": provider, "models": {name: {} for name in models}}
              for provider, models in providers.items()
          ]
      }).encode(),
  )


_CATALOG = {
    "openai": ["gpt-5.5", "gpt-4o"],
    "anthropic": ["claude-sonnet-5", "claude-opus-4-6"],
}


def test_runtime_catalog_check_accepts_a_loaded_catalog(tmp_path, monkeypatch):
  """Measured on the pinned image: /config/providers lists only providers with
  credentials, with every catalog row plus synthetic "-fast" variants."""
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)
  monkeypatch.setattr(
      backend.subprocess,
      "run",
      lambda *a, **k: _provider_list({
          "openai": ["gpt-4o", "gpt-5.5", "gpt-5.5-fast"],
          "vllm": ["served-model"],
      }),
  )
  backend._verify_runtime_catalog_loaded(4096, workspace)


def test_runtime_catalog_check_rejects_opencodes_silent_fallback(
    tmp_path, monkeypatch
):
  """Measured on the pinned image: with an unreadable OPENCODE_MODELS_PATH a
  provider keeps only the row opencode.json declares for the selected model."""
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)
  monkeypatch.setattr(
      backend.subprocess,
      "run",
      lambda *a, **k: _provider_list({"openai": ["gpt-5.5"]}),
  )
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace)
  assert raised.value.error_kind == "opencode_catalog_not_loaded"
  assert "openai (gpt-4o)" in str(raised.value)


def test_runtime_catalog_check_rejects_an_empty_provider_list(
    tmp_path, monkeypatch
):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)
  monkeypatch.setattr(
      backend.subprocess, "run", lambda *a, **k: _provider_list({})
  )
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace, "openai/gpt-5.5")
  assert raised.value.error_kind == "opencode_catalog_not_loaded"


def test_runtime_catalog_check_rejects_malformed_provider_rows(
    tmp_path, monkeypatch
):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)
  monkeypatch.setattr(
      backend.subprocess,
      "run",
      lambda *a, **k: subprocess.CompletedProcess(
          args=[], returncode=0, stdout=b'{"providers": [null]}'
      ),
  )
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace)
  assert raised.value.error_kind == "opencode_catalog_unverifiable"


def test_runtime_catalog_check_requires_the_selected_provider(
    tmp_path, monkeypatch
):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)
  monkeypatch.setattr(
      backend.subprocess,
      "run",
      lambda *a, **k: _provider_list(
          {"anthropic": ["claude-sonnet-5", "claude-opus-4-6"]}
      ),
  )
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace, "openai/gpt-5.5")
  assert raised.value.error_kind == "opencode_catalog_not_loaded"
  assert "openai (gpt-5.5)" in str(raised.value)


def test_runtime_catalog_check_fails_closed_when_unreadable(
    tmp_path, monkeypatch
):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode import backend

  workspace = _catalog_workspace(tmp_path, _CATALOG)

  def refuse(*args, **kwargs):
    raise subprocess.CalledProcessError(7, args[0])

  monkeypatch.setattr(backend.subprocess, "run", refuse)
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace)
  assert raised.value.error_kind == "opencode_catalog_unverifiable"


def test_selected_custom_key_is_bound_at_provider_level():
  from dataclasses import replace

  from multiverse.harnesses.opencode.backend import build_opencode_config
  from multiverse.model_registry.model_config import get_model_configuration

  info = replace(
      get_model_configuration("gpt_4o"), api_key_env="SELECTED_TEST_KEY"
  )
  config = build_opencode_config(
      model="openai/gpt-4o", model_info=info, mcp_url="http://localhost/mcp"
  )
  assert (
      config["provider"]["openai"]["options"]["apiKey"]
      == "{env:SELECTED_TEST_KEY}"
  )


def test_incomplete_selected_model_is_a_setup_failure(tmp_path):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.opencode.backend import setup_opencode_container

  with pytest.raises(SetupInfrastructureError) as caught:
    setup_opencode_container(
        container_name="never-started",
        port=12345,
        mcp_url="http://localhost/mcp",
        model="openai/undeclared-review-model",
        workspace=str(tmp_path),
        env_file=str(tmp_path / "absent.env"),
    )
  assert caught.value.error_kind == "opencode_model_catalog_invalid"
  assert caught.value.phase == "harness_setup"
