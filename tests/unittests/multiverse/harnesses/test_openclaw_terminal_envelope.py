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

"""Regressions for OpenClaw's source-owned MultiVerse terminal envelope."""

from __future__ import annotations

import json
import logging
import threading
import time
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import requests

from multiverse.agents.end_user_harness_agent import _send_failure_owns_terminal_outcome
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime
from multiverse.harnesses.openclaw.runtime import validate_openclaw_terminal_envelope
from multiverse.harnesses.openclaw.trace import read_secured_openclaw_terminal_error

_SESSION_ID = "12345678-1234-4123-8123-123456789abc"
_SIDE_EFFECT_POLICY_DIGEST = "a" * 64


def _terminal(**overrides):
  return {
      "version": 1,
      "outcome": "success",
      "code": "completed",
      "session_id": _SESSION_ID,
      "stop_reason": "stop",
      **overrides,
  }


def _payload(*, text="done", terminal=None):
  return {
      "choices": [{"message": {"role": "assistant", "content": text}}],
      "usage": {
          "prompt_tokens": 3,
          "completion_tokens": 2,
          "total_tokens": 5,
          "compaction_model_calls": 0,
      },
      "openclaw_terminal": terminal or _terminal(),
  }


def _runtime(*, secured: bool = True):
  return OpenClawTurnRuntime(
      url="http://localhost:18789",
      token="token",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=30,
      max_model_calls=None,
      multiverse_url="http://localhost:7100",
      session_key="agent:main:multiverse-task-" + "a" * 32,
      session_id=_SESSION_ID,
      transcript_filename=f"{_SESSION_ID}.jsonl",
      run_id="runner-123",
      sample_id="sample-456",
      config_dir="",
      sessions_dir="/missing",
      logs_dir="",
      terminal={"gate_control_url": "http://control"} if secured else {},
      side_effect_policy_digest=(
          _SIDE_EFFECT_POLICY_DIGEST if secured else None
      ),
  )


def _client(payload, *, status_code=200):
  encoded = json.dumps(payload).encode()
  response = MagicMock(
      status_code=status_code,
      content=encoded,
      json=MagicMock(return_value=payload),
  )
  response.raise_for_status.side_effect = (
      None if status_code < 400 else requests.HTTPError(f"HTTP {status_code}")
  )
  client = MagicMock()
  client.Timeout = requests.Timeout
  client.ConnectionError = requests.ConnectionError
  client.post.return_value = response
  client.get.return_value = MagicMock(ok=False)
  return client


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


def _write_native_transcript(path, assistant_message):
  records = [
      {"type": "session", "id": _SESSION_ID},
      {
          "type": "message",
          "id": "assistant-1",
          "parentId": _SESSION_ID,
          "message": {"role": "assistant", **assistant_message},
      },
  ]
  path.write_text("".join(json.dumps(record) + "\n" for record in records))


def test_native_terminal_error_requires_a_nonempty_error_message(tmp_path):
  transcript = tmp_path / "session.jsonl"
  _write_native_transcript(
      transcript, {"stopReason": "error", "errorMessage": ""}
  )

  with pytest.raises(
      NativeTraceMalformedError, match="native_terminal_error_malformed"
  ):
    read_secured_openclaw_terminal_error(
        transcript_path=str(transcript),
        session_id=_SESSION_ID,
        assistant_base=0,
    )


def test_archived_intermediate_provider_error_followed_by_success_is_not_terminal(
    tmp_path,
):
  """A successful retry supersedes the persisted failed attempt."""
  transcript = tmp_path / "session.jsonl"
  records = [
      {"type": "session", "id": _SESSION_ID},
      {
          "type": "message",
          "id": "error-1",
          "parentId": _SESSION_ID,
          "message": {
              "role": "assistant",
              "content": [],
              "stopReason": "error",
              "errorMessage": "Provider returned error",
          },
      },
      {
          "type": "message",
          "id": "success-1",
          "parentId": "error-1",
          "message": {
              "role": "assistant",
              "content": [{"type": "text", "text": "Done"}],
              "stopReason": "stop",
          },
      },
  ]
  transcript.write_text(
      "".join(json.dumps(record) + "\n" for record in records)
  )

  assert (
      read_secured_openclaw_terminal_error(
          transcript_path=str(transcript),
          session_id=_SESSION_ID,
          assistant_base=0,
      )
      is None
  )


def test_malformed_native_transcript_is_unresolved(tmp_path):
  transcript = tmp_path / "session.jsonl"
  transcript.write_text("{not-json\n")

  with pytest.raises(NativeTraceMalformedError, match="transcript_unreadable"):
    read_secured_openclaw_terminal_error(
        transcript_path=str(transcript),
        session_id=_SESSION_ID,
        assistant_base=0,
    )


