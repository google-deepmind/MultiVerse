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

"""Registry-driven Gemini request contract for LiteLLM."""

from __future__ import annotations

import dataclasses

import pytest

from multiverse.exceptions import UnscoredExecutionError
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.providers import litellm_gemini_contract as contract


def _gemini(name, **changes):
  """A Google thinking model known only from its selected record."""
  return dataclasses.replace(
      get_model_configuration("google/gemini-4-argon"),
      name=name,
      replay_reasoning=False,
      **changes,
  )


def test_contract_follows_declared_capabilities_not_names():
  assert contract.uses_gemini_thinking_contract(_gemini("gemini-9-x"))
  assert not contract.uses_gemini_thinking_contract(
      _gemini(
          "gemini-9-x",
          supports_thinking=False,
          thinking_level=None,
          thinking_efforts=None,
      )
  )
  assert not contract.uses_gemini_thinking_contract(
      get_model_configuration("anthropic/claude-sonnet-5")
  )
  assert not contract.uses_gemini_thinking_contract(None)


@pytest.fixture(name="fresh_contract")
def _fresh_contract(monkeypatch):
  """Install from scratch, restoring LiteLLM's classes afterwards."""
  transformation = pytest.importorskip(
      "litellm.llms.gemini.chat.transformation"
  )
  from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

  if not hasattr(VertexGeminiConfig, "_is_gemini_3_or_newer"):
    pytest.skip("installed LiteLLM predates the Gemini 3 contract hooks")
  config = transformation.GoogleAIStudioGeminiConfig
  monkeypatch.setattr(
      VertexGeminiConfig,
      "_is_gemini_3_or_newer",
      VertexGeminiConfig.__dict__["_is_gemini_3_or_newer"],
  )
  monkeypatch.setattr(config, "map_openai_params", config.map_openai_params)
  monkeypatch.setattr(contract, "_INSTALLED", False)
  monkeypatch.setattr(contract, "_MODELS", {})
  return config, VertexGeminiConfig


@pytest.mark.parametrize("effort", ["low", "medium", "high"])
def test_declared_effort_is_sent_as_the_thinking_level(fresh_contract, effort):
  config, vertex = fresh_contract
  contract.install_litellm_gemini_contract(
      "gemini/gemini-9-x", _gemini("gemini-9-x")
  )

  mapped = config().map_openai_params(
      {"reasoning_effort": effort}, {}, "gemini-9-x", False
  )

  assert vertex._is_gemini_3_or_newer("gemini-9-x")
  assert mapped["thinkingConfig"] == {
      "thinkingLevel": effort,
      "includeThoughts": True,
  }
  assert not {"temperature", "topP", "topK"} & mapped.keys()


def test_unregistered_names_keep_litellm_behaviour(fresh_contract):
  config, vertex = fresh_contract
  contract.install_litellm_gemini_contract(
      "gemini/gemini-9-x", _gemini("gemini-9-x")
  )

  mapped = config().map_openai_params(
      {"reasoning_effort": "high"}, {}, "gemini-9-other", False
  )

  assert not vertex._is_gemini_3_or_newer("gemini-9-other")
  assert "thinkingLevel" not in mapped.get("thinkingConfig", {})


def test_sampling_is_kept_when_the_model_declares_it(fresh_contract):
  config, _ = fresh_contract
  contract.install_litellm_gemini_contract(
      "gemini/gemini-9-x", _gemini("gemini-9-x", supports_sampling=True)
  )

  mapped = config().map_openai_params(
      {"reasoning_effort": "high", "temperature": 0.3},
      {},
      "gemini-9-x",
      False,
  )

  assert mapped["temperature"] == 0.3
  assert mapped["thinkingConfig"]["thinkingLevel"] == "high"


def test_missing_litellm_hooks_fail_closed(fresh_contract, monkeypatch):
  _, vertex = fresh_contract
  monkeypatch.delattr(vertex, "_is_gemini_3_or_newer")

  with pytest.raises(UnscoredExecutionError) as raised:
    contract.install_litellm_gemini_contract(
        "gemini/gemini-9-x", _gemini("gemini-9-x")
    )

  assert raised.value.error_kind == "litellm_gemini_contract_drift"


def test_non_gemini_models_install_nothing(monkeypatch):
  monkeypatch.setattr(contract, "_INSTALLED", False)
  monkeypatch.setattr(contract, "_MODELS", {})

  contract.install_litellm_gemini_contract(
      "anthropic/claude-sonnet-5",
      get_model_configuration("anthropic/claude-sonnet-5"),
  )

  assert not contract._INSTALLED
  assert not contract._MODELS
