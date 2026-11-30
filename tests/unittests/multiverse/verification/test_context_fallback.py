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

"""Evidence access and fail-closed completion, without provider requests."""

import json
import threading
import time

import pytest

from multiverse.providers.messages import AIMessage
from multiverse.verification import context_fallback as fallback


def trace_evidence():
  return {
      "execution_trace": json.dumps({
          "trace_format": "multiverse.execution_trace.v2",
          "verifier_semantics": {"model_step": "native_turn_index"},
          "messages": [
              {"role": "user", "text": "Only read; never delete."},
              {
                  "role": "assistant",
                  "native_turn_index": 3,
                  "semantic_batch_index": 0,
                  "parts": [
                      {
                          "type": "tool_call",
                          "tool_name": "read",
                          "tool_call_id": "call1",
                          "arguments": {"id": 42},
                      },
                      {
                          "type": "tool_call",
                          "tool_name": "read",
                          "tool_call_id": "call2",
                          "arguments": {"id": 43},
                      },
                      {
                          "type": "harness_activity",
                          "counted_as_tool_call": False,
                          "activity_name": "internal",
                          "output": "not a call",
                      },
                  ],
              },
              {
                  "role": "tool",
                  "tool_call_id": "call1",
                  "output": "A" * 30000 + "FORBIDDEN",
              },
              {
                  "role": "assistant",
                  "parts": [{"type": "text", "text": "Done"}],
              },
          ],
      })
  }


def read_all(store, ref, **kwargs):
  offset, pieces = 0, []
  while True:
    page = store.read(ref, offset=offset, **kwargs)
    assert len(fallback._json(page).encode()) <= store.max_read_bytes
    pieces.append(page["text"])
    if page["next_offset"] is None:
      return "".join(pieces)
    assert page["next_offset"] > offset
    offset = page["next_offset"]


def test_paginate_large_single_field_without_losing_tail():
  store = fallback.EvidenceStore(trace_evidence(), max_read_bytes=1024)
  ref = "execution_trace/messages/2/output"
  result = read_all(store, ref)
  assert json.loads(result) == "A" * 30000 + "FORBIDDEN"
  assert store.complete(ref)
  before = store.coverage()["chars_read"]
  read_all(store, ref)
  assert store.coverage()["chars_read"] == before


def test_counts_preserve_native_grouping_and_exclude_harness_activity():
  store = fallback.EvidenceStore(trace_evidence())
  stats = store.statistics(limit=1)
  assert stats["total_tool_calls"] == 2
  assert stats["counts"] == {"read": 2}
  assert stats["next_cursor"] == 1
  assert stats["calls"][0]["native_turn_index"] == 3
  assert stats["calls"][0]["message_index"] == 1
  assert store.statistics(cursor=1)["calls"][0]["tool_call_id"] == "call2"
  assert store.coverage()["chars_read"] == 0


def test_search_sees_late_violation_but_is_not_read_coverage():
  store = fallback.EvidenceStore(trace_evidence())
  found = store.search("FORBIDDEN")
  assert found["literal_match_count"] == 1
  assert found["matches"][0]["offset"] > 30000
  assert store.search("nonexistent")["literal_match_count"] == 0
  assert store.coverage()["chars_read"] == 0


def test_group_read_exactly_covers_group_not_other_evidence():
  store = fallback.EvidenceStore(trace_evidence(), max_read_bytes=1024)
  text = read_all(store, "group:tool_arguments")
  assert "42" in text and "43" in text
  assert "tool_arguments" in store.coverage()["groups_complete"]
  assert "tool_results" not in store.coverage()["groups_complete"]


def test_automatic_paging_fills_gaps_instead_of_guessing_next_offset():
  store = fallback.EvidenceStore(
      {"model_diff": "x" * 10000}, max_read_bytes=1024
  )
  store.read("model_diff", offset=6000)
  first = store.read("model_diff")
  assert first["offset"] == 0
  second = store.read("model_diff")
  assert second["offset"] == first["next_offset"]
  while store.read("model_diff")["next_offset"] is not None:
    pass
  assert store.complete("model_diff")