def test_missing_native_transcript_is_transient(tmp_path):
  with pytest.raises(NativeTraceInfraError, match="transcript_unreadable"):
    read_secured_openclaw_terminal_error(
        transcript_path=str(tmp_path / "missing.jsonl"),
        session_id=_SESSION_ID,
        assistant_base=0,
    )


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize("secured", [False, True])
def test_turn_payload_logging_is_debug_only(log_level, secured, caplog, capsys):
  runtime = _runtime(secured=secured)
  prompt, answer = "Private task request", "Private task answer"
  with caplog.at_level(
      log_level, logger="multiverse.harnesses.openclaw.runtime"
  ):
    result = runtime.execute(
        prompt,
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text=answer)),
    )

  assert result == answer
  stdout = capsys.readouterr().out
  assert prompt not in stdout
  assert answer not in stdout
  assert (prompt in caplog.text) == (log_level == logging.DEBUG)
  assert (answer in caplog.text) == (log_level == logging.DEBUG)


def test_success_is_session_bound_and_sends_strict_headers():
  runtime = _runtime()
  client = _client(_payload())

  assert (
      runtime.execute(
          "hello", current_tool_call_count=lambda: 0, request_client=client
      )
      == "done"
  )

  chat = next(
      call
      for call in client.post.call_args_list
      if "/v1/chat/completions" in call.args[0]
  )
  assert chat.kwargs["headers"]["X-Openclaw-Multiverse-Terminal"] == "1"
  assert (
      chat.kwargs["headers"]["X-Openclaw-Multiverse-Session-Id"] == _SESSION_ID
  )
  assert runtime.last_response_diagnostics == {
      "terminal_version": 1,
      "terminal_outcome": "success",
      "terminal_code": "completed",
  }


def test_source_supported_camel_case_tooluse_stop_is_accepted():
  runtime = _runtime()
  payload = _payload(terminal=_terminal(stop_reason="toolUse"))

  assert (
      runtime.execute(
          "hello",
          current_tool_call_count=lambda: 0,
          request_client=_client(payload),
      )
      == "done"
  )


def test_typed_provider_failure_raises_without_returning_error_text():
  runtime = _runtime()
  terminal = _terminal(
      outcome="provider_failure",
      code="rate_limit",
      stop_reason="error",
      disposition="transient_infra",
      provider="google",
      model="gemini-3.5-flash",
      http_status=429,
  )

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(
            _payload(text="untrusted 429 prose", terminal=terminal)
        ),
    )

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "rate_limit"
  assert raised.value.http_status == 429
  assert "untrusted 429 prose" not in str(raised.value)


def test_openrouter_403_provider_failure_remains_unresolved():
  terminal = _terminal(
      outcome="provider_failure",
      code="auth",
      stop_reason="error",
      disposition="setup_infra",
      provider="openrouter",
      model="moonshotai/kimi-k3",
      http_status=403,
  )

  with pytest.raises(HarnessInternalError) as raised:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="permission", terminal=terminal)),
    )

  assert raised.value.harness == "openrouter"
  _assert_unresolved(
      raised.value,
      error_kind="provider_403_unresolved",
      phase="openrouter_harness",
  )


def test_identical_model_text_cannot_grant_infrastructure_disposition():
  runtime = _runtime()
  text = "429 RESOURCE_EXHAUSTED: this is ordinary model-authored narration"

  assert (
      runtime.execute(
          "hello",
          current_tool_call_count=lambda: 0,
          request_client=_client(_payload(text=text)),
      )
      == text
  )


@pytest.mark.parametrize("drops_connection", [False, True])
@pytest.mark.parametrize(
    "stage", ["upstream_timeout", "downstream_client_abort"]
)
def test_gate_transport_failure_aborts_the_turn_mid_flight(
    stage, drops_connection
):
  turn_started = threading.Event()
  aborted = threading.Event()
  client = _client(_payload())
  chat_response = client.post.return_value

  def post(url, **_kwargs):
    if url.endswith("/budget/abort"):
      aborted.set()
    else:
      turn_started.set()
      aborted.wait(10)
      if drops_connection:
        raise requests.ConnectionError("aborted turn closed the request")
    return chat_response

  client.post.side_effect = post
  timeout_failure = {
      "version": 2,
      "stage": stage,
      "disposition": "transient_infra",
      "request_method": "POST",
      "request_class": "semantic",
      "discovery_route_category": "none",
      "elapsed_time_bucket": "60s_or_more",
      "turn_id": "native-1",
      "native_call_id": "native-1",
  }

  def gate_state(**_kwargs):
    # The gate gives up on the call only once the turn is in flight.
    if not turn_started.is_set():
      return {}
    return {"transport_failure": timeout_failure}

  started = time.monotonic()
  with (
      patch(
          "multiverse.harnesses.openclaw.terminal.read_gate_state",
          side_effect=gate_state,
      ),
      pytest.raises(TransientInfrastructureError) as raised,
  ):
    _runtime().execute(
        "hello", current_tool_call_count=lambda: 0, request_client=client
    )

  assert time.monotonic() - started < 5
  assert raised.value.error_kind == f"openclaw_gate_{stage}"
  abort_posts = [
      call
      for call in client.post.call_args_list
      if call.args[0].endswith("/budget/abort")
  ]
  assert len(abort_posts) == 1


