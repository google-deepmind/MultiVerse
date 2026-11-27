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

"""Tests for the in-image 429 Retry-After strip patch (rate_limit_backoff).

The patch makes hermes' rate-limit retry waits fall through to
`jittered_backoff` (unified by retry_unify) by deleting the Retry-After
header from 429 error objects at the SDKs' error-construction choke point.
Run against the real openai/anthropic SDKs so an SDK bump that moves
`_make_status_error_from_response` fails loudly here.
"""

import os
import sys
import threading
from types import ModuleType
from types import SimpleNamespace

import httpx
import pytest

_REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), *([".."] * 4))
)
sys.path.insert(0, os.path.join(_REPO_ROOT, "docker/patches/hermes"))

from multiverse_hermes_patches import rate_limit_backoff  # noqa: E402  (installs on import)


def _make_response(
    status_code: int, headers: dict, content: bytes | None = None
) -> httpx.Response:
  request = httpx.Request("POST", "https://api.example.com/v1/messages")
  return httpx.Response(
      status_code,
      headers=headers,
      content=content
      or b'{"error": {"type": "rate_limit_error", "message": "slow down"}}',
      request=request,
  )


def _clients():
  import anthropic
  import openai

  return [
      ("openai", openai.OpenAI(api_key="test")),
      ("anthropic", anthropic.Anthropic(api_key="test")),
  ]


@pytest.mark.parametrize("sdk_name,client", _clients())
def test_429_error_loses_retry_after_and_emits_trusted_marker(
    sdk_name, client, capsys
):
  response = _make_response(429, {"retry-after": "2", "retry-after-ms": "2000"})
  err = client._make_status_error_from_response(response)
  assert err.status_code == 429, sdk_name
  assert "retry-after" not in err.response.headers, sdk_name
  assert "retry-after-ms" not in err.response.headers, sdk_name
  # Exactly what hermes conversation_loop reads: it must resolve to None so
  # the loop falls through to jittered_backoff.
  assert err.response.headers.get("retry-after") is None
  assert err.response.headers.get("Retry-After") is None
  stderr = capsys.readouterr().err
  assert rate_limit_backoff._DISPOSITION_PREFIX in stderr
  assert '"disposition":"transient_infra"' in stderr
  assert '"error_kind":"rate_limit"' in stderr
  assert '"http_status":429' in stderr
  assert f'"provider":"{sdk_name}"' in stderr


@pytest.mark.parametrize("sdk_name,client", _clients())
def test_non_quota_400_headers_untouched_and_emits_no_marker(
    sdk_name, client, capsys
):
  response = _make_response(400, {"retry-after": "7"})
  err = client._make_status_error_from_response(response)
  assert err.status_code == 400, sdk_name
  assert err.response.headers.get("retry-after") == "7", sdk_name
  assert rate_limit_backoff._DISPOSITION_PREFIX not in capsys.readouterr().err


@pytest.mark.parametrize("sdk_name,client", _clients())
def test_workspace_quota_prose_alone_has_no_skip_authority(
    sdk_name, client, capsys
):
  response = _make_response(
      400,
      {},
      content=(
          b'{"error":{"message":"You have reached your specified workspace'
          b' API usage limits."}}'
      ),
  )
  err = client._make_status_error_from_response(response)
  assert err.status_code == 400, sdk_name
  assert rate_limit_backoff._DISPOSITION_PREFIX not in capsys.readouterr().err


@pytest.mark.parametrize("sdk_name,client", _clients())
@pytest.mark.parametrize(
    "status,kind,disposition",
    [
        (401, "auth", "setup_infra"),
        (408, "timeout", "transient_infra"),
        (503, "upstream_5xx", "transient_infra"),
    ],
)
def test_other_structural_http_failures_emit_trusted_marker(
    sdk_name, client, status, kind, disposition, capsys
):
  client._make_status_error_from_response(_make_response(status, {}))
  stderr = capsys.readouterr().err
  assert rate_limit_backoff._DISPOSITION_PREFIX in stderr
  assert f'"disposition":"{disposition}"' in stderr
  assert f'"error_kind":"{kind}"' in stderr
  assert f'"http_status":{status}' in stderr


@pytest.mark.parametrize(
    "error,status,kind,disposition",
    [
        (
            lambda errors: errors.ClientError(
                429,
                {"error": {"code": 429, "message": "quota", "status": "x"}},
            ),
            429,
            "rate_limit",
            "transient_infra",
        ),
        (
            lambda errors: errors.ServerError(
                503,
                {"error": {"code": 503, "message": "down", "status": "x"}},
            ),
            503,
            "upstream_5xx",
            "transient_infra",
        ),
        (
            lambda errors: errors.ClientError(
                401,
                {"error": {"code": 401, "message": "bad key", "status": "x"}},
            ),
            401,
            "auth",
            "setup_infra",
        ),
        (
            lambda errors: errors.ClientError(
                400,
                {
                    "error": {
                        "code": 400,
                        "message": "rejected",
                        "status": "API_KEY_INVALID",
                    }
                },
            ),
            400,
            "auth",
            "setup_infra",
        ),
    ],
)
def test_google_genai_errors_emit_trusted_marker(
    error, status, kind, disposition, capsys
):
  from google.genai import errors

  exc = error(errors)
  assert exc.code == status
  stderr = capsys.readouterr().err
  assert rate_limit_backoff._DISPOSITION_PREFIX in stderr
  assert f'"provider":"google"' in stderr
  assert f'"disposition":"{disposition}"' in stderr
  assert f'"error_kind":"{kind}"' in stderr
  assert f'"http_status":{status}' in stderr