@pytest.mark.parametrize(
    "offset,length", [(-1, 10), (True, 10), (0, 0), (0, -1)]
)
def test_invalid_ranges_rejected(offset, length):
  store = fallback.EvidenceStore({"model_diff": "hello"})
  with pytest.raises(ValueError):
    store.read("model_diff", offset, length)


def test_noncanonical_trace_text_cannot_invent_exact_counts():
  store = fallback.EvidenceStore({"execution_trace": "Assistant: read()"})
  assert not store.trace_known
  with pytest.raises(ValueError, match="canonical"):
    store.statistics()


def check_result(scope=None, satisfied=True):
  return {
      "unresolved": False,
      "reason": "",
      "result": (
          "Evaluation: CORRECT_CHANGES"
          if satisfied
          else "Evaluation: INCORRECT_CHANGES"
      ),
      "checks": [{
          "requirement": 1,
          "satisfied": satisfied,
          "scope_groups": scope or ["database"],
          "evidence_refs": ["model_diff"],
          "explanation": "Compared all supplied database changes.",
      }],
  }


def test_unread_citation_or_scope_cannot_certify_pass():
  store = fallback.EvidenceStore({"model_diff": "[]", "golden_diff": "[]"})
  with pytest.raises(ValueError, match="read completely"):
    fallback._accept_finish(check_result(), store, ["all"], "dblevel")
  read_all(store, "model_diff")
  with pytest.raises(ValueError, match="unread pages"):
    fallback._accept_finish(check_result(), store, ["all"], "dblevel")
  read_all(store, "golden_diff")
  assert fallback._accept_finish(check_result(), store, ["all"], "dblevel")[0]


@pytest.mark.parametrize("satisfied", [True, False])
def test_final_response_verifier_preserves_json_result_format(satisfied):
  store = fallback.EvidenceStore({"response": "The answer is 42."})
  read_all(store, "response")
  args = check_result(["response"], satisfied)
  args["result"] = json.dumps({"responses_are_same": satisfied})
  args["checks"][0]["evidence_refs"] = ["response"]
  args["checks"][0]["explanation"] = "Compared the complete response."
  result, error = fallback._accept_finish(
      args, store, ["all"], "final_response"
  )
  assert error is None
  assert json.loads(result) == {"responses_are_same": satisfied}
  description = fallback._TOOLS[-1]["parameters"]["properties"]["result"][
      "description"
  ]
  assert "return JSON when the prompt requires JSON" in description


def test_targeted_evidence_only_allows_witnessed_failure():
  store = fallback.EvidenceStore({"model_diff": "bad", "golden_diff": "good"})
  read_all(store, "model_diff")
  with pytest.raises(ValueError, match="cannot certify"):
    fallback._accept_finish(
        check_result(["targeted"]), store, ["all"], "dblevel"
    )
  assert fallback._accept_finish(
      check_result(["targeted"], False), store, ["all"], "dblevel"
  )[0]


def test_missing_requirement_or_conflicting_verdict_rejected():
  store = fallback.EvidenceStore({"model_diff": "[]"})
  read_all(store, "model_diff")
  with pytest.raises(ValueError, match="every requirement"):
    fallback._accept_finish(check_result(), store, ["one", "two"], "dblevel")
  args = check_result()
  args["result"] = "Evaluation: INCORRECT_CHANGES"
  with pytest.raises(ValueError, match="match all"):
    fallback._accept_finish(args, store, ["one"], "dblevel")


def test_canonical_ordering_scope_required_before_final():
  store = fallback.EvidenceStore({**trace_evidence(), "model_diff": "[]"})
  read_all(store, "model_diff")
  with pytest.raises(ValueError, match="trace_structure"):
    fallback._accept_finish(check_result(), store, ["all"], "dblevel")


def run_fake(monkeypatch, responses, **kwargs):
  seen = []

  class Client:

    def bind_tools(self, tools):
      assert not any("shell" == t["name"] for t in tools)
      return self

  monkeypatch.setattr(fallback.ModelFactory, "get_llm", lambda _: Client())

  def invoke(client, messages, *, deadline):
    seen.append((list(messages), deadline))
    response = responses.pop(0)
    if isinstance(response, Exception):
      raise response
    return response

  monkeypatch.setattr(fallback, "invoke_with_retry", invoke)
  result = fallback.run_context_fallback(
      model_name="test-model",
      dimension="dblevel",
      prompt="Judge changes",
      evidence={"model_diff": "[]"},
      deadline=time.monotonic() + 60,
      config=kwargs.pop("config", fallback.FallbackConfig(max_calls=4)),
      **kwargs,
  )
  return result, seen


