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

"""Tests for the terminal states of the OpenHands harness."""

from types import SimpleNamespace

import httpx
import pytest

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openhands.backend import _enforce_openhands_llm_response_diagnostics
from multiverse.harnesses.openhands.backend import _enforce_openhands_terminal_state
from multiverse.harnesses.openhands.backend import _enforce_openhands_watchdog_outcome
from multiverse.harnesses.openhands.backend import _raise_openhands_turn_outcome

_GEMINI_QUOTA_WRAPPER = """Conversation run failed for id=<conversation-id>: litellm.BadRequestError: GeminiException BadRequestError - {
  "error": {
    "code": 429,
    "message": "You exceeded your current quota, please check your plan and billing details. For more information on this error, head to: https://ai.google.dev/gemini-api/docs/rate-limits. To monitor your current usage, head to: https://ai.dev/rate-limit. \\n* Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_paid_tier_3_input_token_count, limit: 8000000, model: gemini-3.1-pro\\nPlease retry in 33.144037787s.",
    "status": "RESOURCE_EXHAUSTED",
    "details": [
      {
        "@type": "type.googleapis.com/google.rpc.Help",
        "links": [
          {
            "description": "Learn more about Gemini API quotas",
            "url": "https://ai.google.dev/gemini-api/docs/rate-limits"
          }
        ]
      },
      {
        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
        "violations": [
          {
            "quotaMetric": "generativelanguage.googleapis.com/generate_content_paid_tier_3_input_token_count",
            "quotaId": "GenerateContentPaidTierInputTokensPerModelPerMinute-PaidTier3",
            "quotaDimensions": {
              "location": "global",
              "model": "gemini-3.1-pro"
            },
            "quotaValue": "8000000"
          }
        ]
      },
      {
        "@type": "type.googleapis.com/google.rpc.RetryInfo",
        "retryDelay": "33s"
      }
    ]
  }
}
"""

_ANTHROPIC_TPM_WRAPPER = """Conversation run failed for id=<conversation-id>: litellm.RateLimitError: AnthropicException - {"type":"error","error":{"type":"rate_limit_error","message":"This request would exceed your organization's rate limit of 4,600,000 input tokens per minute (org: <org-id>, model: claude-fable-5). For details, refer to: https://docs.claude.com/en/api/rate-limits. You can see the response headers for current usage. Reduce the prompt length or the maximum tokens requested, or try again later. View your current limits at https://console.anthropic.com/settings/limits. You may also contact sales at https://claude.com/contact-sales to discuss your options for a rate limit increase."},"request_id":"<request-id>"}"""


def _assert_unresolved(
    error: UnscoredExecutionError, *, error_kind: str, phase: str
) -> None:
  assert error.unresolved_failure_record() == {
      "error_kind": error_kind,
      "phase": phase,
  }
  assert (
      provider_infra_disposition_from_exception(error, provider="google")
      is None
  )


def test_finished_terminal_accepts_response_extraction():
  _enforce_openhands_terminal_state(
      status=SimpleNamespace(value="finished"),
      error_code=None,
      finished_status=SimpleNamespace(value="finished"),
  )


@pytest.mark.parametrize("code", ["MaxBudgetReached", "MaxIterationsReached"])
def test_normal_return_run_limits_are_scoreable_malformed(code):
  with pytest.raises(ScoreableModelError) as caught:
    _enforce_openhands_terminal_state(status="error", error_code=code)
  assert caught.value.error_kind == "malformed"


def test_stuck_detector_terminal_is_scoreable_model_failure():
  with pytest.raises(ScoreableModelError) as caught:
    _enforce_openhands_terminal_state(status="stuck", error_code=None)
  assert caught.value.error_kind == "malformed"


@pytest.mark.parametrize("status", ["paused", "waiting_for_confirmation"])
def test_interactive_terminal_is_unscored(status):
  with pytest.raises(UnscoredExecutionError) as caught:
    _enforce_openhands_terminal_state(status=status, error_code=None)
  _assert_unresolved(
      caught.value,
      error_kind="openhands_incomplete_terminal",
      phase="openhands_run",
  )


