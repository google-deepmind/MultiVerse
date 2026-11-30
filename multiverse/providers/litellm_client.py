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

"""LiteLLM client wrapper.

Provides a unified interface to various LLM providers (OpenAI, Anthropic,
vLLM endpoints, ...) via the litellm library. Message/tool conversion and
response parsing live in chat_completions.py (shared with OpenRouter); this
client keeps only the transport and LiteLLM quirks.
"""

import copy
from typing import Any
from typing import Dict
from typing import List

from multiverse.providers.base import BaseLLMClient
from multiverse.providers.chat_completions import messages_to_chat_format
from multiverse.providers.chat_completions import parse_chat_response
from multiverse.providers.chat_completions import tools_to_openai_format
from multiverse.providers.key_rotation import RotatingKeyMixin
from multiverse.providers.litellm_runtime import enforce_litellm_request_policy
from multiverse.providers.litellm_runtime import litellm
from multiverse.providers.messages import AIMessage
from multiverse.providers.responses_bridge import ResponsesBridge
from multiverse.providers.timeout import get_client_timeout
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_LITELLM
from multiverse.utils.deadline import current_request_timeout

# NOTE: litellm needs the chat-completions content shape ({"type": "text"});
# the Responses-API shape ({"type": "input_text"}) is rejected here. The
# shared messages_to_chat_format emits the correct one.


