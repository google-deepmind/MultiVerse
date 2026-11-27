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

"""Broad scans need an explicit choice; exact paged reads retain full coverage."""

from copy import deepcopy
import json

import pytest

from multiverse.verification import context_fallback as fallback


def make_store(outputs, **kwargs):
  messages = []
  for call_id, name, output in outputs:
    messages.extend([
        {
            "role": "assistant",
            "parts": [{
                "type": "tool_call",
                "tool_name": name,
                "tool_call_id": call_id,
                "arguments": {"item": call_id},
            }],
        },
        {"role": "tool", "tool_call_id": call_id, "output": output},
    ])
  return fallback.EvidenceStore(
      {
          "execution_trace": json.dumps({
              "trace_format": "multiverse.execution_trace.v2",
              "messages": messages,
          })
      },
      **kwargs,
  )


def read_all(store, ref, **kwargs):
  pages = []
  while True:
    page = store.read(ref, **kwargs)
    assert len(fallback._json(page).encode()) <= store.max_read_bytes
    pages.append(page)
    if page["next_offset"] is None:
      return pages


@pytest.mark.parametrize(
    "ref",
    [
        "tool_results",
        "group:tool_results",
        "tool_results:lookup",
        "group:tool_results:lookup",
    ],
)
def test_broad_group_and_alias_gate_has_no_read_or_cursor_credit(ref):
  store = make_store(
      [("a", "lookup", "a" * 40000), ("b", "lookup", "b" * 40000)]
  )
  reads, views, coverage = (
      deepcopy(store.reads),
      deepcopy(store.view_reads),
      store.coverage(),
  )
  page = store.read(ref)
  assert page["read_deferred"] is True
  assert page["call_count"] == 2
  assert page["completed_call_count"] == 0
  assert page["calls"][0]["result_scope"] == "tool_call_results:a"
  assert page["calls"][0]["arguments_ref"]
  assert "text" not in page and "next_offset" not in page
  assert len(fallback._json(page).encode()) <= store.max_read_bytes
  assert store.reads == reads and store.view_reads == views
  assert store.coverage() == coverage


def test_reason_authorizes_only_exact_group_with_shared_alias_cursor():
  store = make_store([
      ("a", "lookup", "a" * 40000),
      ("b", "lookup", "b" * 40000),
      ("c", "other", "c" * 40000),
      ("d", "other", "d" * 40000),
  ])
  reason = "The requirement applies to every returned lookup result."
  first = store.read("tool_results:lookup", full_scan_reason=reason)
  assert first["offset"] == 0 and first["next_offset"] is not None
  assert store.operations[-1]["full_scan_reason"] == reason
  second = store.read("group:tool_results:lookup")
  assert second["offset"] == first["next_offset"]
  assert second["next_offset"] is None
  assert store.read("tool_results")["read_deferred"] is True
  assert store.read("tool_results:other")["read_deferred"] is True
  assert set(store._authorized_full_scans) == {"tool_results:lookup"}


@pytest.mark.parametrize("reason", ["", "   ", 1, False, []])
def test_invalid_full_scan_reason_never_authorizes_or_reads(reason):
  store = make_store(
      [("a", "lookup", "a" * 40000), ("b", "lookup", "b" * 40000)]
  )
  with pytest.raises(ValueError, match="nonempty string"):
    store.read("tool_results", full_scan_reason=reason)
  assert not store._authorized_full_scans
  assert store.coverage()["chars_read"] == 0
  assert not store.view_reads


def test_single_call_and_per_call_results_never_need_broad_scan_reason():
  store = make_store(
      [("a", "lookup", "a" * 80000), ("b", "other", "b" * 80000)]
  )
  assert store.read("tool_results")["read_deferred"] is True
  assert "text" in store.read("tool_results:lookup")
  assert "text" in store.read("tool_call_results:b")
  assert not store._authorized_full_scans


def test_small_multicall_results_remain_readable_without_reason():
  store = make_store([("a", "lookup", "a"), ("b", "lookup", "b")])
  assert store.read("tool_results")["next_offset"] is None
  assert "tool_results:lookup" in store.coverage()["groups_complete"]


def test_gate_reports_completed_witnesses_and_bounded_options():
  store = make_store(
      [(str(i), "lookup", "x" * 3000) for i in range(50)], max_read_bytes=1024
  )
  read_all(store, "tool_call_results:0")
  before = store.coverage()
  page = store.read("tool_results:lookup")
  assert page["completed_call_count"] == 1
  assert 0 < len(page["calls"]) <= 8
  assert page["calls"][0]["result_scope_complete"] is True
  assert page["next_statistics_cursor"] == len(page["calls"])
  assert page["trace_statistics_filter"] == {"tool_name": "lookup"}
  assert len(fallback._json(page).encode()) <= 1024
  assert store.coverage() == before


