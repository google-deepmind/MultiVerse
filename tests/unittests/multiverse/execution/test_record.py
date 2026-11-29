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

"""Tests for record.tool_call_results_from_history — the call/response pairing
that the trajectory viewer relies on (it pairs each tool call to its response
by id via the final ExecutionResult entry's `tool_call_results`)."""

import unittest

from multiverse.execution.record import build_execution_history
from multiverse.execution.record import ExecutionRecord
from multiverse.execution.record import tool_call_results_from_history


class TestToolCallResultsFromHistory(unittest.TestCase):

  def test_execution_record_is_a_defensive_snapshot(self):
    source = {"sample_id": "s1", "nested": {"value": 1}}
    record = ExecutionRecord(source)

    source["sample_id"] = "changed"
    source["nested"]["value"] = 2
    payload = record.to_dict()
    payload["nested"]["value"] = 3

    self.assertEqual(record.data["sample_id"], "s1")
    self.assertEqual(record.data["nested"]["value"], 1)
    with self.assertRaises(TypeError):
      record.data["new"] = "not allowed"

  def test_pairs_call_with_its_response(self):
    history = [
        {
            "type": "ai",
            "data": {
                "tool_calls": [{"id": "c1", "name": "foo", "args": {"a": 1}}]
            },
        },
        {"type": "tool", "data": {"tool_call_id": "c1", "content": "RESULT1"}},
    ]
    self.assertEqual(
        tool_call_results_from_history(history),
        [{"id": "c1", "name": "foo", "args": {"a": 1}, "response": "RESULT1"}],
    )

  def test_parallel_batch_one_ai_message_two_calls(self):
    history = [
        {
            "type": "ai",
            "data": {
                "tool_calls": [
                    {"id": "c1", "name": "foo", "args": {}},
                    {"id": "c2", "name": "bar", "args": {}},
                ]
            },
        },
        {"type": "tool", "data": {"tool_call_id": "c1", "content": "R1"}},
        {"type": "tool", "data": {"tool_call_id": "c2", "content": "R2"}},
    ]
    fc = tool_call_results_from_history(history)
    self.assertEqual([c["id"] for c in fc], ["c1", "c2"])
    self.assertEqual([c["response"] for c in fc], ["R1", "R2"])

  def test_call_without_a_response_gets_none(self):
    history = [{
        "type": "ai",
        "data": {"tool_calls": [{"id": "c1", "name": "foo", "args": {}}]},
    }]
    fc = tool_call_results_from_history(history)
    self.assertEqual(len(fc), 1)
    self.assertIsNone(fc[0]["response"])

  def test_empty_history(self):
    self.assertEqual(tool_call_results_from_history([]), [])

  def test_tool_call_results_ids_match_ai_tool_call_ids(self):
    """The viewer pairs responses to calls by id — so the derived
    tool_call_results ids must equal the ai messages' tool_call ids exactly."""
    history = [
        {
            "type": "ai",
            "data": {"tool_calls": [{"id": "x1", "name": "a", "args": {}}]},
        },
        {"type": "tool", "data": {"tool_call_id": "x1", "content": "r"}},
        {
            "type": "ai",
            "data": {"tool_calls": [{"id": "x2", "name": "b", "args": {}}]},
        },
        {"type": "tool", "data": {"tool_call_id": "x2", "content": "r"}},
    ]
    ai_ids = [
        tc["id"]
        for m in history
        if m["type"] == "ai"
        for tc in m["data"]["tool_calls"]
    ]
    self.assertEqual(
        [c["id"] for c in tool_call_results_from_history(history)], ai_ids
    )

  def test_ignores_non_message_entries(self):
    """The final ExecutionResult entry (no `type`) must not be misread."""
    history = [
        {
            "type": "ai",
            "data": {"tool_calls": [{"id": "c1", "name": "foo", "args": {}}]},
        },
        {"type": "tool", "data": {"tool_call_id": "c1", "content": "R1"}},
        {
            "no_of_executions": 1,
            "tool_call_results": [],
        },  # ExecutionResult entry
    ]
    fc = tool_call_results_from_history(history)
    self.assertEqual(len(fc), 1)
    self.assertEqual(fc[0]["id"], "c1")

  def test_build_execution_history_preserves_parallel_calls(self):
    source = [
        {
            "type": "ai",
            "data": {
                "tool_calls": [
                    {"id": "c1", "name": "foo", "args": {"a": 1}},
                    {"id": "c2", "name": "bar", "args": {"b": 2}},
                ]
            },
        },
        {"type": "tool", "data": {"tool_call_id": "c1", "content": "R1"}},
        {"type": "tool", "data": {"tool_call_id": "c2", "content": "R2"}},
    ]

    history = build_execution_history(
        source,
        program_execution=1,
        final_assertion_passed=True,
        final_assertion_errors=[],
        elapsed_time="00:01 minutes",
    )

    self.assertEqual(len(source), 3)
    self.assertEqual(
        [c["id"] for c in history[-1]["tool_call_results"]], ["c1", "c2"]
    )
    self.assertEqual(
        [c["response"] for c in history[-1]["tool_call_results"]], ["R1", "R2"]
    )
    self.assertTrue(history[-1]["execution_successful"])

  def test_build_execution_history_adds_abort_marker(self):
    history = build_execution_history(
        [{"type": "human", "data": {"content": "hello"}}],
        program_execution=2,
        final_assertion_passed=False,
        final_assertion_errors=["not reached"],
        elapsed_time="00:02 minutes",
        model_execution_error="turn timed out",
    )

    self.assertEqual(history[-2]["type"], "system")
    self.assertEqual(
        history[-2]["data"]["content"], "[run aborted] turn timed out"
    )
    self.assertEqual(history[-1]["other_errors"], "turn timed out")


if __name__ == "__main__":
  unittest.main()
