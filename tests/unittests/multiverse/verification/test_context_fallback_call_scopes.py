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

"""Per-call evidence witnesses retain exact records and fail closed on links."""

import json

import pytest

from multiverse.verification import context_fallback as fallback


def call(call_id, name="lookup"):
  return {
      "role": "assistant",
      "parts": [{
          "type": "tool_call",
          "tool_name": name,
          "tool_call_id": call_id,
          "arguments": {"id": call_id},
      }],
  }


def result(call_id, body="answer", name=None):
  event = {"role": "tool", "tool_call_id": call_id, "output": body}
  if name is not None:
    event["tool_name"] = name
  return event


def store(messages, **kwargs):
  return fallback.EvidenceStore(
      {
          "execution_trace": json.dumps({
              "trace_format": "multiverse.execution_trace.v2",
              "messages": messages,
          })
      },
      **kwargs,
  )


def read_all(evidence, group):
  while evidence.read("group:" + group)["next_offset"] is not None:
    pass


def finish(
    scope="tool_call_results:one", ref="execution_trace/messages/1/output"
):
  return {
      "unresolved": False,
      "result": "Evaluation: CORRECT_CHANGES",
      "checks": [{
          "requirement": 1,
          "satisfied": True,
          "scope_groups": ["trace_structure", "tool_arguments", scope],
          "evidence_refs": [ref],
          "explanation": (
              "The exact matched call returned the required witness."
          ),
      }],
  }


def test_single_witness_uses_original_records_without_completing_other_calls():
  evidence = store([
      call("one"),
      result("one", "required witness"),
      call("two"),
      result("two", "irrelevant content" * 4000),
  ])
  scope = "tool_call_results:one"
  original_total = evidence.coverage()["chars_total"]
  assert scope not in evidence.catalog()["groups"]
  assert evidence.statistics(limit=1)["calls"][0]["result_scope"] == scope
  rows = evidence.list_records(group=scope)["records"]
  assert rows == [{
      "ref": "execution_trace/messages/1/output",
      "group": "tool_results",
      "chars": len(json.dumps("required witness")),
      "call_result_scope": scope,
      "call_result_scope_complete": False,
  }]
  for group in ("trace_structure", "tool_arguments", scope):
    read_all(evidence, group)
  complete = evidence.coverage()["groups_complete"]
  assert scope in complete
  assert "tool_call_results:two" not in complete
  assert "tool_results:lookup" not in complete
  assert "tool_results" not in complete
  assert evidence.coverage()["chars_total"] == original_total
  assert fallback._accept_finish(
      finish(), evidence, ["A call returned the required witness"], "dblevel"
  ) == ("Evaluation: CORRECT_CHANGES", None)


def test_unread_call_scope_cannot_certify_success():
  evidence = store([call("one"), result("one")])
  read_all(evidence, "trace_structure")
  read_all(evidence, "tool_arguments")
  with pytest.raises(ValueError, match="read completely"):
    fallback._accept_finish(finish(), evidence, ["witness"], "dblevel")


def test_partial_call_result_cannot_certify_success():
  evidence = store(
      [call("one"), result("one", "x" * 5000)], max_read_bytes=1024
  )
  read_all(evidence, "trace_structure")
  read_all(evidence, "tool_arguments")
  evidence.read("group:tool_call_results:one")
  assert "tool_call_results:one" not in evidence.coverage()["groups_complete"]
  with pytest.raises(ValueError, match="read completely"):
    fallback._accept_finish(finish(), evidence, ["witness"], "dblevel")
  read_all(evidence, "tool_call_results:one")
  assert fallback._accept_finish(finish(), evidence, ["witness"], "dblevel")[0]


def test_one_call_witness_does_not_grant_broad_universal_scope():
  evidence = store([
      call("one"),
      result("one", "safe"),
      call("two"),
      result("two", "violation"),
  ])
  for group in ("trace_structure", "tool_arguments", "tool_call_results:one"):
    read_all(evidence, group)
  with pytest.raises(ValueError, match="scope has unread pages"):
    fallback._accept_finish(
        finish(scope="tool_results:lookup"),
        evidence,
        ["Every lookup result is safe"],
        "dblevel",
    )