def test_google_400_message_only_auth_phrase_has_no_skip_authority(capsys):
  from google.genai import errors

  errors.ClientError(
      400,
      {"error": {"code": 400, "message": "API_KEY_INVALID"}},
  )

  assert rate_limit_backoff._DISPOSITION_PREFIX not in capsys.readouterr().err


def test_native_gemini_error_wrapper_emits_google_marker(capsys):
  class NativeGeminiError(Exception):

    def __init__(self, status_code):
      self.status_code = status_code
      super().__init__(f"Gemini HTTP {status_code}")

  NativeGeminiError.__init__ = rate_limit_backoff._make_error_init_wrapper(
      NativeGeminiError.__init__, "google"
  )
  NativeGeminiError(429)
  stderr = capsys.readouterr().err
  assert rate_limit_backoff._DISPOSITION_PREFIX in stderr
  assert '"provider":"google"' in stderr
  assert '"error_kind":"rate_limit"' in stderr


def test_install_is_idempotent():
  import anthropic._base_client as ab
  from google.genai import errors
  import openai._base_client as ob

  before = (
      ob.BaseClient._make_status_error_from_response,
      ab.BaseClient._make_status_error_from_response,
      errors.APIError.__init__,
  )
  rate_limit_backoff.install()
  after = (
      ob.BaseClient._make_status_error_from_response,
      ab.BaseClient._make_status_error_from_response,
      errors.APIError.__init__,
  )
  assert before == after
  # Single layer of wrapping: __wrapped__ is the pristine SDK method.
  for fn in after:
    assert not hasattr(fn.__wrapped__, "__wrapped__")


def test_lazy_anthropic_loader_installs_hook_after_sdk_arrives(monkeypatch):
  sdk = object()
  adapter = ModuleType("agent.anthropic_adapter")
  adapter._get_anthropic_sdk = lambda: sdk
  agent = ModuleType("agent")
  agent.__path__ = []
  agent.anthropic_adapter = adapter
  monkeypatch.setitem(sys.modules, "agent", agent)
  monkeypatch.setitem(sys.modules, "agent.anthropic_adapter", adapter)
  installed = []
  monkeypatch.setattr(
      rate_limit_backoff,
      "_install_for",
      lambda provider: installed.append(provider) or True,
  )

  assert rate_limit_backoff._install_lazy_anthropic_hook() is True
  assert adapter._get_anthropic_sdk() is sdk
  assert installed == ["anthropic"]


def test_provider_capture_crosses_threads_at_api_catch_boundary():
  error = type("ProviderError", (), {"status_code": 429})()
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    thread = threading.Thread(
        target=rate_limit_backoff.capture_provider_error,
        args=(error, "anthropic"),
    )
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive()
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["source_error"] is error
  assert captured[0]["provider_failure"] == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }


def test_provider_attempts_receive_distinct_monotonic_ordinals():
  first_error = type("ProviderError", (), {"status_code": 429})()
  final_error = ValueError("structurally unclassified")
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_error(first_error, "anthropic")
    rate_limit_backoff.capture_provider_error(final_error, "anthropic")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["source_error"] is first_error
  assert captured[0]["provider_failure"]["error_kind"] == "rate_limit"
  assert captured[1]["source_error"] is final_error
  assert captured[1]["provider_failure"] is None
  assert captured[1]["attempt_ordinal"] > captured[0]["attempt_ordinal"]


def test_completed_response_preserves_structured_upstream_error_code():
  response_error = {"code": 503}
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(
        SimpleNamespace(error=response_error), "openrouter"
    )
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["source_error"] is response_error
  assert captured[0]["provider_failure"] == {
      "disposition": "transient_infra",
      "error_kind": "upstream_5xx",
      "http_status": 503,
      "provider": "openai",
  }