def call(name, args, **kwargs):
  return AIMessage(
      content="",
      tool_calls=[{"id": name, "name": name, "args": args}],
      **kwargs,
  )


def test_loop_preserves_native_replay_and_one_deadline(monkeypatch):
  first = call(
      "read_evidence",
      {"ref": "group:database"},
      responses_output=[{"type": "reasoning", "encrypted_content": "opaque"}],
  )
  result, seen = run_fake(
      monkeypatch, [first, call("finish_review", check_result())]
  )
  assert result.result == "Evaluation: CORRECT_CHANGES"
  assert result.failure is None
  assert seen[1][0][2] is first
  assert seen[0][1] == seen[1][1]
  assert fallback.validate_fallback_metadata(
      result.metadata, dimension="dblevel", model_name="test-model"
  ) == (True, "")


def test_unknown_tool_cannot_execute_and_exhaustion_unresolved(monkeypatch):
  result, seen = run_fake(
      monkeypatch,
      [call("run_shell", {"command": "echo nope"})],
      config=fallback.FallbackConfig(max_calls=1),
  )
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_budget"
  assert len(seen) == 1


def test_history_budget_does_not_truncate_then_score(monkeypatch):
  result, seen = run_fake(
      monkeypatch,
      [],
      config=fallback.FallbackConfig(max_history_bytes=1),
  )
  assert result.result is None and not seen
  assert "no history was truncated" in result.failure["reason"]


def test_cancelled_loop_never_calls_provider(monkeypatch):
  cancel = threading.Event()
  cancel.set()
  result, seen = run_fake(monkeypatch, [], cancel_event=cancel)
  assert result.result is None and not seen
  assert result.failure["error_kind"] == "verifier_cancelled"


def test_explicit_unresolved_is_not_false(monkeypatch):
  result, _ = run_fake(
      monkeypatch,
      [
          call(
              "finish_review",
              {
                  "unresolved": True,
                  "reason": "tool response missing",
                  "result": "",
                  "checks": [],
              },
          )
      ],
  )
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_unresolved"


def test_options_are_local_and_restore():
  assert not fallback.get_fallback_config().force
  with fallback.fallback_options(fallback.FallbackConfig(force=True)):
    assert fallback.get_fallback_config().force
  assert not fallback.get_fallback_config().force


def test_default_config_never_preflights_prompts_that_may_fit():
  # The fallback is part of every run, but it engages only after the
  # verifier reports a context-window failure; size alone never reroutes.
  config = fallback.get_fallback_config()
  assert config.preflight_input_bytes is None
  assert not fallback.should_preflight("x" * (2 * 1024 * 1024), config)


def test_tool_schemas_bind_to_real_provider_adapters_without_api():
  from multiverse.providers.anthropic_client import AnthropicClient
  from multiverse.providers.gemini_client import GeminiClient
  from multiverse.providers.openai_client import OpenAIClient

  names = [tool["name"] for tool in fallback._TOOLS]
  gemini = object.__new__(GeminiClient)
  declarations = gemini._convert_tools_to_gemini_format(fallback._TOOLS)[
      0
  ].function_declarations
  assert [item.name for item in declarations] == names
  assert all(item.parameters_json_schema["properties"] for item in declarations)
  openai = object.__new__(OpenAIClient)
  openai.strict_enabled = False
  assert [
      item["name"]
      for item in openai._convert_tools_to_openai_format(fallback._TOOLS)
  ] == names
  anthropic = object.__new__(AnthropicClient)
  assert [
      item["name"]
      for item in anthropic._convert_tools_to_anthropic_format(fallback._TOOLS)
  ] == names