@pytest.mark.parametrize(
    "messages",
    [
        [call("one")],
        [call("one"), call("one"), result("one")],
        [call("one"), result("one", "first"), result("one", "duplicate")],
        [call("one"), result("one", name="different_tool")],
        [result("one"), call("one")],
        [call("one"), result("unknown", name="lookup")],
        [call("one"), result(None, name="lookup")],
        [call("one"), result("one"), result(None, "orphan")],
        [call("one"), result("one"), result("one", name="different_tool")],
        [call("one"), result("one"), result("unknown", name="lookup")],
    ],
)
def test_invalid_linkage_never_certifies_a_call_scope(messages):
  evidence = store(messages)
  for group in ("trace_structure", "tool_arguments", "tool_results"):
    if evidence._group_items(group):
      read_all(evidence, group)
  assert "tool_call_results:one" not in evidence.coverage()["groups_complete"]
  assert evidence.call_result_linkage_errors["tool_call_results:one"]
  assert all(
      "call_result_scope" not in row
      for row in evidence.list_records(group="tool_results")["records"]
  )
  refs = [ref for ref, _ in evidence._group_items("tool_results")]
  if refs:
    with pytest.raises(ValueError, match="scope has unread pages"):
      fallback._accept_finish(
          finish(ref=refs[0]), evidence, ["witness"], "dblevel"
      )


def test_name_only_linkage_does_not_invent_a_call_id():
  evidence = store([call(None), result(None, name="lookup")])
  assert evidence.statistics()["calls"][0]["result_scope"] is None
  assert not evidence.call_result_groups
  read_all(evidence, "tool_results:lookup")
  assert "tool_results:lookup" in evidence.coverage()["groups_complete"]


def test_another_call_missing_result_does_not_invalidate_unambiguous_witness():
  evidence = store([call("one"), result("one"), call("two")])
  read_all(evidence, "tool_call_results:one")
  assert "tool_call_results:one" in evidence.coverage()["groups_complete"]
  assert "tool_call_results:two" not in evidence.coverage()["groups_complete"]
  assert "tool_results:lookup" not in evidence.coverage()["groups_complete"]


def test_identical_payloads_never_share_coverage_across_calls():
  evidence = store([call("one"), result("one"), call("two"), result("two")])
  read_all(evidence, "tool_call_results:one")
  assert "tool_call_results:two" not in evidence.coverage()["groups_complete"]
  assert not evidence.complete("execution_trace/messages/3/output")


def test_one_matched_result_with_multiple_fields_requires_all_fields():
  message = result("one")
  message["content"] = "second field"
  evidence = store([call("one"), message])
  evidence.read("execution_trace/messages/1/output")
  assert "tool_call_results:one" not in evidence.coverage()["groups_complete"]
  evidence.read("execution_trace/messages/1/content")
  assert "tool_call_results:one" in evidence.coverage()["groups_complete"]


def test_per_call_scopes_are_not_individually_prefilled():
  evidence = store([
      call("one"),
      result("one", "small witness"),
      call("two"),
      result("two", "x" * 100000),
  ])
  config = fallback.FallbackConfig()
  messages, included = fallback._initial_messages(
      "Judge", ["Find witness"], evidence, config, initial_review=True
  )
  assert not any(group.startswith("tool_call_results:") for group in included)
  assert "tool_results:lookup" not in included
  assert not evidence.complete("execution_trace/messages/1/output")
  assert fallback._request_bytes(messages, fallback._RETRIEVAL_TOOLS) <= (
      config.max_history_bytes - fallback._PREFILL_RESERVE_BYTES
  )


def test_scope_alias_shares_canonical_cursor_and_measured_reads():
  evidence = store(
      [call("one"), result("one", "x" * 3000)], max_read_bytes=1024
  )
  scope = "tool_call_results:one"
  first = evidence.read(scope)
  assert first["ref"] == "group:" + scope
  assert first["call_result_scope_complete"] is False
  second = evidence.read("group:" + scope)
  assert second["offset"] == first["next_offset"]
  page = second
  while page["next_offset"] is not None:
    page = evidence.read(scope)
    assert len(fallback._json(page).encode()) <= evidence.max_read_bytes
  assert page["call_result_scope_complete"] is True
  assert evidence.view_reads.keys() == {"group:" + scope}
  assert all(op["ref"] == "group:" + scope for op in evidence.operations)
  assert scope in evidence.coverage()["groups_complete"]


