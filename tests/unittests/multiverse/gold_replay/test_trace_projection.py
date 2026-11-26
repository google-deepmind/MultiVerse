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

"""Pure projection tests: no tool dispatcher or LLM is called."""

import copy
import unittest

from multiverse.gold_replay.run import project_trace


def trace_steps(grouped=True):
  steps = [
      {"text": {"content": "Please read both", "role": "USER"}},
      {"text": {"content": "I will read both", "role": "AGENT"}},
      {"function_call": {"name": "read_a", "arguments": {}}},
      {"function_call": {"name": "read_b", "arguments": {}}},
      {"function_call_response": {"name": "read_a"}},
      {"function_call_response": {"name": "read_b"}},
      {"text": {"content": "Both completed", "role": "AGENT"}},
  ]
  if grouped:
    for index in (1, 2, 3):
      steps[index]["assistant_message_id"] = 1
  return steps


def live_call(index, name, result=None, error=None):
  item = {"id": f"gold_0_{index}", "name": name, "arguments": {"actual": name}}
  if error is None:
    item["result"] = result
  else:
    item["exception"] = {"message": error}
  return item


class TestGoldTraceProjection(unittest.TestCase):

  def test_complete_group_is_constructed_directly_from_live_calls(self):
    live = [[live_call(0, "read_a", "A"), live_call(1, "read_b", "B")]]
    messages, info = project_trace(trace_steps(), live)
    self.assertTrue(info["projection_complete"])
    self.assertEqual(info["final_response_text"], "Both completed")
    self.assertEqual(messages[1]["data"]["content"], "I will read both")
    self.assertEqual(messages[1]["gold_step_indices"], [1, 2, 3])
    self.assertEqual(
        [call["name"] for call in messages[1]["data"]["tool_calls"]],
        ["read_a", "read_b"],
    )
    self.assertEqual(
        messages[1]["data"]["tool_calls"][0]["args"], {"actual": "read_a"}
    )
    self.assertEqual(
        [
            message["data"]["content"]
            for message in messages
            if message["type"] == "tool"
        ],
        ["A", "B"],
    )

  def test_partial_batch_never_adds_unexecuted_final_text(self):
    live = [[
        live_call(0, "read_a", "A"),
        live_call(1, "read_b", error="interrupted"),
    ]]
    messages, info = project_trace(trace_steps(), live)
    self.assertFalse(info["projection_complete"])
    self.assertIsNone(info["final_response_text"])
    self.assertNotIn("Both completed", [m["data"]["content"] for m in messages])
    self.assertTrue(messages[1]["gold_partial_batch"])
    self.assertEqual(messages[1]["gold_step_indices"], [1, 2])
    self.assertEqual(len(messages[1]["data"]["tool_calls"]), 1)

  def test_no_live_batches_does_not_fabricate_group_or_final_response(self):
    messages, info = project_trace(trace_steps(), [])
    self.assertEqual([m["type"] for m in messages], ["human"])
    self.assertFalse(info["projection_complete"])
    self.assertIsNone(info["final_response_text"])

  def test_result_before_binding_exception_is_retained_but_not_completed(self):
    call = live_call(0, "read_a", "A")
    call["exception"] = {"message": "ambiguous returned ID"}
    messages, info = project_trace(trace_steps(), [[call]])
    self.assertEqual(messages[-1]["type"], "tool")
    self.assertEqual(messages[-1]["data"]["content"], "A")
    self.assertFalse(info["projection_complete"])

  def test_ungrouped_plan_remains_separate_from_call_batch(self):
    live = [[live_call(0, "read_a", "A"), live_call(1, "read_b", "B")]]
    messages, _ = project_trace(trace_steps(grouped=False), live)
    self.assertEqual(messages[1]["data"]["content"], "I will read both")
    self.assertEqual(messages[1]["data"]["tool_calls"], [])
    self.assertEqual(messages[2]["data"]["content"], "")
    self.assertEqual(len(messages[2]["data"]["tool_calls"]), 2)

  def test_source_bytes_and_live_records_are_unchanged(self):
    steps = trace_steps()
    live = [[live_call(0, "read_a", "A"), live_call(1, "read_b", "B")]]
    before = copy.deepcopy((steps, live))
    project_trace(steps, live)
    self.assertEqual((steps, live), before)

  def test_extra_batch_and_extra_call_are_rejected(self):
    for live in (
        [[live_call(0, "read_a"), live_call(1, "read_b")], []],
        [[
            live_call(0, "read_a"),
            live_call(1, "read_b"),
            live_call(2, "read_c"),
        ]],
    ):
      with self.assertRaisesRegex(
          ValueError, "more call batches|invalid call count"
      ):
        project_trace(trace_steps(), live)

  def test_live_id_or_name_mismatch_is_rejected(self):
    for key in ("id", "name"):
      call = live_call(0, "read_a", "A")
      call[key] = "incorrect"
      with self.assertRaisesRegex(ValueError, "does not match"):
        project_trace(trace_steps(), [[call]])

  def test_no_call_after_interruption(self):
    live = [[
        live_call(0, "read_a", error="interrupted"),
        live_call(1, "read_b", "B"),
    ]]
    with self.assertRaisesRegex(ValueError, "continues after"):
      project_trace(trace_steps(), live)

  def test_result_requires_actual_arguments(self):
    call = live_call(0, "read_a", "A")
    del call["arguments"]
    with self.assertRaisesRegex(ValueError, "executed arguments"):
      project_trace(trace_steps(), [[call]])


if __name__ == "__main__":
  unittest.main()
