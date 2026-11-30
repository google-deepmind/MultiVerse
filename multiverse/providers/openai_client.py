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
OpenAI client wrapper using native openai SDK.

This module provides a direct interface to OpenAI's models without
the overhead of langchain abstractions.
"""

import json
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from openai import OpenAI

from multiverse.model_registry.model_config import selected_thinking_effort
from multiverse.providers.base import BaseLLMClient
from multiverse.providers.chat_completions import decode_model_tool_arguments
from multiverse.providers.key_rotation import RotatingKeyMixin
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import is_message_type as _is_message_type
from multiverse.providers.messages import usage_dict
from multiverse.providers.messages import usage_field
from multiverse.providers.terminal_outcome import enforce_terminal_outcome
from multiverse.providers.terminal_outcome import terminal_outcome
from multiverse.providers.terminal_outcome import terminal_token
from multiverse.providers.timeout import get_client_timeout
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_OPENAI
from multiverse.utils.deadline import current_request_timeout


class OpenAIClient(RotatingKeyMixin, BaseLLMClient):
  """Client for interacting with OpenAI models."""

  requires_terminal_outcome = True

  def __init__(
      self,
      api_keys,
      model_name: str,
      temperature: float | None = 1.0,
      supports_thinking: bool = False,
      strict_enabled: bool = False,
      thinking_level: Optional[str] = None,
      base_url: Optional[str] = None,
      max_tokens: Optional[int] = None,
      responses_reasoning_replay: bool = False,
      supports_sampling: bool = True,
  ):
    """
    Initialize the OpenAI client.

    Args:
        api_keys: One or more OpenAI API keys. A single key (or single-element
            list) disables rotation; multiple keys enable rotation on
            rate-limit / invalid-key errors.
        model_name: Name of the OpenAI model to use
        temperature: Temperature for generation (0.0 to 2.0)
        supports_thinking: Whether to preserve thinking blocks (OpenAI o1 reasoning)
        strict_enabled: Whether to enable OpenAI strict mode on tool schemas
        thinking_level: Reasoning effort (e.g. "HIGH"); defaults to "medium"
        base_url: Selected endpoint; None uses the SDK's standard setting.
        responses_reasoning_replay: Whether this model's opaque reasoning
            state must survive stateless tool continuations. When set, the
            client replays the provider's own output items and asks for
            encrypted reasoning content with server-side storage disabled.
            Declared per model on its ModelRegistration; the client never
            infers it from the model name.
        supports_sampling: Whether the model accepts sampling parameters. When
            False, temperature is omitted; the model name is never consulted.
    """
    self._timeout = get_client_timeout(LLM_REQUEST_TIMEOUT_OPENAI)
    self.base_url = base_url
    self._init_rotation(api_keys)
    self._rebuild_client(self._current_key or "")
    # Freeze the endpoint the SDK resolved, so key rotation cannot pick up a
    # changed environment setting.
    self.base_url = str(self.client.base_url)
    self.model_name = model_name
    self.temperature = temperature
    self.supports_thinking = supports_thinking
    self.strict_enabled = strict_enabled
    self.thinking_level = thinking_level
    self.max_tokens = max_tokens
    self.responses_reasoning_replay = responses_reasoning_replay
    self.supports_sampling = supports_sampling
    self.tools = None

  def _rebuild_client(self, api_key: str) -> None:
    self.client = OpenAI(
        api_key=api_key, base_url=self.base_url, timeout=self._timeout
    )

  def bind_tools(self, tools: List[Dict[str, Any]]) -> "OpenAIClient":
    """
    Bind tools/functions to the LLM for function calling.

    Args:
        tools: List of tool/function schemas in JSON format

    Returns:
        Self with tools bound
    """
    # Convert tools to OpenAI format
    self.tools = self._convert_tools_to_openai_format(tools)
    return self

  @staticmethod
  def _get_schema_nesting_depth(obj, depth=0):
    """
    Recursively calculate the maximum nesting depth of a JSON schema.

    Each level of 'properties' or 'items' adds one level of nesting.
    OpenAI strict mode enforces a max of 10 levels.

    Args:
        obj: Schema dict (or sub-schema) to measure
        depth: Current depth (used for recursion)

    Returns:
        Maximum nesting depth found
    """
    if not isinstance(obj, dict):
      return depth

    max_depth = depth

    properties = obj.get("properties")
    if isinstance(properties, dict):
      for prop_schema in properties.values():
        max_depth = max(
            max_depth,
            OpenAIClient._get_schema_nesting_depth(prop_schema, depth + 1),
        )

    items = obj.get("items")
    if isinstance(items, dict):
      max_depth = max(
          max_depth,
          OpenAIClient._get_schema_nesting_depth(items, depth + 1),
      )

    for key in ("anyOf", "oneOf", "allOf"):
      variants = obj.get(key)
      if isinstance(variants, list):
        for variant in variants:
          max_depth = max(
              max_depth,
              OpenAIClient._get_schema_nesting_depth(variant, depth),
          )

    additional = obj.get("additionalProperties")
    if isinstance(additional, dict):
      max_depth = max(
          max_depth,
          OpenAIClient._get_schema_nesting_depth(additional, depth + 1),
      )

    return max_depth

  @staticmethod
  def _schema_supports_strict(obj, depth=0, *, root=True):
    """Whether strict mode can preserve this tool's accepted inputs.

    OpenAI strict schemas require ``additionalProperties: false``. A schema
    which deliberately accepts dynamic dictionary keys cannot be rewritten to
    that form without changing the tool contract. Likewise, an unstructured
    nested object has no finite property set to enumerate. Such tools remain
    usable through ordinary non-strict function calling.
    """
    if not isinstance(obj, dict):
      return True
    if depth > 10:
      return False

    additional = obj.get("additionalProperties")
    if additional is True or isinstance(additional, dict):
      return False

    obj_type = obj.get("type")
    is_object = obj_type == "object" or (
        isinstance(obj_type, list) and "object" in obj_type
    )
    properties = obj.get("properties")
    if (
        is_object
        and not root
        and isinstance(properties, dict)
        and not properties
        and additional is not False
    ):
      return False

    if isinstance(properties, dict):
      if not all(
          OpenAIClient._schema_supports_strict(
              child,
              depth + 1,
              root=False,
          )
          for child in properties.values()
      ):
        return False
    items = obj.get("items")
    if isinstance(items, dict) and not OpenAIClient._schema_supports_strict(
        items,
        depth + 1,
        root=False,
    ):
      return False
    for keyword in ("allOf", "anyOf", "oneOf"):
      branches = obj.get(keyword)
      if isinstance(branches, list) and not all(
          OpenAIClient._schema_supports_strict(
              branch,
              depth,
              root=False,
          )
          for branch in branches
      ):
        return False
    return True

  def _convert_tools_to_openai_format(
      self, tools: List[Dict[str, Any]]
  ) -> List[Dict[str, Any]]:
    """
    Convert tool schemas to OpenAI tool definition format.

    Sets strict: True only when the schema's nesting depth is <= 10
    (OpenAI's strict mode limit).

    Args:
        tools: List of tool schemas

    Returns:
        List of OpenAI tool definitions
    """
    openai_tools = []

    for tool in tools:
      parameters = tool.get("parameters", {})
      depth = self._get_schema_nesting_depth(parameters)

      openai_tool = {
          "type": "function",
          "name": tool.get("name"),
          "description": tool.get("description", ""),
          "parameters": parameters,
          # The Responses API treats an omitted value as eligible for
          # server-side strict-schema normalization. MultiVerse schemas are
          # the execution contract, so say ``false`` explicitly unless this
          # client proved strict mode can preserve that contract.
          "strict": False,
      }

      if (
          self.strict_enabled
          and depth <= 10
          and self._schema_supports_strict(parameters)
      ):
        openai_tool["strict"] = True

      openai_tools.append(openai_tool)

    return openai_tools

  def _messages_to_openai_format(
      self, messages: List[Any]
  ) -> List[Dict[str, Any]]:
    """
    Convert custom or langchain messages to OpenAI format.

    This method accepts both the custom message classes and langchain
    message classes.

    Args:
        messages: List of message objects (custom or langchain)

    Returns:
        List of OpenAI chat messages
    """
    instructions = None
    chat_messages: List[Dict[str, Any]] = []

    for msg in messages:
      content = getattr(msg, "content", "")

      if _is_message_type(msg, "system"):
        if instructions is not None:
          instructions = (
              f"{instructions}\n{content}"
              if isinstance(content, str)
              else str(content)
          )
        else:
          instructions = content if isinstance(content, str) else str(content)

      elif _is_message_type(msg, "human"):
        # Text only: `additional_data` is carried through verbatim and never
        # probed or downloaded.
        user_content = [{
            "type": "input_text",
            "text": content if isinstance(content, str) else str(content),
        }]

        chat_messages.append({"role": "user", "content": user_content})

      elif _is_message_type(msg, "ai"):
        # Responses output items carry provider IDs, opaque reasoning state,
        # and their original order. Replay them verbatim when available
        # instead of reconstructing a weaker approximation from message text.
        responses_output = getattr(msg, "responses_output", None)
        if responses_output:
          chat_messages.extend(responses_output)
          continue
        # Handle reasoning/summary
        summary = getattr(msg, "summary", "")
        if summary:
          chat_messages.append({"type": "reasoning", "summary": summary})

        # Handle content
        if isinstance(content, str):
          chat_messages.append({"role": "assistant", "content": content})

        # Handle tool calls
        tool_calls = getattr(msg, "tool_calls", [])
        for tool_call in tool_calls:
          chat_messages.append({
              "call_id": tool_call.get("id"),
              "name": tool_call.get("name"),
              "arguments": json.dumps(tool_call.get("args", {})),
              "type": "function_call",
          })
      elif _is_message_type(msg, "tool"):
        # Tool response
        tool_call_id = getattr(msg, "tool_call_id", None)

        if not tool_call_id:
          raise ValueError(
              "ToolMessage must contain a valid 'tool_call_id' for OpenAI API"
              " tool results."
          )

        # Format tool content
        if isinstance(content, (dict, list)):
          tool_content = json.dumps(content)
        elif isinstance(content, str):
          tool_content = content
        else:
          tool_content = str(content)

        chat_messages.append({
            "call_id": tool_call_id,
            "output": tool_content,
            "type": "function_call_output",
        })

    return instructions, chat_messages

  def _parse_openai_response(self, response: Any) -> AIMessage:
    """
    Parse OpenAI response into custom AIMessage format.

    Args:
        response: OpenAI response object

    Returns:
        AIMessage with content and tool calls
    """
    output = getattr(response, "output", None) or []

    content = ""
    tool_calls = []
    summary = None

    # Handle content
    if getattr(response, "output_text", None):
      content = response.output_text

    refusal_present = False
    output_item_incomplete = False
    for item in output:
      item_type = getattr(item, "type", None)
      item_status = terminal_token(getattr(item, "status", None))
      if item_status is not None and item_status != "completed":
        output_item_incomplete = True
      if item_type == "reasoning":
        if summary is None:
          summary = []
        for sum_item in getattr(item, "summary", None) or []:
          summary.append({"text": sum_item.text, "type": "summary_text"})
      elif item_type == "message":
        refusal_present = refusal_present or any(
            getattr(part, "type", None) == "refusal"
            for part in getattr(item, "content", None) or []
        )
      elif item_type == "refusal":
        refusal_present = True

    # Attach token usage for reporting and cost accounting. The Responses API
    # counts cached prompt tokens inside input_tokens and reasoning tokens
    # inside output_tokens, and names both in the details objects.
    u = getattr(response, "usage", None)
    input_details = usage_field(u, "input_tokens_details")
    output_details = usage_field(u, "output_tokens_details")
    usage = usage_dict(
        usage_field(u, "input_tokens"),
        usage_field(u, "output_tokens"),
        usage_field(u, "total_tokens"),
        cache_read_tokens=usage_field(input_details, "cached_tokens"),
        cache_write_tokens=usage_field(input_details, "cache_write_tokens"),
        reasoning_tokens=usage_field(output_details, "reasoning_tokens"),
    )

    response_error = getattr(response, "error", None)
    incomplete_details = getattr(response, "incomplete_details", None)
    if isinstance(response_error, dict):
      response_error_code = response_error.get("code") or response_error.get(
          "type"
      )
    else:
      response_error_code = getattr(response_error, "code", None) or getattr(
          response_error, "type", None
      )
    if response_error is not None and response_error_code is None:
      response_error_code = "error_present"
    response_status = getattr(response, "status", None)
    response_status_token = terminal_token(response_status)
    terminal = terminal_outcome(
        source="openai_responses",
        status=response_status,
        detail_code=(
            getattr(incomplete_details, "reason", None)
            or response_error_code
            or ("refusal" if refusal_present else None)
            or (
                "output_item_incomplete"
                if response_status_token == "completed"
                and output_item_incomplete
                else None
            )
        ),
        provider="openai",
    )
    # Terminal status has higher authority than model-authored function JSON.
    # Responses can contain a truncated call when status=incomplete; reject
    # that terminal outcome before json.loads can turn it into a scored
    # malformed-action error.
    enforce_terminal_outcome(terminal)

    for item in output:
      if getattr(item, "type", None) == "function_call":
        tool_calls.append({
            "id": item.call_id,
            "name": item.name,
            "args": decode_model_tool_arguments(item.arguments),
        })

    if summary:
      ai_message = AIMessage(
          content=content,
          tool_calls=tool_calls,
          usage_metadata=usage,
          terminal_outcome=terminal,
          **{"summary": summary},
      )
    else:
      ai_message = AIMessage(
          content=content,
          tool_calls=tool_calls,
          usage_metadata=usage,
          terminal_outcome=terminal,
      )

    if output:
      ai_message.responses_output = [
          item.model_dump(exclude_none=True) for item in output
      ]
    return ai_message

  def invoke(self, messages: List[Any]) -> AIMessage:
    """
    Invoke the OpenAI model with messages.

    Args:
        messages: List of message objects

    Returns:
        AIMessage with the model's response
    """

    # Convert messages to OpenAI format
    instructions, chat_messages = self._messages_to_openai_format(messages)

    if not chat_messages:
      raise ValueError("No messages to send to the model after conversion.")

    # Prepare request parameters
    request_params = {
        "model": self.model_name,
        "input": chat_messages,
        "timeout": current_request_timeout(self._timeout),
    }

    # add instruction as system message if present
    if instructions:
      request_params["instructions"] = instructions

    # Send temperature only when the model samples, as declared on the
    # registration (`supports_sampling`); never inferred from the model name.
    if self.temperature is not None and self.supports_sampling:
      request_params["temperature"] = self.temperature
    if self.max_tokens is not None:
      request_params["max_output_tokens"] = self.max_tokens
    # Conversation history may be retried with another API key after a
    # rate-limit response. Keep every Responses request self-contained so a
    # replacement key does not need access to the first key's stored items.
    request_params["store"] = False
    request_params["include"] = ["reasoning.encrypted_content"]

    # Add tools if present
    if self.tools:
      request_params["tools"] = self.tools

    if self.supports_thinking:
      # Same high default as every harness adapter when no level is declared.
      effort = selected_thinking_effort(self.thinking_level)
      request_params["reasoning"] = {"effort": effort}

    # Bind this request to the credential that built its SDK client. Two
    # verifier dimensions can fail concurrently after another call has
    # rotated the shared client; attributing both to "current" would cool or
    # disable the replacement key even though it never made the older call.
    sdk_client, failed_key = self._snapshot_client_and_key()
    try:
      response = sdk_client.responses.create(**request_params)
    except Exception as exc:
      self._handle_key_failure(exc, failed_key)
      raise

    # Parse and return the response
    return self._parse_openai_response(response)
