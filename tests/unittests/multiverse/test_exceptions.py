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

"""Tests for trusted evaluation-disposition exceptions and records."""

import httpx
import pytest

from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import parse_snapshot_failure_scope
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import provider_unresolved_failure_from_exception
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import snapshot_failure_scope


def test_disposition_round_trips_one_canonical_record():
  record = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "google",
      "http_status": 429,
      "phase": "model_call",
  }

  disposition = EvaluationDisposition.from_mapping(record)

  assert disposition is not None
  assert disposition.to_record() == record


def test_july31_exact_assertion_control_transport_record_round_trips():
  """The sole archived assertion transport record remains readable as-is."""
  record = {
      "disposition": "transient_infra",
      "error_kind": "control_transport",
      "phase": "assertion",
  }

  disposition = EvaluationDisposition.from_mapping(record)

  assert disposition is not None
  assert disposition.to_record() == record


def test_context_window_can_be_declared_scoreable():
  error = ScoreableModelError(
      error_kind="context_window", detail="model exhausted its context"
  )
  assert error.error_kind == "context_window"


def test_non_model_termination_cannot_be_declared_scoreable():
  with pytest.raises(ValueError, match="Unsupported scoreable model error"):
    ScoreableModelError(
        error_kind="turn_deadline", detail="source-owned termination"
    )


@pytest.mark.parametrize(
    "candidate",
    (
        None,
        [],
        {},
        {"disposition": "unknown", "error_kind": "failure"},
        {"disposition": "setup_infra"},
        {"disposition": "setup_infra", "error_kind": "UPPERCASE"},
        {"disposition": "setup_infra", "error_kind": "has spaces"},
        {
            "disposition": "setup_infra",
            "error_kind": "auth",
            "model_controlled": True,
        },
        {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "http_status": True,
        },
        {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "http_status": 99,
        },
        {
            "disposition": "transient_infra",
            "error_kind": "rate_limit",
            "http_status": 600,
        },
        {
            "disposition": "setup_infra",
            "error_kind": "permission",
            "provider": "openrouter",
            "http_status": 403,
            "phase": "model_call",
        },
        {
            "disposition": "transient_infra",
            "error_kind": "permission",
            "provider": "openrouter",
            "http_status": 403,
            "phase": "model_call",
        },
    ),
)
def test_disposition_rejects_noncanonical_shapes(candidate):
  assert EvaluationDisposition.from_mapping(candidate) is None


def test_exception_sanitizes_trusted_details_into_canonical_record():
  error = EvaluationDispositionError(
      "provider failed",
      disposition="setup_infra",
      error_kind="Invalid API Key!",
      provider="Google GenAI",
      http_status="401",
      phase="Model Setup",
  )

  assert error.disposition_record() == {
      "disposition": "setup_infra",
      "error_kind": "invalid_api_key",
      "provider": "google_genai",
      "http_status": 401,
      "phase": "model_setup",
  }
  assert (
      EvaluationDisposition.from_mapping(error.disposition_record()) is not None
  )


@pytest.mark.parametrize(
    "reported_kind",
    (
        "auth",
        "authentication",
        "permission",
        "APIError",
        "content_policy",
        "moderation",
    ),
)
def test_every_openrouter_403_kind_has_no_skip_authority(reported_kind):
  with pytest.raises(HarnessInternalError) as raised:
    ProviderInfrastructureError(
        provider="openrouter",
        error_kind=reported_kind,
        http_status=403,
        detail="provider rejected the request",
    )

  assert raised.value.harness == "openrouter"
  assert raised.value.error_kind == "provider_403_unresolved"


@pytest.mark.parametrize(
    ("status", "reported_kind"),
    [
        (401, "authentication"),
        (402, "billing"),
    ],
)
def test_openrouter_401_and_402_setup_classification_is_unchanged(
    status, reported_kind
):
  error = ProviderInfrastructureError(
      provider="openrouter",
      error_kind=reported_kind,
      http_status=status,
      detail="provider rejected the request",
  )

  assert error.disposition_record() == {
      "disposition": "setup_infra",
      "error_kind": reported_kind,
      "provider": "openrouter",
      "http_status": status,
      "phase": "model_call",
  }


def test_openrouter_error_kind_canonicalization_requires_structural_403():
  error = ProviderInfrastructureError(
      provider="openrouter",
      error_kind="APIError",
      http_status=500,
      detail="prose says Key limit exceeded but is not classification input",
  )

  assert error.error_kind == "apierror"
  assert error.disposition == "transient_infra"


