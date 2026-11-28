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

"""LiteLLMClient request-parameter and thinking-policy tests."""

import copy
import unittest
from unittest.mock import ANY
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.providers.litellm_client import LiteLLMClient
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage


def _invoke_and_capture(client):
  with (
      patch(
          "multiverse.providers.litellm_client.litellm.completion"
      ) as mock_completion,
      patch(
          "multiverse.providers.litellm_client.parse_chat_response",
          return_value=MagicMock(),
      ),
  ):
    client.invoke([HumanMessage(content="hi")])
    return mock_completion.call_args.kwargs


class TestLiteLLMClientThinkingPolicy(unittest.TestCase):

  def test_terminal_diagnostic_names_underlying_provider(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="anthropic/claude-fable-5",
    )
    parsed = AIMessage(
        content="",
        terminal_outcome={"source": "openai_chat", "status": "failed"},
    )
    with (
        patch(
            "multiverse.providers.litellm_client.litellm.completion",
            return_value=MagicMock(),
        ),
        patch(
            "multiverse.providers.litellm_client.parse_chat_response",
            return_value=parsed,
        ) as mock_parse,
    ):
      client.invoke([HumanMessage(content="hi")])

    mock_parse.assert_called_once_with(ANY, provider="anthropic")

  def test_terminal_diagnostic_prefers_trusted_logical_provider(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="openai/qwen3.6-35b-a3b",
        logical_provider="vllm",
    )
    parsed = AIMessage(
        content="",
        terminal_outcome={"source": "openai_chat", "status": "failed"},
    )
    with (
        patch(
            "multiverse.providers.litellm_client.litellm.completion",
            return_value=MagicMock(),
        ),
        patch(
            "multiverse.providers.litellm_client.parse_chat_response",
            return_value=parsed,
        ) as mock_parse,
    ):
      client.invoke([HumanMessage(content="hi")])

    mock_parse.assert_called_once_with(ANY, provider="vllm")

  def test_thinking_model_gets_reasoning_kwargs_and_no_temperature(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="openai/gpt-5.4",
        temperature=0.0,
        supports_thinking=True,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(params.get("reasoning_effort"), "high")
    # Thinking models must not get a sampling temperature (API default 1.0
    # applies; explicit non-default values are rejected by several
    # providers) — mirrors anthropic_client.
    self.assertNotIn("temperature", params)

  def test_thinking_claude_gets_native_adaptive_params(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="anthropic/claude-fable-5",
        supports_thinking=True,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(
        params.get("thinking"),
        {"type": "adaptive", "display": "summarized"},
    )
    self.assertEqual(params.get("output_config"), {"effort": "high"})
    self.assertNotIn("temperature", params)

  def test_thinking_openrouter_gets_effort_and_quantization_routing(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="openrouter/z-ai/glm-5.2",
        supports_thinking=True,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(params.get("reasoning_effort"), "high")
    self.assertEqual(
        params.get("extra_body"),
        # Every OpenRouter routing block includes the configured provider
        # exclusions, including model-specific routes.
        {
            "provider": {
                "only": ["z-ai"],
                "ignore": ["DekaLLM"],
            }
        },
    )

  def test_non_thinking_model_keeps_configured_temperature(self):
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="gpt-4",
        temperature=0.3,
        supports_thinking=False,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(params.get("temperature"), 0.3)
    self.assertNotIn("reasoning_effort", params)

  def test_model_name_never_decides_temperature(self):
    # There is no o1/o- name heuristic; an unregistered id keeps the
    # temperature it is configured with.
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="o1-preview",
        supports_thinking=False,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(params["temperature"], 1.0)

  def test_sampling_thinking_model_gets_registry_temperature(self):
    # Thinking does not drop temperature for the sampling OpenRouter/Gemini
    # models whose registry declares it.
    from multiverse.model_registry.model_config import get_model_configuration

    info = get_model_configuration("kimi_k3")
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="openrouter/moonshotai/kimi-k3",
        supports_thinking=True,
        model_info=info,
    )
    params = _invoke_and_capture(client)
    self.assertEqual(params["temperature"], info.default_temperature)
    self.assertEqual(params["reasoning_effort"], "high")

  def test_anthropic_thinking_request_sends_no_sampling(self):
    # Claude Sonnet 4.6 supports sampling, but not with thinking enabled.
    from multiverse.model_registry.model_config import get_model_configuration

    info = get_model_configuration("claude_sonnet_4_6")
    self.assertTrue(info.supports_sampling)
    client = LiteLLMClient(
        api_keys=["k"],
        model_name="anthropic/claude-sonnet-4-6",
        temperature=1.0,
        supports_thinking=True,
        model_info=info,
    )
    params = _invoke_and_capture(client)
    self.assertNotIn("temperature", params)
    self.assertEqual(params["thinking"]["type"], "adaptive")

  def test_hosted_endpoint_and_token_limit_are_explicit_request_params(self):
    client = LiteLLMClient(
        api_keys=["scoped-key"],
        model_name="openai/qwen3.6-35b-a3b",
        temperature=0.0,
        api_base="http://127.0.0.1:8777/v1",
        max_tokens=16000,
        allowed_openai_params=["reasoning_effort"],
    )

    params = _invoke_and_capture(client)

    self.assertEqual(params["api_key"], "scoped-key")
    self.assertEqual(params["api_base"], "http://127.0.0.1:8777/v1")
    self.assertEqual(params["max_tokens"], 16000)
    self.assertEqual(params["allowed_openai_params"], ["reasoning_effort"])

  def test_vllm_reasoning_replay_is_explicit_and_wire_correct(self):
    client = LiteLLMClient(
        api_keys=["scoped-key"],
        model_name="openai/qwen3.6-35b-a3b",
        supports_thinking=True,
        replay_reasoning=True,
    )
    prior = AIMessage(
        content="",
        tool_calls=[{"id": "call-1", "name": "lookup", "args": {}}],
        summary=[{"type": "summary_text", "text": "look up the record"}],
    )

    with (
        patch(
            "multiverse.providers.litellm_client.litellm.completion"
        ) as completion,
        patch(
            "multiverse.providers.litellm_client.parse_chat_response",
            return_value=MagicMock(),
        ),
    ):
      client.invoke([prior])

    assistant = completion.call_args.kwargs["messages"][0]
    self.assertEqual(assistant["reasoning"], "look up the record")

  def test_provider_cannot_mutate_bound_or_caller_owned_tool_schema(self):
    tool = {
        "name": "export_file",
        "description": "Export one file.",
        "parameters": {
            "type": "object",
            "properties": {"file_id": {"type": "string"}},
            "required": ["file_id"],
            "additionalProperties": False,
        },
    }
    client = LiteLLMClient(
        api_keys=["scoped-key"],
        model_name="openai/qwen3.6-35b-a3b",
    ).bind_tools([tool])

    observed_schemas = []

    def mutate_request_schema(**params):
      observed_schemas.append(copy.deepcopy(params["tools"]))
      del params["tools"][0]["function"]["parameters"]["additionalProperties"]
      return MagicMock()

    with (
        patch(
            "multiverse.providers.litellm_client.litellm.completion",
            side_effect=mutate_request_schema,
        ),
        patch(
            "multiverse.providers.litellm_client.parse_chat_response",
            return_value=MagicMock(),
        ),
    ):
      client.invoke([HumanMessage(content="export")])
      client.invoke([HumanMessage(content="export again")])

    self.assertEqual(len(observed_schemas), 2)
    for schema in observed_schemas:
      self.assertFalse(
          schema[0]["function"]["parameters"]["additionalProperties"]
      )
    self.assertFalse(tool["parameters"]["additionalProperties"])
    self.assertFalse(
        client.tools[0]["function"]["parameters"]["additionalProperties"]
    )


if __name__ == "__main__":
  unittest.main()
