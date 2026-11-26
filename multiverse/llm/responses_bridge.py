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

"""Chat-completions calls served through the OpenAI Responses API.

ADK and the explicit ``litellm/openai/<id>`` route speak chat completions,
while every OpenAI model runs on the Responses API. LiteLLM's own
completion-to-Responses bridge splits one response into a choice per output
item and its callers read only ``choices[0]``, so a preamble followed by tool
calls, or parallel tool calls, lost the calls. It also reports an incomplete
or failed response as a normal stop.

This module converts in both directions itself, using LiteLLM's public
``responses``/``aresponses`` API:

* The provider's terminal status is enforced first, with the same rules as
  the native OpenAI client, so truncation, refusal, failure, an attached error
  or a missing status raises its typed outcome before any caller parses
  model-authored tool arguments. Tool arguments are then validated and kept as
  the provider's exact string.
* A normal response becomes one chat choice holding every text part and every
  tool call in order, with provider usage once.
* Each response's raw output items are replayed verbatim (order, item IDs,
  encrypted reasoning, exact arguments) only when the caller's assistant
  message identifies that response: either it carries the raw output itself
  (``responses_output``, as ``LiteLLMClient`` messages do) or the caller
  passes the turn token this bridge issued for it (ADK). Any other assistant
  message is rebuilt from its text and calls, so it cannot borrow another
  turn's provider state.

Streaming is not supported: callers must make non-streaming requests.
"""

from __future__ import annotations

import copy
import itertools
import threading
import time
from typing import Any
import uuid

from multiverse.exceptions import HarnessInternalError
from multiverse.llm.chat_completions import decode_model_tool_arguments
from multiverse.llm.litellm_runtime import litellm
from multiverse.llm.terminal_outcome import enforce_terminal_outcome
from multiverse.llm.terminal_outcome import terminal_outcome
from multiverse.llm.terminal_outcome import terminal_token

_IGNORED_CHAT_PARAMS = frozenset({
    # Chat-only switches with no Responses equivalent; the request built here
    # already contains every parameter the Responses API needs.
    "allowed_openai_params",
    "drop_params",
})
_COPIED_PARAMS = frozenset({
    "api_key",
    "api_base",
    "timeout",
    "temperature",
    "top_p",
    "parallel_tool_calls",
    "extra_headers",
    "num_retries",
})
_CAP_PARAMS = ("max_output_tokens", "max_completion_tokens", "max_tokens")
TURN_TOKEN_PREFIX = "multiverse-responses-turn:"


def _get(value: Any, name: str, default: Any = None) -> Any:
  if isinstance(value, dict):
    return value.get(name, default)
  return getattr(value, name, default)


def _plain(item: Any) -> Any:
  """Omit null protocol fields, leaving opaque tool-argument strings exact."""
  if hasattr(item, "model_dump"):
    item = item.model_dump(exclude_none=True)
  if isinstance(item, dict):
    return {
        key: _plain(value) for key, value in item.items() if value is not None
    }
  if isinstance(item, list):
    return [_plain(value) for value in item]
  return item


def _text_parts(content: Any) -> list[str]:
  """Return the text of a chat content value (string or text-part list)."""
  if content is None:
    return []
  if isinstance(content, str):
    return [content] if content else []
  parts = []
  for part in content:
    if _get(part, "type") != "text":
      raise ValueError(
          "Responses bridge: unsupported assistant/tool content part"
          f" {_get(part, 'type')!r}"
      )
    parts.append(_get(part, "text") or "")
  return parts


def _user_content(content: Any) -> list[dict]:
  if isinstance(content, str):
    return [{"type": "input_text", "text": content}]
  converted = []
  for part in content or []:
    kind = _get(part, "type")
    if kind == "text":
      converted.append({"type": "input_text", "text": _get(part, "text") or ""})
    elif kind == "image_url":
      image = _get(part, "image_url")
      url = image if isinstance(image, str) else _get(image, "url")
      detail = None if isinstance(image, str) else _get(image, "detail")
      converted.append(
          {"type": "input_image", "image_url": url, "detail": detail or "auto"}
      )
    else:
      raise ValueError(
          f"Responses bridge: unsupported user content part {kind!r}"
      )
  return converted


def _function_tool(tool: dict) -> dict:
  if tool.get("type") != "function":
    raise ValueError(
        f"Responses bridge: unsupported tool type {tool.get('type')!r}"
    )
  function = tool["function"]
  return {
      "type": "function",
      "name": function["name"],
      "description": function.get("description"),
      "parameters": function.get("parameters") or {"type": "object"},
      # The Responses API defaults to strict schemas, which rewrite ordinary
      # JSON schemas server-side. Keep chat semantics unless asked otherwise.
      "strict": bool(function.get("strict", False)),
  }


