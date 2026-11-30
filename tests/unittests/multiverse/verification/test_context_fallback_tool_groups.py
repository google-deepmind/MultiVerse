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

"""Exact scoped tool-result evidence, with fail-closed linkage coverage."""

import json

import pytest

from multiverse.verification.context_fallback import EvidenceStore


def call(name, call_id=None):
  part = {"type": "tool_call", "tool_name": name, "arguments": {}}
  if call_id is not None:
    part["tool_call_id"] = call_id
  return {"role": "assistant", "parts": [part]}


def result(body, call_id=None, name=None):
  event = {"role": "tool", "output": body}
  if call_id is not None:
    event["tool_call_id"] = call_id
  if name is not None:
    event["tool_name"] = name
  return event


def store(messages, max_read_bytes=16384):
  return EvidenceStore(
      {
          "execution_trace": json.dumps({
              "trace_format": "multiverse.execution_trace.v2",
              "messages": messages,
          })
      },
      max_read_bytes=max_read_bytes,
  )


def read_all(evidence, group):
  pieces = []
  while True:
    page = evidence.read("group:" + group)
    pieces.append(page["text"])
    if page["next_offset"] is None:
      return "".join(pieces)


def test_all_calls_of_exact_name_in_output_order_share_original_ledger():
  evidence = store([
      call("lookup", "one"),
      call("lookup_extra", "other"),
      call("lookup", "two"),
      result("second", "two"),
      result("unrelated", "other"),
      result("first", "one"),
  ])
  group = "tool_results:lookup"
  assert evidence.catalog()["groups"][group] == 2
  assert len(evidence.records) == evidence.catalog()["record_count"]
  rows = evidence.list_records(group=group)["records"]
  assert [row["ref"] for row in rows] == [
      "execution_trace/messages/3/output",
      "execution_trace/messages/5/output",
  ]
  assert all(row["group"] == "tool_results" for row in rows)
  before = evidence.coverage()["chars_total"]
  text = read_all(evidence, group)
  assert text.index('"second"') < text.index('"first"')
  assert "unrelated" not in text
  assert group in evidence.coverage()["groups_complete"]
  assert "tool_results" not in evidence.coverage()["groups_complete"]
  assert evidence.coverage()["chars_total"] == before
  consumed = evidence.coverage()["chars_read"]
  for row in rows:
    evidence.read(row["ref"])
  assert evidence.coverage()["chars_read"] == consumed
  assert evidence.search("unrelated", group=group)["literal_match_count"] == 0
  assert evidence.search("second", group=group)["literal_match_count"] == 1


def test_large_scoped_result_needs_every_page_and_marks_broad_coverage():
  evidence = store([call("lookup", "id"), result("x" * 6000, "id")], 1024)
  group = "tool_results:lookup"
  assert evidence.read("group:" + group)["next_offset"] is not None
  assert group not in evidence.coverage()["groups_complete"]
  read_all(evidence, group)
  assert group in evidence.coverage()["groups_complete"]
  assert "tool_results" in evidence.coverage()["groups_complete"]
  assert evidence.complete("execution_trace/messages/1/output")


def test_unique_explicit_name_can_link_without_id():
  evidence = store([call("lookup"), result("value", name="lookup")])
  read_all(evidence, "tool_results:lookup")
  assert "tool_results:lookup" in evidence.coverage()["groups_complete"]


def test_matching_explicit_name_and_id_link():
  evidence = store([call("lookup", "id"), result("value", "id", name="lookup")])
  read_all(evidence, "tool_results:lookup")
  assert "tool_results:lookup" in evidence.coverage()["groups_complete"]


@pytest.mark.parametrize(
    "messages",
    [
        [call("lookup", "one"), call("lookup", "two"), result("one", "one")],
        [call("lookup", "dup"), call("lookup", "dup"), result("v", "dup")],
        [call("lookup", "id"), result("v1", "id"), result("v2", "id")],
        [call("lookup"), call("lookup"), result("v", name="lookup")],
        [call("lookup", "id"), result("v", "unknown", name="lookup")],
        [call("lookup", "id"), result("v")],
        [result("v", "id"), call("lookup", "id")],
    ],
)
def test_missing_ambiguous_unmatched_or_reversed_links_never_complete(messages):
  evidence = store(messages)
  read_all(evidence, "tool_results")
  assert "tool_results:lookup" not in evidence.coverage()["groups_complete"]
  assert evidence.catalog()["scoped_tool_result_groups"]["tool_results:lookup"][
      "linkage_errors"
  ]


def test_missing_result_group_is_visible_but_never_vacuously_complete():
  evidence = store([call("lookup", "id")])
  assert evidence.catalog()["groups"]["tool_results:lookup"] == 0
  assert evidence.list_records(group="tool_results:lookup")["records"] == []
  assert "tool_results:lookup" not in evidence.coverage()["groups_complete"]
  with pytest.raises(ValueError, match="empty"):
    evidence.read("group:tool_results:lookup")


def test_conflicting_name_invalidates_both_affected_groups():
  evidence = store([call("lookup", "id"), result("v", "id", name="delete")])
  read_all(evidence, "tool_results")
  for group in ("tool_results:lookup", "tool_results:delete"):
    assert group not in evidence.coverage()["groups_complete"]
    assert evidence.catalog()["scoped_tool_result_groups"][group][
        "linkage_errors"
    ]


def test_unidentified_orphan_result_blocks_all_scoped_certification():
  evidence = store([call("lookup", "id"), result("v", "id"), result("orphan")])
  read_all(evidence, "tool_results")
  assert "tool_results:lookup" not in evidence.coverage()["groups_complete"]


def test_native_harness_results_are_not_tool_results():
  evidence = store([
      call("lookup", "id"),
      result("real result", "id"),
      {
          "role": "assistant",
          "parts": [{
              "type": "harness_activity_result",
              "activity_name": "lookup",
              "tool_name": "lookup",
              "tool_call_id": "id",
              "counted_as_tool_call": False,
              "output": "internal activity",
          }],
      },
  ])
  assert evidence.catalog()["groups"]["tool_results:lookup"] == 1
  text = read_all(evidence, "tool_results:lookup")
  assert "real result" in text and "internal activity" not in text
  assert "tool_results:lookup" in evidence.coverage()["groups_complete"]
  assert "harness_activity" not in evidence.coverage()["groups_complete"]


def test_explicit_part_name_and_id_are_used_for_typed_result_part():
  evidence = store([
      call("lookup", "id"),
      {
          "role": "assistant",
          "parts": [{
              "type": "tool_result",
              "tool_name": "lookup",
              "tool_call_id": "id",
              "output": {"answer": 42},
          }],
      },
  ])
  rows = evidence.list_records(group="tool_results:lookup")["records"]
  assert rows[0]["ref"] == "execution_trace/messages/1/parts/0/output"
  read_all(evidence, "tool_results:lookup")
  assert "tool_results:lookup" in evidence.coverage()["groups_complete"]
