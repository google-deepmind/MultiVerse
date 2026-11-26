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

"""Focused contract tests for OpenCode's v1.14.48 terminal envelope."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
import requests

from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.opencode.backend import ContextWindowExceededError
from multiverse.harnesses.opencode.backend import OpenCodeProtocolError
from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime


class _Response:

  def __init__(
      self,
      payload: Any,
      *,
      error: BaseException | None = None,
      status_code: int = 200,
  ):
    self.payload = payload
    self.error = error
    self.status_code = status_code
    self.ok = status_code < 400

  def raise_for_status(self):
    if self.error is not None:
      raise self.error

  def json(self):
    if isinstance(self.payload, BaseException):
      raise self.payload
    return self.payload


class _Client:
  Timeout = requests.Timeout

  def __init__(self, response: _Response | BaseException):
    self.response = response

  def post(self, *_args, **_kwargs):
    if isinstance(self.response, BaseException):
      raise self.response
    return self.response

  def get(self, *_args, **_kwargs):
    # A completed OpenCode turn is certified from the persisted current-turn
    # session window, not only the final POST response.
    if isinstance(self.response, _Response) and isinstance(
        self.response.payload, dict
    ):
      response = _Response([self.response.payload])
      response.ok = True
      return response
    return _Response([], status_code=503)


class _NoThreadWatchdog:
  """Deterministic watchdog stand-in for usage-provenance unit tests."""

  def __init__(self, *_args, **_kwargs):
    self.last_tokens = 0
    self.last_calls = 0

  def __enter__(self):
    return self

  def __exit__(self, *_args):
    return False

  def stop(self):
    return None

  def raise_if_tripped(self, *_args, **_kwargs):
    return None


class _CachedNoThreadWatchdog(_NoThreadWatchdog):

  def __init__(self, *_args, **_kwargs):
    super().__init__()
    self.last_tokens = 33
    self.last_calls = 3


class _PrimingNoThreadWatchdog(_NoThreadWatchdog):
  """Prime once synchronously so tests can inspect the baseline contract."""

  instances = []

  def __init__(self, *_args, **kwargs):
    super().__init__()
    self._poll_usage = kwargs["poll_usage"]
    self.baseline = None
    self.__class__.instances.append(self)

  def __enter__(self):
    self.baseline = self._poll_usage()
    if self.baseline is not None:
      self.last_tokens, self.last_calls = self.baseline
    return self


class _UsageSequenceClient:
  Timeout = requests.Timeout

  def __init__(self, terminal_payload, get_responses):
    self.terminal_response = _Response(terminal_payload)
    self.get_responses = iter(get_responses)
    self.get_calls = 0

  def post(self, *_args, **_kwargs):
    return self.terminal_response

  def get(self, *_args, **_kwargs):
    self.get_calls += 1
    return next(self.get_responses)


def _get_response(payload, *, ok=True):
  return _Response(payload, status_code=200 if ok else 503)


def _runtime(
    model_ref: str = "gemini_3_1_pro_high",
) -> OpenCodeTurnRuntime:
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref=model_ref,
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  return runtime


def _terminal(
    *,
    finish: str | None = "stop",
    error: dict | None = None,
    text: str = "done",
    parts: list[dict] | None = None,
    message_id: str = "assistant-terminal",
) -> dict:
  info = {
      "id": message_id,
      "sessionID": "session-1",
      "role": "assistant",
      "time": {"created": 10, "completed": 11},
  }
  if finish is not None:
    info["finish"] = finish
  if error is not None:
    info["error"] = error
  return {
      "info": info,
      "parts": parts if parts is not None else [{"type": "text", "text": text}],
  }


def _overflow_compaction_messages() -> list[dict]:
  """A minimal OpenCode 1.14.48 automatic-overflow lineage."""
  return [
      {
          "info": {
              "id": "user-1",
              "role": "user",
              "sessionID": "session-1",
          },
          "parts": [{"type": "text", "text": "start"}],
      },
      {
          "info": {
              "id": "assistant-overflow",
              "role": "assistant",
              "sessionID": "session-1",
              "parentID": "user-1",
              "agent": "build",
              "time": {"created": 10, "completed": 11},
          },
          "parts": [],
      },
      {
          "info": {
              "id": "user-compaction",
              "role": "user",
              "sessionID": "session-1",
          },
          "parts": [{
              "id": "part-compaction",
              "messageID": "user-compaction",
              "sessionID": "session-1",
              "type": "compaction",
              "auto": True,
              "overflow": True,
          }],
      },
      {
          "info": {
              "id": "assistant-summary",
              "role": "assistant",
              "sessionID": "session-1",
              "parentID": "user-compaction",
              "summary": True,
              "mode": "compaction",
              "agent": "compaction",
              "time": {"created": 12, "completed": 13},
          },
          "parts": [
              {"type": "step-start"},
              {"type": "text", "text": "summary"},
              {"type": "step-finish"},
          ],
      },
      {
          "info": {
              "id": "assistant-final",
              "role": "assistant",
              "sessionID": "session-1",
              "parentID": "user-compaction",
              "finish": "stop",
              "time": {"created": 14, "completed": 15},
          },
          "parts": [
              {"type": "step-start"},
              {"type": "text", "text": "done"},
              {"type": "step-finish"},
          ],
      },
  ]


def _execute(payload: Any) -> tuple[str, OpenCodeTurnRuntime]:
  runtime = _runtime()
  result = runtime.execute("hello", request_client=_Client(_Response(payload)))
  return result, runtime


def _assert_unresolved(
    error: UnscoredExecutionError,
    *,
    error_kind: str,
    phase: str,
    provider: str | None = None,
    http_status: int | None = None,
) -> None:
  expected = {"error_kind": error_kind, "phase": phase}
  if provider is not None:
    expected["provider"] = provider
  if http_status is not None:
    expected["http_status"] = http_status
  assert error.unresolved_failure_record() == expected
  assert (
      provider_infra_disposition_from_exception(error, provider="google")
      is None
  )


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_turn_payload_logging_is_debug_only(log_level, caplog, capsys):
  runtime = _runtime()
  prompt, answer = "Private task request", "Private task answer"
  with caplog.at_level(
      log_level, logger="multiverse.harnesses.opencode.backend"
  ):
    result = runtime.execute(
        prompt, request_client=_Client(_Response(_terminal(text=answer)))
    )

  assert result == answer
  stdout = capsys.readouterr().out
  assert prompt not in stdout
  assert answer not in stdout
  assert (prompt in caplog.text) == (log_level == logging.DEBUG)
  assert (answer in caplog.text) == (log_level == logging.DEBUG)


def test_successful_model_text_containing_429_is_not_an_error():
  result, runtime = _execute(
      _terminal(text="The incident report contains HTTP 429 from last week.")
  )

  assert result == "The incident report contains HTTP 429 from last week."
  assert runtime.last_provider_error is None
  assert runtime.last_response_diagnostics["finish"] == "stop"


def test_completed_empty_text_part_is_a_normal_model_outcome():
  """A trusted stop with empty model text stays scoreable downstream."""
  result, runtime = _execute(_terminal(finish="stop", text=""))

  assert result == ""
  assert runtime.last_provider_error is None
  assert runtime.last_response_diagnostics["finish"] == "stop"
  assert runtime.last_response_diagnostics["text_parts"] == 1
  assert runtime.last_usage["model_calls"] == 1
  assert runtime.last_usage["model_calls_complete"] is True


def test_evidence_deadline_retains_cached_watchdog_usage(monkeypatch):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _CachedNoThreadWatchdog)
  monkeypatch.setattr(backend, "OPENCODE_EVIDENCE_DEADLINE_SECONDS", 0.001)
  messages = [
      {
          "info": {
              "id": f"assistant-{index}",
              "role": "assistant",
              "time": {"created": index, "completed": index + 1},
              "finish": "stop",
              "tokens": {"total": 11},
          },
          "parts": [
              {"type": "step-start"},
              {"type": "text", "text": "working"},
          ],
      }
      for index in range(3)
  ]
  client = _UsageSequenceClient(
      _terminal(),
      [
          _get_response([], ok=False),  # evidence request unavailable
          _get_response(messages),  # native trace resync
      ],
  )
  runtime = _runtime()

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute("hello", request_client=client)

  _assert_unresolved(
      raised.value,
      error_kind="opencode_mcp_transport_evidence_unavailable",
      phase="opencode_mcp_transport",
      provider="google",
  )
  assert runtime.last_usage["model_calls"] == 3
  assert runtime.last_usage["model_calls_complete"] is False

  assert (
      runtime.read_native_turns(has_trusted_calls=False, request_get=client.get)
      == []
  )
  assert runtime.last_usage["model_calls"] == 3
  assert runtime.last_usage["model_calls_complete"] is True


def test_terminal_post_with_stale_empty_get_retries(monkeypatch):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  terminal = _terminal()
  client = _UsageSequenceClient(
      terminal,
      [_get_response([]), _get_response([terminal])],
  )
  runtime = _runtime()

  assert runtime.execute("hello", request_client=client) == "done"
  assert client.get_calls == 2
  assert runtime.last_usage["model_calls"] == 1
  assert runtime.last_usage["model_calls_complete"] is True


def test_source_owned_overflow_compaction_is_complete_evidence(monkeypatch):
  """A recovered overflow is a real model call, not a stale placeholder."""
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  messages = _overflow_compaction_messages()
  client = _UsageSequenceClient(
      _terminal(message_id="assistant-final"),
      [
          _get_response(messages),  # exact terminal evidence
          _get_response(messages),  # native trace read
      ],
  )
  runtime = _runtime()

  assert runtime.execute("hello", request_client=client) == "done"
  assert runtime.last_usage["model_calls"] == 3
  assert runtime.last_usage["model_calls_complete"] is True

  assert (
      runtime.read_native_turns(has_trusted_calls=False, request_get=client.get)
      == []
  )
  assert runtime.assistant_base == 3
  assert runtime.last_usage["model_calls"] == 3
  assert runtime.last_usage["model_calls_complete"] is True


def test_unrelated_completed_empty_assistant_remains_unresolved(monkeypatch):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  monkeypatch.setattr(backend, "OPENCODE_EVIDENCE_DEADLINE_SECONDS", 0.001)
  empty = {
      "info": {
          "id": "assistant-empty",
          "role": "assistant",
          "sessionID": "session-1",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [],
  }
  client = _UsageSequenceClient(
      _terminal(),
      [_get_response([empty]), _get_response([empty])],
  )
  runtime = _runtime()

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute("hello", request_client=client)

  _assert_unresolved(
      raised.value,
      error_kind="opencode_mcp_transport_evidence_unavailable",
      phase="opencode_mcp_transport",
      provider="google",
  )
  assert runtime.last_usage["model_calls_complete"] is False


@pytest.mark.parametrize(
    "broken_lineage",
    [
        "unfinished-overflow",
        "not-automatic",
        "not-overflow",
        "extra-marker-part",
        "marker-not-immediate",
        "summary-parent-mismatch",
        "summary-session-mismatch",
        "duplicate-summary-child",
    ],
)
def test_unproven_overflow_lineage_remains_unresolved(
    monkeypatch, broken_lineage
):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  monkeypatch.setattr(backend, "OPENCODE_EVIDENCE_DEADLINE_SECONDS", 0.001)
  messages = _overflow_compaction_messages()
  if broken_lineage == "unfinished-overflow":
    messages[1]["info"]["time"].pop("completed")
  elif broken_lineage == "not-automatic":
    messages[2]["parts"][0]["auto"] = False
  elif broken_lineage == "not-overflow":
    messages[2]["parts"][0]["overflow"] = False
  elif broken_lineage == "extra-marker-part":
    messages[2]["parts"].append({"type": "text", "text": "not source-owned"})
  elif broken_lineage == "marker-not-immediate":
    messages.insert(
        2,
        {
            "info": {"role": "user", "sessionID": "session-1"},
            "parts": [{"type": "text", "text": "intervening"}],
        },
    )
  elif broken_lineage == "summary-parent-mismatch":
    messages[3]["info"]["parentID"] = "different-user"
  elif broken_lineage == "summary-session-mismatch":
    messages[3]["info"]["sessionID"] = "different-session"
  elif broken_lineage == "duplicate-summary-child":
    messages.append({
        "info": {
            **messages[3]["info"],
            "id": "assistant-summary-duplicate",
        },
        "parts": list(messages[3]["parts"]),
    })

  client = _UsageSequenceClient(
      _terminal(message_id="assistant-final"),
      [_get_response(messages)],
  )
  runtime = _runtime()

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute("hello", request_client=client)

  _assert_unresolved(
      raised.value,
      error_kind="opencode_mcp_transport_evidence_unavailable",
      phase="opencode_mcp_transport",
      provider="google",
  )


def test_overflow_lineage_does_not_hide_later_mcp_transport_failure(
    monkeypatch,
):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  messages = _overflow_compaction_messages()
  messages[-1]["parts"].insert(
      1,
      {
          "type": "tool",
          "tool": "multiverse_example_search",
          "callID": "call-1",
          "state": {
              "status": "error",
              "input": {"query": "test"},
              "error": "MCP transport request failed",
              "metadata": {
                  "multiverseMcpTransport": {
                      "version": 2,
                      "outcome": "rejected",
                      "category": "connection",
                  }
              },
          },
      },
  )
  client = _UsageSequenceClient(
      _terminal(message_id="assistant-final"),
      [_get_response(messages)],
  )
  runtime = _runtime()

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute("hello", request_client=client)

  _assert_unresolved(
      raised.value,
      error_kind="opencode_mcp_transport_failure",
      phase="opencode_mcp_transport",
      provider="google",
  )


def test_session_creation_auth_rejection_is_exact_pre_provider_zero():
  error_response = type("R", (), {"status_code": 401})()
  client = _Client(
      _Response(
          {},
          error=requests.HTTPError(response=error_response),
      )
  )
  runtime = _runtime()
  runtime.session_id = None

  with pytest.raises(SetupInfrastructureError):
    runtime.execute("hello", request_client=client)

  assert runtime.last_usage["model_calls"] == 0
  assert runtime.last_usage["model_calls_complete"] is True


def test_valid_empty_session_primes_zero_before_new_generation(monkeypatch):
  """An empty pre-turn session is observable zero, not missing evidence."""
  import multiverse.harnesses.opencode.backend as backend

  _PrimingNoThreadWatchdog.instances.clear()
  monkeypatch.setattr(backend, "ModelCallWatchdog", _PrimingNoThreadWatchdog)
  terminal = _terminal(
      parts=[
          {"type": "step-start"},
          {"type": "text", "text": "done"},
      ]
  )
  terminal["info"]["tokens"] = {"total": 11}
  client = _UsageSequenceClient(
      terminal,
      [
          _get_response([]),  # exact pre-turn cumulative baseline
          _get_response([terminal]),  # exact terminal evidence
      ],
  )
  runtime = _runtime()

  assert runtime.execute("hello", request_client=client) == "done"
  assert _PrimingNoThreadWatchdog.instances[0].baseline == (0, 0)
  assert runtime.last_usage["model_calls"] == 1
  assert runtime.last_usage["model_calls_complete"] is True


def test_parallel_and_unknown_part_types_are_bounded_without_text_leakage():
  secret_text = "MODEL_RESPONSE_SECRET_MUST_NOT_ENTER_DIAGNOSTICS"
  secret_type = "unknown-secret-bearing-part-type"
  parts = [
      {"type": "step-start"},
      {"type": "text", "text": secret_text},
      {"type": "text", "text": "second"},
      {"type": "reasoning", "text": "private reasoning"},
      {"type": "tool", "callID": "call-1"},
      {"type": "tool", "callID": "call-2"},
      {"type": secret_type, "payload": secret_text},
  ]

  result, runtime = _execute(_terminal(parts=parts))

  assert result == f"{secret_text}\nsecond"
  diagnostics = dict(runtime.last_response_diagnostics)
  assert diagnostics.pop("watchdog_teardown") in {
      "lt_10ms",
      "lt_100ms",
      "lt_500ms",
      "lt_join_bound",
      "join_bound",
  }
  assert diagnostics == {
      "finish": "stop",
      "error_name": None,
      "text_parts": 2,
      "text_parts_truncated": False,
      "response_parts": 7,
      "response_parts_truncated": False,
      "response_part_types": {
          "text": 2,
          "reasoning": 1,
          "tool": 2,
          "step-start": 1,
          "step-finish": 0,
          "other": 1,
      },
      "evidence_attempts": 1,
      "evidence_elapsed": "lt_100ms",
      "evidence_last": "complete",
  }
  serialized = json.dumps(runtime.last_response_diagnostics)
  assert secret_text not in serialized
  assert secret_type not in serialized


def test_response_part_diagnostics_are_capped():
  parts = [{"type": "text", "text": f"part-{index}"} for index in range(70)]

  _result, runtime = _execute(_terminal(parts=parts))

  assert runtime.last_response_diagnostics["text_parts"] == 64
  assert runtime.last_response_diagnostics["text_parts_truncated"] is True
  assert runtime.last_response_diagnostics["response_parts"] == 64
  assert runtime.last_response_diagnostics["response_parts_truncated"] is True
  assert runtime.last_response_diagnostics["response_part_types"]["text"] == 64


@pytest.mark.parametrize("finish", ["length", "content-filter"])
def test_source_owned_non_stop_finish_is_scoreable(finish):
  runtime = _runtime()

  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=finish, text="partial answer"))
        ),
    )

  assert raised.value.error_kind == (
      "output_limit" if finish == "length" else "content_filter"
  )
  assert runtime.last_response_diagnostics["finish"] == finish
  assert runtime.last_response_diagnostics["model_termination"] == finish


@pytest.mark.parametrize(
    ("error", "expected_type", "expected_kind"),
    [
        (
            {
                "name": "ProviderAuthError",
                "data": {"providerID": "google", "message": "rejected"},
            },
            ProviderInfrastructureError,
            "authentication",
        ),
        (
            {"name": "UnknownError", "data": {"message": "unknown"}},
            UnscoredExecutionError,
            "opencode_unknown_error",
        ),
        (
            {"name": "MessageAbortedError", "data": {"message": "abort"}},
            UnscoredExecutionError,
            "opencode_message_aborted",
        ),
        (
            {
                "name": "StructuredOutputError",
                "data": {"message": "not structured", "retries": 2},
            },
            OpenCodeProtocolError,
            "unexpected_structured_output_error",
        ),
        (
            {
                "name": "ContextOverflowError",
                "data": {"message": "too long"},
            },
            ContextWindowExceededError,
            "context_window",
        ),
        (
            {
                "name": "APIError",
                "data": {
                    "message": "quota",
                    "statusCode": 429,
                    "isRetryable": True,
                },
            },
            ProviderInfrastructureError,
            "rate_limit",
        ),
    ],
)
def test_structured_assistant_error_variants_raise_typed_outcomes(
    error, expected_type, expected_kind
):
  runtime = _runtime()

  with pytest.raises(expected_type) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  if expected_kind is not None:
    assert raised.value.error_kind == expected_kind


def test_output_length_error_is_scoreable_even_with_partial_text():
  runtime = _runtime()
  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(
                _terminal(
                    finish=None,
                    error={"name": "MessageOutputLengthError", "data": {}},
                    text="partial",
                )
            )
        ),
    )

  assert raised.value.error_kind == "output_limit"
  assert runtime.last_response_diagnostics["finish"] == "length"
  assert runtime.last_response_diagnostics["model_termination"] == "length"


def test_context_overflow_accepts_upstream_error_finish_pair():
  """OpenCode 1.14.48 emits both fields on its context-overflow path."""
  error = {
      "name": "ContextOverflowError",
      "data": {"message": "too long", "responseBody": ""},
  }
  runtime = _runtime()

  with pytest.raises(ContextWindowExceededError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish="error", error=error, text=""))
        ),
    )

  assert raised.value.error_kind == "context_window"
  assert runtime.last_response_diagnostics["finish"] == "error"
  assert (
      runtime.last_response_diagnostics["error_name"] == "ContextOverflowError"
  )


def test_unknown_finish_accepts_source_owned_unknown_error():
  runtime = _runtime()
  error = {
      "name": "UnknownError",
      "data": {
          "message": (
              "Provider stream ended with finish reason unknown without "
              "error details"
          )
      },
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish="unknown", error=error, text=""))
        ),
    )

  _assert_unresolved(
      raised.value,
      error_kind="opencode_unknown_error",
      phase="opencode_terminal",
      provider="google",
  )
  assert runtime.last_response_diagnostics["finish"] == "unknown"
  assert runtime.last_response_diagnostics["error_name"] == "UnknownError"


def test_non_retryable_api_error_is_unscored_without_using_harness_text():
  runtime = _runtime()
  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(
                _terminal(
                    finish=None,
                    error={
                        "name": "APIError",
                        "data": {
                            "message": "provider rejected the final generation",
                            "statusCode": 400,
                            "isRetryable": False,
                        },
                    },
                    text="harness-generated error text",
                )
            )
        ),
    )

  _assert_unresolved(
      raised.value,
      error_kind="opencode_api_error_unclassified",
      phase="opencode_terminal",
      provider="google",
      http_status=400,
  )
  assert "provider rejected" not in str(raised.value)
  assert runtime.last_response_diagnostics["model_termination"] == "api_error"
  assert runtime.last_response_diagnostics["error_status"] == 400
  assert runtime.last_provider_error is None


def test_unknown_error_prose_cannot_grant_infrastructure_disposition(capsys):
  runtime = _runtime()
  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(
                _terminal(
                    finish=None,
                    error={
                        "name": "UnknownError",
                        "data": {"message": "429 RESOURCE_EXHAUSTED"},
                    },
                    text="Error: provider rate limit",
                )
            )
        ),
    )
  assert not isinstance(raised.value, TransientInfrastructureError)
  _assert_unresolved(
      raised.value,
      error_kind="opencode_unknown_error",
      phase="opencode_terminal",
      provider="google",
  )
  assert "RESOURCE_EXHAUSTED" not in str(raised.value)
  # This path raises before an AIMessage is built, so the structured log line
  # is the evidence that survives rather than last_response_diagnostics.
  logged = capsys.readouterr().out
  assert "OpenCode UnknownError diagnostic:" in logged
  diagnostic = json.loads(logged.split("OpenCode UnknownError diagnostic:")[1])
  assert diagnostic["message_preview"] == "429 RESOURCE_EXHAUSTED"
  assert diagnostic["message_truncated"] is False
  assert diagnostic["message_bytes"] == 22
  assert len(diagnostic["message_sha256"]) == 64


def test_exact_unknown_operation_timeout_is_transient_infrastructure():
  runtime = _runtime(model_ref="kimi_k3")
  error = {
      "name": "UnknownError",
      "data": {"message": "The operation timed out."},
  }

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "timeout"
  assert raised.value.provider == "openrouter"


_RAW_FINISH_MALFORMED_MESSAGE = (
    "Provider stream ended with finish reason error without error details"
    " [multiverse_raw_finish reason=MALFORMED_FUNCTION_CALL]"
)


def test_raw_finish_malformed_function_call_is_scored_malformed():
  runtime = _runtime(model_ref="gemini_3_1_pro_high")
  error = {
      "name": "UnknownError",
      "data": {"message": _RAW_FINISH_MALFORMED_MESSAGE},
  }

  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.error_kind == "malformed"
  assert str(raised.value).startswith("[error_gate] malformed:")
  assert (
      runtime.last_response_diagnostics["model_termination"]
      == "malformed_function_call"
  )


def test_raw_finish_other_reason_remains_unresolved():
  runtime = _runtime(model_ref="gemini_3_1_pro_high")
  error = {
      "name": "UnknownError",
      "data": {
          "message": (
              "Provider stream ended with finish reason error without error"
              " details [multiverse_raw_finish reason=RECITATION]"
          )
      },
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.error_kind == "opencode_unknown_error"


def test_raw_finish_marker_inside_prose_is_not_spoofable():
  runtime = _runtime(model_ref="gemini_3_1_pro_high")
  error = {
      "name": "UnknownError",
      "data": {"message": f"tool output said: {_RAW_FINISH_MALFORMED_MESSAGE}"},
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.error_kind == "opencode_unknown_error"


def test_archived_embedded_openrouter_429_remains_unresolved():
  """Serialized JSON in UnknownError.message remains untrusted prose."""
  runtime = _runtime(model_ref="gpt_oss_120b")
  error = {
      "name": "UnknownError",
      "data": {
          "message": (
              '{"code":429,"message":"Provider returned error",'
              '"metadata":{"error_type":"rate_limit_exceeded"}}'
          )
      },
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  _assert_unresolved(
      raised.value,
      error_kind="opencode_unknown_error",
      phase="opencode_terminal",
      provider="openrouter",
  )


def test_retryable_api_error_does_not_need_a_status_code():
  runtime = _runtime()
  error = {
      "name": "APIError",
      "data": {"message": "retry", "isRetryable": True},
  }

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "retryable_api_error"


@pytest.mark.parametrize(
    ("status", "is_retryable", "disposition", "kind"),
    [
        (401, False, "setup_infra", "authentication"),
        (402, False, "setup_infra", "billing"),
        (403, True, "setup_infra", "permission"),
        (408, False, "transient_infra", "retryable_api_error"),
        (500, False, "transient_infra", "retryable_api_error"),
        (529, False, "transient_infra", "retryable_api_error"),
    ],
)
def test_api_error_uses_only_structured_status_and_retryability(
    status, is_retryable, disposition, kind
):
  runtime = _runtime()
  error = {
      "name": "APIError",
      "data": {
          # Deliberately contradictory prose: it must have no authority.
          "message": "This text says success and must not affect routing.",
          "statusCode": status,
          "isRetryable": is_retryable,
      },
  }

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.disposition == disposition
  assert raised.value.error_kind == kind
  assert raised.value.http_status == status


def test_archived_operation_timeout_dto_is_transient_infrastructure():
  """Preserve the structured timeout envelope and its error classification."""
  runtime = _runtime()
  error = {
      "name": "APIError",
      "data": {
          "message": "The operation timed out.",
          "statusCode": 408,
          "isRetryable": False,
      },
  }

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "retryable_api_error"
  assert raised.value.http_status == 408


@pytest.mark.parametrize(
    "reported_message",
    (
        "key permission denied",
        "request blocked by moderation",
        "request blocked by a guardrail",
    ),
)
def test_openrouter_403_api_error_remains_unresolved(reported_message):
  runtime = _runtime(model_ref="gpt_oss_120b")
  error = {
      "name": "APIError",
      "data": {
          "message": reported_message,
          "statusCode": 403,
          "isRetryable": False,
      },
  }

  with pytest.raises(HarnessInternalError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(
            _Response(_terminal(finish=None, error=error, text=""))
        ),
    )

  assert raised.value.harness == "openrouter"
  _assert_unresolved(
      raised.value,
      error_kind="provider_403_unresolved",
      phase="openrouter_harness",
  )


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ([], "response_shape_invalid"),
        ({"parts": []}, "terminal_info_invalid"),
        (
            {"info": {"role": "user", "finish": "stop"}, "parts": []},
            "terminal_role_invalid",
        ),
        (
            {"info": {"role": "assistant", "finish": "stop"}},
            "terminal_parts_invalid",
        ),
        (
            {
                "info": {"role": "assistant", "finish": "stop"},
                "parts": ["text"],
            },
            "terminal_part_invalid",
        ),
        (
            {
                "info": {"role": "assistant", "finish": "stop"},
                "parts": [{"type": "text", "text": 429}],
            },
            "terminal_text_part_invalid",
        ),
        (
            {"info": {"role": "assistant"}, "parts": []},
            "terminal_outcome_missing",
        ),
        (
            _terminal(finish="tool-calls"),
            "terminal_tool_loop_incomplete",
        ),
        (
            _terminal(finish="error"),
            "terminal_error_evidence_missing",
        ),
        (
            _terminal(finish="unknown"),
            "terminal_error_evidence_missing",
        ),
        (
            # ``other`` is scored (see the dedicated test below); any
            # unsupported finish token fails closed.
            _terminal(finish="unsupported-finish"),
            "terminal_finish_unknown",
        ),
        (
            _terminal(
                finish="stop",
                error={"name": "UnknownError", "data": {"message": "x"}},
            ),
            "terminal_outcome_contradictory",
        ),
        (
            _terminal(
                finish=None,
                error={"name": "FutureError", "data": {"message": "x"}},
            ),
            "terminal_error_shape_invalid",
        ),
        (
            _terminal(
                finish=None,
                error={"name": "APIError", "data": {"message": "x"}},
            ),
            "terminal_error_shape_invalid",
        ),
    ],
)
def test_malformed_or_ambiguous_terminal_envelopes_fail_closed(payload, code):
  runtime = _runtime()

  with pytest.raises(OpenCodeProtocolError) as raised:
    runtime.execute("hello", request_client=_Client(_Response(payload)))

  assert raised.value.error_kind == code
  assert isinstance(raised.value, HarnessInternalError)
  _assert_unresolved(raised.value, error_kind=code, phase="opencode_harness")


def test_invalid_response_json_is_a_protocol_failure():
  runtime = _runtime()

  with pytest.raises(OpenCodeProtocolError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(_Response(ValueError("bad json"))),
    )

  _assert_unresolved(
      raised.value,
      error_kind="response_json_invalid",
      phase="opencode_harness",
  )


def test_other_terminal_finish_is_scored_malformed():
  # The AI SDK's ``other`` finish (provider ended the stream for an
  # unspecified reason, no error payload) scores like the "finish reason
  # error without details" case.
  runtime = _runtime()

  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello", request_client=_Client(_Response(_terminal(finish="other")))
    )

  assert raised.value.error_kind == "malformed"
  assert (
      runtime.last_response_diagnostics["model_termination"] == "finish_other"
  )
  assert (
      runtime.last_response_diagnostics["rejected_finish"]["value"] == "other"
  )


def test_unknown_terminal_finish_records_only_bounded_diagnostic(capsys):
  runtime = _runtime()

  with pytest.raises(OpenCodeProtocolError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(_Response(_terminal(finish="future-finish"))),
    )

  assert raised.value.error_kind == "terminal_finish_unknown"
  diagnostic = runtime.last_response_diagnostics["rejected_finish"]
  assert diagnostic["value"] == "future-finish"
  assert diagnostic["value_type"] == "str"
  assert diagnostic["value_bytes"] == len("future-finish")
  assert len(diagnostic["value_sha256"]) == 64
  assert "future-finish" in capsys.readouterr().out


def test_arbitrary_terminal_finish_text_is_not_logged(capsys):
  runtime = _runtime()
  unsafe_finish = "provider said private content"

  with pytest.raises(OpenCodeProtocolError):
    runtime.execute(
        "hello",
        request_client=_Client(_Response(_terminal(finish=unsafe_finish))),
    )

  diagnostic = runtime.last_response_diagnostics["rejected_finish"]
  assert "value" not in diagnostic
  assert unsafe_finish not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("transport_error", "expected_type", "expected_kind"),
    [
        (
            requests.Timeout(),
            HarnessInternalError,
            "turn_deadline_usage_unavailable",
        ),
        (
            requests.ConnectionError(),
            TransientInfrastructureError,
            "opencode_connection",
        ),
        (
            requests.HTTPError(response=type("R", (), {"status_code": 503})()),
            TransientInfrastructureError,
            "opencode_http_server_error",
        ),
        (
            requests.HTTPError(response=type("R", (), {"status_code": 400})()),
            UnscoredExecutionError,
            "opencode_http_failure_unclassified",
        ),
    ],
)
def test_transport_failures_stay_typed_separately(
    transport_error, expected_type, expected_kind
):
  runtime = _runtime()
  client = _Client(transport_error)

  with pytest.raises(expected_type) as raised:
    runtime.execute("hello", request_client=client)

  if expected_kind is not None:
    assert raised.value.error_kind == expected_kind