def test_provider_error_redacts_openrouter_management_key_identifier():
  key_identifier = (
      "f2fca99102aa165289eccb25eb1d26359b7835ab18d8a9c4fb1091337e5a9240"
  )
  error = ProviderInfrastructureError(
      provider="openrouter",
      error_kind="authentication",
      http_status=401,
      detail=(
          "Manage it using "
          "https://openrouter.ai/workspaces/team/keys/"
          f"{key_identifier}"
      ),
  )

  assert key_identifier not in str(error)
  assert "https://openrouter.ai/workspaces/team" not in str(error)
  assert "[REDACTED_OPENROUTER_MANAGEMENT_URL]" in str(error)


@pytest.mark.parametrize("http_status", (True, 1, 99, 600))
def test_exception_cannot_emit_status_rejected_by_process_boundary(http_status):
  with pytest.raises(ValueError):
    EvaluationDispositionError(
        "provider failed",
        disposition="transient_infra",
        error_kind="connection",
        http_status=http_status,
    )


def test_security_diagnostic_accepts_only_bounded_identifier_evidence():
  error = HarnessSecurityError(
      "native_call_log_parent_mismatch",
      diagnostic={
          "harness": "openclaw",
          "tool_name": "slick/send_message",
          "call_id": "call-123",
          "turn_id": 7,
          "expected_count": 2,
          "observed_count": 1,
      },
  )

  assert error.diagnostic_record() == {
      "version": 1,
      "error_kind": "native_call_log_parent_mismatch",
      "evidence": {
          "harness": "openclaw",
          "tool_name": "slick/send_message",
          "call_id": "call-123",
          "turn_id": 7,
          "expected_count": 2,
          "observed_count": 1,
      },
  }


@pytest.mark.parametrize(
    "diagnostic",
    (
        {"args": {"secret": "value"}},
        {"result": "provider output"},
        {"tool_name": "contains spaces"},
        {"call_id": "x" * 161},
        {"observed_count": 1.5},
    ),
)
def test_security_diagnostic_rejects_unbounded_or_sensitive_shapes(diagnostic):
  with pytest.raises((TypeError, ValueError)):
    HarnessSecurityError("trace_mismatch", diagnostic=diagnostic)


def test_precise_inner_429_outranks_generic_outer_403():
  """Compatibility wrappers must not hide a structured provider cause."""

  class PermissionDeniedError(RuntimeError):
    pass

  PermissionDeniedError.__module__ = "litellm.exceptions"

  class ClientError(RuntimeError):
    pass

  ClientError.__module__ = "google.genai.errors"

  inner = ClientError("opaque inner provider failure")
  inner.status_code = 429
  inner.body = {
      "error": {
          "code": 429,
          "status": "RESOURCE_EXHAUSTED",
          "details": [{"type": "google.rpc.RetryInfo"}],
      }
  }
  outer = PermissionDeniedError("opaque compatibility wrapper")
  outer.status_code = 403
  outer.__cause__ = inner

  assert provider_infra_disposition_from_exception(
      outer, provider="gemini"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "gemini",
      "http_status": 429,
      "phase": "model_call",
      "provider_reason": "resource_exhausted",
  }


def test_generic_inner_429_outranks_named_outer_permission_wrapper():
  class PermissionDeniedError(RuntimeError):
    pass

  PermissionDeniedError.__module__ = "litellm.exceptions"

  class APIStatusError(RuntimeError):
    pass

  APIStatusError.__module__ = "anthropic"

  inner = APIStatusError("opaque root")
  inner.status_code = 429
  outer = PermissionDeniedError("opaque compatibility wrapper")
  outer.status_code = 403
  outer.__cause__ = inner

  assert provider_infra_disposition_from_exception(
      outer, provider="anthropic"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "anthropic",
      "http_status": 429,
      "phase": "model_call",
  }


def test_openhands_original_exception_is_part_of_trusted_chain():
  class ConversationRunError(RuntimeError):
    pass

  ConversationRunError.__module__ = "openhands.sdk.conversation"

  class RateLimitError(RuntimeError):
    pass

  RateLimitError.__module__ = "anthropic"

  inner = RateLimitError("opaque")
  inner.status_code = 429
  outer = ConversationRunError("opaque wrapper")
  outer.original_exception = inner

  assert provider_infra_disposition_from_exception(
      outer, provider="anthropic"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "anthropic",
      "http_status": 429,
      "phase": "model_call",
  }


