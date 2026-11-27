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

"""Tests for multiverse.harnesses.common.protocol."""

import pytest

from multiverse.harnesses.common.protocol import HarnessTurn


def _call(call_id, name):
  return {
      "name": name,
      "args": {"value": call_id},
      "id": call_id,
      "result": {"ok": call_id},
  }


def test_ordinary_turn_preserves_one_parallel_group():
  first = _call("call-a", "service_a")
  second = _call("call-b", "service_b")

  turn = HarnessTurn.from_mapping({
      "narration": "visible",
      "text": "reasoning",
      "calls": [first, second],
  })

  assert turn.narration == "visible"
  assert turn.reasoning == "reasoning"
  assert [
      [call.id for call in group] for group in turn.semantic_call_groups
  ] == [["call-a", "call-b"]]


def test_explicit_groups_own_semantic_order_without_changing_raw_call_set():
  first = _call("call-a", "service_a")
  second = _call("call-b", "service_b")

  turn = HarnessTurn.from_mapping({
      "narration": "",
      "text": "",
      # Trusted server arrival order may differ from native parallel-parent
      # order, so this list is deliberately reversed.
      "calls": [second, first],
      "semantic_call_groups": [[first], [second]],
      "native_turn_id": "assistant-turn",
  })

  assert [call.id for call in turn.semantic_calls] == ["call-a", "call-b"]
  assert turn.native_turn_id == "assistant-turn"


def test_native_activity_is_distinct_from_semantic_calls():
  turn = HarnessTurn.from_mapping({
      "narration": "",
      "text": "",
      "calls": [],
      "native_activity": [{
          "name": "exec",
          "args": {"command": "true"},
          "id": "native-a",
          "result": "",
      }],
  })

  assert turn.semantic_calls == ()
  assert turn.native_activity[0].as_content_block() == {
      "type": "native_activity",
      "tool_name": "exec",
      "arguments": {"command": "true"},
      "result": "",
      "native_call_id": "native-a",
      "counted_as_tool_call": False,
  }


def test_nested_source_mutation_cannot_rewrite_canonical_evidence():
  call = _call("call-a", "service_a")
  call["args"]["nested"] = {"values": [1]}
  call["result"]["nested"] = {"values": [2]}
  activity = {
      "name": "exec",
      "args": {"nested": [3]},
      "id": "native-a",
      "result": {"nested": [4]},
  }
  turn = HarnessTurn.from_mapping({
      "calls": [call],
      "native_activity": [activity],
  })

  call["args"]["nested"]["values"].append(99)
  call["result"]["nested"]["values"].append(99)
  activity["args"]["nested"].append(99)
  activity["result"]["nested"].append(99)

  canonical_call = turn.semantic_calls[0]
  assert canonical_call.args["nested"]["values"] == [1]
  assert canonical_call.result["nested"]["values"] == [2]
  block = turn.native_activity[0].as_content_block()
  assert block["arguments"]["nested"] == [3]
  assert block["result"]["nested"] == [4]


def test_mutating_an_export_cannot_rewrite_later_exports():
  turn = HarnessTurn.from_mapping({
      "calls": [_call("call-a", "service_a")],
      "native_activity": [{
          "name": "exec",
          "args": {"nested": [1]},
          "id": "native-a",
          "result": {"nested": [2]},
      }],
  })

  tool_call = turn.semantic_calls[0].as_tool_call()
  activity = turn.native_activity[0].as_content_block()
  tool_call["args"]["value"] = "changed"
  activity["arguments"]["nested"].append(99)
  activity["result"]["nested"].append(99)

  assert turn.semantic_calls[0].as_tool_call()["args"] == {"value": "call-a"}
  next_activity = turn.native_activity[0].as_content_block()
  assert next_activity["arguments"] == {"nested": [1]}
  assert next_activity["result"] == {"nested": [2]}


@pytest.mark.parametrize(
    "record",
    (
        {"calls": [{"name": "a", "args": {}, "id": "a"}]},
        {
            "calls": [_call("a", "a")],
            "semantic_call_groups": [[_call("b", "b")]],
            "native_turn_id": "turn",
        },
        {
            "calls": [_call("a", "original")],
            "semantic_call_groups": [[_call("a", "changed")]],
        },
        {
            "calls": [_call("a", "a"), _call("a", "a")],
        },
        {
            "calls": [_call("a", "a"), _call("b", "b")],
            "semantic_call_groups": [[_call("a", "a")], [_call("b", "b")]],
        },
    ),
)
def test_invalid_or_unpaired_turn_evidence_is_rejected(record):
  with pytest.raises(ValueError):
    HarnessTurn.from_mapping(record)