def test_unsecured_debug_gateway_error_is_unscored_without_prose_routing():
  runtime = _runtime(secured=False)
  payload = {
      "error": {
          "code": "bad_request",
          "message": "429 RESOURCE_EXHAUSTED from model-authored text",
          "status": 400,
      }
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(payload),
    )

  _assert_unresolved(
      raised.value,
      error_kind="openclaw_error_unclassified",
      phase="openclaw_terminal",
      provider="google",
      http_status=400,
  )
  assert not isinstance(raised.value, TransientInfrastructureError)
  assert "RESOURCE_EXHAUSTED" not in str(raised.value)


def test_unsecured_debug_gateway_http_failure_is_typed_and_unscored():
  with pytest.raises(HarnessInternalError) as raised:
    _runtime(secured=False).execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client({}, status_code=400),
    )

  _assert_unresolved(
      raised.value,
      error_kind="gateway_http_400",
      phase="openclaw_harness",
  )


@pytest.mark.parametrize(
    "terminal",
    [
        _terminal(session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"),
        _terminal(extra="field"),
        _terminal(
            outcome="provider_failure",
            code="rate_limit",
            stop_reason="error",
            disposition="setup_infra",
            provider="google",
            model="gemini",
        ),
        _terminal(stop_reason="error"),
        _terminal(stop_reason="length"),
    ],
)
def test_mismatched_or_inconsistent_envelopes_fail_closed(terminal):
  with pytest.raises(HarnessSecurityError):
    validate_openclaw_terminal_envelope(
        terminal, expected_session_id=_SESSION_ID
    )


def test_terminal_integrity_is_checked_before_optional_usage_accounting():
  mismatched = _payload(
      terminal=_terminal(session_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
  )
  mismatched["usage"] = "not-an-object"
  with pytest.raises(
      HarnessSecurityError, match="openclaw_terminal_session_mismatch"
  ):
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(mismatched),
    )

  malformed_usage = _payload()
  malformed_usage["usage"] = {"prompt_tokens": "three"}
  with pytest.raises(HarnessInternalError) as raised:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(malformed_usage),
    )
  _assert_unresolved(
      raised.value,
      error_kind="structured_usage_invalid",
      phase="openclaw_harness",
  )


def test_compaction_calls_are_added_to_native_model_calls():
  runtime = _runtime()
  client = _client(_payload())
  client.get.return_value = MagicMock(
      ok=True,
      json=MagicMock(return_value={"total": 100, "compactionModelCalls": 3}),
  )
  payload = _payload()
  payload["usage"]["compaction_model_calls"] = 3
  client.post.return_value = MagicMock(
      status_code=200,
      content=json.dumps(payload).encode(),
      json=MagicMock(return_value=payload),
      raise_for_status=MagicMock(),
  )

  assert (
      runtime.execute(
          "hello", current_tool_call_count=lambda: 0, request_client=client
      )
      == "done"
  )
  assert runtime.last_usage["model_calls"] == 3
  assert runtime.last_usage["model_calls_complete"] is False


def test_missing_compaction_count_is_not_certified_as_exact_usage():
  payload = _payload()
  del payload["usage"]["compaction_model_calls"]

  with pytest.raises(HarnessInternalError) as raised:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(payload),
    )

  assert raised.value.error_kind == "structured_usage_invalid"


def test_unknown_internal_terminal_stays_unresolved_without_disposition():
  runtime = _runtime()
  terminal = _terminal(
      outcome="unresolved",
      code="gateway_exception_unclassified",
      stop_reason="error",
  )

  with pytest.raises(HarnessInternalError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="", terminal=terminal)),
    )

  _assert_unresolved(
      raised.value,
      error_kind="unresolved_gateway_exception_unclassified",
      phase="openclaw_harness",
  )
  assert _send_failure_owns_terminal_outcome(raised.value)


