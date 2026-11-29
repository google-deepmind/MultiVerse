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

"""Tests for multiverse.verification.execution_trace."""

from __future__ import annotations

import copy

import pytest

from multiverse.execution.engine import harness_model_call_count_from_history
from multiverse.execution.record import step_and_tool_call_counts_from_history
from multiverse.verification.execution_trace import build_execution_trace


def test_explicit_trace_format_is_version_checked():
  entries = [{"type": "ai", "data": {"content": "Done."}}]
  trace = build_execution_trace(entries)
  assert trace["trace_format"] == "multiverse.execution_trace.v1"
  assert (
      build_execution_trace(
          entries, trace_format="multiverse.execution_trace.v1"
      )
      == trace
  )
  for invalid in ("multiverse.execution_trace.v2", "unknown", ""):
    with pytest.raises(ValueError, match="does not match"):
      build_execution_trace(entries, trace_format=invalid)
  assert entries == [{"type": "ai", "data": {"content": "Done."}}]


def _ai(
    content,
    *,
    native_turn_index,
    role,
    batch_count,
    tool_calls=None,
    batch_index=None,
    continuation_kind=None,
    terminal=False,
):
  data = {
      "content": content,
      "tool_calls": tool_calls or [],
      "trace_projection_version": 2,
      "native_turn_id": f"turn-{native_turn_index}",
      "native_turn_index": native_turn_index,
      "projection_role": role,
      "semantic_batch_count": batch_count,
  }
  if batch_index is not None:
    data["semantic_batch_index"] = batch_index
  if continuation_kind is not None:
    data["continuation_kind"] = continuation_kind
  if terminal:
    data["terminal_outcome"] = {"status": "completed"}
  return {"type": "ai", "data": data}


def _call(call_id):
  return {
      "name": "search",
      "args": {"q": call_id},
      "id": call_id,
      "type": "tool_call",
  }


def test_native_v2_preserves_one_model_turn_with_ordered_chronology():
  entries = [
      _ai(
          [
              {"type": "text", "text": "I will check."},
              {
                  "type": "native_activity",
                  "phase": "invocation",
                  "tool_name": "exec",
                  "arguments": {"command": "run"},
                  "native_call_id": "exec-1",
              },
          ],
          native_turn_index=0,
          role="native_turn_start",
          batch_count=2,
          batch_index=0,
          tool_calls=[_call("call-1")],
      ),
      {
          "type": "tool",
          "data": {
              "content": "first",
              "tool_call_id": "call-1",
              "name": "search",
          },
      },
      _ai(
          "",
          native_turn_index=0,
          role="native_turn_continuation",
          batch_count=2,
          batch_index=1,
          tool_calls=[_call("call-2")],
      ),
      {
          "type": "tool",
          "data": {
              "content": "second",
              "tool_call_id": "call-2",
              "name": "search",
          },
      },
      _ai(
          [{
              "type": "native_activity",
              "phase": "result",
              "tool_name": "exec",
              "result": "first\nsecond\nextra shell evidence",
              "native_call_id": "exec-1",
          }],
          native_turn_index=0,
          role="native_turn_continuation",
          batch_count=2,
          continuation_kind="native_activity_result",
      ),
      _ai(
          "Done.",
          native_turn_index=1,
          role="native_turn_start",
          batch_count=0,
          terminal=True,
      ),
  ]

  trace = build_execution_trace(entries)

  assert trace["trace_format"] == "multiverse.execution_trace.v2"
  assert [
      part["type"]
      for message in trace["messages"]
      if message["role"] == "assistant"
      for part in message["parts"]
  ] == [
      "text",
      "harness_activity_invocation",
      "tool_call",
      "tool_call",
      "harness_activity_result",
      "text",
  ]
  assert trace["verifier_semantics"]["model_step"] == "native_turn_index"
  assert all(
      part["counted_as_tool_call"] is False
      for message in trace["messages"]
      if message["role"] == "assistant"
      for part in message["parts"]
      if part["type"].startswith("harness_activity")
  )
  assert harness_model_call_count_from_history(entries) == 2
  assert step_and_tool_call_counts_from_history(entries) == (2, 2)


