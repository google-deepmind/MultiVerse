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

"""Offline coverage and budget gates for sufficiency-first rubric reviews."""

import json
import time
from types import SimpleNamespace

import pytest

from multiverse.providers.messages import AIMessage
from multiverse.verification import context_fallback as fallback

RESULT_REF = "execution_trace/messages/2/output"
ANSWER_REF = "execution_trace/messages/3/parts/0/text"
REQUIREMENTS = ["The final response contains the returned source value."]
PASS = "Evaluation: SATISFIES_ALL_EXPECTATIONS"


def evidence():
  return {
      "execution_trace": json.dumps({
          "trace_format": "multiverse.execution_trace.v2",
          "messages": [
              {"role": "user", "text": "Report the source value."},
              {
                  "role": "assistant",
                  "native_turn_index": 0,
                  "semantic_batch_index": 0,
                  "parts": [{
                      "type": "tool_call",
                      "tool_name": "lookup",
                      "tool_call_id": "lookup1",
                      "arguments": {"id": 42},
                  }],
              },
              {
                  "role": "tool",
                  "tool_name": "lookup",
                  "tool_call_id": "lookup1",
                  "output": "source-value",
              },
              {
                  "role": "assistant",
                  "parts": [{"type": "text", "text": "source-value"}],
              },
          ],
      })
  }


def finish(*, source=False):
  return {
      "unresolved": False,
      "reason": "",
      "result": PASS,
      "checks": [{
          "requirement": 1,
          "satisfied": True,
          "scope_groups": (
              ["tool_results:lookup"] if source else ["assistant_text"]
          ),
          "evidence_refs": [RESULT_REF if source else ANSWER_REF],
          "explanation": "The complete cited record has the required value.",
      }],
  }


def request(**overrides):
  return {
      "requirement_ids": [1],
      "missing_information": "The original lookup result is not supplied.",
      **overrides,
  }


def call(name, args, **kwargs):
  return AIMessage(
      content="",
      tool_calls=[{"id": "call_" + name, "name": name, "args": args}],
      **kwargs,
  )


def run_fake(monkeypatch, responses, *, config=None, bind_hook=None):
  # Keep a small result out of the automatic prefill so retrieval is necessary
  # without making the test depend on many pages of synthetic padding.
  monkeypatch.setattr(fallback, "_PREFILL_TOOL_GROUP_MAX_BYTES", 0)
  responses = iter(responses)
  seen, bindings, factories = [], [], []

  class Client:

    def __init__(self, names=()):
      self.names = names

    def bind_tools(self, tools):
      names = tuple(tool["name"] for tool in tools)
      bindings.append(names)
      if bind_hook:
        bind_hook(names)
      # Returning a new client catches callers that ignore bind_tools' return.
      return Client(names)

  def factory(model_name):
    factories.append(model_name)
    return Client()

  def invoke(client, messages, *, deadline):
    seen.append({
        "tools": client.names,
        "messages": list(messages),
        "deadline": deadline,
    })
    return next(responses)

  monkeypatch.setattr(fallback.ModelFactory, "get_llm", factory)
  monkeypatch.setattr(fallback, "invoke_with_retry", invoke)
  result = fallback.run_context_fallback(
      model_name="test-model",
      dimension="instruction",
      prompt="Apply the supplied requirements to the original evidence.",
      evidence=evidence(),
      requirements=REQUIREMENTS,
      deadline=time.monotonic() + 60,
      config=config or fallback.FallbackConfig(max_calls=8),
  )
  return result, seen, bindings, factories


def tool_outputs(messages):
  return [
      json.loads(message.content)
      for message in messages
      if message.to_dict()["type"] == "tool"
  ]


def test_complete_prefill_can_finish_without_enabling_retrieval(monkeypatch):
  result, seen, bindings, factories = run_fake(
      monkeypatch, [call("finish_review", finish())]
  )
  assert result.result == PASS
  assert result.failure is None
  assert result.metadata["model_calls"] == 1
  assert result.metadata["evidence_requests"] == []
  assert bindings == [("finish_review", "request_more_evidence")]
  assert len(seen) == 1 and factories == ["test-model"]
  assert fallback.validate_fallback_metadata(
      result.metadata, dimension="instruction", model_name="test-model"
  ) == (True, "")


def test_request_then_read_then_finish_preserves_history_and_deadline(
    monkeypatch,
):
  first = call(
      "request_more_evidence",
      request(),
      responses_output=[{"type": "reasoning", "encrypted_content": "opaque"}],
  )
  result, seen, bindings, factories = run_fake(
      monkeypatch,
      [
          first,
          call("read_evidence", {"ref": "group:tool_results:lookup"}),
          call("finish_review", finish(source=True)),
      ],
  )
  assert result.result == PASS
  assert result.metadata["model_calls"] == 3
  assert result.metadata["evidence_requests"] == [
      {"model_call": 1, **request()}
  ]
  assert "read_evidence" not in seen[0]["tools"]
  assert "read_evidence" in seen[1]["tools"]
  assert "request_more_evidence" in seen[1]["tools"]
  assert seen[1]["messages"][2] is first
  assert len({entry["deadline"] for entry in seen}) == 1
  assert "tool_results:lookup" in result.metadata["coverage"]["groups_complete"]
  assert len(bindings) == 2 and factories == ["test-model"]