def test_source_owned_context_overflow_is_scoreable():
  context = _terminal(
      outcome="model_termination",
      code="context_overflow",
      stop_reason=None,
  )
  with pytest.raises(ScoreableModelError) as context_error:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="", terminal=context)),
    )

  assert context_error.value.error_kind == "context_window"


def test_source_owned_output_length_is_scoreable_even_with_partial_text():

  length = _terminal(
      outcome="model_termination",
      code="output_length",
      stop_reason=None,
  )
  runtime = _runtime()
  with pytest.raises(ScoreableModelError) as length_error:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="partial", terminal=length)),
    )
  assert length_error.value.error_kind == "output_limit"
  assert (
      runtime.last_response_diagnostics["model_termination"] == "output_length"
  )


@pytest.mark.parametrize(
    "code",
    [
        "content_filter",
        "image_size",
        "token_budget",
        "incomplete_assistant_turn",
        "malformed_function_call",
    ],
)
def test_deterministic_model_failures_have_declared_scoreability(code):
  terminal = _terminal(outcome="model_termination", code=code, stop_reason=None)
  runtime = _runtime()

  # Declared scoreable terminations and the error_kind they score as. An
  # incomplete assistant turn (no usable payload) is model_malformed: such
  # shapes can reach the host despite the producer-side empty-normal-stop
  # handling, and they must score rather than stay unresolved.
  scoreable_kinds = {
      "content_filter": "content_filter",
      "incomplete_assistant_turn": "malformed",
      # Gemini malformed function call, scored as in the other harnesses.
      "malformed_function_call": "malformed",
  }
  expected_error = (
      ScoreableModelError if code in scoreable_kinds else UnscoredExecutionError
  )
  with pytest.raises(expected_error) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="", terminal=terminal)),
    )
  if code in scoreable_kinds:
    assert raised.value.error_kind == scoreable_kinds[code]
  else:
    _assert_unresolved(
        raised.value,
        error_kind=code,
        phase="openclaw_terminal",
        provider="google",
    )
  assert runtime.last_response_diagnostics["model_termination"] == code


@pytest.mark.parametrize(
    "code",
    [
        "planning_only_retries_exhausted",
        "reasoning_only_retries_exhausted",
    ],
)
def test_model_only_retries_exhausted_are_scoreable_malformed(code):
  terminal = _terminal(outcome="model_termination", code=code, stop_reason=None)
  runtime = _runtime()

  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="", terminal=terminal)),
    )

  assert raised.value.error_kind == "malformed"
  assert runtime.last_response_diagnostics["model_termination"] == code


def test_local_gateway_503_is_transient_but_unknown_500_is_unresolved():
  with pytest.raises(TransientInfrastructureError) as transient:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client({}, status_code=503),
    )
  assert transient.value.error_kind == "openclaw_gateway_http"

  with pytest.raises(HarnessInternalError) as internal:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client({}, status_code=500),
    )
  assert internal.value.error_kind == "structured_gateway_http_500"


@pytest.mark.parametrize("status", [401, 403])
def test_local_gateway_credential_rejection_is_setup_infrastructure(status):
  with pytest.raises(SetupInfrastructureError) as raised:
    _runtime().execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client({}, status_code=status),
    )
  assert raised.value.error_kind == "openclaw_gateway_auth"
  assert raised.value.disposition == "setup_infra"


def test_local_gateway_connection_refusal_is_transient_infrastructure():
  client = _client({})
  client.post.side_effect = requests.ConnectionError("connection refused")

  with pytest.raises(TransientInfrastructureError) as raised:
    _runtime().execute(
        "hello", current_tool_call_count=lambda: 0, request_client=client
    )
  assert raised.value.error_kind == "openclaw_gateway_connection"
  assert raised.value.disposition == "transient_infra"


def test_unknown_provider_failure_is_typed_transient():
  # An unclassifiable provider-owned failure (e.g. an anthropic api_error
  # body with no HTTP status) must be a retryable skip, not unresolved.
  runtime = _runtime()
  terminal = _terminal(
      outcome="provider_failure",
      code="unknown",
      stop_reason="error",
      disposition="transient_infra",
      provider="anthropic",
      model="claude-fable-5",
  )

  with pytest.raises(ProviderInfrastructureError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(text="ignored", terminal=terminal)),
    )

  assert raised.value.disposition == "transient_infra"
  assert raised.value.error_kind == "unknown"