def test_native_v2_does_not_repeat_projected_native_activity():
  projected_call = _call("call-1")
  projected_call["projection_native_call_id"] = "exec-1"
  entries = [
      _ai(
          [
              {
                  "type": "native_activity",
                  "phase": "invocation",
                  "tool_name": "exec",
                  "native_call_id": "exec-1",
              },
              {
                  "type": "native_activity",
                  "phase": "invocation",
                  "tool_name": "exec",
                  "native_call_id": "unprojected",
              },
          ],
          native_turn_index=0,
          role="native_turn_start",
          batch_count=1,
          batch_index=0,
          tool_calls=[projected_call],
      ),
      _ai(
          [{
              "type": "native_activity",
              "phase": "result",
              "tool_name": "exec",
              "native_call_id": "exec-1",
          }],
          native_turn_index=0,
          role="native_turn_continuation",
          batch_count=1,
          continuation_kind="native_activity_result",
      ),
  ]

  trace = build_execution_trace(entries)
  assistant_parts = [
      part
      for message in trace["messages"]
      if message["role"] == "assistant"
      for part in message["parts"]
  ]
  assert [part["type"] for part in assistant_parts] == [
      "harness_activity_invocation",
      "tool_call",
  ]
  assert assistant_parts[0]["harness_activity_id"] == "unprojected"
  assert assistant_parts[1]["tool_call_id"] == "call-1"
  assert len(trace["messages"]) == 1


def test_native_v2_rejects_narration_on_a_synthetic_continuation():
  entries = [
      _ai(
          "Narrated once.",
          native_turn_index=0,
          role="native_turn_start",
          batch_count=2,
          batch_index=0,
          tool_calls=[_call("call-1")],
      ),
      _ai(
          "Duplicated narration.",
          native_turn_index=0,
          role="native_turn_continuation",
          batch_count=2,
          batch_index=1,
          tool_calls=[_call("call-2")],
      ),
  ]

  with pytest.raises(ValueError, match="continuation"):
    build_execution_trace(entries)


def test_native_v2_completed_response_must_be_its_own_text_only_turn():
  valid = _ai(
      "Done.",
      native_turn_index=0,
      role="native_turn_start",
      batch_count=0,
      terminal=True,
  )
  invalid = copy.deepcopy(valid)
  invalid["data"].update({
      "projection_role": "native_turn_continuation",
      "continuation_kind": "terminal_response",
  })

  with pytest.raises(ValueError, match="continuation|text-only"):
    build_execution_trace([invalid])


def test_native_v2_completed_response_may_be_truthfully_empty():
  entry = _ai(
      "",
      native_turn_index=0,
      role="native_turn_start",
      batch_count=0,
      terminal=True,
  )

  trace = build_execution_trace([entry])

  assert trace["trace_format"] == "multiverse.execution_trace.v2"
  assert trace["messages"] == [{
      "role": "assistant",
      "parts": [],
      "native_turn_index": 0,
      "projection_role": "native_turn_start",
      "semantic_batch_count": 0,
  }]


def test_native_v2_empty_completed_response_requires_empty_string_content():
  entry = _ai(
      [],
      native_turn_index=0,
      role="native_turn_start",
      batch_count=0,
      terminal=True,
  )

  with pytest.raises(ValueError, match="text-only"):
    build_execution_trace([entry])


def test_native_v2_completed_model_turn_can_precede_next_user_turn():
  entries = [
      _ai(
          "First turn complete.",
          native_turn_index=0,
          role="native_turn_start",
          batch_count=0,
          terminal=True,
      ),
      {"type": "human", "data": {"content": "Stop the conversation."}},
  ]

  trace = build_execution_trace(entries)

  assert [message["role"] for message in trace["messages"]] == [
      "assistant",
      "user",
  ]


def test_native_v2_zero_batch_turn_cannot_hide_a_semantic_call():
  entry = _ai(
      "",
      native_turn_index=0,
      role="native_turn_start",
      batch_count=0,
      tool_calls=[_call("call-1")],
  )

  with pytest.raises(ValueError, match="zero-batch"):
    build_execution_trace([entry])
