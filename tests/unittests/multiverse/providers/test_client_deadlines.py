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

"""Tests that model client requests use the remaining time budget."""

from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.providers.anthropic_client import AnthropicClient
from multiverse.providers.litellm_client import LiteLLMClient
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.openai_client import OpenAIClient
from multiverse.providers.openrouter_client import OpenRouterClient
from multiverse.utils.deadline import deadline_after
from multiverse.utils.deadline import scoped_deadline


def _assert_capped(timeout):
  assert 0 < timeout <= 0.2


def test_openai_request_uses_remaining_owner_budget():
  sdk = MagicMock()
  with patch("multiverse.providers.openai_client.OpenAI", return_value=sdk):
    client = OpenAIClient(api_keys=["key"], model_name="gpt-test")
  client._parse_openai_response = MagicMock(
      return_value=AIMessage(content="ok")
  )

  with scoped_deadline(deadline_after(0.2)):
    client.invoke([HumanMessage(content="hello")])

  _assert_capped(sdk.responses.create.call_args.kwargs["timeout"])


def test_anthropic_request_uses_remaining_owner_budget():
  sdk = MagicMock()
  with patch(
      "multiverse.providers.anthropic_client.Anthropic", return_value=sdk
  ):
    client = AnthropicClient(api_keys=["key"], model_name="claude-test")
  client._parse_anthropic_response = MagicMock(
      return_value=AIMessage(content="ok")
  )

  with scoped_deadline(deadline_after(0.2)):
    client.invoke([HumanMessage(content="hello")])

  _assert_capped(sdk.messages.create.call_args.kwargs["timeout"])


def test_openrouter_request_uses_remaining_owner_budget():
  sdk = MagicMock()
  with patch("multiverse.providers.openrouter_client.OpenAI", return_value=sdk):
    client = OpenRouterClient(api_keys=["key"], model_name="vendor/model")
  with patch(
      "multiverse.providers.openrouter_client.parse_chat_response",
      return_value=AIMessage(content="ok"),
  ):
    with scoped_deadline(deadline_after(0.2)):
      client.invoke([HumanMessage(content="hello")])

  _assert_capped(sdk.chat.completions.create.call_args.kwargs["timeout"])


def test_litellm_request_uses_remaining_owner_budget():
  client = LiteLLMClient(api_keys=["key"], model_name="openai/gpt-test")
  with (
      patch(
          "multiverse.providers.litellm_client.litellm.completion"
      ) as completion,
      patch(
          "multiverse.providers.litellm_client.parse_chat_response",
          return_value=AIMessage(content="ok"),
      ),
      scoped_deadline(deadline_after(0.2)),
  ):
    client.invoke([HumanMessage(content="hello")])

  _assert_capped(completion.call_args.kwargs["timeout"])