def test_openhands_outer_403_cannot_hide_nested_gemini_429():
  """Preserve error classification through the complete exception wrapper chain."""

  class ConversationRunError(RuntimeError):
    pass

  ConversationRunError.__module__ = "openhands.sdk.conversation"

  class PermissionDeniedError(RuntimeError):
    pass

  PermissionDeniedError.__module__ = "litellm.exceptions"

  class ClientError(RuntimeError):
    pass

  ClientError.__module__ = "google.genai.errors"

  provider_error = ClientError("opaque Gemini failure")
  provider_error.status_code = 429
  provider_error.body = {
      "error": {
          "code": 429,
          "status": "RESOURCE_EXHAUSTED",
          "details": [{"type": "google.rpc.RetryInfo"}],
      }
  }
  compatibility_error = PermissionDeniedError("opaque LiteLLM wrapper")
  compatibility_error.status_code = 403
  compatibility_error.__cause__ = provider_error
  openhands_error = ConversationRunError("opaque OpenHands wrapper")
  openhands_error.original_exception = compatibility_error

  assert provider_infra_disposition_from_exception(
      openhands_error, provider="gemini"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "gemini",
      "http_status": 429,
      "phase": "model_call",
      "provider_reason": "resource_exhausted",
  }


@pytest.mark.parametrize(
    "body",
    [
        {"error": {"code": 403}},
        {
            "error": {
                "code": 403,
                "metadata": {"error_type": "permission_denied"},
            }
        },
        {
            "error": {
                "code": "invalid_api_key",
                "metadata": {"error_type": "authentication"},
            }
        },
        {
            "error": {
                "code": 403,
                "metadata": {
                    "reasons": ["moderation flag"],
                    "flagged_input": "bounded",
                },
            }
        },
    ],
)
def test_openhands_ambiguous_openrouter_403_chain_remains_unresolved(body):
  class ConversationRunError(RuntimeError):
    pass

  ConversationRunError.__module__ = "openhands.sdk.conversation"

  class PermissionDeniedError(RuntimeError):
    pass

  PermissionDeniedError.__module__ = "litellm.exceptions"
  inner = PermissionDeniedError("untrusted provider prose")
  inner.status_code = 403
  inner.body = body
  outer = ConversationRunError("OpenHands wrapper")
  outer.original_exception = inner

  assert (
      provider_infra_disposition_from_exception(outer, provider="openrouter")
      is None
  )


def test_archived_openhands_openrouter_key_limit_403_remains_unresolved():
  """July 31: a key-limit 403 is still ambiguous under OpenRouter's contract."""

  class ConversationRunError(RuntimeError):
    pass

  ConversationRunError.__module__ = "openhands.sdk.conversation"

  class APIError(RuntimeError):
    pass

  APIError.__module__ = "litellm.exceptions"
  inner = APIError(
      "APIError: OpenrouterException - "
      '{"error":{"message":"Key limit exceeded (total limit). Manage it '
      'using https://openrouter.ai/workspaces/[redacted]/keys/[redacted]",'
      '"code":403}}'
  )
  inner.status_code = 403
  inner.body = {
      "error": {
          "message": "Key limit exceeded (total limit)",
          "code": 403,
      }
  }
  outer = ConversationRunError(
      "Conversation run failed for id=bdd640fb-0667-4ad1-9c80-317fa3b1799d"
  )
  outer.original_exception = inner

  assert (
      provider_infra_disposition_from_exception(outer, provider="openrouter")
      is None
  )
  assert provider_unresolved_failure_from_exception(
      outer,
      error_kind="provider_403_unresolved",
      phase="openrouter_harness",
      provider="openrouter",
  ) == {
      "error_kind": "provider_403_unresolved",
      "provider": "openrouter",
      "http_status": 403,
      "phase": "openrouter_harness",
  }


def test_ambiguous_deeper_openrouter_403_cannot_override_retryable_wrapper():
  class APIStatusError(RuntimeError):
    pass

  APIStatusError.__module__ = "openai"
  cause = APIStatusError("opaque root")
  cause.status_code = 403
  wrapper = APIStatusError("opaque wrapper")
  wrapper.status_code = 429
  wrapper.__cause__ = cause

  assert provider_infra_disposition_from_exception(
      wrapper, provider="openrouter"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "openrouter",
      "http_status": 429,
      "phase": "model_call",
  }


def test_error_prose_cannot_override_structured_status_chain():
  class APIConnectionError(RuntimeError):
    pass

  APIConnectionError.__module__ = "openai"
  error = APIConnectionError("429 RESOURCE_EXHAUSTED written only in prose")

  assert provider_infra_disposition_from_exception(
      error, provider="openrouter"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "connection",
      "provider": "openrouter",
      "phase": "model_call",
  }