def test_request_alone_does_not_grant_read_coverage(monkeypatch):
  result, seen, _, _ = run_fake(
      monkeypatch,
      [
          call("request_more_evidence", request()),
          call("finish_review", finish(source=True)),
          call("finish_review", finish()),
      ],
  )
  assert result.result == PASS
  assert "read completely" in tool_outputs(seen[2]["messages"])[-1]["error"]
  assert (
      "tool_results:lookup" not in result.metadata["coverage"][
          "groups_complete"
      ]
  )


@pytest.mark.parametrize(
    "name,args",
    [
        ("read_evidence", {"ref": RESULT_REF}),
        ("search_evidence", {"query": "source-value"}),
        ("list_records", {}),
        ("trace_statistics", {}),
    ],
)
def test_initial_phase_rejects_undeclared_retrieval_tools(
    monkeypatch, name, args
):
  result, seen, bindings, _ = run_fake(
      monkeypatch, [call(name, args), call("finish_review", finish())]
  )
  assert result.result == PASS
  assert (
      "unavailable in this phase" in tool_outputs(seen[1]["messages"])[0][
          "error"
      ]
  )
  assert len(bindings) == 1
  assert result.metadata["evidence_requests"] == []
  assert (
      "tool_results:lookup" not in result.metadata["coverage"][
          "groups_complete"
      ]
  )


@pytest.mark.parametrize(
    "overrides",
    [
        {"requirement_ids": []},
        {"requirement_ids": [True]},
        {"requirement_ids": [0]},
        {"requirement_ids": [2]},
        {"requirement_ids": [1, 1]},
        {"requirement_ids": [1, "1"]},
        {"requirement_ids": "1"},
        {"missing_information": " "},
        {"missing_information": None},
        {"model_call": 99},
    ],
)
def test_invalid_evidence_request_cannot_change_phase(monkeypatch, overrides):
  result, seen, bindings, _ = run_fake(
      monkeypatch,
      [
          call("request_more_evidence", request(**overrides)),
          call("finish_review", finish()),
      ],
  )
  assert result.result == PASS
  assert "error" in tool_outputs(seen[1]["messages"])[0]
  assert result.metadata["evidence_requests"] == []
  assert len(bindings) == 1


def test_batched_request_cannot_enable_reads_in_same_response(monkeypatch):
  response = AIMessage(
      content="",
      tool_calls=[
          {"id": "request", "name": "request_more_evidence", "args": request()},
          {"id": "read", "name": "read_evidence", "args": {"ref": RESULT_REF}},
      ],
  )
  result, seen, bindings, _ = run_fake(
      monkeypatch, [response, call("finish_review", finish())]
  )
  outputs = tool_outputs(seen[1]["messages"])
  assert len(outputs) == 2 and all("error" in output for output in outputs)
  assert result.result == PASS
  assert result.metadata["evidence_requests"] == []
  assert len(bindings) == 1
  assert (
      "tool_results:lookup" not in result.metadata["coverage"][
          "groups_complete"
      ]
  )


def test_initial_finish_rejects_unread_citations(monkeypatch):
  result, seen, _, _ = run_fake(
      monkeypatch,
      [
          call("finish_review", finish(source=True)),
          call("finish_review", finish()),
      ],
  )
  assert result.result == PASS
  assert "read completely" in tool_outputs(seen[1]["messages"])[0]["error"]


def test_transition_does_not_reset_model_call_budget(monkeypatch):
  result, seen, bindings, _ = run_fake(
      monkeypatch,
      [call("request_more_evidence", request())],
      config=fallback.FallbackConfig(max_calls=1),
  )
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_budget"
  assert result.metadata["model_calls"] == 1
  assert len(seen) == 1 and len(bindings) == 2


def test_transition_does_not_reset_history_byte_budget(monkeypatch):
  first = call("request_more_evidence", request())
  first.content = "x" * 40000
  result, seen, bindings, _ = run_fake(
      monkeypatch,
      [first],
      config=fallback.FallbackConfig(max_history_bytes=20000),
  )
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_budget"
  assert "no history was truncated" in result.failure["reason"]
  assert result.metadata["model_calls"] == 1
  assert len(seen) == 1 and len(bindings) == 2


def test_transition_does_not_reset_deadline(monkeypatch):
  clock = [time.monotonic()]
  monkeypatch.setattr(
      fallback, "time", SimpleNamespace(monotonic=lambda: clock[0])
  )

  def bind_hook(names):
    if "read_evidence" in names:
      clock[0] += 120

  result, seen, _, _ = run_fake(
      monkeypatch,
      [call("request_more_evidence", request())],
      bind_hook=bind_hook,
  )
  assert result.result is None
  assert result.failure["error_kind"] == "verifier_deadline"
  assert result.metadata["model_calls"] == 1 and len(seen) == 1