def _tool_choice(choice: Any) -> Any:
  if choice is None or isinstance(choice, str):
    return choice
  if _get(choice, "type") == "function":
    return {"type": "function", "name": _get(_get(choice, "function"), "name")}
  raise ValueError(f"Responses bridge: unsupported tool_choice {choice!r}")


def _enforce_terminal(response: Any) -> None:
  """Reject a non-normal Responses outcome before reading model output."""
  refusal = False
  item_incomplete = False
  for item in _get(response, "output") or []:
    if terminal_token(_get(item, "status")) not in (None, "completed"):
      item_incomplete = True
    kind = _get(item, "type")
    if kind == "refusal":
      refusal = True
    elif kind == "message":
      refusal = refusal or any(
          _get(part, "type") == "refusal"
          for part in _get(item, "content") or []
      )
  error = _get(response, "error")
  error_code = None
  if error is not None:
    error_code = _get(error, "code") or _get(error, "type") or "error_present"
  status = _get(response, "status")
  enforce_terminal_outcome(
      terminal_outcome(
          source="openai_responses",
          status=status,
          detail_code=(
              _get(_get(response, "incomplete_details"), "reason")
              or error_code
              or ("refusal" if refusal else None)
              or (
                  "output_item_incomplete"
                  if terminal_token(status) == "completed" and item_incomplete
                  else None
              )
          ),
          provider="openai",
      )
  )


