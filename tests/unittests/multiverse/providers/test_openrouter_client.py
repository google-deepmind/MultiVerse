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

"""Tests for multiverse.providers.openrouter_client."""

from unittest.mock import patch

from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.openrouter_client import OpenRouterClient


def test_openrouter_native_request_uses_selected_effort():
  with (
      patch("multiverse.providers.openrouter_client.OpenAI") as openai,
      patch(
          "multiverse.providers.openrouter_client.parse_chat_response",
          return_value=AIMessage(content="ok"),
      ),
  ):
    client = OpenRouterClient(
        api_keys=["test-key"],
        model_name="vendor/model-registration-test",
        supports_thinking=True,
        thinking_level="LOW",
    )
    client.invoke([HumanMessage(content="hi")])

  request = openai.return_value.chat.completions.create.call_args.kwargs
  assert request["extra_body"]["reasoning"] == {"effort": "low"}


def test_truncated_openrouter_body_is_transient_infrastructure():
  import json

  import pytest

  from multiverse.exceptions import ProviderInfrastructureError

  with patch("multiverse.providers.openrouter_client.OpenAI") as openai:
    openai.return_value.chat.completions.create.side_effect = (
        json.JSONDecodeError("Expecting value", "\n\n\n", 3)
    )
    client = OpenRouterClient(
        api_keys=["test-key"],
        model_name="vendor/model-registration-test",
        supports_thinking=True,
        thinking_level="LOW",
    )
    with pytest.raises(ProviderInfrastructureError) as raised:
      client.invoke([HumanMessage(content="hi")])

  assert raised.value.error_kind == "truncated_response"
  assert raised.value.disposition == "transient_infra"
