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

"""Serialize the agent trajectory for instruction-following verification."""

from __future__ import annotations

import json
from typing import Any

TRACE_FORMAT_V1 = "multiverse.execution_trace.v1"
TRACE_FORMAT_V2 = "multiverse.execution_trace.v2"


def _uses_native_v2(entries: list[dict[str, Any]]) -> bool:
  return any(
      isinstance(entry, dict)
      and entry.get("type") == "ai"
      and isinstance(entry.get("data"), dict)
      and entry["data"].get("trace_projection_version") == 2
      for entry in entries
  )


def _tool_call(*, name: Any, arguments: Any, call_id: Any) -> dict[str, Any]:
  call = {
      "type": "tool_call",
      "tool_name": name,
      "arguments": arguments,
  }
  if call_id is not None:
    call["tool_call_id"] = call_id
  return call


def projected_native_call_ids(entries: list[dict[str, Any]]) -> set[str]:
  """Return native activities represented by projected MultiVerse calls."""
  native_call_ids = set()
  for entry in entries:
    if not isinstance(entry, dict) or entry.get("type") != "ai":
      continue
    data = entry.get("data")
    if not isinstance(data, dict):
      continue
    calls = data.get("tool_calls")
    if not isinstance(calls, list):
      continue
    for call in calls:
      native_call_id = (
          call.get("projection_native_call_id")
          if isinstance(call, dict)
          else None
      )
      if isinstance(native_call_id, str) and native_call_id:
        native_call_ids.add(native_call_id)
  return native_call_ids