@pytest.mark.parametrize(
    "typed_error",
    [
        TransientInfrastructureError(
            error_kind="openhands_mcp_timeout",
            phase="openhands_mcp_transport",
            detail="source-owned timeout",
        ),
        UnscoredExecutionError(
            error_kind="openhands_malformed_conversation_history",
            phase="openhands_model_call",
            detail="source-owned SDK failure",
        ),
    ],
)
def test_conversation_run_wrapper_preserves_exact_typed_cause(typed_error):
  wrapper = RuntimeError("ConversationRunError prose has no authority")
  wrapper.__cause__ = typed_error
  watchdog = SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )

  with pytest.raises(type(typed_error)) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=watchdog,
        timed_out=False,
        turn_deadline=10,
        run_error=wrapper,
    )

  assert caught.value is typed_error


def test_untyped_conversation_run_error_is_not_reclassified():
  source_error = ValueError("ordinary SDK bug")
  wrapper = RuntimeError("ConversationRunError")
  wrapper.__cause__ = source_error
  watchdog = SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )

  with pytest.raises(RuntimeError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=watchdog,
        timed_out=False,
        turn_deadline=10,
        run_error=wrapper,
    )

  assert caught.value is wrapper


def test_structured_provider_cause_is_typed_before_generic_sdk_wrapper():
  error_type = type(
      "ServerError", (RuntimeError,), {"__module__": "google.genai.errors"}
  )
  source_error = error_type("provider text is not authority")
  source_error.status_code = 503
  wrapper = RuntimeError("ConversationRunError")
  wrapper.__cause__ = source_error
  watchdog = SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )

  with pytest.raises(EvaluationDispositionError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=watchdog,
        timed_out=False,
        turn_deadline=10,
        run_error=wrapper,
        provider="google",
    )

  assert caught.value.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": "upstream_5xx",
      "http_status": 503,
      "provider": "google",
      "phase": "model_call",
  }


def test_exact_litellm_gemini_quota_wrapper_uses_inner_429():
  """The outer 403-like wrapper cannot hide Google's exact 429."""
  google_error_type = type(
      "ClientError", (RuntimeError,), {"__module__": "google.genai.errors"}
  )
  google_error = google_error_type("structured Google quota failure")
  google_error.status_code = 429
  google_error.body = {
      "error": {
          "code": 429,
          "status": "RESOURCE_EXHAUSTED",
          "details": [{"@type": "type.googleapis.com/google.rpc.RetryInfo"}],
      }
  }

  litellm_error_type = type(
      "BadRequestError", (RuntimeError,), {"__module__": "litellm.exceptions"}
  )
  litellm_error = litellm_error_type(_GEMINI_QUOTA_WRAPPER)
  # This is the misleading outer status. The exact source-owned Google cause
  # above must outrank it.
  litellm_error.status_code = 403
  litellm_error.__cause__ = google_error

  conversation_error_type = type(
      "ConversationRunError",
      (RuntimeError,),
      {"__module__": "openhands.sdk.conversation"},
  )
  conversation_error = conversation_error_type(_GEMINI_QUOTA_WRAPPER)
  conversation_error.original_exception = litellm_error

  with pytest.raises(EvaluationDispositionError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=7200,
        run_error=conversation_error,
        provider="google",
    )

  assert caught.value.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "google",
      "http_status": 429,
      "phase": "model_call",
      "provider_reason": "resource_exhausted",
  }
  assert "<conversation-id>" not in str(caught.value)


def test_exact_litellm_anthropic_tpm_wrapper_is_rate_limit():
  """The Anthropic TPM exception is retryable infrastructure."""
  litellm_error_type = type(
      "RateLimitError", (RuntimeError,), {"__module__": "litellm.exceptions"}
  )
  litellm_error = litellm_error_type(_ANTHROPIC_TPM_WRAPPER)
  litellm_error.status_code = 429

  conversation_error_type = type(
      "ConversationRunError",
      (RuntimeError,),
      {"__module__": "openhands.sdk.conversation"},
  )
  conversation_error = conversation_error_type(_ANTHROPIC_TPM_WRAPPER)
  conversation_error.original_exception = litellm_error

  with pytest.raises(EvaluationDispositionError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=7200,
        run_error=conversation_error,
        provider="anthropic",
    )

  assert caught.value.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "anthropic",
      "http_status": 429,
      "phase": "model_call",
  }
  assert "<conversation-id>" not in str(caught.value)


def test_outer_raw_httpx_error_has_no_provider_authority():
  source_error = httpx.ReadTimeout("local transport ownership is ambiguous")
  wrapper = RuntimeError("ConversationRunError")
  wrapper.__cause__ = source_error
  watchdog = SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )

  with pytest.raises(RuntimeError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=watchdog,
        timed_out=False,
        turn_deadline=10,
        run_error=wrapper,
        provider="google",
    )

  assert caught.value is wrapper


