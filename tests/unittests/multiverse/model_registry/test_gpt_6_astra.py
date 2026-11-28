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

"""Astra must use explicit reasoning and the tool-capable Responses API.

Astra is the worked example of the declarative model contract: nothing below
asserts that an adapter recognises the string "gpt-6-astra". Each test asserts
that a capability DECLARED on the model's ModelRegistration reaches the wire —
`max_input_tokens`, `supports_sampling`, `responses_reasoning_replay`,
`catalog_cost` and `opencode_options`. A second Responses-only OpenAI model would satisfy these
paths with no production edit.
"""

import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.openclaw.backend import _build_config_set_commands
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.providers.messages import HumanMessage
from multiverse.providers.model_factory import ModelFactory
from multiverse.providers.openai_client import OpenAIClient
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config


@pytest.mark.parametrize("ref", ["gpt_6_astra", "openai/gpt-6-astra"])
def test_model_policy(ref):
  info = get_model_configuration(ref)
  assert info.name == "gpt-6-astra"
  assert info.provider == "openai"
  assert info.thinking_level == "HIGH"
  assert info.default_temperature is None
  assert info.context_window == 1050000
  assert info.max_tokens == 128000
  # The declarative capabilities that every adapter reads instead of
  # deriving them from the model name.
  assert info.max_input_tokens == 922000
  assert info.effective_max_input_tokens() == 922000
  assert info.supports_sampling is False
  assert info.responses_reasoning_replay is True
  assert info.whole_toolset_discovery is True


@pytest.mark.parametrize("ref", ["gpt_6_astra", "openai/gpt-6-astra"])
def test_factory_applies_astra_policy(ref):
  with (
      patch(
          "multiverse.providers.model_factory.resolve_api_keys",
          return_value=["test-only"],
      ),
      patch("multiverse.providers.model_factory.OpenAIClient") as client,
  ):
    ModelFactory.get_llm(ref)
  kwargs = client.call_args.kwargs
  assert kwargs["model_name"] == "gpt-6-astra"
  assert kwargs["temperature"] is None
  assert kwargs["thinking_level"] == "HIGH"
  assert kwargs["max_tokens"] == 128000
  # The factory forwards the declared capability; the client does not infer
  # it from the model name.
  assert kwargs["responses_reasoning_replay"] is True


def test_factory_sends_the_declared_output_limit():
  with (
      patch(
          "multiverse.providers.model_factory.resolve_api_keys",
          return_value=["test-only"],
      ),
      patch("multiverse.providers.model_factory.OpenAIClient") as client,
  ):
    ModelFactory.get_llm("openai/gpt-5.6-sol")
  assert client.call_args.kwargs["max_tokens"] == 128000
  assert client.call_args.kwargs["responses_reasoning_replay"] is False


def test_native_requests_use_responses_high_without_sampling():
  with patch("multiverse.providers.openai_client.OpenAI") as sdk:
    sdk.return_value.responses.create.return_value = SimpleNamespace(
        output=[],
        output_text="ok",
        status="completed",
        usage=None,
        error=None,
        incomplete_details=None,
    )
    client = OpenAIClient(
        api_keys="test-only",
        model_name="gpt-6-astra",
        temperature=None,
        supports_thinking=True,
        thinking_level="HIGH",
        max_tokens=128000,
        responses_reasoning_replay=True,
    )
    client.invoke([HumanMessage("Hello")])
    request = sdk.return_value.responses.create.call_args.kwargs
    assert request["reasoning"] == {"effort": "high"}
    assert request["max_output_tokens"] == 128000
    assert "temperature" not in request
    assert request["store"] is False
    assert request["include"] == ["reasoning.encrypted_content"]
    sdk.return_value.chat.completions.create.assert_not_called()


def test_openhands_uses_explicit_offline_capabilities():
  config = make_openhands_reasoning_config("openai/gpt-6-astra")
  assert config["api_mode"] == "responses"
  assert config["reasoning_effort"] == "high"
  assert config["max_input_tokens"] == 922000
  assert config["max_output_tokens"] == 128000
  assert config["capability_overrides"]["supports_reasoning_effort"]
  assert not config["capability_overrides"]["supports_sampling_params"]
  assert not config["capability_overrides"]["supports_prompt_cache_retention"]
  # Every OpenAI model uses the Responses API, not only GPT-6.
  assert (
      make_openhands_reasoning_config("openai/gpt-5.6-sol")["api_mode"]
      == "responses"
  )


def test_openhands_native_condenser_keeps_high():
  # No-sampling OpenAI models: keep the effort pin and drop sampling values.
  for model in ("openai/gpt-6-astra", "openai/gpt-5.6-sol"):
    assert make_openhands_chat_reasoning_overrides(model) == {
        "reasoning_effort": "high",
        "allowed_openai_params": ["reasoning_effort"],
        "temperature": None,
        "top_p": None,
        "top_k": None,
    }


def test_hermes_action_and_compression_routing():
  config = build_hermes_config(
      model="openai/gpt-6-astra", mcp_url="http://localhost:9000/sse"
  )
  assert config["provider"] == "openai-api"
  assert config["model"]["api_mode"] == "codex_responses"
  assert config["model"]["context_length"] == 1050000
  assert config["auxiliary"]["compression"]["extra_body"] == {
      "reasoning": {"effort": "high"}
  }


def test_opencode_forces_reasoning_in_pinned_sdk():
  config = build_opencode_config(
      model="openai/gpt-6-astra", mcp_url="http://localhost:9000/sse"
  )
  options = config["provider"]["openai"]["models"]["gpt-6-astra"]["options"]
  assert options["forceReasoning"]
  assert options["reasoningEffort"] == "high"
  assert options["store"] is False
  assert options["include"] == ["reasoning.encrypted_content"]


@pytest.mark.parametrize("base_url", [None, "https://us.api.openai.com/v1/"])
def test_openclaw_keeps_the_selected_openai_endpoint(base_url):
  """GPT-6 uses the shared OpenAI gateway template; the provider-level base
  URL (e.g. a regional endpoint) is the only endpoint the gateway sees."""
  from multiverse.model_registry.harness_artifacts import build_model_policy

  commands = _build_config_set_commands(
      model="openai/gpt-6-astra",
      port=9000,
      token="not-persisted",
      turn_deadline_seconds=900,
      provider_environment={"OPENAI_BASE_URL": base_url} if base_url else {},
  )
  providers = [
      c for c in commands if c.startswith("config set models.providers.openai ")
  ]
  if base_url:
    (command,) = providers
    definition = json.loads(command.split(" ")[3])
    assert definition == {"baseUrl": base_url.rstrip("/"), "models": []}
  else:
    assert not providers
  assert "config set agents.defaults.contextTokens 922000" in commands
  entry = build_model_policy()["models"]["gpt-6-astra"]
  assert entry["gatewayTemplate"] == "gpt-5.2"
  assert entry["api"] == "openai-responses"
  assert entry["contextWindow"] == 1050000
  assert entry["maxTokens"] == 128000
  assert entry["reasoning"] is True
  # A hard-coded URL here would override the regional provider endpoint.
  assert "baseUrl" not in entry