def test_all_provider_5xx_statuses_are_transient():
  class APIStatusError(RuntimeError):
    pass

  APIStatusError.__module__ = "openai"
  # Preserve the provider status code through exception wrapping.
  for status in (500, 501, 502, 505, 511, 599):
    error = APIStatusError("opaque")
    error.status_code = status
    assert provider_infra_disposition_from_exception(
        error, provider="openrouter"
    ) == {
        "disposition": "transient_infra",
        "error_kind": "upstream_5xx",
        "provider": "openrouter",
        "http_status": status,
        "phase": "model_call",
    }


@pytest.mark.parametrize(
    ("error", "kind", "status"),
    [
        (httpx.ReadTimeout("opaque"), "timeout", 408),
        (httpx.ConnectError("opaque"), "connection", 503),
    ],
)
def test_structured_httpx_transport_types_are_provider_infra(
    error, kind, status
):
  assert provider_infra_disposition_from_exception(
      error, provider="google", allow_generic_transport=True
  ) == {
      "disposition": "transient_infra",
      "error_kind": kind,
      "provider": "google",
      "http_status": status,
      "phase": "model_call",
  }


def test_provider_unresolved_uses_only_sdk_structure_and_bounded_fields():
  class ClientError(RuntimeError):
    pass

  ClientError.__module__ = "google.genai.errors"
  error = ClientError("SECRET_SENTINEL and arbitrary provider prose")
  error.status_code = 400

  assert provider_unresolved_failure_from_exception(
      error,
      error_kind="tool_provider_unclassified",
      phase="tool_call",
  ) == {
      "error_kind": "tool_provider_unclassified",
      "provider": "google",
      "http_status": 400,
      "phase": "tool_call",
  }


def test_provider_unresolved_rejects_standalone_http_transport_ownership():
  response = httpx.Response(401, request=httpx.Request("GET", "http://local"))
  error = httpx.HTTPStatusError(
      "local request rejected", request=response.request, response=response
  )
  assert (
      provider_unresolved_failure_from_exception(
          error,
          error_kind="tool_provider_unclassified",
          phase="tool_call",
      )
      is None
  )


def test_arbitrary_remote_module_attribute_has_no_provider_authority():
  error = RuntimeError("local benchmark failure")
  error.remote_module = "openai"
  error.status_code = 429

  assert (
      provider_infra_disposition_from_exception(error, provider="google")
      is None
  )
  assert (
      provider_unresolved_failure_from_exception(
          error,
          error_kind="tool_provider_unclassified",
          phase="tool_call",
      )
      is None
  )


def test_exact_gemini_remote_wrapper_retains_provider_authority():
  from multiverse.providers.gemini_client import GeminiWorkerRemoteError

  error = GeminiWorkerRemoteError(
      "opaque",
      remote_module="google.genai.errors",
      remote_type="ClientError",
      status_code=429,
      code="RESOURCE_EXHAUSTED",
  )

  assert provider_infra_disposition_from_exception(
      error, provider="google"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "google",
      "http_status": 429,
      "phase": "model_call",
  }

  assert provider_unresolved_failure_from_exception(
      error,
      error_kind="tool_provider_unclassified",
      phase="tool_call",
  ) == {
      "error_kind": "tool_provider_unclassified",
      "provider": "google",
      "http_status": 429,
      "phase": "tool_call",
  }


@pytest.mark.parametrize(
    ("error", "disposition", "kind"),
    [
        pytest.param(
            __import__(
                "google.auth.exceptions", fromlist=["x"]
            ).DefaultCredentialsError("opaque"),
            "setup_infra",
            "authentication",
            id="default-credentials",
        ),
        pytest.param(
            __import__("google.auth.exceptions", fromlist=["x"]).RefreshError(
                "opaque", retryable=False
            ),
            "setup_infra",
            "authentication",
            id="nonretryable-refresh",
        ),
        pytest.param(
            __import__("google.auth.exceptions", fromlist=["x"]).RefreshError(
                "opaque", retryable=True
            ),
            "transient_infra",
            "credential_refresh",
            id="retryable-refresh",
        ),
        pytest.param(
            __import__("google.auth.exceptions", fromlist=["x"]).TransportError(
                "opaque"
            ),
            "transient_infra",
            "connection",
            id="transport",
        ),
    ],
)
def test_google_auth_types_have_structural_provider_classification(
    error, disposition, kind
):
  assert provider_infra_disposition_from_exception(error) == {
      "disposition": disposition,
      "error_kind": kind,
      "provider": "google",
      "phase": "model_call",
  }