class _FailureLatch:

  def __init__(self, error=None, *, timeout=None):
    self.error = error
    self.timeout = timeout

  def raise_if_timed_out(self):
    if self.timeout is not None:
      raise self.timeout

  def raise_if_failed(self):
    if self.error is not None:
      raise self.error


def _quiet_watchdog():
  return SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )


def test_exact_mcp_latch_outranks_flattened_conversation_error():
  mcp_error = TransientInfrastructureError(
      error_kind="openhands_mcp_timeout",
      phase="openhands_mcp_transport",
      detail="captured at exact MCP boundary",
  )
  outer = RuntimeError("ConversationRunError")

  with pytest.raises(TransientInfrastructureError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="google",
        mcp_failures=_FailureLatch(mcp_error),
        model_failures=_FailureLatch(),
        event_capture_error=ValueError("secondary event-copy failure"),
    )

  assert caught.value is mcp_error


def test_tool_call_timeout_outranks_a_tripped_model_call_budget():
  timeout = TransientInfrastructureError(
      error_kind="openhands_mcp_timeout",
      phase="openhands_mcp_transport",
      detail="tool call hit the tool-call timeout",
  )

  def budget_tripped(**_kwargs):
    raise RuntimeError("model-call budget exceeded")

  with pytest.raises(TransientInfrastructureError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=SimpleNamespace(
            raise_if_tripped=budget_tripped,
            raise_for_turn_deadline=lambda **_kwargs: None,
        ),
        timed_out=False,
        turn_deadline=10,
        run_error=None,
        provider="google",
        mcp_failures=_FailureLatch(timeout=timeout),
        model_failures=_FailureLatch(),
        event_capture_error=None,
    )

  assert caught.value is timeout


def test_exact_model_latch_outranks_flattened_conversation_error():
  model_error = UnscoredExecutionError(
      error_kind="openhands_model_failure",
      phase="openhands_model_call",
      detail="captured at exact model boundary",
  )
  outer = RuntimeError("ConversationRunError")

  with pytest.raises(UnscoredExecutionError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="google",
        mcp_failures=_FailureLatch(),
        model_failures=_FailureLatch(model_error),
        event_capture_error=ValueError("secondary event-copy failure"),
    )

  assert caught.value is model_error


def test_outer_run_error_outranks_secondary_event_capture_failure():
  outer = RuntimeError("ConversationRunError")

  with pytest.raises(RuntimeError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="google",
        mcp_failures=_FailureLatch(),
        model_failures=_FailureLatch(),
        event_capture_error=ValueError("secondary event-copy failure"),
    )

  assert caught.value is outer


def test_final_google_403_cause_is_terminal_after_openhands_sdk_retries():
  error_type = type("ClientError", (Exception,), {})
  error_type.__module__ = "google.genai.errors"
  source = error_type("opaque provider prose")
  source.status_code = 403
  source.body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}
  outer = RuntimeError("ConversationRunError")
  outer.__cause__ = source

  with pytest.raises(EvaluationDispositionError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="google",
        mcp_failures=_FailureLatch(),
        model_failures=_FailureLatch(),
        event_capture_error=None,
    )

  assert caught.value.disposition == "setup_infra"
  assert caught.value.error_kind == "quota_permission_exhausted"


def test_openrouter_403_cause_remains_unresolved_not_setup():
  error_type = type("PermissionDeniedError", (RuntimeError,), {})
  error_type.__module__ = "litellm.exceptions"
  source_error = error_type("ambiguous OpenRouter refusal")
  source_error.status_code = 403
  wrapper = RuntimeError("ConversationRunError")
  wrapper.__cause__ = source_error
  watchdog = SimpleNamespace(
      raise_if_tripped=lambda **_kwargs: None,
      raise_for_turn_deadline=lambda **_kwargs: None,
  )

  with pytest.raises(RuntimeError) as caught:
    _enforce_openhands_watchdog_outcome(
        model_watchdog=watchdog,
        timed_out=False,
        turn_deadline=10,
        run_error=wrapper,
        provider="openrouter",
    )

  assert caught.value is wrapper


@pytest.mark.parametrize(
    "status", ["error", "idle", "running", "deleting", "", None]
)
def test_unknown_normal_return_state_is_unresolved_protocol_failure(status):
  with pytest.raises(HarnessInternalError) as caught:
    _enforce_openhands_terminal_state(
        status=status, error_code="UnexpectedConversationError"
    )
  _assert_unresolved(
      caught.value,
      error_kind="openhands_terminal_protocol",
      phase="openhands_harness",
  )


