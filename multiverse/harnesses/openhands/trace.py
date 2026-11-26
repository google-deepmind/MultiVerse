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

"""OpenHands SDK event decoding into canonical native turns."""

from __future__ import annotations

from collections import defaultdict
from collections import deque
import json


def openhands_content_text(content) -> str:
  """Join text parts from one OpenHands message without exposing reasoning."""
  if isinstance(content, str):
    return content
  parts = []
  for item in content or []:
    text = getattr(item, "text", None)
    if text:
      parts.append(text)
  return "".join(parts)


def clean_openhands_tool_call_id(tool_call_id):
  """Strip OpenHands's Gemini thought-signature suffix from a call ID.

  The suffix contains characters that are invalid in the trajectory viewer's
  CSS selector. Pairing still uses the complete SDK ID; this value is only the
  base for a scorer-visible trace ID.
  """
  if isinstance(tool_call_id, str) and "__thought__" in tool_call_id:
    return tool_call_id.split("__thought__", 1)[0]
  return tool_call_id


def _decode_openhands_native_messages(messages) -> list[dict]:
  """Convert OpenHands SDK messages into unclassified native turns."""
  results = defaultdict(deque)
  for message in messages:
    if getattr(message, "role", None) == "tool" and getattr(
        message, "tool_call_id", None
    ):
      results[message.tool_call_id].append(
          openhands_content_text(message.content)
      )

  turns = []
  used_trace_ids = set()
  for message in messages:
    if getattr(message, "role", None) != "assistant" or not getattr(
        message, "tool_calls", None
    ):
      continue
    calls = []
    turn_trace_ids = {}
    for tool_call in message.tool_calls:
      try:
        args = (
            json.loads(tool_call.arguments)
            if isinstance(tool_call.arguments, str)
            else (tool_call.arguments or {})
        )
      except (ValueError, TypeError):
        args = {"_raw_arguments": tool_call.arguments}
      raw_call_id = tool_call.id
      call_id = turn_trace_ids.get(raw_call_id)
      if call_id is None:
        base_call_id = clean_openhands_tool_call_id(raw_call_id)
        call_id = base_call_id
        suffix = 2
        while call_id in used_trace_ids:
          call_id = f"{base_call_id}__openhands_{suffix}"
          suffix += 1
        turn_trace_ids[raw_call_id] = call_id
        used_trace_ids.add(call_id)
      result_queue = results.get(raw_call_id)
      calls.append({
          "name": tool_call.name,
          "args": args,
          "id": call_id,
          "result": result_queue.popleft() if result_queue else "",
      })
    if calls:
      # `content` is user-facing narration. `reasoning_content` is private
      # chain-of-thought and remains in the hidden reasoning slot. Never use
      # reasoning as a fallback for empty narration.
      narration = openhands_content_text(getattr(message, "content", None))
      reasoning = getattr(message, "reasoning_content", None) or ""
      turns.append({
          "text": reasoning,
          "narration": narration,
          "calls": calls,
      })

  return turns


def _openhands_args_match(native_args, trusted_args) -> bool:
  """Match SDK arguments to the exact request that reached MultiVerse."""
  if native_args == trusted_args:
    return True
  if not isinstance(native_args, dict) or not isinstance(trusted_args, dict):
    return False
  normalized = dict(native_args)
  for annotation in ("security_risk", "summary"):
    if annotation not in trusted_args:
      normalized.pop(annotation, None)
  return normalized == trusted_args


def _classify_openhands_native_turns(
    turns,
    *,
    trusted_calls: list[dict],
    request_args_by_id: dict,
) -> list[dict] | None:
  """Separate MultiVerse calls from SDK-local native activity.

  OpenHands does not namespace MCP tools, and its native trace can also hold
  built-in actions such as ``finish`` or validation failures. Match every
  trusted MultiVerse request against one native action by exact name and raw
  request arguments. Unmatched native actions remain auditable but cannot be
  counted or formatted as MultiVerse calls. If the SDK trace omits a trusted
  action, the caller reconciles that action from the complete trusted log
  without discarding the native groups that were successfully classified.
  """
  slots = [
      (turn_index, call_index, call)
      for turn_index, turn in enumerate(turns)
      for call_index, call in enumerate(turn["calls"])
  ]
  unused = set(range(len(slots)))
  semantic_slots = set()
  for trusted_call in trusted_calls:
    trusted_args = request_args_by_id.get(
        trusted_call.get("id"), trusted_call.get("args")
    )
    match = next(
        (
            slot_index
            for slot_index in unused
            if slots[slot_index][2].get("name") == trusted_call.get("name")
            and _openhands_args_match(
                slots[slot_index][2].get("args"), trusted_args
            )
        ),
        None,
    )
    if match is None:
      continue
    unused.remove(match)
    semantic_slots.add(match)

  classified = []
  slot_index = 0
  for turn in turns:
    semantic_calls = []
    native_activity = []
    for call in turn["calls"]:
      if slot_index in semantic_slots:
        semantic_calls.append(call)
      else:
        native_activity.append(call)
      slot_index += 1
    classified_turn = {
        **turn,
        "calls": semantic_calls,
        "native_activity": native_activity,
    }
    if semantic_calls or native_activity:
      classified.append(classified_turn)
  return classified


def read_openhands_native_turns(
    events,
    *,
    trusted_calls: list[dict],
    request_args_by_id: dict,
    diagnostics: dict | None = None,
) -> list[dict] | None:
  """Decode one captured OpenHands event window into native model turns.

  ActionEvents from one model response share an ``llm_response_id``. The SDK
  combines them into one assistant message with a parallel tool-call batch;
  this owner preserves that grouping and pairs the corresponding tool-role
  messages by cleaned call ID. It then reconciles native actions one-for-one
  with the trusted MultiVerse log so SDK-local actions remain non-scoring audit
  evidence. ``None`` asks the caller to use its complete trusted fallback.
  """
  if events is None:
    if diagnostics is not None:
      diagnostics["native_message_conversion"] = "not_attempted"
    return None

  # Keep the optional SDK import at the execution boundary so importing the
  # OpenHands setup owner does not require the SDK in CLI-only environments.
  from openhands.sdk import LLMConvertibleEvent

  llm_events = [
      event for event in events if isinstance(event, LLMConvertibleEvent)
  ]
  if diagnostics is not None:
    diagnostics["native_convertible_events"] = len(llm_events)
  if not llm_events:
    if diagnostics is not None:
      diagnostics["native_message_conversion"] = "no_convertible_events"
      diagnostics["native_messages"] = 0
    return []
  try:
    messages = LLMConvertibleEvent.events_to_messages(llm_events)
  except Exception as error:
    if diagnostics is not None:
      diagnostics["native_message_conversion"] = "failed"
      diagnostics["native_message_conversion_error"] = type(error).__name__
    raise
  if diagnostics is not None:
    diagnostics["native_message_conversion"] = "succeeded"
    diagnostics["native_messages"] = len(messages)
  try:
    turns = _decode_openhands_native_messages(messages)
    classified = _classify_openhands_native_turns(
        turns,
        trusted_calls=trusted_calls,
        request_args_by_id=request_args_by_id,
    )
  except Exception as error:
    if diagnostics is not None:
      diagnostics["native_turn_decode"] = "failed"
      diagnostics["native_turn_decode_error"] = type(error).__name__
    raise
  if diagnostics is not None:
    diagnostics["native_turn_decode"] = "succeeded"
    diagnostics["native_turns"] = len(classified or [])
  return classified


__all__ = [
    "clean_openhands_tool_call_id",
    "openhands_content_text",
    "read_openhands_native_turns",
]