def test_foreign_gemini_worker_name_has_no_structural_authority():
  ForeignWorkerError = type(
      "GeminiWorkerConnectionError",
      (ConnectionError,),
      {"__module__": "custom_harness.worker"},
  )

  assert (
      provider_infra_disposition_from_exception(ForeignWorkerError("opaque"))
      is None
  )


def _google_client_error(status_code, reason):
  class ClientError(RuntimeError):
    pass

  ClientError.__module__ = "google.genai.errors"
  error = ClientError("opaque provider prose")
  error.status_code = status_code
  error.body = {"error": {"code": status_code, "status": reason}}
  return error


def test_google_terminal_403_reason_is_setup_infra():
  """A 403 for a suspended consumer or disabled service is not quota pressure.
  It cannot recover by waiting or rotating keys."""
  for reason in ("CONSUMER_SUSPENDED", "SERVICE_DISABLED"):
    record = provider_infra_disposition_from_exception(
        _google_client_error(403, reason), provider="gemini"
    )
    assert record["disposition"] == "setup_infra", reason
    assert record["error_kind"] == "authentication", reason
    assert record["http_status"] == 403
    assert record["provider_reason"] == reason.lower()


def test_google_terminal_detail_reason_wins_over_generic_status():
  error = _google_client_error(403, "PERMISSION_DENIED")
  error.body["error"]["details"] = [{"reason": "SERVICE_DISABLED"}]

  record = provider_infra_disposition_from_exception(error, provider="gemini")

  assert record["disposition"] == "setup_infra"
  assert record["error_kind"] == "authentication"
  assert record["provider_reason"] == "service_disabled"


def test_provider_infrastructure_error_preserves_provider_reason():
  """Reconstructing ProviderInfrastructureError preserves provider_reason."""
  error = ProviderInfrastructureError(
      provider="gemini",
      error_kind="quota_permission",
      http_status=403,
      disposition="transient_infra",
      provider_reason="permission_denied",
      detail="user-sim call failed",
  )
  assert error.provider_reason == "permission_denied"
  assert error.disposition_record()["provider_reason"] == "permission_denied"


def test_google_permission_denied_403_is_retryable_quota_pressure():
  """Google can report shared-key overload as 403/PERMISSION_DENIED.
  While another healthy key is available, this is a retryable failure."""
  assert provider_infra_disposition_from_exception(
      _google_client_error(403, "PERMISSION_DENIED"), provider="gemini"
  ) == {
      "disposition": "transient_infra",
      "error_kind": "quota_permission",
      "provider": "gemini",
      "http_status": 403,
      "phase": "model_call",
      "provider_reason": "permission_denied",
  }


def test_google_403_with_invalid_key_marker_keeps_setup_authority():
  assert provider_infra_disposition_from_exception(
      _google_client_error(403, "API_KEY_INVALID"), provider="gemini"
  ) == {
      "disposition": "setup_infra",
      "error_kind": "authentication",
      "provider": "gemini",
      "http_status": 403,
      "phase": "model_call",
      "provider_reason": "api_key_invalid",
  }


def test_disposition_round_trips_provider_reason():
  record = EvaluationDisposition(
      disposition="transient_infra",
      error_kind="quota_permission",
      provider="gemini",
      http_status=403,
      phase="model_call",
      provider_reason="permission_denied",
  ).to_record()
  assert EvaluationDisposition.from_mapping(record).provider_reason == (
      "permission_denied"
  )


def test_disposition_round_trips_bounded_failure_scope():
  record = EvaluationDisposition(
      disposition="transient_infra",
      error_kind="state_fetch_transport",
      phase="state_fetch",
      failure_scope="final.gridwell_drive",
      failure_subtype="readtimeout",
  ).to_record()

  round_tripped = EvaluationDisposition.from_mapping(record)
  assert round_tripped.failure_scope == "final.gridwell_drive"
  assert round_tripped.failure_subtype == "readtimeout"


def test_snapshot_failure_scope_has_one_canonical_bounded_grammar():
  scope = snapshot_failure_scope("final", "Gridwell Drive")

  assert scope == "final.gridwell_drive"
  assert parse_snapshot_failure_scope(scope) == ("final", "gridwell_drive")
  assert parse_snapshot_failure_scope("other.gridwell_drive") is None
  with pytest.raises(ValueError, match="unsupported snapshot stage"):
    snapshot_failure_scope("other", "gridwell_drive")