def test_error_detail_cannot_reclassify_protocol_failure():
  with pytest.raises(HarnessInternalError) as caught:
    _enforce_openhands_terminal_state(
        status="error",
        error_code="429 RESOURCE_EXHAUSTED supplied as untrusted prose",
    )
  _assert_unresolved(
      caught.value,
      error_kind="openhands_terminal_protocol",
      phase="openhands_harness",
  )


def _diagnostics(
    *,
    response_api,
    response_shape="content",
    finish_reason=None,
    response_status=None,
):
  return {
      "llm_response_api": response_api,
      "llm_response_shape": response_shape,
      "llm_finish_reason": finish_reason,
      "llm_response_status": response_status,
  }


@pytest.mark.parametrize(
    "diagnostics",
    [
        _diagnostics(response_api="chat_completion", finish_reason="stop"),
        _diagnostics(
            response_api="chat_completion",
            finish_reason="stop",
            response_status="completed",
        ),
        _diagnostics(
            response_api="chat_completion",
            response_shape="tool_calls",
            finish_reason="tool_calls",
        ),
        _diagnostics(
            response_api="chat_completion",
            response_shape="tool_calls",
            finish_reason="function_call",
        ),
        _diagnostics(response_api="responses", response_status="completed"),
        _diagnostics(
            response_api="responses",
            response_shape="tool_calls",
            response_status="completed",
        ),
    ],
)
def test_llm_terminal_truth_table_accepts_normal_source_statuses(diagnostics):
  _enforce_openhands_llm_response_diagnostics(
      diagnostics, require_terminal_output=True
  )


@pytest.mark.parametrize(
    ("diagnostics", "error_kind"),
    [
        (
            _diagnostics(response_api="responses", response_status="failed"),
            "openhands_model_failure",
        ),
        (
            _diagnostics(response_api="responses", response_status="error"),
            "openhands_model_failure",
        ),
        (
            _diagnostics(response_api="responses", response_status="cancelled"),
            "openhands_model_cancelled",
        ),
        (
            _diagnostics(
                response_api="responses", response_status="incomplete"
            ),
            "openhands_model_incomplete",
        ),
        (
            _diagnostics(
                response_api="responses",
                finish_reason="max_output_tokens",
                response_status="incomplete",
            ),
            "output_limit",
        ),
        (
            _diagnostics(
                response_api="responses", response_status="in_progress"
            ),
            "openhands_model_nonterminal",
        ),
        (
            _diagnostics(response_api="responses", response_status="queued"),
            "openhands_model_nonterminal",
        ),
        (
            _diagnostics(response_api="responses", response_status="other"),
            "openhands_terminal_evidence_unknown",
        ),
        (
            _diagnostics(response_api="responses", response_status=None),
            "openhands_terminal_evidence_missing",
        ),
        (
            _diagnostics(
                response_api="chat_completion", finish_reason="length"
            ),
            "output_limit",
        ),
        (
            _diagnostics(
                response_api="chat_completion",
                finish_reason="max_output_tokens",
            ),
            "output_limit",
        ),
        (
            _diagnostics(
                response_api="chat_completion",
                finish_reason="content_filter",
            ),
            "content_filter",
        ),
        (
            _diagnostics(response_api="chat_completion", finish_reason="error"),
            "openhands_model_failure",
        ),
        (
            _diagnostics(
                response_api="chat_completion", finish_reason="cancelled"
            ),
            "openhands_model_cancelled",
        ),
        (
            _diagnostics(response_api="chat_completion", finish_reason="other"),
            "openhands_terminal_evidence_unknown",
        ),
        (
            _diagnostics(response_api="chat_completion", finish_reason=None),
            "openhands_terminal_evidence_missing",
        ),
        (
            _diagnostics(
                response_api="chat_completion",
                response_shape="content",
                finish_reason="tool_calls",
            ),
            "openhands_terminal_evidence_contradictory",
        ),
        (
            _diagnostics(
                response_api="chat_completion",
                response_shape="tool_calls",
                finish_reason="stop",
            ),
            "openhands_terminal_evidence_contradictory",
        ),
        (
            _diagnostics(
                response_api="responses",
                finish_reason="max_output_tokens",
                response_status="completed",
            ),
            "output_limit",
        ),
        (
            _diagnostics(response_api="unknown"),
            "openhands_terminal_evidence_unknown",
        ),
    ],
)
def test_llm_terminal_truth_table_rejects_error_or_ambiguous_evidence(
    diagnostics, error_kind
):
  scoreable = error_kind in {
      "content_filter",
      "output_limit",
  }
  expected_error = ScoreableModelError if scoreable else UnscoredExecutionError
  with pytest.raises(expected_error) as caught:
    _enforce_openhands_llm_response_diagnostics(
        diagnostics, require_terminal_output=True
    )
  if scoreable:
    assert caught.value.error_kind == error_kind
    return
  _assert_unresolved(
      caught.value,
      error_kind=error_kind,
      phase="openhands_model_call",
  )


