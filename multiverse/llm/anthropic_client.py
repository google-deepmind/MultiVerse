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
Anthropic client wrapper using native anthropic SDK.

This module provides a direct interface to Anthropic's Claude models without
the overhead of langchain abstractions.
"""

import json
import os
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from anthropic import Anthropic
from anthropic import BadRequestError

from multiverse.exceptions import ScoreableModelError
from multiverse.llm.base import BaseLLMClient
from multiverse.llm.key_rotation import RotatingKeyMixin
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import is_message_type as _is_message_type
from multiverse.llm.terminal_outcome import terminal_outcome
from multiverse.llm.timeout import get_client_timeout
from multiverse.llm.timeout import LLM_REQUEST_TIMEOUT_ANTHROPIC
from multiverse.models.model_config import CLAUDE_MANUAL_THINKING_BUDGET_TOKENS
from multiverse.models.model_config import CLAUDE_MANUAL_THINKING_PREFIXES
from multiverse.models.model_config import selected_thinking_effort
from multiverse.utils.deadline import current_request_timeout

_DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"


def _matches_model_family(model_name: str, family: str) -> bool:
  return model_name == family or model_name.startswith(family + "-")


def _normalize_anthropic_base_url(value: Optional[str]) -> str:
  """Return one explicit SDK base for absent, blank, and slash variants."""
  if value is None or not value.strip():
    return _DEFAULT_ANTHROPIC_BASE_URL
  return value.strip().rstrip("/")


def _usage_token_count(value: object) -> int:
  """Return one SDK usage counter without trusting dynamic response fields."""
  if isinstance(value, bool) or not isinstance(value, int) or value < 0:
    return 0
  return value


class AnthropicClient(RotatingKeyMixin, BaseLLMClient):
  """Client for interacting with Anthropic Claude models."""

  requires_terminal_outcome = True

  def __init__(
      self,
      api_keys,
      model_name: str,
      temperature: float = 1.0,
      supports_thinking: bool = False,
      betas: list = [],
      base_url: Optional[str] = None,
      thinking_level: Optional[str] = None,
      thinking_contract: Optional[str] = None,
      thinking_budget_tokens: Optional[int] = None,
      thinking_effort_with_manual_budget: bool = False,
      max_tokens: Optional[int] = None,
  ):
    """
    Initialize the Anthropic client.

    Args:
        api_keys: One or more Anthropic API keys. A single key (or
            single-element list) disables rotation; multiple keys enable
            rotation on rate-limit / invalid-key errors.
        model_name: Name of the Claude model to use
        temperature: Temperature for generation (0.0 to 1.0)
        supports_thinking: Whether to preserve thinking blocks (Anthropic Extended Thinking feature)
        base_url: Frozen Anthropic endpoint. When omitted, capture the current
            ANTHROPIC_BASE_URL once, falling back to the official SDK default.
        thinking_level: Selected effort from the model registration. A
            request that sends an effort requires it; there is no default
            level.
        thinking_contract: "manual_budget" or "adaptive", declared on the
            model's ModelRegistration. When omitted, the request shape falls
            back to the prefix families below, which cover Claude ids that
            have no registration.
        thinking_budget_tokens: Manual extended-thinking budget, required by
            the "manual_budget" contract.
        thinking_effort_with_manual_budget: Whether this model accepts
            output_config.effort alongside a manual budget (Opus 4.5).
        max_tokens: Output ceiling for the request.
    """
    self._timeout = get_client_timeout(LLM_REQUEST_TIMEOUT_ANTHROPIC)
    environment_base_url = os.environ.get("ANTHROPIC_BASE_URL")
    self._base_url = _normalize_anthropic_base_url(
        base_url if base_url is not None else environment_base_url
    )
    self._init_rotation(api_keys)
    self._rebuild_client(self._current_key or "")
    self.model_name = model_name
    self.temperature = temperature
    self.supports_thinking = supports_thinking
    self.tools = None
    self.betas = betas
    self.thinking_level = thinking_level
    self.thinking_contract = thinking_contract
    self.thinking_budget_tokens = thinking_budget_tokens
    self.thinking_effort_with_manual_budget = thinking_effort_with_manual_budget
    self.max_tokens = max_tokens

  def _rebuild_client(self, api_key: str) -> None:
    self.client = Anthropic(
        api_key=api_key,
        base_url=self._base_url,
        timeout=self._timeout,
    )

  def bind_tools(self, tools: List[Dict[str, Any]]) -> "AnthropicClient":
    """
    Bind tools/functions to the LLM for function calling.

    Args:
        tools: List of tool/function schemas in JSON format

    Returns:
        Self with tools bound
    """
    # Convert tools to Anthropic format
    self.tools = self._convert_tools_to_anthropic_format(tools)
    return self

  def _convert_tools_to_anthropic_format(
      self, tools: List[Dict[str, Any]]
  ) -> List[Dict[str, Any]]:
    """
    Convert tool schemas to Anthropic tool definition format.

    Args:
        tools: List of tool schemas

    Returns:
        List of Anthropic tool definitions
    """
    anthropic_tools = []

    for tool in tools:
      # Anthropic tool format is a simple dict with name, description, and input_schema
      anthropic_tool = {
          "name": tool.get("name"),
          "description": tool.get("description", ""),
          "input_schema": tool.get(
              "parameters", {}
          ),  # parameters is expected to be valid JSON Schema
      }
      anthropic_tools.append(anthropic_tool)

    return anthropic_tools

  def _messages_to_anthropic_format(
      self, messages: List[Any]
  ) -> tuple[Optional[str], List[Dict[str, Any]]]:
    """
    Convert custom or langchain messages to Anthropic format.

    This method accepts both the custom message classes and langchain
    message classes.

    Args:
        messages: List of message objects (custom or langchain)

    Returns:
        Tuple of (system_message, chat_messages)
    """
    system_message: Optional[str] = None
    chat_messages: List[Dict[str, Any]] = []

    for msg in messages:
      content = getattr(msg, "content", "")

      if _is_message_type(msg, "system"):
        # Anthropic handles system messages separately
        if system_message is not None:
          # CRITICAL: Raise error or concatenate if multiple system messages exist
          # The Anthropic API only accepts one 'system' prompt
          system_message = (
              f"{system_message}\n{content}"
              if isinstance(content, str)
              else str(content)
          )
        else:
          system_message = content if isinstance(content, str) else str(content)

      elif _is_message_type(msg, "human"):
        # Text only: `additional_data` is carried through verbatim and never
        # probed or downloaded.
        user_content = [{
            "type": "text",
            "text": content if isinstance(content, str) else str(content),
        }]

        chat_messages.append({
            "role": "user",
            "content": (
                user_content  # Content can be a string, or a list of content blocks
            ),
        })

      elif _is_message_type(msg, "ai"):
        message_content = []

        # 1. Add text content
        if isinstance(content, str):
          if content:  # Only add non-empty content
            message_content.append({"type": "text", "text": content})
        elif isinstance(content, list):
          for item in content:
            if isinstance(item, dict):
              item_type = item.get("type")

              if item_type == "text":
                text = item.get("text", "")
                if text:
                  message_content.append({"type": "text", "text": text})
              elif item_type in ["thinking", "redacted_thinking"]:
                # Preserve thinking blocks if supported
                if self.supports_thinking:
                  message_content.append(item)
              elif item_type == "tool_use":
                # Skip tool_use blocks from content - they will be added from tool_calls attribute
                continue
              else:
                # For other structured content (e.g., images), append it directly
                message_content.append(item)
            else:
              # Fallback for non-dict items in list
              message_content.append({"type": "text", "text": str(item)})

        # 2. Add tool calls
        tool_calls = getattr(msg, "tool_calls", None)
        if tool_calls:
          for tool_call in tool_calls:
            message_content.append({
                "type": "tool_use",
                "id": tool_call.get(
                    "id", f"call_{len(message_content)}"
                ),  # Must have an ID
                "name": tool_call.get("name"),
                "input": tool_call.get("args", {}),
            })

        if message_content:
          chat_messages.append(
              {"role": "assistant", "content": message_content}
          )

      elif _is_message_type(msg, "tool"):
        # Tool response (ToolMessage should contain tool_call_id from the preceding AI message)
        tool_call_id = getattr(msg, "tool_call_id", None)

        # CRITICAL CHECK: Anthropic requires a non-empty tool_use_id
        if not tool_call_id:
          raise ValueError(
              "ToolMessage must contain a valid 'tool_call_id' for Anthropic"
              " API tool results."
          )

        # Anthropic expects the content of the tool result to be structured content (often JSON/dict)
        if isinstance(content, dict):
          tool_content = json.dumps(content)
        elif isinstance(content, (str, list)):
          tool_content = content
        else:
          tool_content = str(content)

        chat_messages.append({
            "role": "user",
            "content": [{
                "type": "tool_result",
                "tool_use_id": tool_call_id,
                "content": tool_content,
            }],
        })

    return system_message, chat_messages

  def _parse_anthropic_response(self, response: Any) -> AIMessage:
    """
    Parse Anthropic response into custom AIMessage format.

    Args:
        response: Anthropic response object

    Returns:
        AIMessage with content and tool calls
    """
    tool_calls = []
    raw_content = []

    # Extract content and tool calls from response
    for content_block in response.content:
      if content_block.type == "text":
        raw_content.append({"type": "text", "text": content_block.text})
      elif content_block.type == "thinking":
        # Handle thinking blocks if supported
        if self.supports_thinking:
          raw_content.append({
              "type": "thinking",
              "thinking": content_block.thinking,
              "signature": (
                  content_block.signature
                  if hasattr(content_block, "signature")
                  else ""
              ),
          })
      elif content_block.type == "tool_use":
        tool_call = {
            "id": content_block.id,
            "name": content_block.name,
            "args": content_block.input,
        }
        tool_calls.append(tool_call)
        raw_content.append({
            "type": "tool_use",
            "id": content_block.id,
            "name": content_block.name,
            "input": content_block.input,
        })

    # Attach token usage for reporting and cost accounting.
    # (same contract as gemini_client; without it the budget adds 0/step).
    usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "uncached_input_tokens": 0,
        "cache_read_tokens": 0,
        "cache_write_tokens": 0,
    }
    u = getattr(response, "usage", None)
    if u is not None:
      uncached_it = _usage_token_count(getattr(u, "input_tokens", 0))
      cache_read = _usage_token_count(getattr(u, "cache_read_input_tokens", 0))
      cache_write = _usage_token_count(
          getattr(u, "cache_creation_input_tokens", 0)
      )
      it = uncached_it + cache_read + cache_write
      ot = _usage_token_count(getattr(u, "output_tokens", 0))
      usage = {
          "input_tokens": it,
          "output_tokens": ot,
          "total_tokens": it + ot,
          "uncached_input_tokens": uncached_it,
          "cache_read_tokens": cache_read,
          "cache_write_tokens": cache_write,
      }
    return AIMessage(
        content=raw_content,
        tool_calls=tool_calls,
        usage_metadata=usage,
        # Source-owned enum, enforced centrally by invoke_with_retry before
        # this message can enter scoring. The body itself has no authority.
        stop_reason=getattr(response, "stop_reason", None),
        terminal_outcome=terminal_outcome(
            source="anthropic",
            status=getattr(response, "stop_reason", None),
            provider="anthropic",
        ),
    )

  def invoke(self, messages: List[Any]) -> AIMessage:
    """
    Invoke the Anthropic model with messages.

    Args:
        messages: List of message objects

    Returns:
        AIMessage with the model's response
    """
    # Convert messages to Anthropic format
    system_message, chat_messages = self._messages_to_anthropic_format(messages)

    if not chat_messages:
      raise ValueError("No messages to send to the model after conversion.")

    # Cache the conversation history by putting an ephemeral breakpoint on the
    # last message. The breakpoint moves to the end each turn, but Anthropic
    # auto-checks ~20 blocks before it for hits, so the growing transcript
    # prefix (which only grows by a couple of blocks per agent turn) keeps
    # hitting the cache written on the previous turn.
    last_message = chat_messages[-1]
    last_content = last_message["content"]
    if isinstance(last_content, str):
      last_content = [{"type": "text", "text": last_content}]
      last_message["content"] = last_content
    if last_content:
      last_content[-1] = {
          **last_content[-1],
          "cache_control": {"type": "ephemeral"},
      }

    # Prepare request parameters
    request_params = {
        "model": self.model_name,
        "messages": chat_messages,
        # The registration's declared ceiling; the literal remains the
        # fallback for Claude ids resolved without one.
        "max_tokens": self.max_tokens or 64000,
        "timeout": current_request_timeout(self._timeout),
    }

    # Claude 4.5 does not support adaptive thinking. Anthropic's documented
    # request shape for that generation is manual extended thinking with a
    # token budget, configured here as 48k tokens.
    # Opus 4.5 is the one manual-thinking model that also accepts `effort`.
    # Claude 4.6+ and 5 use adaptive thinking plus explicit HIGH effort.
    if self.supports_thinking:
      if self.thinking_contract is not None:
        manual_thinking = self.thinking_contract == "manual_budget"
        budget_tokens = self.thinking_budget_tokens
        effort_with_budget = self.thinking_effort_with_manual_budget
      else:
        # No registration: fall back to the prefix families, which still
        # cover `anthropic/<name>` references and models.json aliases.
        manual_thinking = any(
            _matches_model_family(self.model_name, family)
            for family in CLAUDE_MANUAL_THINKING_PREFIXES
        )
        budget_tokens = CLAUDE_MANUAL_THINKING_BUDGET_TOKENS
        effort_with_budget = _matches_model_family(
            self.model_name, "claude-opus-4-5"
        )
      if manual_thinking:
        request_params["thinking"] = {
            "type": "enabled",
            "budget_tokens": budget_tokens,
        }
        if effort_with_budget:
          request_params["output_config"] = {
              "effort": selected_thinking_effort(self.thinking_level)
          }
      else:
        # display=summarized keeps supported reasoning text auditable.
        request_params["thinking"] = {
            "type": "adaptive",
            "display": "summarized",
        }
        request_params["output_config"] = {
            "effort": selected_thinking_effort(self.thinking_level)
        }
    elif self.temperature is not None:
      request_params["temperature"] = self.temperature

    # Add system message if present
    if system_message:
      request_params["system"] = [{
          "type": "text",
          "text": system_message,
          "cache_control": {"type": "ephemeral"},
      }]

    # Add tools if present (only include tools parameter if we have tools)
    if self.tools:
      tools_for_request = [dict(t) for t in self.tools]
      tools_for_request[-1]["cache_control"] = {"type": "ephemeral"}
      request_params["tools"] = tools_for_request

    if self.betas:
      request_params["betas"] = self.betas

    sdk_client, failed_key = self._snapshot_client_and_key()
    try:
      if self.betas:
        response = sdk_client.beta.messages.create(**request_params)
      else:
        response = sdk_client.messages.create(**request_params)
    except Exception as exc:
      if (
          isinstance(exc, BadRequestError)
          and "prompt is too long:" in str(exc).lower()
      ):
        raise ScoreableModelError(
            error_kind="context_window",
            detail=(
                "Anthropic rejected the request because the prompt exceeded"
                " the model context window"
            ),
        ) from exc
      self._handle_key_failure(exc, failed_key)
      raise

    # Parse and return the response
    return self._parse_anthropic_response(response)
