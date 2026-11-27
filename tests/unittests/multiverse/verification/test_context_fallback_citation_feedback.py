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

"""Failed finish calls name missing evidence without granting read credit."""

from copy import deepcopy
import json

import pytest

from multiverse.verification import context_fallback as fallback


def finish(refs, groups=None):
  return {
      "unresolved": False,
      "result": "Evaluation: CORRECT_CHANGES",
      "checks": [{
          "requirement": 1,
          "satisfied": True,
          "scope_groups": groups or ["database"],
          "evidence_refs": refs,
          "explanation": "Compared all required evidence.",
      }],
  }


def rejection(store, refs, groups=None, max_bytes=65536):
  snapshot = deepcopy((store.reads, store.view_reads, store.operations))
  coverage = store.coverage()
  with pytest.raises(fallback._UnreadCitationError) as caught:
    fallback._accept_finish(finish(refs, groups), store, ["all"], "dblevel")
  output = caught.value.tool_output(max_bytes)
  assert len(fallback._json(output).encode()) <= max_bytes
  assert snapshot == (store.reads, store.view_reads, store.operations)
  assert coverage == store.coverage()
  return output


def test_mixed_unknown_complete_partial_and_unread_refs_are_precise():
  store = fallback.EvidenceStore({
      "model_diff": "abcdefghij",
      "golden_diff": "complete",
      "response": "unread",
  })
  store.read("golden_diff")
  store.read("model_diff", offset=0, length=3)
  store.read("model_diff", offset=6, length=2)
  output = rejection(
      store, ["golden_diff", "model_diff", "not_a_record", 7, "response"]
  )
  assert output["unread_citations_total"] == 4
  assert output["unread_citations"] == [
      {
          "citation_index": 1,
          "ref": "model_diff",
          "known": True,
          "complete": False,
          "chars_read": 5,
          "total_chars": 10,
          "next_unread_offset": 3,
      },
      {"citation_index": 2, "ref": "not_a_record", "known": False},
      {"citation_index": 3, "ref": 7, "known": False},
      {
          "citation_index": 4,
          "ref": "response",
          "known": True,
          "complete": False,
          "chars_read": 0,
          "total_chars": 6,
          "next_unread_offset": 0,
      },
  ]
  assert output["unread_scope_groups"] == ["database"]


def test_partially_read_tail_reports_first_gap_not_highest_offset():
  store = fallback.EvidenceStore({"model_diff": "abcdefghij"})
  store.read("model_diff", offset=7, length=3)
  output = rejection(store, ["model_diff"])
  assert output["unread_citations"][0]["next_unread_offset"] == 0
  assert output["unread_citations"][0]["chars_read"] == 3


@pytest.mark.parametrize("unknown", ["x" * 10000, {"bad": "🦆" * 10000}])
def test_oversized_invalid_refs_are_bounded_and_identified_by_index(unknown):
  store = fallback.EvidenceStore({"model_diff": "[]"})
  output = rejection(store, [unknown] * 100, max_bytes=1024)
  assert output["unread_citations_total"] == 100
  assert output["unread_citations"] == [{
      "citation_index": 0,
      "known": False,
      "details_omitted_due_to_size": True,
  }]


def test_feedback_includes_measured_per_call_aliases_and_missing_scope():
  messages = []
  for call_id in ("one", "two"):
    messages += [
        {
            "role": "assistant",
            "parts": [{
                "type": "tool_call",
                "tool_name": "lookup",
                "tool_call_id": call_id,
                "arguments": {"id": call_id},
            }],
        },
        {"role": "tool", "tool_call_id": call_id, "output": "record"},
    ]
  store = fallback.EvidenceStore({
      "execution_trace": json.dumps({
          "trace_format": "multiverse.execution_trace.v2",
          "messages": messages,
      })
  })
  for group in ("trace_structure", "tool_arguments", "tool_call_results:one"):
    while store.read(group)["next_offset"] is not None:
      pass
  output = rejection(
      store,
      [
          "execution_trace/messages/1/output",
          "execution_trace/messages/3/output",
      ],
      ["trace_structure", "tool_results:lookup"],
  )
  assert output["completed_call_result_scopes_for_cited_records"] == [
      "tool_call_results:one"
  ]
  assert output["unread_scope_groups"] == ["tool_results:lookup"]
  item = output["unread_citations"][0]
  assert item["call_result_scope"] == "tool_call_results:two"
  assert item["call_result_scope_complete"] is False
  # The reply itself cannot make the subsequent finish valid.
  rejection(
      store, ["execution_trace/messages/3/output"], ["tool_results:lookup"]
  )


def test_targeted_failure_still_requires_complete_cited_record():
  store = fallback.EvidenceStore({"model_diff": "abcdefghij"})
  args = finish(["model_diff"], ["targeted"])
  args["checks"][0]["satisfied"] = False
  args["result"] = "Evaluation: INCORRECT_CHANGES"
  with pytest.raises(fallback._UnreadCitationError) as caught:
    fallback._accept_finish(args, store, ["all"], "dblevel")
  assert caught.value.tool_output(1024)["unread_scope_groups"] == []