def test_unknown_scope_alias_is_not_invented():
  evidence = store([call("one"), result("one")])
  with pytest.raises(KeyError):
    evidence.read("tool_call_results:unknown")
  assert evidence.coverage()["chars_read"] == 0


def test_raw_record_completes_and_reports_scope_without_reread():
  evidence = store([call("one"), result("one")])
  scope = "tool_call_results:one"
  for group in ("trace_structure", "tool_arguments"):
    read_all(evidence, group)
  page = evidence.read("execution_trace/messages/1/output")
  assert page["call_result_scope"] == scope
  assert page["call_result_scope_complete"] is True
  assert evidence.statistics()["calls"][0]["result_scope_complete"] is True
  assert (
      evidence.list_records(group=scope)["records"][0][
          "call_result_scope_complete"
      ]
      is True
  )
  before = evidence.coverage()["chars_read"]
  assert fallback._accept_finish(finish(), evidence, ["witness"], "dblevel")[0]
  assert evidence.coverage()["chars_read"] == before
  assert "group:" + scope not in evidence.view_reads


def test_raw_multifield_scope_is_complete_only_after_all_payloads():
  message = result("one")
  message["content"] = "another payload"
  evidence = store([call("one"), message])
  first = evidence.read("execution_trace/messages/1/output")
  assert first["call_result_scope_complete"] is False
  second = evidence.read("execution_trace/messages/1/content")
  assert second["call_result_scope_complete"] is True


def test_invalid_linkage_alias_never_reports_complete_scope():
  evidence = store([call("one"), result("one"), result("one")])
  page = evidence.read("tool_call_results:one")
  assert page["next_offset"] is None
  assert page["call_result_scope_complete"] is False
  assert "tool_call_results:one" not in evidence.coverage()["groups_complete"]


def test_unread_scope_feedback_names_missing_and_completed_scopes():
  evidence = store([
      call("one"),
      result("one", "safe"),
      call("two"),
      result("two", "violation"),
  ])
  for group in ("trace_structure", "tool_arguments"):
    read_all(evidence, group)
  evidence.read("execution_trace/messages/1/output")
  with pytest.raises(fallback._UnreadScopeError) as caught:
    fallback._accept_finish(
        finish(scope="tool_results:lookup"),
        evidence,
        ["Every result must be safe"],
        "dblevel",
    )
  feedback = caught.value.tool_output(1024)
  assert feedback["requirement"] == 1
  assert feedback["unread_scope_groups"] == ["tool_results:lookup"]
  assert feedback["completed_call_result_scopes_for_cited_records"] == [
      "tool_call_results:one"
  ]
  assert "tool_results:lookup" not in evidence.coverage()["groups_complete"]
  assert not evidence.complete("execution_trace/messages/3/output")
  assert len(fallback._json(feedback).encode()) <= 1024


def test_unread_scope_feedback_is_bounded_and_keeps_total_counts():
  groups = ["tool_call_results:" + str(i) + "x" * 100 for i in range(100)]
  feedback = fallback._UnreadScopeError(1, groups, groups).tool_output(1024)
  assert len(fallback._json(feedback).encode()) <= 1024
  assert feedback["unread_scope_groups_total"] == 100
  assert feedback["completed_call_result_scopes_total"] == 100
  assert len(feedback["unread_scope_groups"]) < 100


def test_completion_fields_fit_read_and_list_byte_budgets():
  messages = [
      event
      for i in range(10)
      for event in (
          call(str(i)),
          result(str(i), "\U0001f638" * 500),
      )
  ]
  evidence = store(messages, max_read_bytes=1024)
  listing = evidence.list_records(group="tool_results")
  assert listing["next_cursor"] is not None
  assert len(fallback._json(listing).encode()) <= 1024
  ref = listing["records"][0]["ref"]
  page = evidence.read(ref)
  assert len(fallback._json(page).encode()) <= 1024
  assert page["next_offset"] is not None
  assert page["call_result_scope_complete"] is False
