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

"""Shared logic for OpenAI-chat-completions-shaped providers.

OpenRouter and LiteLLM speak the same wire format (messages list with
system/user/assistant/tool roles, OpenAI tool definitions, choices[0].message
responses). This module shares conversion and parsing across both clients;
the clients provide their transport (`invoke`) and provider-specific behavior.
"""

import json
from typing import Any
from typing import Dict
from typing import List
import uuid

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import is_message_type
from multiverse.providers.messages import usage_dict
from multiverse.providers.messages import usage_field
from multiverse.providers.terminal_outcome import enforce_terminal_outcome
from multiverse.providers.terminal_outcome import terminal_outcome


def decode_model_tool_arguments(arguments: object) -> object:
  """Decode model-authored tool JSON and attach score authority locally."""
  try:
    return json.loads(arguments)
  except json.JSONDecodeError as exc:
    raise ScoreableModelError(
        error_kind="json_decode",
        detail="model returned malformed JSON tool arguments",
    ) from exc


def _structured_error_code(error: object) -> str | None:
  """Read only a machine field from a provider-owned error envelope."""
  if error is None:
    return None
  if isinstance(error, dict):
    value = error.get("code") or error.get("type")
  else:
    value = getattr(error, "code", None) or getattr(error, "type", None)
  return str(value) if value is not None else "error_present"


def _structured_error_http_status(error: object) -> int | None:
  """Return a validated numeric status from a provider error envelope."""
  if isinstance(error, dict):
    value = error.get("code") or error.get("status")
  else:
    value = getattr(error, "code", None) or getattr(error, "status", None)
  if isinstance(value, bool):
    return None
  try:
    status = int(value)
  except (TypeError, ValueError):
    return None
  return status if 100 <= status <= 599 else None