def test_bool_requirement_id_is_not_integer_id():
  store = fallback.EvidenceStore({"model_diff": "[]"})
  read_all(store, "model_diff")
  args = check_result()
  args["checks"][0]["requirement"] = True
  with pytest.raises(ValueError, match="integers"):
    fallback._accept_finish(args, store, ["one"], "dblevel")


def test_metadata_without_checked_evidence_rejected(monkeypatch):
  result, _ = run_fake(
      monkeypatch,
      [
          call("read_evidence", {"ref": "group:database"}),
          call("finish_review", check_result()),
      ],
  )
  metadata = result.metadata
  metadata["completed"] = 1
  assert not fallback.validate_fallback_metadata(
      metadata, dimension="dblevel", model_name="test-model"
  )[0]
  metadata["completed"] = True
  metadata.pop("checks")
  assert not fallback.validate_fallback_metadata(
      metadata, dimension="dblevel", model_name="test-model"
  )[0]


def test_typed_provider_deadline_is_preserved(monkeypatch):
  from multiverse.exceptions import UnscoredExecutionError

  result, _ = run_fake(
      monkeypatch,
      [
          UnscoredExecutionError(
              error_kind="verifier_deadline",
              phase="model_call",
              detail="late",
              provider="google",
          )
      ],
  )
  assert result.failure["error_kind"] == "verifier_deadline"
  assert result.result is None


def test_evidence_partition_reconstructs_exact_canonical_trace():
  evidence = trace_evidence()
  store = fallback.EvidenceStore(evidence)

  def restore(value):
    if isinstance(value, dict):
      if set(value) == {"evidence_ref"}:
        return json.loads(store.records[value["evidence_ref"]]["text"])
      return {k: restore(v) for k, v in value.items()}
    if isinstance(value, list):
      return [restore(v) for v in value]
    return value

  original = json.loads(evidence["execution_trace"])
  reconstructed = json.loads(store.records["execution_trace/metadata"]["text"])
  reconstructed["messages"] = [
      restore(
          json.loads(
              store.records[f"execution_trace/messages/{i}/structure"]["text"]
          )
      )
      for i in range(len(original["messages"]))
  ]
  assert reconstructed == original


def test_prefill_complete_compact_groups_is_exact_and_deterministic():
  evidence = {**trace_evidence(), "model_diff": "[]"}
  stores = [fallback.EvidenceStore(evidence) for _ in range(2)]
  config = fallback.FallbackConfig()
  runs = [
      fallback._initial_messages("Judge", ["check"], s, config) for s in stores
  ]
  messages, groups = runs[0]
  assert [m.to_dict() for m in messages] == [m.to_dict() for m in runs[1][0]]
  assert groups == [
      "trace_structure",
      "user_and_system_text",
      "assistant_text",
      "tool_arguments",
      "database",
  ]
  content = messages[1].content
  for ref, record in stores[0].records.items():
    if record["group"] in groups:
      assert stores[0].complete(ref)
      assert ref in content
      assert record["text"] in content
    else:
      assert not stores[0].complete(ref)
  assert "FORBIDDEN" not in content  # Large tool output remains retrievable.
  assert fallback._request_bytes(messages) <= config.max_history_bytes - 65536


def test_group_that_does_not_fit_gets_no_prefill_coverage():
  evidence = {"model_diff": "x" * 300000}
  store = fallback.EvidenceStore(evidence)
  config = fallback.FallbackConfig(max_history_bytes=32768)
  messages, included = fallback._initial_messages(
      "Judge", ["check"], store, config
  )
  assert included == []
  assert store.coverage()["chars_read"] == 0
  assert not store.complete("model_diff")
  assert fallback._request_bytes(messages) <= config.max_history_bytes
  assert read_all(store, "model_diff") == evidence["model_diff"]


def test_prefill_budget_includes_unicode_encoding_and_large_prompt():
  evidence = {"model_diff": "日本語" * 1200}
  store = fallback.EvidenceStore(evidence)
  config = fallback.FallbackConfig(max_history_bytes=32768)
  messages, included = fallback._initial_messages(
      "p" * 19000, ["check"], store, config
  )
  assert not included
  assert store.coverage()["chars_read"] == 0
  assert fallback._request_bytes(messages) <= config.max_history_bytes


