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

"""
OpenRouter client wrapper using OpenAI SDK.

This module provides an interface to OpenRouter's API using the OpenAI SDK
with a custom base URL pointing to OpenRouter's endpoint. Message/tool
conversion and response parsing live in chat_completions.py (shared with
LiteLLM); this client keeps only the transport and OpenRouter quirks.
"""

import copy
import json
from typing import Any
from typing import Dict
from typing import List

from openai import BadRequestError
from openai import OpenAI

from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.model_registry.model_config import selected_thinking_effort
from multiverse.providers.base import BaseLLMClient
from multiverse.providers.chat_completions import messages_to_chat_format
from multiverse.providers.chat_completions import parse_chat_response
from multiverse.providers.chat_completions import tools_to_openai_format
from multiverse.providers.key_rotation import RotatingKeyMixin
from multiverse.providers.messages import AIMessage
from multiverse.providers.timeout import get_client_timeout
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_OPENROUTER
from multiverse.utils.deadline import current_request_timeout

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_CONTEXT_WINDOW_MESSAGE_PREFIX = "this endpoint's maximum context length is "


def _is_context_window_error(exc: BaseException) -> bool:
  if not isinstance(exc, BadRequestError) or exc.status_code != 400:
    return False
  body = exc.body
  if not isinstance(body, dict):
    return False
  message = body.get("message")
  return isinstance(message, str) and message.lower().startswith(
      _CONTEXT_WINDOW_MESSAGE_PREFIX
  )


class OpenRouterClient(RotatingKeyMixin, BaseLLMClient):
  """Client for interacting with models via OpenRouter."""

  requires_terminal_outcome = True

  def __init__(
      self,
      api_keys,
      model_name: str,
      temperature: float = 1.0,
      supports_thinking: bool = False,
      thinking_level: str | None = None,
      model_info: Any | None = None,
  ):
    """
    Initialize the OpenRouter client.

    Args:
        api_keys: One or more OpenRouter API keys. A single key (or
            single-element list) disables rotation; multiple keys enable
            rotation on rate-limit / invalid-key errors.
        model_name: Name of the model to use (e.g., "google/gemini-2.0-flash-001")
        temperature: Temperature for generation (0.0 to 2.0)
        supports_thinking: Whether to preserve thinking blocks
        thinking_level: Selected OpenRouter reasoning effort. Defaults to high.
        model_info: Selected registration, including variant routing pins.
    """
    self._timeout = get_client_timeout(LLM_REQUEST_TIMEOUT_OPENROUTER)
    self._init_rotation(api_keys)
    self._rebuild_client(self._current_key or "")
    self.model_name = model_name
    self.temperature = temperature
    self.supports_thinking = supports_thinking
    self.thinking_level = thinking_level
    self.model_info = copy.deepcopy(model_info)
    self.tools = None

  def _rebuild_client(self, api_key: str) -> None:
    self.client = OpenAI(
        api_key=api_key,
        base_url=OPENROUTER_BASE_URL,
        timeout=get_client_timeout(LLM_REQUEST_TIMEOUT_OPENROUTER),
        # invoke_with_retry owns the retry loop outside provider_capacity.
        # The OpenAI SDK otherwise retries twice inside one lease, hiding
        # overload responses and sleeping while a shared slot stays occupied.
        max_retries=0,
    )

  def bind_tools(self, tools: List[Dict[str, Any]]) -> "OpenRouterClient":
    """Bind tools/functions to the LLM for function calling."""
    self.tools = tools_to_openai_format(tools)
    return self

  def invoke(self, messages: List[Any]) -> AIMessage:
    """
    Invoke the model via OpenRouter.

    Args:
        messages: List of message objects

    Returns:
        AIMessage with the model's response
    """
    chat_messages = messages_to_chat_format(
        messages,
        # Reasoning models get their prior trace replayed (see
        # messages_to_chat_format docstring). supports_thinking is exactly
        # the reasoning-model flag, so non-reasoning OpenRouter models get
        # the wire format without replayed reasoning.
        replay_reasoning=self.supports_thinking,
    )
    if not chat_messages:
      raise ValueError("No messages to send to the model after conversion.")

    request_params = {
        "model": self.model_name,
        "messages": chat_messages,
        "timeout": current_request_timeout(self._timeout),
    }
    # None is a no-sampling model: send no temperature rather than null.
    if self.temperature is not None:
      request_params["temperature"] = self.temperature
    if self.tools:
      request_params["tools"] = self.tools
      request_params["tool_choice"] = "auto"
    # OpenRouter exposes reasoning via the `reasoning` extra-body parameter
    # with effort levels: minimal, low, medium, high.
    extra_body = {}
    if self.supports_thinking:
      extra_body["reasoning"] = {
          "effort": selected_thinking_effort(self.thinking_level)
      }
      # Native usage accounting: makes the response carry
      # completion_tokens_details.reasoning_tokens (the ACTUAL
      # provider-counted reasoning tokens, not a text approximation).
      extra_body["usage"] = {"include": True}
    # Pin serving hosts to the model's least-quantized tier so behavior
    # (and reasoning volume) is comparable across calls/harnesses.
    # Local import: model_utils transitively imports this module.
    from multiverse.utils.model_utils import make_openrouter_provider_routing

    routing = make_openrouter_provider_routing(
        self.model_name, model_info=getattr(self, "model_info", None)
    )
    if routing:
      extra_body["provider"] = routing
    if extra_body:
      request_params["extra_body"] = extra_body

    sdk_client, failed_key = self._snapshot_client_and_key()
    try:
      response = sdk_client.chat.completions.create(**request_params)
    except Exception as exc:
      if isinstance(exc, json.JSONDecodeError):
        # OpenRouter streams whitespace keep-alives while the upstream works;
        # if the upstream drops the request the body ends with no JSON at all.
        # Nothing was generated, so retry instead of failing the sample.
        raise ProviderInfrastructureError(
            provider="openrouter",
            error_kind="truncated_response",
            detail="OpenRouter returned a body with no JSON response",
            disposition="transient_infra",
        ) from exc
      if _is_context_window_error(exc):
        raise ScoreableModelError(
            error_kind="context_window",
            detail=(
                "OpenRouter rejected the request because it exceeded the"
                " model context window"
            ),
        ) from exc
      self._handle_key_failure(exc, failed_key)
      raise
    parsed = parse_chat_response(response, provider="openrouter")
    # Which serving host answered — OpenRouter's `provider` response field.
    # This diagnostic provenance helps identify provider-specific response
    # failures. It is excluded from verifier input: the verifiers' trace is
    # built from content and tool calls, not served_by, usage_metadata, or
    # summary.
    served_by = getattr(response, "provider", None)
    if served_by:
      parsed.served_by = served_by
    return parsed