def tools_to_openai_format(
    tools: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
  """Convert tool schemas to OpenAI tool definitions."""
  return [
      {
          "type": "function",
          "function": {
              "name": tool.get("name"),
              "description": tool.get("description", ""),
              "parameters": tool.get("parameters", {}),
          },
      }
      for tool in tools
  ]


def messages_to_chat_format(
    messages: List[Any],
    replay_reasoning: bool = False,
    responses_output: bool = False,
) -> List[Dict[str, Any]]:
  """Convert custom/langchain messages to OpenAI chat-completions format.

  Text only: `additional_data` rides through verbatim, and a URL appearing
  in a prompt is never probed or downloaded.

  Args:
      messages: message objects (custom or langchain).
      replay_reasoning: attach each assistant turn's captured reasoning back
        onto the outgoing message (`reasoning_details` verbatim + `reasoning`
        text). OpenRouter reasoning models want their prior trace back in
        tool loops (kimi-k3 REQUIRES it; glm-5.2/qwen-3.6 preserved thinking;
        deepseek-v4 hosts 400 without it; gpt-oss harmony recommends it) —
        every harness path already does this (hermes, pi-ai, opencode,
        openhands for listed models); this flag closes the same gap for the
        native client. Default False: the LiteLLM path and non-reasoning
        models keep the previous wire format byte-identical.
      responses_output: carry each assistant turn's raw Responses output
        (`responses_output`) for the Responses bridge, which replays it.
  """
  chat_messages: List[Dict[str, Any]] = []

  for msg in messages:
    content = getattr(msg, "content", "")

    if is_message_type(msg, "system"):
      chat_messages.append({
          "role": "system",
          "content": content if isinstance(content, str) else str(content),
      })

    elif is_message_type(msg, "human"):
      chat_messages.append({
          "role": "user",
          "content": [{
              "type": "text",
              "text": content if isinstance(content, str) else str(content),
          }],
      })

    elif is_message_type(msg, "ai"):
      message_dict: Dict[str, Any] = {
          "role": "assistant",
          "content": content if content else None,
      }
      if responses_output and getattr(msg, "responses_output", None):
        message_dict["responses_output"] = msg.responses_output
      if replay_reasoning:
        reasoning_details = getattr(msg, "reasoning_details", None)
        if reasoning_details:
          message_dict["reasoning_details"] = reasoning_details
        summary = getattr(msg, "summary", None)
        if summary:
          reasoning_text = "".join(
              s.get("text", "") for s in summary if isinstance(s, dict)
          )
          if reasoning_text:
            message_dict["reasoning"] = reasoning_text
      tool_calls = getattr(msg, "tool_calls", [])
      if tool_calls:
        message_dict["tool_calls"] = [
            {
                "id": tc.get("id"),
                "type": "function",
                "function": {
                    "name": tc.get("name"),
                    "arguments": json.dumps(tc.get("args", {})),
                },
            }
            for tc in tool_calls
        ]
      chat_messages.append(message_dict)

    elif is_message_type(msg, "tool"):
      tool_call_id = getattr(msg, "tool_call_id", None)
      if not tool_call_id:
        raise ValueError(
            "ToolMessage must contain a valid 'tool_call_id' for"
            " chat-completions tool results."
        )
      if isinstance(content, (dict, list)):
        tool_content = json.dumps(content)
      elif isinstance(content, str):
        tool_content = content
      else:
        tool_content = str(content)
      chat_messages.append({
          "tool_call_id": tool_call_id,
          "role": "tool",
          "name": getattr(msg, "name", None),
          "content": tool_content,
      })

  return chat_messages


def parse_chat_response(
    response: Any, *, provider: str | None = None
) -> AIMessage:
  """Parse a chat-completions response into the custom AIMessage format.

  Handles both attribute-shaped and dict-shaped `usage` (litellm varies by
  provider) and captures `reasoning_content` (e.g. DeepSeek via litellm) as
  a summary block when present.
  """
  choices = getattr(response, "choices", None)
  if not choices:
    # Providers can return a success-shaped body with choices=None and the
    # failure under `error`. Preserve that structured error for retry logs
    # and error classification rather than indexing an absent choice.
    err = getattr(response, "error", None)
    http_status = _structured_error_http_status(err)
    raise UnscoredExecutionError(
        error_kind=(
            "model_call_failed"
            if err is not None
            else "terminal_choices_missing"
        ),
        phase="model_call",
        detail="chat-completions response did not contain a choice",
        provider=provider,
        http_status=http_status,
    )
  message = choices[0].message
  content = getattr(message, "content", None) or ""

  # Validate provider-owned terminal metadata before decoding model-authored
  # tool arguments. A length/policy/error terminal can carry truncated JSON;
  # scoring that JSONDecodeError first would mislabel a provider terminal
  # failure as an ordinary malformed model action.
  terminal = terminal_outcome(
      source="openai_chat",
      status=getattr(choices[0], "finish_reason", None),
      detail_code=(
          _structured_error_code(getattr(response, "error", None))
          or ("refusal" if bool(getattr(message, "refusal", None)) else None)
      ),
      provider=provider,
  )
  enforce_terminal_outcome(terminal)

  tool_calls = []
  native_tool_calls = getattr(message, "tool_calls", None)
  if native_tool_calls:
    for tc in native_tool_calls:
      tool_calls.append({
          "id": tc.id,
          "name": tc.function.name,
          "args": decode_model_tool_arguments(tc.function.arguments),
      })
  # Some OpenAI-compatible endpoints return one call in the message's
  # `function_call` field and no `tool_calls`. That field carries no call
  # id, so one is generated here.
  single_function_call = getattr(message, "function_call", None)
  if single_function_call is not None and not tool_calls:
    tool_calls.append({
        "id": f"call_function_{uuid.uuid4().hex}",
        "name": single_function_call.name,
        "args": decode_model_tool_arguments(single_function_call.arguments),
    })

  kwargs = {}
  # `reasoning_content` is DeepSeek-via-litellm's field; `reasoning` is
  # OpenRouter's. Capture whichever is present so the text survives into
  # model_logs, including responses with reasoning but empty `content`.
  # `content` remains unchanged for audit. Structured finish metadata below
  # determines whether this response is admissible; an empty final is the
  # shared conservative unresolved backstop.
  summary = getattr(message, "reasoning_content", None) or getattr(
      message, "reasoning", None
  )
  if summary:
    kwargs["summary"] = [{"text": summary, "type": "summary_text"}]
  # OpenRouter's structured reasoning blocks, kept VERBATIM for replay:
  # reasoning models (kimi-k3 requires it, glm-5.2/qwen-3.6 preserved
  # thinking, deepseek-v4 host enforcement, gpt-oss harmony) expect their
  # prior reasoning passed back on subsequent tool-loop requests, and
  # OpenRouter's canonical replay format is the untouched reasoning_details
  # list. Serialized into model_logs like `summary` (and equally invisible
  # to the raters: their trace is built from content and tool calls only).
  reasoning_details = getattr(message, "reasoning_details", None)
  if reasoning_details:
    kwargs["reasoning_details"] = [
        rd.model_dump(exclude_none=True) if hasattr(rd, "model_dump") else rd
        for rd in reasoning_details
    ]

  # Attach token usage for reporting and cost accounting. Chat completions
  # count cached prompt tokens inside prompt_tokens and reasoning tokens
  # inside completion_tokens, and name both in the details objects when the
  # server reports them.
  u = getattr(response, "usage", None)
  prompt_details = usage_field(u, "prompt_tokens_details")
  completion_details = usage_field(u, "completion_tokens_details")
  usage = usage_dict(
      usage_field(u, "prompt_tokens"),
      usage_field(u, "completion_tokens"),
      usage_field(u, "total_tokens"),
      cache_read_tokens=usage_field(prompt_details, "cached_tokens"),
      cache_write_tokens=usage_field(prompt_details, "cache_write_tokens"),
      reasoning_tokens=usage_field(completion_details, "reasoning_tokens"),
  )
  return AIMessage(
      content=content,
      tool_calls=tool_calls,
      usage_metadata=usage,
      terminal_outcome=terminal,
      **kwargs,
  )