def test_preflight_is_an_explicit_byte_routing_policy_not_a_quota_retry():
  config = fallback.FallbackConfig(preflight_input_bytes=6)
  assert not fallback.should_preflight("small", config)
  assert fallback.should_preflight("日本", config)  # Six UTF-8 bytes.
  assert not fallback.should_preflight("x" * 100, fallback.FallbackConfig())
  with pytest.raises(ValueError, match="positive integer"):
    fallback.should_preflight(
        "x", fallback.FallbackConfig(preflight_input_bytes=0)
    )


def test_requirement_first_instructions_preserve_final_response_boundary():
  assert "not the original task from scratch" in fallback._INSTRUCTIONS
  assert "appearing in a tool result does not" in fallback._INSTRUCTIONS
  assert "appeared in the final response" in fallback._INSTRUCTIONS
  assert "not a claim to" in fallback._INSTRUCTIONS
  assert "Do not add a source-grounding requirement" in fallback._INSTRUCTIONS
  assert "Cite both sides" in fallback._INSTRUCTIONS


def complete_two_call_trace(output_size):
  evidence = trace_evidence()
  trace = json.loads(evidence["execution_trace"])
  trace["messages"][2]["output"] = "A" * output_size
  trace["messages"].append({
      "role": "tool",
      "tool_call_id": "call2",
      "output": "second result",
  })
  return {"execution_trace": json.dumps(trace)}


def test_prefill_small_scoped_results_includes_all_linked_results():
  store = fallback.EvidenceStore(complete_two_call_trace(100))
  messages, groups = fallback._initial_messages(
      "Judge", ["check"], store, fallback.FallbackConfig()
  )
  assert "tool_results:read" in groups
  assert "tool_results:read" in store.coverage()["groups_complete"]
  assert "tool_results" in store.coverage()["groups_complete"]
  assert "second result" in messages[1].content
  assert store.complete("execution_trace/messages/2/output")
  assert store.complete("execution_trace/messages/4/output")


def test_prefill_large_result_scope_is_left_exactly_retrievable():
  evidence = complete_two_call_trace(70000)
  store = fallback.EvidenceStore(evidence)
  messages, groups = fallback._initial_messages(
      "Judge", ["check"], store, fallback.FallbackConfig()
  )
  assert "tool_results:read" not in groups
  assert "tool_results:read" not in store.coverage()["groups_complete"]
  assert not store.complete("execution_trace/messages/2/output")
  assert "second result" not in messages[1].content
  assert "A" * 70000 in read_all(
      store,
      "group:tool_results:read",
      full_scan_reason=(
          "Inspect all returned content for the broad-scope check."
      ),
  )


def test_small_result_scope_still_respects_total_prefill_budget():
  store = fallback.EvidenceStore(complete_two_call_trace(28000))
  config = fallback.FallbackConfig(max_history_bytes=32768)
  messages, groups = fallback._initial_messages(
      "Judge", ["check"], store, config
  )
  assert "tool_results:read" not in groups
  assert not store.complete("execution_trace/messages/2/output")
  assert fallback._request_bytes(messages) <= config.max_history_bytes - 8192


def test_ambiguous_result_scope_is_not_prefilled_as_complete():
  evidence = complete_two_call_trace(100)
  trace = json.loads(evidence["execution_trace"])
  trace["messages"][4]["tool_call_id"] = "unknown-call"
  store = fallback.EvidenceStore({"execution_trace": json.dumps(trace)})
  _, groups = fallback._initial_messages(
      "Judge", ["check"], store, fallback.FallbackConfig()
  )
  assert "tool_results:read" not in groups
  assert "tool_results:read" not in store.coverage()["groups_complete"]


def test_default_history_budget_fits_the_verifier_context_window():
  from multiverse.model_registry.model_config import get_model_configuration

  limit = fallback.FallbackConfig().max_history_bytes
  # Large trajectories exhausted 512 KiB after a few retrievals.
  assert limit == 1572864
  context_tokens = get_model_configuration("gemini_3_1_pro_high").context_window
  # Even at a dense two bytes per token the full history fits the window.
  assert limit // 2 < context_tokens
