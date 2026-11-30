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

"""Anthropic request-shape regressions for model-generation capabilities."""

from unittest.mock import MagicMock
from unittest.mock import patch

from anthropic import BadRequestError
import httpx
import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.providers.anthropic_client import _DEFAULT_ANTHROPIC_BASE_URL
from multiverse.providers.anthropic_client import AnthropicClient
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage


def _thinking_request(
    model_name: str, *, thinking_level: str | None = "HIGH"
) -> dict:
  sdk = MagicMock()
  with patch(
      "multiverse.providers.anthropic_client.Anthropic", return_value=sdk
  ):
    client = AnthropicClient(
        api_keys=["test-key"],
        model_name=model_name,
        supports_thinking=True,
        thinking_level=thinking_level,
    )
  client._parse_anthropic_response = MagicMock(
      return_value=AIMessage(content="ok")
  )

  client.invoke([HumanMessage(content="hello")])

  return sdk.messages.create.call_args.kwargs


def _bad_request(body: dict) -> BadRequestError:
  request = httpx.Request("POST", f"{_DEFAULT_ANTHROPIC_BASE_URL}/v1/messages")
  response = httpx.Response(400, request=request)
  return BadRequestError(
      f"Error code: 400 - {body!r}", response=response, body=body
  )


def test_prompt_too_long_response_is_a_scoreable_context_window_failure():
  sdk = MagicMock()
  sdk.messages.create.side_effect = _bad_request({
      "type": "error",
      "error": {
          "type": "invalid_request_error",
          "message": "prompt is too long: 1392970 tokens > 1000000 maximum",
      },
      "request_id": "req_test",
  })
  with patch(
      "multiverse.providers.anthropic_client.Anthropic", return_value=sdk
  ):
    client = AnthropicClient(
        api_keys=["test-key"], model_name="claude-sonnet-5"
    )

  with pytest.raises(ScoreableModelError, match="context window") as raised:
    client.invoke([HumanMessage(content="hello")])

  assert raised.value.error_kind == "context_window"


@pytest.mark.parametrize(
    "body",
    (
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "request rejected by a safety policy",
            },
        },
        {
            "type": "error",
            "error": {
                "type": "invalid_request_error",
                "message": "prompt is too long according to a safety policy",
            },
        },
    ),
)
def test_other_anthropic_bad_requests_are_not_reclassified(body):
  sdk = MagicMock()
  original = _bad_request(body)
  sdk.messages.create.side_effect = original
  with patch(
      "multiverse.providers.anthropic_client.Anthropic", return_value=sdk
  ):
    client = AnthropicClient(
        api_keys=["test-key"], model_name="claude-sonnet-5"
    )

  with pytest.raises(BadRequestError) as raised:
    client.invoke([HumanMessage(content="hello")])

  assert raised.value is original


@pytest.mark.parametrize(
    "model_name",
    (
        "claude-sonnet-4-5-20250929",
        "claude-sonnet-4-5-20250929-1m",
        "claude-haiku-4-5-20251001",
    ),
)
def test_claude_4_5_uses_supported_manual_thinking(model_name):
  request = _thinking_request(model_name)

  assert request["thinking"] == {
      "type": "enabled",
      "budget_tokens": 48000,
  }
  assert "output_config" not in request
  assert "temperature" not in request


def test_claude_opus_4_5_combines_manual_thinking_with_supported_effort():
  request = _thinking_request("claude-opus-4-5-20251101")

  assert request["thinking"] == {
      "type": "enabled",
      "budget_tokens": 48000,
  }
  assert request["output_config"] == {"effort": "high"}


@pytest.mark.parametrize(
    "model_name",
    (
        "claude-opus-4-6",
        "claude-sonnet-4-6",
        "claude-sonnet-5",
        "claude-fable-5",
    ),
)
def test_claude_4_6_and_later_keep_adaptive_high_effort(model_name):
  request = _thinking_request(model_name)

  assert request["thinking"] == {
      "type": "adaptive",
      "display": "summarized",
  }
  assert request["output_config"] == {"effort": "high"}
  assert "temperature" not in request


def test_adaptive_thinking_without_a_declared_level_is_an_error():
  # The client has no default effort to send when no level is declared.
  with pytest.raises(ValueError, match="no thinking_level is declared"):
    _thinking_request("claude-sonnet-5", thinking_level=None)


def test_adaptive_anthropic_uses_the_selected_effort():
  request = _thinking_request("claude-sonnet-5", thinking_level="LOW")

  assert request["thinking"] == {
      "type": "adaptive",
      "display": "summarized",
  }
  assert request["output_config"] == {"effort": "low"}


@pytest.mark.parametrize(
    "model_name",
    (
        "claude-sonnet-4-50",
        "claude-haiku-4-5x",
        "claude-opus-4-500",
    ),
)
def test_claude_4_5_like_names_do_not_trigger_manual_thinking(model_name):
  request = _thinking_request(model_name)

  assert request["thinking"] == {
      "type": "adaptive",
      "display": "summarized",
  }
  assert request["output_config"] == {"effort": "high"}