class ResponsesBridge:
  """Converts one caller's chat requests and keeps its replay state.

  An instance belongs to a single client (one agent or LLM client), so the
  provider output it remembers is scoped to that client's conversation.
  """

  def __init__(self, *, retain_outputs: bool = True) -> None:
    self._lock = threading.Lock()
    # Turn token issued for each response -> its raw output items.
    self._outputs: dict[str, list[dict]] = {}
    self._retain_outputs = retain_outputs
    # Saved ADK turns can outlive this bridge. Object addresses can be reused,
    # so each bridge needs an identity independent of its memory allocation.
    self._token_namespace = uuid.uuid4().hex
    self._counter = itertools.count(1)

  # -- request ---------------------------------------------------------------

  def build_request(
      self, params: dict, turn_tokens: list | None = None
  ) -> dict:
    """Build a Responses request; ``turn_tokens`` name each assistant turn."""
    params = dict(params)
    if params.pop("stream", False):
      raise ValueError("Responses bridge: streaming requests are not supported")
    request: dict[str, Any] = {
        "model": params.pop("model"),
        "input": self._input_items(params.pop("messages"), turn_tokens),
        "store": False,
        "include": ["reasoning.encrypted_content"],
    }
    tools = params.pop("tools", None)
    if tools:
      request["tools"] = [_function_tool(tool) for tool in tools]
    tool_choice = _tool_choice(params.pop("tool_choice", None))
    if tool_choice is not None:
      request["tool_choice"] = tool_choice
    effort = params.pop("reasoning_effort", None)
    if effort is not None:
      request["reasoning"] = (
          dict(effort) if isinstance(effort, dict) else {"effort": effort}
      )
    caps = [params.pop(name) for name in _CAP_PARAMS if name in params]
    caps = [cap for cap in caps if cap is not None]
    if caps:
      request["max_output_tokens"] = min(caps)
    for name in _COPIED_PARAMS:
      value = params.pop(name, None)
      if value is not None:
        request[name] = value
    for name in _IGNORED_CHAT_PARAMS:
      params.pop(name, None)
    unknown = sorted(
        name for name, value in params.items() if value is not None
    )
    if unknown:
      raise ValueError(
          "Responses bridge: unsupported chat parameters " + ", ".join(unknown)
      )
    return request

  def _input_items(
      self, messages: list, turn_tokens: list | None
  ) -> list[dict]:
    items: list[dict] = []
    assistant_count = sum(
        1 for message in messages if _get(message, "role") == "assistant"
    )
    if turn_tokens is not None and len(turn_tokens) != assistant_count:
      turn_tokens = None  # cannot pair tokens with turns; replay nothing
    tokens = iter(turn_tokens or [])
    for message in messages:
      role = _get(message, "role")
      content = _get(message, "content")
      if role in ("system", "developer"):
        items.append({"role": role, "content": "".join(_text_parts(content))})
      elif role == "user":
        items.append({"role": "user", "content": _user_content(content)})
      elif role == "assistant":
        token = next(tokens, None)
        raw = _get(message, "responses_output")
        if raw is None and token is not None:
          with self._lock:
            raw = self._outputs.get(token)
        items.extend(
            [
                _plain(item)
                for item in raw
                if _get(item, "type") != "reasoning"
                or _get(item, "encrypted_content")
            ]
            if raw is not None
            else self._assistant_items(message)
        )
      elif role == "tool":
        output = content
        if not isinstance(output, str):
          output = "".join(_text_parts(output))
        items.append({
            "type": "function_call_output",
            "call_id": _get(message, "tool_call_id"),
            "output": output,
        })
      else:
        raise ValueError(f"Responses bridge: unsupported message role {role!r}")
    return items

  def _assistant_items(self, message: Any) -> list[dict]:
    """Rebuild an assistant turn this bridge cannot identify."""
    tool_calls = _get(message, "tool_calls") or []
    text = "".join(_text_parts(_get(message, "content")))
    items = []
    if text:
      items.append({
          "type": "message",
          "role": "assistant",
          "content": [{"type": "output_text", "text": text}],
      })
    for call in tool_calls:
      function = _get(call, "function")
      items.append({
          "type": "function_call",
          "call_id": _get(call, "id"),
          "name": _get(function, "name"),
          "arguments": _get(function, "arguments"),
      })
    return items

  # -- response --------------------------------------------------------------

  def to_chat_response(self, response: Any, model: str) -> Any:
    """Return a single-choice chat ``ModelResponse`` for a Responses result.

    Raises the typed terminal outcome for any non-normal response, and a
    scoreable malformed-arguments error for invalid tool-call JSON.
    """
    _enforce_terminal(response)
    output = [_plain(item) for item in _get(response, "output") or []]
    texts: list[str] = []
    tool_calls: list[dict] = []
    summaries: list[str] = []
    for item in output:
      if not isinstance(item, dict):
        raise HarnessInternalError(
            harness="responses_bridge", error_kind="unsupported_output_item"
        )
      kind = item.get("type")
      if kind == "reasoning":
        summaries.extend(
            _get(part, "text") or "" for part in item.get("summary") or []
        )
      elif kind == "message":
        message_text = []
        for part in item.get("content") or []:
          if _get(part, "type") != "output_text":
            raise HarnessInternalError(
                harness="responses_bridge",
                error_kind="unsupported_output_content",
            )
          message_text.append(_get(part, "text") or "")
        if message_text:
          texts.append("".join(message_text))
      elif kind == "function_call":
        # Validate here: callers such as ADK substitute "{}" for empty
        # arguments and parse before checking anything else.
        decode_model_tool_arguments(item.get("arguments"))
        tool_calls.append({
            "id": item.get("call_id"),
            "type": "function",
            "function": {
                "name": item.get("name"),
                "arguments": item.get("arguments"),
            },
        })
      else:
        raise HarnessInternalError(
            harness="responses_bridge", error_kind="unsupported_output_item"
        )

    content = "".join(texts)
    token = f"{TURN_TOKEN_PREFIX}{self._token_namespace}:{next(self._counter)}"
    if self._retain_outputs:
      with self._lock:
        self._outputs[token] = output

    message: dict[str, Any] = {
        "role": "assistant",
        "content": content or None,
        "tool_calls": tool_calls or None,
    }
    if summaries:
      message["reasoning_content"] = "\n".join(summaries)
    result = litellm.ModelResponse(
        id=_get(response, "id"),
        created=int(_get(response, "created_at") or time.time()),
        model=model,
        object="chat.completion",
        choices=[{
            "index": 0,
            "finish_reason": "tool_calls" if tool_calls else "stop",
            "message": message,
        }],
    )
    # Callers that keep their own messages (LiteLLMClient) carry this raw
    # output on the turn they record.
    result._hidden_params["multiverse_responses_output"] = copy.deepcopy(output)
    result._hidden_params["multiverse_responses_turn_token"] = token
    usage = _get(response, "usage")
    if usage is not None:
      input_tokens = _get(usage, "input_tokens") or 0
      output_tokens = _get(usage, "output_tokens") or 0
      result.usage = litellm.Usage(
          prompt_tokens=input_tokens,
          completion_tokens=output_tokens,
          total_tokens=_get(usage, "total_tokens")
          or input_tokens + output_tokens,
          prompt_tokens_details={
              "cached_tokens": (
                  _get(_get(usage, "input_tokens_details"), "cached_tokens")
                  or 0
              )
          },
          completion_tokens_details={
              "reasoning_tokens": (
                  _get(_get(usage, "output_tokens_details"), "reasoning_tokens")
                  or 0
              )
          },
      )
    return result

  # -- calls -----------------------------------------------------------------

  def send(self, turn_tokens=None, **params) -> tuple[Any, str]:
    """Send one request; return the raw Responses result and the model."""
    request = self.build_request(params, turn_tokens)
    return litellm.responses(**request), request["model"]

  def completion(self, turn_tokens=None, **params) -> Any:
    return self.to_chat_response(*self.send(turn_tokens, **params))

  async def acompletion(self, turn_tokens=None, **params) -> Any:
    request = self.build_request(params, turn_tokens)
    response = await litellm.aresponses(**request)
    return self.to_chat_response(response, request["model"])