@pytest.mark.parametrize("response_shape", ["empty", "reasoning_only"])
@pytest.mark.parametrize(
    "diagnostics",
    [
        _diagnostics(
            response_api="chat_completion",
            finish_reason="stop",
        ),
        _diagnostics(
            response_api="responses",
            response_status="completed",
        ),
    ],
)
def test_source_proven_empty_final_response_is_scoreable_malformed(
    diagnostics, response_shape
):
  diagnostics = {**diagnostics, "llm_response_shape": response_shape}
  with pytest.raises(ScoreableModelError) as caught:
    _enforce_openhands_llm_response_diagnostics(
        diagnostics, require_terminal_output=True
    )
  assert caught.value.error_kind == "malformed"


def test_normal_empty_intermediate_response_can_reach_sdk_recovery_loop():
  diagnostics = _diagnostics(
      response_api="chat_completion",
      response_shape="empty",
      finish_reason="stop",
  )

  _enforce_openhands_llm_response_diagnostics(
      diagnostics, require_terminal_output=False
  )
  with pytest.raises(ScoreableModelError) as caught:
    _enforce_openhands_llm_response_diagnostics(
        diagnostics, require_terminal_output=True
    )
  assert caught.value.error_kind == "malformed"


def test_stop_finish_with_tool_calls_is_allowlisted_for_openrouter():
  # DeepSeek (via OpenRouter) intermittently reports finish_reason="stop" on
  # a response carrying well-formed tool calls; the calls are usable.
  _enforce_openhands_llm_response_diagnostics(
      _diagnostics(
          response_api="chat_completion",
          response_shape="tool_calls",
          finish_reason="stop",
      ),
      require_terminal_output=False,
      provider="openrouter",
  )


def test_stop_finish_with_tool_calls_still_fails_for_other_providers():
  with pytest.raises(UnscoredExecutionError) as caught:
    _enforce_openhands_llm_response_diagnostics(
        _diagnostics(
            response_api="chat_completion",
            response_shape="tool_calls",
            finish_reason="stop",
        ),
        require_terminal_output=False,
        provider="anthropic",
    )
  _assert_unresolved(
      caught.value,
      error_kind="openhands_terminal_evidence_contradictory",
      phase="openhands_model_call",
  )


def test_typed_scoreable_cause_outranks_the_recovered_model_latch():
  """A typed content-filter cause must outrank an untyped model-latch failure.
  The SDK can wrap ScoreableModelError in ConversationRunError; this must
  not change the outcome to openhands_model_call_recovered."""
  typed = ScoreableModelError(
      error_kind="content_filter",
      detail="provider applied a content filter",
  )
  outer = RuntimeError("ConversationRunError")
  outer.__cause__ = typed

  with pytest.raises(ScoreableModelError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="anthropic",
        mcp_failures=_FailureLatch(),
        model_failures=_FailureLatch(RuntimeError("untyped twin")),
        event_capture_error=None,
    )

  assert caught.value is typed


def test_untyped_run_error_still_defers_to_the_model_latch():
  model_error = UnscoredExecutionError(
      error_kind="openhands_model_failure",
      phase="openhands_model_call",
      detail="captured at exact model boundary",
  )
  outer = RuntimeError("ConversationRunError")
  outer.__cause__ = ValueError("no classification authority")

  with pytest.raises(UnscoredExecutionError) as caught:
    _raise_openhands_turn_outcome(
        model_watchdog=_quiet_watchdog(),
        timed_out=False,
        turn_deadline=10,
        run_error=outer,
        provider="google",
        mcp_failures=_FailureLatch(),
        model_failures=_FailureLatch(model_error),
        event_capture_error=None,
    )

  assert caught.value is model_error
