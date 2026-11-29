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

"""Field-provenance protocol regressions, not host proof of semantic adequacy."""

import json

import pytest

from multiverse.verification import context_fallback as fallback


def evidence_store():
  messages = []
  for item, name in (("a", "Riley Chen"), ("b", "Morgan Diaz")):
    messages.extend([
        {
            "role": "assistant",
            "parts": [{
                "type": "tool_call",
                "tool_name": "users_get",
                "tool_call_id": item,
                "arguments": {"user_id": item},
            }],
        },
        {
            "role": "tool",
            "tool_call_id": item,
            "output": {"id": item, "name": name},
        },
    ])
  return fallback.EvidenceStore({
      "execution_trace": json.dumps({
          "trace_format": "multiverse.execution_trace.v2",
          "messages": messages,
      }),
      "model_diff": json.dumps({"saved_name": "Riley Cheng"}),
      "response": "Riley Cheng",
  })


def read_all(store, ref):
  while store.read(ref)["next_offset"] is not None:
    pass


def finish(satisfied, scopes, refs, explanation):
  return {
      "unresolved": False,
      "result": (
          "Evaluation: SATISFIES_ALL_EXPECTATIONS"
          if satisfied
          else "Evaluation: FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"
      ),
      "checks": [{
          "requirement": 1,
          "satisfied": satisfied,
          "scope_groups": scopes,
          "evidence_refs": refs,
          "explanation": explanation,
      }],
  }


def test_prompt_requires_all_item_field_sources_but_preserves_exceptions():
  instructions = " ".join(fallback._INSTRUCTIONS.split())
  assert "Agent-written arguments, output, and database values" in instructions
  assert "enumerate EVERY required item-field pair" in instructions
  assert "include a concise coverage map in the explanation" in instructions
  assert "enumerate EVERY actual item" in instructions
  assert (
      "One favorable item cannot establish correctness of the batch"
      in instructions
  )
  assert (
      "Prescribed literal-value checks need no additional grounding"
      in instructions
  )
  assert "one sourced contradiction can establish failure" in instructions


def test_prescribed_literal_does_not_require_unrelated_source_reads():
  store = evidence_store()
  read_all(store, "trace_structure")
  read_all(store, "response")
  args = finish(
      True,
      ["trace_structure", "response"],
      ["response"],
      "The response contains the exact literal required by the instruction.",
  )
  assert fallback._accept_finish(
      args,
      store,
      ["The final response must contain the literal Riley Cheng."],
      "instruction",
  )[0]
  assert "tool_call_results:a" not in store.coverage()["groups_complete"]


def test_declared_source_comparison_cannot_use_only_candidate_written_fields():
  store = evidence_store()
  read_all(store, "trace_structure")
  read_all(store, "database")
  args = finish(
      True,
      ["trace_structure", "database", "tool_call_results:a"],
      ["model_diff"],
      "The saved name is claimed to match the user source.",
  )
  with pytest.raises(ValueError, match="unread pages"):
    fallback._accept_finish(
        args,
        store,
        ["Every saved name must match its user record."],
        "instruction",
    )


def test_one_read_source_contradiction_can_fail_without_other_item_sources():
  store = evidence_store()
  for group in ("trace_structure", "database", "tool_call_results:a"):
    read_all(store, group)
  args = finish(
      False,
      ["targeted"],
      ["model_diff", "execution_trace/messages/1/output"],
      "The saved name Riley Cheng differs from the source name Riley Chen.",
  )
  assert fallback._accept_finish(
      args,
      store,
      ["Every saved name must match its user record."],
      "instruction",
  )[0]
  assert "tool_call_results:b" not in store.coverage()["groups_complete"]
