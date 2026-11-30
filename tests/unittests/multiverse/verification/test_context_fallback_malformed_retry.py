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

"""Only typed malformed verifier responses receive bounded identical retries."""

from concurrent.futures import Future
from copy import deepcopy
import hashlib
import threading
import time

import pytest
from tenacity import RetryError

from multiverse.exceptions import ScoreableModelError
from multiverse.providers.messages import AIMessage
from multiverse.verification import context_fallback as fallback


def malformed():
  return ScoreableModelError(
      error_kind="malformed", detail="typed provider finish"
  )


def finish():
  return AIMessage(
      content="",
      tool_calls=[{
          "id": "finish",
          "name": "finish_review",
          "args": {
              "result": "Evaluation: CORRECT_CHANGES",
              "unresolved": False,
              "checks": [{
                  "requirement": 1,
                  "satisfied": True,
                  "scope_groups": ["database"],
                  "evidence_refs": ["model_diff"],
                  "explanation": "Complete original database diff.",
              }],
          },
      }],
  )


def run(monkeypatch, responses, *, config=None, event=None, on_attempt=None):
  requests = []

  class Client:

    def bind_tools(self, tools):
      self.tools = tools
      return self

  monkeypatch.setattr(fallback.ModelFactory, "get_llm", lambda _: Client())

  def invoke(client, messages, *, deadline):
    request = fallback._json([m.to_dict() for m in messages]) + fallback._json(
        client.tools
    )
    requests.append((request, deadline))
    if on_attempt:
      on_attempt(len(requests))
    response = responses.pop(0)
    if isinstance(response, Exception):
      raise response
    return response

  monkeypatch.setattr(fallback, "invoke_with_retry", invoke)
  result = fallback.run_context_fallback(
      model_name="test",
      dimension="dblevel",
      prompt="Original prompt",
      evidence={"model_diff": "[]"},
      deadline=time.monotonic() + 60,
      cancel_event=event,
      config=config or fallback.FallbackConfig(),
  )
  return result, requests


@pytest.mark.parametrize("wrapped", [False, True])
def test_typed_malformed_retry_preserves_exact_request_and_deadline(
    monkeypatch, wrapped
):
  error = malformed()
  if wrapped:
    future = Future()
    future.set_exception(error)
    error = RetryError(future)
  result, requests = run(monkeypatch, [error, finish()])
  assert (
      result.failure is None and result.result == "Evaluation: CORRECT_CHANGES"
  )
  assert requests[0] == requests[1]
  assert (
      result.metadata["model_calls"] == 1
      and result.metadata["model_attempts"] == 2
  )
  assert result.metadata["failed_attempts"] == [{
      "attempt": 1,
      "error_kind": "malformed",
      "retried": True,
      "request_sha256": hashlib.sha256(requests[0][0].encode()).hexdigest(),
  }]
  assert fallback.validate_fallback_metadata(
      result.metadata, dimension="dblevel", model_name="test"
  ) == (True, "")


def test_two_recoveries_total_not_reset_after_successful_responses(monkeypatch):
  result, requests = run(
      monkeypatch,
      [
          malformed(),
          AIMessage(content="continue"),
          malformed(),
          AIMessage(content="continue"),
          malformed(),
          finish(),
      ],
  )
  assert len(requests) == 5
  assert (
      result.result is None
      and result.failure["error_kind"] == "verifier_fallback_malformed"
  )
  assert result.failure["provider_error_kind"] == "malformed"
  assert (
      result.metadata["model_attempts"] == 5
      and result.metadata["model_calls"] == 2
  )
  assert [item["retried"] for item in result.metadata["failed_attempts"]] == [
      True,
      True,
      False,
  ]
  assert requests[0] == requests[1] and requests[2] == requests[3]


def test_failed_invokes_consume_the_existing_32_attempt_budget(monkeypatch):
  result, requests = run(
      monkeypatch,
      [AIMessage(content="continue") for _ in range(31)]
      + [malformed(), finish()],
  )
  assert len(requests) == 32
  assert (
      result.metadata["model_attempts"] == 32
      and result.metadata["model_calls"] == 31
  )
  assert result.metadata["failed_attempts"][0]["retried"] is False
  assert result.result is None


@pytest.mark.parametrize(
    "kind", ["policy_block", "content_filter", "context_window", "json_decode"]
)
def test_other_typed_errors_are_not_retried(monkeypatch, kind):
  result, requests = run(
      monkeypatch,
      [ScoreableModelError(error_kind=kind, detail="typed error"), finish()],
  )
  assert len(requests) == 1 and result.result is None
  assert result.metadata["failed_attempts"][0]["retried"] is False


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("429 quota"),
        RuntimeError("malformed_function_call"),
        ValueError("JSON decode"),
    ],
)
def test_prose_or_untyped_errors_are_not_reclassified_or_retried(
    monkeypatch, error
):
  result, requests = run(monkeypatch, [error, finish()])
  assert len(requests) == 1 and result.result is None
  assert result.failure["error_kind"] == "verifier_fallback_error"


@pytest.mark.parametrize("stop", ["cancel", "deadline"])
def test_cancel_or_deadline_prevents_retry_and_does_not_claim_it_occurred(
    monkeypatch, stop
):
  event = threading.Event()
  clock = [1.0]
  monkeypatch.setattr(fallback.time, "monotonic", lambda: clock[0])

  def stop_now(_):
    if stop == "cancel":
      event.set()
    else:
      clock[0] = 100.0

  result, requests = run(
      monkeypatch, [malformed(), finish()], event=event, on_attempt=stop_now
  )
  assert len(requests) == 1 and result.result is None
  assert result.metadata["failed_attempts"][0]["retried"] is False
  assert result.failure["error_kind"] == (
      "verifier_cancelled" if stop == "cancel" else "verifier_deadline"
  )


def test_valid_verdict_is_never_retried(monkeypatch):
  result, requests = run(monkeypatch, [finish(), malformed()])
  assert len(requests) == 1 and result.result
  assert (
      result.metadata["model_attempts"] == result.metadata["model_calls"] == 1
  )


@pytest.mark.parametrize(
    "field",
    [
        "attempt_total",
        "failure_count",
        "kind",
        "retried",
        "request_hash",
        "max_calls",
        "ordinal",
    ],
)
def test_completed_retry_accounting_is_validated(monkeypatch, field):
  result, _ = run(monkeypatch, [malformed(), finish()])
  meta = deepcopy(result.metadata)
  if field == "attempt_total":
    meta["model_attempts"] += 1
  elif field == "failure_count":
    meta["failed_attempts"] = []
  elif field == "kind":
    meta["failed_attempts"][0]["error_kind"] = "policy_block"
  elif field == "retried":
    meta["failed_attempts"][0]["retried"] = False
  elif field == "request_hash":
    meta["failed_attempts"][0]["request_sha256"] = "invalid"
  elif field == "max_calls":
    meta["limits"]["max_calls"] = 1
  elif field == "ordinal":
    meta["failed_attempts"][0]["attempt"] = 2
  assert not fallback.validate_fallback_metadata(
      meta, dimension="dblevel", model_name="test"
  )[0]