class LiteLLMClient(RotatingKeyMixin, BaseLLMClient):
  """Client for interacting with models via LiteLLM."""

  requires_terminal_outcome = True

  def __init__(
      self,
      api_keys,
      model_name: str,
      temperature: float | None = 1.0,
      supports_thinking: bool = False,
      api_base: str | None = None,
      max_tokens: int | None = None,
      allowed_openai_params: List[str] | None = None,
      replay_reasoning: bool = False,
      logical_provider: str | None = None,
      model_info: Any | None = None,
      credential_pool_id: str | None = None,
      responses_api: bool = False,
  ):
    """Initialize the LiteLLM client.

    Args:
        api_keys: One or more API keys for the provider. A single key (or
            single-element list) disables rotation; multiple keys enable
            rotation on rate-limit / invalid-key errors.
        model_name: Name of the model to use (e.g., "gpt-4", "claude-3-opus")
        temperature: Registry temperature, or None to send no sampling.
        supports_thinking: Whether the model supports reasoning/thinking blocks
        api_base: Explicit OpenAI-compatible endpoint for this model.
        max_tokens: Optional output-token limit from the model definition.
        allowed_openai_params: Optional parameters LiteLLM may forward through
            an OpenAI-compatible transport.
        replay_reasoning: Whether captured assistant reasoning is replayed on
            later tool-loop requests for a compatible endpoint.
        logical_provider: Trusted MultiVerse provider identity used for
            capacity accounting when the wire adapter prefix differs (for
            example, vLLM uses LiteLLM's ``openai/`` adapter).
        model_info: The selected model record. This preserves alias-specific
            request policy when multiple registrations share one wire id.
        credential_pool_id: Optional capacity identity when the SDK needs a
            placeholder key for a keyless local endpoint. Real key pools use
            their fingerprint derived from ``api_keys``.
        responses_api: Send requests through the OpenAI Responses API (see
            responses_bridge) instead of chat completions.
    """
    self.model_name = model_name
    self.temperature = temperature
    self.supports_thinking = supports_thinking
    responses_api = responses_api and model_name.startswith("openai/")
    if responses_api and api_base is None:
      from multiverse.providers.model_factory import _resolve_native_openai_base

      api_base = _resolve_native_openai_base(None)
    self.api_base = api_base
    self.max_tokens = max_tokens
    self.allowed_openai_params = list(allowed_openai_params or [])
    self.replay_reasoning = replay_reasoning
    self.logical_provider = logical_provider
    # ModelInfo is frozen only at the top level; nested JSON fields remain
    # mutable. Keep an owned snapshot so later caller/provider mutations cannot
    # change this client's request policy.
    self.model_info = copy.deepcopy(model_info)
    self.tools = None
    self._responses_bridge = ResponsesBridge() if responses_api else None
    self._init_rotation(api_keys)
    if credential_pool_id is not None:
      self.credential_pool_id = credential_pool_id
    self._rebuild_client(self._current_key or "")

  def _rebuild_client(self, api_key: str) -> None:
    # LiteLLM has no persistent SDK client object; the key is passed per
    # request via `params["api_key"]`, so rotation just updates the field.
    self.api_key = api_key

  def bind_tools(self, tools: List[Dict[str, Any]]) -> "LiteLLMClient":
    """Bind tools/functions to the LLM for function calling."""
    # Treat caller-owned schemas as immutable. Provider adapters are allowed to
    # normalize their request payload, and LiteLLM's hosted-vLLM adapter does so
    # in place. Keeping an independent bound copy prevents that normalization
    # from changing SchemaProcessor output used elsewhere in the task.
    self.tools = copy.deepcopy(tools_to_openai_format(tools))
    return self

  def invoke(self, messages: List[Any]) -> AIMessage:
    """Invoke the model with messages via LiteLLM.

    Args:
        messages: List of message objects

    Returns:
        AIMessage with the model's response
    """
    chat_messages = messages_to_chat_format(
        messages,
        replay_reasoning=self.replay_reasoning,
        responses_output=self._responses_bridge is not None,
    )

    api_key, failed_key = self._snapshot_client_and_key("api_key")
    params = {
        "model": self.model_name,
        "messages": chat_messages,
        "api_key": api_key,
        "timeout": current_request_timeout(
            get_client_timeout(LLM_REQUEST_TIMEOUT_LITELLM)
        ),
    }
    if self.api_base:
      params["api_base"] = self.api_base
    if self.max_tokens is not None:
      params["max_tokens"] = self.max_tokens
    if self.allowed_openai_params:
      params["allowed_openai_params"] = list(self.allowed_openai_params)
    # Use the selected model's declared reasoning level (HIGH by default):
    # Claude gets native adaptive thinking + output_config; OpenRouter gets
    # effort + quantization-pinned routing; everything else reasoning_effort.
    # Temperature is the registry's (None: a no-sampling model or an Anthropic
    # thinking request); never inferred from the model name.
    from multiverse.utils.model_utils import registry_request_temperature

    temperature = registry_request_temperature(
        self.model_name, self.model_info, self.temperature
    )
    if temperature is not None:
      params["temperature"] = temperature
    if self.supports_thinking:
      # Local import: model_utils transitively imports this module.
      from multiverse.providers.litellm_gemini_contract import install_litellm_gemini_contract
      from multiverse.utils.model_utils import make_litellm_reasoning_kwargs

      params.update(
          make_litellm_reasoning_kwargs(
              self.model_name, model_info=self.model_info
          )
      )
      install_litellm_gemini_contract(self.model_name, self.model_info)

    if self.tools:
      # Give every request its own copy as well. Some LiteLLM provider
      # transforms mutate nested schema dictionaries in place; without this,
      # the first invocation changes the tools advertised on later turns.
      params["tools"] = copy.deepcopy(self.tools)
      params["tool_choice"] = "auto"

    # LiteLLM captures these environment-controlled globals at import. Reset
    # them immediately before every request so an inherited value or unrelated
    # caller cannot inject placeholder messages or silently discard fields.
    enforce_litellm_request_policy()
    try:
      if self._responses_bridge is not None:
        raw_response, wire_model = self._responses_bridge.send(**params)
      else:
        response = litellm.completion(**params)
    except Exception as exc:
      self._handle_key_failure(exc, failed_key)
      raise
    if self._responses_bridge is not None:
      # Terminal outcomes and malformed arguments are model results, not key
      # failures, so convert outside the rotation handler.
      response = self._responses_bridge.to_chat_response(
          raw_response, wire_model
      )
    # ``model_name`` begins with LiteLLM's wire adapter, which is not always
    # the provider MultiVerse is evaluating.  In particular, hosted vLLM uses
    # the ``openai/`` adapter. Prefer the trusted routing identity supplied by
    # model_factory; fall back to the prefix only when a client is constructed
    # directly, without that identity.
    provider = self.logical_provider or (
        self.model_name.split("/", 1)[0]
        if "/" in self.model_name
        else "litellm"
    )
    parsed = parse_chat_response(response, provider=provider)
    if self._responses_bridge is not None:
      # The turn owns its raw provider output; the bridge replays it verbatim.
      parsed.responses_output = response._hidden_params[
          "multiverse_responses_output"
      ]
    return parsed