def test_context_window_machine_code_is_a_model_failure_not_infra():
  error = SimpleNamespace(
      status_code=400,
      body={"error": {"code": "context_length_exceeded"}},
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_error(error, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["source_error"] is error
  assert captured[0]["provider_failure"] is None
  assert captured[0]["provider_context_code"] == "CONTEXT_LENGTH_EXCEEDED"
  assert captured[0]["response_kind"] == "provider_error"


def test_connection_exception_is_classified_without_phrase_matching():
  error = type("APIConnectionError", (Exception,), {})()

  assert rate_limit_backoff._provider_disposition(error, "openai") == {
      "disposition": "transient_infra",
      "error_kind": "connection",
      "http_status": 503,
      "provider": "openai",
  }


def test_builtin_timeout_subclass_from_gemini_is_typed_as_google_timeout():
  class ProviderDeadlineExceeded(TimeoutError):
    pass

  error = ProviderDeadlineExceeded("untrusted prose")
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_error(error, "gemini")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["source_error"] is error
  assert captured[0]["provider_failure"] == {
      "disposition": "transient_infra",
      "error_kind": "timeout",
      "http_status": 408,
      "provider": "google",
  }


def test_openai_policy_response_keeps_machine_reason_and_empty_shape():
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="content_filter",
              message=SimpleNamespace(content="", tool_calls=None),
          )
      ]
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    ordinal = rate_limit_backoff.capture_provider_response(response, "openai")
    assert rate_limit_backoff.provider_attempt_ordinal(response) == ordinal
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["sdk_family"] == "openai"
  assert captured[0]["response_type"] == "openai_chat_completion"
  assert captured[0]["response_kind"] == "policy"
  assert captured[0]["provider_terminal_reason"] == "content_filter"
  assert captured[0]["has_error"] is False
  assert captured[0]["content_present"] is False


def test_google_malformed_function_call_keeps_typed_empty_shape():
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="malformed_function_call",
              message=SimpleNamespace(content="", tool_calls=None),
          )
      ]
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "gemini")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["sdk_family"] == "google"
  assert captured[0]["response_kind"] == "malformed_tool_call"
  assert captured[0]["provider_terminal_reason"] == "malformed_function_call"
  assert captured[0]["has_error"] is False
  assert captured[0]["content_present"] is False


def test_non_google_malformed_function_call_remains_unknown():
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="malformed_function_call",
              message=SimpleNamespace(content="", tool_calls=None),
          )
      ]
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["response_kind"] == "unknown"
  assert captured[0]["provider_terminal_reason"] == "other"


def test_anthropic_refusal_keeps_sdk_reason_separate_from_hermes_mapping():
  response = SimpleNamespace(
      stop_reason="refusal",
      content=[SimpleNamespace(type="text", text="Blocked")],
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "anthropic")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["response_kind"] == "policy"
  assert captured[0]["provider_terminal_reason"] == "refusal"
  assert captured[0]["content_present"] is True


def test_anthropic_normal_stop_keeps_end_turn_reason():
  response = SimpleNamespace(
      stop_reason="end_turn",
      content=[SimpleNamespace(type="text", text="done")],
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "anthropic")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["response_kind"] == "text_stop"
  assert captured[0]["provider_terminal_reason"] == "end_turn"


def test_codex_responses_function_call_has_finite_tool_shape():
  response = SimpleNamespace(
      status="completed",
      output=[
          SimpleNamespace(
              type="function_call",
              status="completed",
              name="lookup",
              arguments='{"query":"Ada"}',
          )
      ],
  )
  token = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(token)

  assert captured[0]["response_type"] == "openai_response"
  assert captured[0]["response_kind"] == "tool_call"
  assert captured[0]["provider_terminal_reason"] == "tool_calls"


def test_nested_stream_fallback_is_one_logical_provider_attempt():
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="stop",
              message=SimpleNamespace(content="done", tool_calls=None),
          )
      ]
  )
  capture = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    outer = rate_limit_backoff.begin_provider_attempt("openai")
    inner = rate_limit_backoff.begin_provider_attempt("openai")
    inner_ordinal = rate_limit_backoff.finish_provider_attempt(
        inner, response=response
    )
    outer_ordinal = rate_limit_backoff.finish_provider_attempt(
        outer, response=response
    )
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(capture)

  assert inner_ordinal == outer_ordinal
  assert len(captured) == 1
  assert captured[0]["attempt_ordinal"] == outer_ordinal
  assert captured[0]["response_kind"] == "text_stop"


def test_hostile_sdk_attribute_is_unresolved_without_leaking_prose():
  class HostileResponse:

    @property
    def choices(self):
      raise RuntimeError("secret provider prose")

  response = HostileResponse()
  capture = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(capture)

  assert captured[0]["response_kind"] == "unknown"
  assert "secret provider prose" not in repr(captured[0])


def test_hostile_sdk_string_subclass_cannot_escape_capture():
  class HostileText(str):

    def strip(self, *_args, **_kwargs):
      raise RuntimeError("secret string prose")

  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason=HostileText("stop"),
              message=SimpleNamespace(content="done", tool_calls=[]),
          )
      ]
  )
  capture = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_response(response, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(capture)

  assert captured[0]["response_kind"] == "unknown"
  assert "secret string prose" not in repr(captured[0])


def test_hostile_status_conversion_cannot_mask_provider_exception():
  class HostileStatus:

    def __int__(self):
      raise RuntimeError("secret status prose")

  error = type(
      "UnclassifiedProviderError",
      (Exception,),
      {"status_code": HostileStatus()},
  )("original provider error")
  capture = rate_limit_backoff.begin_provider_disposition_capture("root")
  try:
    rate_limit_backoff.capture_provider_error(error, "openai")
  finally:
    captured = rate_limit_backoff.finish_provider_disposition_capture(capture)

  assert captured[0]["response_kind"] == "provider_error"
  assert captured[0]["provider_failure"] is None
  assert "secret status prose" not in repr(captured[0])
