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

"""Runtime budgeting uses a bound adapter's exact payload, without truncation."""

from copy import deepcopy
import json
import time

import pytest

from multiverse.providers.messages import AIMessage
from multiverse.verification import context_fallback as fallback


def call(name, args, **extra):
  return AIMessage(
      content="",
      tool_calls=[{"id": name, "name": name, "args": args}],
      **extra,
  )


def finish(ref="model_diff"):
  return call(
      "finish_review",
      {
          "unresolved": False,
          "result": "Evaluation: CORRECT_CHANGES",
          "checks": [{
              "requirement": 1,
              "satisfied": True,
              "scope_groups": ["database"],
              "evidence_refs": [ref],
              "explanation": "Read the full original database diff.",
          }],
      },
  )


def run(monkeypatch, responses, counter=None, *, limit=20000):
  seen, counts = [], []

  class Client:

    def bind_tools(self, tools):
      self.tools = tools
      return self

  client = Client()
  if counter is not None:

    def count(messages):
      counts.append((list(messages), list(client.tools)))
      return counter(messages)

    client.request_payload_bytes = count
  monkeypatch.setattr(fallback.ModelFactory, "get_llm", lambda _: client)

  def invoke(bound, messages, *, deadline):
    assert bound is client
    seen.append(list(messages))
    return responses.pop(0)

  monkeypatch.setattr(fallback, "invoke_with_retry", invoke)
  result = fallback.run_context_fallback(
      model_name="test",
      dimension="dblevel",
      prompt="Judge original changes",
      evidence={"model_diff": "[]"},
      deadline=time.monotonic() + 60,
      config=fallback.FallbackConfig(max_history_bytes=limit),
  )
  return result, seen, counts


def test_exact_adapter_counter_avoids_double_charging_host_metadata(
    monkeypatch,
):
  replay = {"duplicate_host_snapshot": "x" * 30000}
  first = call("read_evidence", {"ref": "model_diff"}, **replay)
  result, seen, counts = run(monkeypatch, [first, finish()], lambda _: 1000)
  assert result.result and result.failure is None
  assert len(seen) == len(counts) == 2
  assert seen[1][2] is first  # No signatures or host snapshots were deleted.
  assert first.duplicate_host_snapshot == replay["duplicate_host_snapshot"]
  assert result.metadata["request_byte_accounting"] == "provider_sdk_payload"
  assert result.metadata["largest_host_history_bytes"] > 20000
  assert result.metadata["initial_provider_request_bytes"] == 1000
  assert result.metadata["largest_provider_request_bytes"] == 1000
  assert result.metadata["largest_request_bytes"] == 1000
  assert result.metadata["limits"]["max_history_bytes"] == 20000


def test_actual_adapter_payload_over_limit_stops_before_invoke(monkeypatch):
  result, seen, counts = run(monkeypatch, [finish()], lambda _: 20001)
  assert not seen and len(counts) == 1
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_budget"
  assert result.metadata["largest_request_bytes"] == 20001


def test_adapters_without_counter_keep_generic_conservative_budget(monkeypatch):
  first = call(
      "read_evidence", {"ref": "model_diff"}, host_snapshot="x" * 30000
  )
  result, seen, counts = run(monkeypatch, [first, finish()])
  assert len(seen) == 1 and not counts
  assert result.failure["error_kind"] == "verifier_fallback_budget"
  assert result.metadata["request_byte_accounting"] == (
      "normalized_messages_and_tools"
  )
  assert result.metadata["initial_provider_request_bytes"] is None
  assert result.metadata["largest_provider_request_bytes"] == 0
  assert result.metadata["largest_request_bytes"] == (
      result.metadata["largest_host_history_bytes"]
  )


@pytest.mark.parametrize("invalid", [None, True, -1, 0, "100"])
def test_bad_adapter_measurements_fail_closed_without_provider_call(
    monkeypatch, invalid
):
  result, seen, _ = run(monkeypatch, [finish()], lambda _: invalid)
  assert not seen and result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_error"


def test_adapter_replay_validation_error_is_not_bypassed(monkeypatch):
  def invalid(_):
    raise ValueError("Native replay mismatch")

  result, seen, _ = run(monkeypatch, [finish()], invalid)
  assert not seen and result.failure["error_kind"] == "verifier_fallback_error"


def test_precise_citation_error_reaches_judge_and_can_be_corrected(monkeypatch):
  result, seen, _ = run(monkeypatch, [finish("mistaken_ref"), finish()])
  assert result.result and result.failure is None
  reply = json.loads(seen[1][-1].content)
  assert reply["unread_citations"] == [{
      "citation_index": 0,
      "ref": "mistaken_ref",
      "known": False,
  }]
  assert reply["unread_scope_groups"] == []
  assert result.metadata["coverage"]["records_read_completely"] == 1


@pytest.mark.parametrize("provider", [False, True])
@pytest.mark.parametrize(
    "field,value",
    [
        ("request_byte_accounting", "unsupported"),
        ("prefill_byte_accounting", "unsupported"),
        ("initial_request_bytes", 0),
        ("largest_request_bytes", 30000),
        ("initial_host_history_bytes", True),
        ("largest_host_history_bytes", 0),
        ("initial_provider_request_bytes", 9),
        ("largest_provider_request_bytes", 9),
    ],
)
def test_completed_accounting_provenance_cannot_be_tampered(
    monkeypatch, provider, field, value
):
  result, _, _ = run(
      monkeypatch, [finish()], (lambda _: 1000) if provider else None
  )
  assert fallback.validate_fallback_metadata(
      result.metadata, dimension="dblevel", model_name="test"
  ) == (True, "")
  invalid = deepcopy(result.metadata)
  invalid[field] = value
  assert not fallback.validate_fallback_metadata(
      invalid, dimension="dblevel", model_name="test"
  )[0]


@pytest.mark.parametrize("cap", [True, 999, None])
def test_completed_effective_request_cannot_exceed_declared_byte_cap(
    monkeypatch, cap
):
  result, _, _ = run(monkeypatch, [finish()], lambda _: 1000)
  result.metadata["limits"]["max_history_bytes"] = cap
  assert not fallback.validate_fallback_metadata(
      result.metadata, dimension="dblevel", model_name="test"
  )[0]