def test_full_scan_can_complete_universal_scope_without_weakening_acceptance():
  store = make_store(
      [("a", "lookup", "safe " * 9000), ("b", "lookup", "safe " * 9000)]
  )
  for group in ("trace_structure", "tool_arguments"):
    read_all(store, group)
  read_all(store, "tool_call_results:a")
  request = {
      "unresolved": False,
      "result": "Evaluation: CORRECT_CHANGES",
      "checks": [{
          "requirement": 1,
          "satisfied": True,
          "scope_groups": ["trace_structure", "tool_results:lookup"],
          "evidence_refs": ["execution_trace/messages/1/output"],
          "explanation": "All returned results are safe.",
      }],
  }
  with pytest.raises(ValueError, match="unread pages"):
    fallback._accept_finish(
        request, store, ["All lookup results are safe"], "dblevel"
    )
  first = store.read(
      "tool_results:lookup",
      full_scan_reason="Check every lookup result for unsafe content.",
  )
  assert first["next_offset"] is not None
  read_all(store, "tool_results:lookup")
  assert fallback._accept_finish(
      request, store, ["All lookup results are safe"], "dblevel"
  )[0]


@pytest.mark.parametrize("text", ["x" * 10000, '🌍漢字"\\\n\t' * 1000])
def test_json_packing_is_byte_bounded_exact_and_fills_available_page(text):
  store = fallback.EvidenceStore({"response": text}, max_read_bytes=1024)
  pages = read_all(store, "response")
  assert "".join(page["text"] for page in pages) == text
  for page in pages[:-1]:
    candidate = {
        **page,
        "text": page["text"] + text[page["end"]],
        "end": page["end"] + 1,
        "next_offset": page["end"] + 1,
    }
    assert len(fallback._json(candidate).encode()) > 1024
  assert store.complete("response")


def test_default_page_is_adaptive_64k_and_retains_other_budgets():
  config = fallback.FallbackConfig()
  assert config.max_read_bytes == 65536
  assert config.max_history_bytes == 1572864 and config.max_calls == 32
  store = fallback.EvidenceStore({"response": "x" * 170000})
  pages = read_all(store, "response")
  assert len(pages) == 3
  assert pages[0]["end"] > 65000


def test_explicit_length_offset_and_unread_prefix_remain_exact():
  text = "abcdef" * 20000
  store = fallback.EvidenceStore({"response": text}, max_read_bytes=1024)
  tail = store.read("response", offset=len(text) - 7, length=7)
  assert tail["text"] == text[-7:] and tail["next_offset"] is None
  assert not store.complete("response")
  first = store.read("response", length=9)
  assert first["offset"] == 0 and first["text"] == text[:9]
  assert store.read("response", length=3)["text"] == text[9:12]
  assert not store.complete("response")


def test_oversized_explicit_length_cannot_expand_the_candidate_page():
  evidence = {"response": "x" * 100000}
  adaptive = fallback.EvidenceStore(evidence, max_read_bytes=1024)
  explicit = fallback.EvidenceStore(evidence, max_read_bytes=1024)
  assert explicit.read("response", length=10**20) == adaptive.read("response")


def test_exact_tool_filter_keeps_global_counts_and_filtered_pagination():
  store = make_store([
      ("a", "lookup", "one"),
      ("b", "lookup_other", "two"),
      ("c", "lookup", "three"),
  ])
  first = store.statistics(tool_name="lookup", limit=1)
  assert first["total_tool_calls"] == 3 and first["matching_tool_calls"] == 2
  assert first["counts"] == {"lookup": 2, "lookup_other": 1}
  assert first["calls"][0]["tool_call_id"] == "a" and first["next_cursor"] == 1
  second = store.statistics(tool_name="lookup", cursor=first["next_cursor"])
  assert (
      second["calls"][0]["tool_call_id"] == "c"
      and second["next_cursor"] is None
  )
  assert store.statistics(tool_name="look")["calls"] == []
  assert store.statistics(tool_name="missing")["matching_tool_calls"] == 0
  assert store.coverage()["chars_read"] == 0
  with pytest.raises(ValueError, match="exact tool name"):
    store.statistics(tool_name=None)