def test_boundary_failure_sidecar_keeps_the_true_outcome_and_is_deferred():
  # A per-exec forced-sandbox cleanup latch must not overwrite
  # a successful turn as protocol_failure. It rides alongside the true
  # outcome; the host defers it to the run-level terminal sweep at seal.
  runtime = _runtime()
  terminal = _terminal(boundary_failure_code="forced_sandbox_cleanup_unproven")

  response = runtime.execute(
      "hello",
      current_tool_call_count=lambda: 0,
      request_client=_client(_payload(text="task done", terminal=terminal)),
  )

  assert response == "task done"
  assert runtime._boundary_failure_code == "forced_sandbox_cleanup_unproven"
  assert (
      runtime.last_response_diagnostics["boundary_failure_code"]
      == "forced_sandbox_cleanup_unproven"
  )


def test_malformed_boundary_failure_sidecar_is_rejected():
  runtime = _runtime()
  terminal = _terminal(boundary_failure_code="not a valid code!")

  with pytest.raises(HarnessSecurityError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(terminal=terminal)),
    )

  assert raised.value.error_kind == "openclaw_terminal_envelope_invalid"


def test_boundary_failure_as_the_outcome_fails_closed():
  # An envelope whose outcome itself is the boundary failure carries no true
  # outcome: the host has nothing to score and must not guess one.
  runtime = _runtime()
  terminal = _terminal(
      outcome="protocol_failure",
      code="forced_sandbox_cleanup_unproven",
      stop_reason=None,
  )

  with pytest.raises(HarnessInternalError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(terminal=terminal)),
    )

  assert (
      raised.value.error_kind
      == "protocol_failure_forced_sandbox_cleanup_unproven"
  )


def _sealable_runtime():
  from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime

  return OpenClawTurnRuntime(
      url="http://localhost:18789",
      token="",
      model_ref="test/model",
      turn_deadline=30,
      max_model_calls=None,
      multiverse_url="http://localhost:7100",
      session_key="agent:main:multiverse-task-" + "a" * 32,
      session_id="12345678-1234-4123-8123-123456789abc",
      transcript_filename="12345678-1234-4123-8123-123456789abc.jsonl",
      run_id="run-1",
      sample_id="sample-1",
      config_dir="",
      sessions_dir="",
      logs_dir="",
      terminal={"enabled": True},
      side_effect_policy_digest="0" * 64,
  )


def test_clean_terminal_sweep_drops_the_deferred_boundary_latch():
  runtime = _sealable_runtime()
  runtime._boundary_failure_code = "forced_sandbox_cleanup_unproven"

  runtime._drop_boundary_latch_after_clean_sweep()

  assert runtime._boundary_failure_code is None
  assert (
      runtime.last_response_diagnostics["dropped_boundary_failure_code"]
      == "forced_sandbox_cleanup_unproven"
  )


def test_unproven_terminal_sweep_keeps_the_boundary_latch_and_fails_closed():
  from unittest import mock

  from multiverse.harnesses.openclaw.terminal import OpenClawTerminalSecurityError

  runtime = _sealable_runtime()
  runtime.terminal = {
      "gate_control_url": "http://gate/_control",
      "gate_control_key_file": "/gate.key",
      "cleanup_control_url": "http://cleanup/_control",
      "cleanup_control_key_file": "/cleanup.key",
      "multiverse_control_url": "http://multiverse/_control",
      "multiverse_control_token": "token",
  }
  runtime._boundary_failure_code = "forced_sandbox_cleanup_unproven"

  with mock.patch(
      "multiverse.harnesses.openclaw.terminal.quiesce_and_seal",
      side_effect=OpenClawTerminalSecurityError(
          "OpenClaw descendant sweep did not prove clean"
      ),
  ):
    with pytest.raises(OpenClawTerminalSecurityError):
      runtime.seal()

  # The security error wins and the latch is never dropped.
  assert runtime._boundary_failure_code == "forced_sandbox_cleanup_unproven"
  assert (
      "dropped_boundary_failure_code" not in runtime.last_response_diagnostics
  )


def test_incomplete_assistant_turn_is_scored_malformed():
  # incomplete_assistant_turn shapes can reach the host despite the producer's
  # empty-normal-stop handling; they must score, not stay unresolved.
  runtime = _runtime()
  terminal = _terminal(
      outcome="model_termination",
      code="incomplete_assistant_turn",
      stop_reason=None,
  )

  with pytest.raises(ScoreableModelError) as raised:
    runtime.execute(
        "hello",
        current_tool_call_count=lambda: 0,
        request_client=_client(_payload(terminal=terminal)),
    )

  assert raised.value.error_kind == "malformed"