def build_execution_trace(
    entries: list[dict[str, Any]], *, trace_format: str | None = None
) -> dict[str, Any]:
  """Convert a saved trajectory to ordered messages with typed assistant parts."""
  native_v2 = _uses_native_v2(entries)
  expected_format = TRACE_FORMAT_V2 if native_v2 else TRACE_FORMAT_V1
  if trace_format is not None and trace_format != expected_format:
    raise ValueError("execution trace format does not match its version")
  projected_activity_ids = projected_native_call_ids(entries)
  messages = []
  v2_turns: dict[int, dict[str, Any]] = {}
  last_v2_turn_index = -1
  for entry in entries:
    if not isinstance(entry, dict):
      continue
    entry_type = entry.get("type")
    data = entry.get("data", {})
    if not isinstance(data, dict):
      data = {}

    if entry_type in ("human", "system"):
      messages.append({
          "role": "user" if entry_type == "human" else "system",
          "text": data.get("content", ""),
      })
      continue

    if entry_type == "ai":
      parts = []
      suppressed_projected_activities = 0
      seen_tool_call_ids = set()
      content = data.get("content", "")
      if isinstance(content, str):
        if content:
          parts.append({"type": "text", "text": content})
      elif isinstance(content, list):
        for block in content:
          if isinstance(block, str):
            parts.append({"type": "text", "text": block})
          elif isinstance(block, dict):
            block_type = block.get("type")
            if block_type == "text":
              parts.append({
                  "type": "text",
                  "text": block.get("text", ""),
              })
            elif block_type == "tool_use":
              call_id = block.get("id")
              if call_id is None or call_id not in seen_tool_call_ids:
                parts.append(
                    _tool_call(
                        name=block.get("name", ""),
                        arguments=block.get("input", {}),
                        call_id=call_id,
                    )
                )
                if call_id is not None:
                  seen_tool_call_ids.add(call_id)
            elif block_type == "native_activity":
              if block.get("native_call_id") in projected_activity_ids:
                suppressed_projected_activities += 1
                continue
              phase = block.get("phase") if native_v2 else None
              if phase == "invocation":
                harness_activity = {
                    "type": "harness_activity_invocation",
                    "activity_name": block.get("tool_name", ""),
                    "arguments": block.get("arguments"),
                }
              elif phase == "result":
                harness_activity = {
                    "type": "harness_activity_result",
                    "activity_name": block.get("tool_name", ""),
                    "output": block.get("result", ""),
                }
              else:
                harness_activity = {
                    "type": "harness_activity",
                    "activity_name": block.get("tool_name", ""),
                    "arguments": block.get("arguments"),
                    "output": block.get("result", ""),
                }
              harness_activity["counted_as_tool_call"] = False
              if block.get("native_call_id") is not None:
                harness_activity["harness_activity_id"] = block[
                    "native_call_id"
                ]
              parts.append(harness_activity)
          # Thinking/provider-only blocks are deliberately omitted.

      raw_tool_calls = data.get("tool_calls", [])
      if isinstance(raw_tool_calls, list):
        for call in raw_tool_calls:
          if not isinstance(call, dict):
            continue
          call_id = call.get("id")
          if call_id is not None and call_id in seen_tool_call_ids:
            continue
          parts.append(
              _tool_call(
                  name=call.get("name", ""),
                  arguments=call.get("args"),
                  call_id=call_id,
              )
          )
          if call_id is not None:
            seen_tool_call_ids.add(call_id)

      # Calls in one parts array came from one assistant message, preserving
      # the same-step/parallel-batch boundary used by IF trace rubrics.
      assistant = {"role": "assistant", "parts": parts}
      if native_v2:
        native_turn_id = data.get("native_turn_id")
        native_turn_index = data.get("native_turn_index")
        projection_role = data.get("projection_role")
        batch_count = data.get("semantic_batch_count")
        batch_index = data.get("semantic_batch_index")
        continuation_kind = data.get("continuation_kind")
        if (
            data.get("trace_projection_version") != 2
            or not isinstance(native_turn_id, str)
            or not native_turn_id
            or type(native_turn_index) is not int
            or native_turn_index < 0
            or projection_role not in {
                "native_turn_start",
                "native_turn_continuation",
            }
            or type(batch_count) is not int
            or batch_count < 0
            or (batch_count == 0 and batch_index is not None)
            or (
                batch_count > 0
                and batch_index is not None
                and (
                    type(batch_index) is not int
                    or not 0 <= batch_index < batch_count
                )
            )
            or continuation_kind not in {
                None,
                "native_activity_result",
                "terminal_response",
            }
        ):
          raise ValueError("native v2 execution trace metadata is invalid")
        if projection_role == "native_turn_start":
          if (
              native_turn_index in v2_turns
              or native_turn_index <= last_v2_turn_index
              or continuation_kind is not None
              or (batch_count > 0 and batch_index != 0)
          ):
            raise ValueError("native v2 turn start is invalid")
          last_v2_turn_index = native_turn_index
          v2_turns[native_turn_index] = {
              "native_turn_id": native_turn_id,
              "batch_count": batch_count,
              "batch_indexes": [],
          }
        else:
          turn = v2_turns.get(native_turn_index)
          if (
              turn is None
              or native_turn_index != last_v2_turn_index
              or turn["native_turn_id"] != native_turn_id
              or turn["batch_count"] != batch_count
              or any(part.get("type") == "text" for part in parts)
              or (batch_index is None and continuation_kind is None)
              or (batch_index is not None and continuation_kind is not None)
          ):
            raise ValueError("native v2 continuation is invalid")
        turn = v2_turns[native_turn_index]
        if batch_index is not None:
          expected_index = len(turn["batch_indexes"])
          if (
              batch_index != expected_index
              or not any(part.get("type") == "tool_call" for part in parts)
              or any(
                  part.get("type")
                  not in {
                      "text",
                      "tool_call",
                      "harness_activity_invocation",
                      "harness_activity_result",
                  }
                  for part in parts
              )
              or (
                  projection_role == "native_turn_continuation"
                  and any(
                      part.get("type") == "harness_activity_invocation"
                      for part in parts
                  )
              )
              or (
                  any(
                      part.get("type") == "harness_activity_result"
                      for part in parts
                  )
                  and (
                      projection_role != "native_turn_start" or batch_index != 0
                  )
              )
          ):
            raise ValueError("native v2 batch metadata is invalid")
          turn["batch_indexes"].append(batch_index)
        elif continuation_kind == "native_activity_result":
          if (not parts and suppressed_projected_activities == 0) or any(
              part.get("type") != "harness_activity_result" for part in parts
          ):
            raise ValueError("native v2 activity result is invalid")
        elif continuation_kind == "terminal_response":
          raise ValueError(
              "native v2 final response must start a text-only turn"
          )
        elif batch_count == 0 and any(
            part.get("type") == "tool_call" for part in parts
        ):
          raise ValueError("native v2 zero-batch turn contains a tool call")
        terminal_outcome = data.get("terminal_outcome")
        if (
            isinstance(terminal_outcome, dict)
            and terminal_outcome.get("status") == "completed"
        ):
          empty_completed_turn = (
              content == ""
              and isinstance(raw_tool_calls, list)
              and not raw_tool_calls
              and not parts
          )
          if (
              projection_role != "native_turn_start"
              or batch_count != 0
              or (not parts and not empty_completed_turn)
              or any(part.get("type") != "text" for part in parts)
          ):
            raise ValueError(
                "native v2 completed response must be a text-only turn"
            )
        assistant.update({
            "native_turn_index": native_turn_index,
            "projection_role": projection_role,
            "semantic_batch_count": batch_count,
        })
        if batch_index is not None:
          assistant["semantic_batch_index"] = batch_index
        if continuation_kind is not None:
          assistant["continuation_kind"] = continuation_kind
        if (
            not parts
            and suppressed_projected_activities
            and continuation_kind == "native_activity_result"
        ):
          continue
      messages.append(assistant)
      continue

    if entry_type == "tool":
      tool_message = {
          "role": "tool",
          "output": data.get("content", ""),
      }
      for source_key, target_key in (
          ("tool_call_id", "tool_call_id"),
          ("name", "tool_name"),
          ("status", "status"),
      ):
        if data.get(source_key) is not None:
          tool_message[target_key] = data[source_key]
      messages.append(tool_message)

  if native_v2 and any(
      turn["batch_indexes"] != list(range(turn["batch_count"]))
      for turn in v2_turns.values()
  ):
    raise ValueError("native v2 semantic batches are incomplete")
  trace = {
      "trace_format": expected_format,
      "messages": messages,
  }
  if native_v2:
    trace["verifier_semantics"] = {
        "model_step": "native_turn_index",
        "semantic_batch": "native_turn_index+semantic_batch_index",
        "parallelism_requires": (
            "one semantic batch with request-commit dependency evidence"
        ),
        "narration_owner": "native_turn_start",
    }
  return trace


def serialize_execution_trace(entries: list[dict[str, Any]]) -> str:
  """Return compact JSON whose values cannot close the prompt's XML tags."""
  rendered = json.dumps(
      build_execution_trace(entries),
      ensure_ascii=True,
      separators=(",", ":"),
      default=repr,
  )
  return (
      rendered.replace("&", r"\u0026")
      .replace("<", r"\u003c")
      .replace(">", r"\u003e")
  )
