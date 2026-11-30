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

"""Exceptions and evaluation dispositions shared across the package."""

import dataclasses
import inspect
import re
from typing import Any
from typing import Dict
from typing import Mapping
from typing import Optional

from multiverse.utils.secure_output import redact_provider_management_identifiers

_SAFE_KIND_RE = re.compile(r"[^a-z0-9_.-]+")
_DISPOSITION_TOKEN_RE = re.compile(r"^[a-z0-9_.-]{1,80}$")
_UNRESOLVED_DETAIL_MAX_CHARS = 500
KEY_POOL_EXHAUSTED_ATTR = "_multiverse_key_pool_exhausted"
RETRY_BUDGET_EXHAUSTED_ATTR = "_multiverse_provider_retry_budget_exhausted"
_ALLOWED_DISPOSITIONS = {
    "setup_infra",
    "transient_infra",
    "security_failure",
}
DISPOSITION_RECORD_FIELDS = (
    "disposition",
    "error_kind",
    "provider",
    "http_status",
    "phase",
    "failure_scope",
    "failure_subtype",
    "provider_reason",
)
_DISPOSITION_FIELDS = frozenset(DISPOSITION_RECORD_FIELDS)
_DISPOSITION_OPTIONAL_FIELDS = DISPOSITION_RECORD_FIELDS[2:]
_DISPOSITION_TOKEN_FIELDS = (
    "error_kind",
    "provider",
    "phase",
    "failure_scope",
    "failure_subtype",
    "provider_reason",
)
_SNAPSHOT_FAILURE_STAGES = frozenset({"initial", "final"})

# Security diagnostics cross the same container boundary as a disposition,
# but never participate in deciding whether a sample is skipped.  Keep the
# vocabulary deliberately small so call arguments, tool results, provider
# prose, and credentials cannot be attached accidentally.
_SECURITY_DIAGNOSTIC_FIELDS = {
    "harness",
    "tool_name",
    "call_id",
    "turn_id",
    "session_id",
    "record_id",
    "parent_id",
    "gate_call_id",
    "gate_instance_id",
    "native_call_id",
    "expected_count",
    "observed_count",
    "expected_digest",
    "observed_digest",
    "status",
}
_SECURITY_DIAGNOSTIC_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")


def _safe_kind(value: object, default: str) -> str:
  text = _SAFE_KIND_RE.sub("_", str(value or "").strip().lower()).strip("_")
  return text[:80] or default


def snapshot_failure_scope(stage: str, target: str) -> str:
  """Encode one bounded DB-snapshot stage/target disposition token."""
  if stage not in _SNAPSHOT_FAILURE_STAGES:
    raise ValueError(f"unsupported snapshot stage: {stage!r}")
  normalized_target = _SAFE_KIND_RE.sub(
      "_", str(target or "").strip().lower()
  ).strip("_")
  if not normalized_target:
    raise ValueError("snapshot failure target must not be empty")
  available = 80 - len(stage) - 1
  return f"{stage}.{normalized_target[:available]}"


def parse_snapshot_failure_scope(value: object) -> tuple[str, str] | None:
  """Decode a canonical DB-snapshot failure scope, if valid."""
  if not isinstance(value, str) or not _DISPOSITION_TOKEN_RE.fullmatch(value):
    return None
  stage, separator, target = value.partition(".")
  if stage not in _SNAPSHOT_FAILURE_STAGES or separator != "." or not target:
    return None
  return stage, target


def _safe_unresolved_detail(value: object) -> str:
  """Return one bounded, single-line diagnostic with credentials redacted."""
  text = redact_provider_management_identifiers(str(value or ""))
  text = " ".join(text.split())
  return text[:_UNRESOLVED_DETAIL_MAX_CHARS]


@dataclasses.dataclass(frozen=True)
class EvaluationDisposition:
  """Canonical trusted non-score outcome crossing process boundaries."""

  disposition: str
  error_kind: str
  provider: Optional[str] = None
  http_status: Optional[int] = None
  phase: Optional[str] = None
  # Bounded non-prose subresource/stage evidence used when the generic error
  # kind alone cannot establish that failures from separate runs are equal.
  # Example: ``final.gridwell_drive`` for a DB snapshot read.
  failure_scope: Optional[str] = None
  # Bounded structural exception/response evidence used to keep unlike
  # status-less failures from appearing identical across retries.
  # Example: ``readtimeout`` versus ``connectionerror``.
  failure_subtype: Optional[str] = None
  # The provider's own structured reason enum (e.g. Google's
  # PERMISSION_DENIED vs CONSUMER_SUSPENDED), lowercased. Without it a
  # quota-shaped 403 and a genuinely revoked key were indistinguishable
  # after the fact.
  provider_reason: Optional[str] = None

  def __post_init__(self) -> None:
    if self.disposition not in _ALLOWED_DISPOSITIONS:
      raise ValueError(
          f"Unsupported evaluation disposition: {self.disposition!r}"
      )
    for name in _DISPOSITION_TOKEN_FIELDS:
      value = getattr(self, name)
      if value is None and name != "error_kind":
        continue
      if not isinstance(value, str) or not _DISPOSITION_TOKEN_RE.fullmatch(
          value
      ):
        raise ValueError(f"Invalid evaluation disposition {name}: {value!r}")
    if self.http_status is not None and (
        isinstance(self.http_status, bool)
        or not isinstance(self.http_status, int)
        or not 100 <= self.http_status <= 599
    ):
      raise ValueError(
          f"Invalid evaluation disposition http_status: {self.http_status!r}"
      )
    if (
        self.provider == "openrouter"
        and self.http_status == 403
        and self.disposition in {"setup_infra", "transient_infra"}
    ):
      raise ValueError(
          "OpenRouter HTTP 403 is ambiguous and has no infrastructure-skip"
          " authority"
      )

  @classmethod
  def from_mapping(cls, candidate: object) -> Optional["EvaluationDisposition"]:
    if not isinstance(candidate, Mapping) or not set(candidate).issubset(
        _DISPOSITION_FIELDS
    ):
      return None
    try:
      return cls(
          disposition=candidate.get("disposition"),
          error_kind=candidate.get("error_kind"),
          provider=candidate.get("provider"),
          http_status=candidate.get("http_status"),
          phase=candidate.get("phase"),
          failure_scope=candidate.get("failure_scope"),
          failure_subtype=candidate.get("failure_subtype"),
          provider_reason=candidate.get("provider_reason"),
      )
    except (TypeError, ValueError):
      return None

  def to_record(self) -> Dict[str, Any]:
    record: Dict[str, Any] = {
        "disposition": self.disposition,
        "error_kind": self.error_kind,
    }
    for name in _DISPOSITION_OPTIONAL_FIELDS:
      value = getattr(self, name)
      if value is not None:
        record[name] = value
    return record


@dataclasses.dataclass(frozen=True)
class UnresolvedFailure:
  """Bounded diagnostic for an unscored, non-disposition failure."""

  error_kind: str
  provider: Optional[str] = None
  http_status: Optional[int] = None
  phase: Optional[str] = None
  detail: Optional[str] = None

  def __post_init__(self) -> None:
    for name in ("error_kind", "provider", "phase"):
      value = getattr(self, name)
      if value is None and name != "error_kind":
        continue
      if not isinstance(value, str) or not _DISPOSITION_TOKEN_RE.fullmatch(
          value
      ):
        raise ValueError(f"Invalid unresolved failure {name}: {value!r}")
    if self.http_status is not None and (
        isinstance(self.http_status, bool)
        or not isinstance(self.http_status, int)
        or not 100 <= self.http_status <= 599
    ):
      raise ValueError(
          f"Invalid unresolved failure http_status: {self.http_status!r}"
      )
    if self.detail is not None and (
        not isinstance(self.detail, str)
        or not self.detail
        or len(self.detail) > _UNRESOLVED_DETAIL_MAX_CHARS
        or "\n" in self.detail
        or "\r" in self.detail
    ):
      raise ValueError(f"Invalid unresolved failure detail: {self.detail!r}")

  @classmethod
  def from_mapping(cls, candidate: object) -> Optional["UnresolvedFailure"]:
    fields = {"error_kind", "provider", "http_status", "phase", "detail"}
    if not isinstance(candidate, Mapping) or not set(candidate).issubset(
        fields
    ):
      return None
    try:
      return cls(
          error_kind=candidate.get("error_kind"),
          provider=candidate.get("provider"),
          http_status=candidate.get("http_status"),
          phase=candidate.get("phase"),
          detail=candidate.get("detail"),
      )
    except (TypeError, ValueError):
      return None

  def to_record(self) -> Dict[str, Any]:
    record: Dict[str, Any] = {"error_kind": self.error_kind}
    for name in ("provider", "http_status", "phase", "detail"):
      value = getattr(self, name)
      if value is not None:
        record[name] = value
    return record


class EvaluationDispositionError(RuntimeError):
  """Trusted control/provider failure with machine-readable disposition."""

  def __init__(
      self,
      message: str,
      *,
      disposition: str,
      error_kind: str,
      provider: Optional[str] = None,
      http_status: Optional[int] = None,
      phase: Optional[str] = None,
      failure_scope: Optional[str] = None,
      failure_subtype: Optional[str] = None,
      provider_reason: Optional[str] = None,
  ):
    canonical = EvaluationDisposition(
        disposition=disposition,
        error_kind=_safe_kind(error_kind, "unknown"),
        provider=_safe_kind(provider, "unknown") if provider else None,
        http_status=int(http_status) if http_status is not None else None,
        phase=_safe_kind(phase, "unknown") if phase else None,
        failure_scope=(
            _safe_kind(failure_scope, "unknown") if failure_scope else None
        ),
        failure_subtype=(
            _safe_kind(failure_subtype, "unknown") if failure_subtype else None
        ),
        provider_reason=(
            _safe_kind(provider_reason, "unknown") if provider_reason else None
        ),
    )
    self.disposition = canonical.disposition
    self.error_kind = canonical.error_kind
    self.provider = canonical.provider
    self.http_status = canonical.http_status
    self.phase = canonical.phase
    self.failure_scope = canonical.failure_scope
    self.failure_subtype = canonical.failure_subtype
    self.provider_reason = canonical.provider_reason
    super().__init__(message)

  def disposition_record(self) -> Dict[str, Any]:
    return EvaluationDisposition(
        disposition=self.disposition,
        error_kind=self.error_kind,
        provider=self.provider,
        http_status=self.http_status,
        phase=self.phase,
        failure_scope=self.failure_scope,
        failure_subtype=self.failure_subtype,
        provider_reason=self.provider_reason,
    ).to_record()


class ProviderInfrastructureError(EvaluationDispositionError):
  """A trusted provider/harness adapter reported upstream infrastructure."""

  def __init__(
      self,
      *,
      provider: str,
      error_kind: str,
      detail: str,
      http_status: Optional[int] = None,
      phase: str = "model_call",
      disposition: Optional[str] = None,
      failure_scope: Optional[str] = None,
      failure_subtype: Optional[str] = None,
      provider_reason: Optional[str] = None,
  ):
    canonical_provider = _safe_kind(provider, "unknown")
    if canonical_provider == "openrouter" and http_status == 403:
      # OpenRouter documents 403 as covering insufficient key permissions,
      # guardrail blocks, and moderation flags. Once an adapter reports that
      # status, no attached kind can recover the lost distinction. Keep the
      # cell unresolved instead of granting an infrastructure skip.
      raise HarnessInternalError(
          harness="openrouter", error_kind="provider_403_unresolved"
      )
    if disposition is None:
      disposition = (
          "setup_infra" if http_status in {401, 402, 403} else "transient_infra"
      )
    detail = redact_provider_management_identifiers(detail)
    super().__init__(
        f"provider infrastructure ({provider}/{error_kind}): {detail}",
        disposition=disposition,
        error_kind=error_kind,
        provider=provider,
        http_status=http_status,
        phase=phase,
        failure_scope=failure_scope,
        failure_subtype=failure_subtype,
        provider_reason=provider_reason,
    )


class SetupInfrastructureError(EvaluationDispositionError):
  """Trusted runner/setup failure before a scoreable model outcome exists."""

  def __init__(
      self,
      *,
      error_kind: str,
      phase: str,
      detail: str,
      http_status: Optional[int] = None,
      failure_scope: Optional[str] = None,
      failure_subtype: Optional[str] = None,
  ):
    super().__init__(
        f"setup infrastructure ({phase}/{error_kind}): {detail}",
        disposition="setup_infra",
        error_kind=error_kind,
        http_status=http_status,
        phase=phase,
        failure_scope=failure_scope,
        failure_subtype=failure_subtype,
    )


class TransientInfrastructureError(EvaluationDispositionError):
  """Trusted local/runtime liveness failure that should be retried."""

  def __init__(
      self,
      *,
      error_kind: str,
      phase: str,
      detail: str,
      http_status: Optional[int] = None,
      failure_scope: Optional[str] = None,
      failure_subtype: Optional[str] = None,
  ):
    super().__init__(
        f"transient infrastructure ({phase}/{error_kind}): {detail}",
        disposition="transient_infra",
        error_kind=error_kind,
        http_status=http_status,
        phase=phase,
        failure_scope=failure_scope,
        failure_subtype=failure_subtype,
    )


class UnscoredExecutionError(RuntimeError):
  """A trusted execution failure that leaves the cell ``unresolved``.

  ``unresolved`` is already MultiVerse's public, retryable, non-score state.
  This exception retains a bounded machine-readable reason without creating
  another public skip disposition.  Unlike setup/transient/security failures,
  it therefore never authorizes a ``skipped`` result skeleton.
  """

  def __init__(
      self,
      *,
      error_kind: str,
      phase: str,
      detail: str,
      provider: Optional[str] = None,
      http_status: Optional[int] = None,
      persist_detail: bool = False,
  ):
    canonical = UnresolvedFailure(
        error_kind=_safe_kind(error_kind, "unknown"),
        provider=_safe_kind(provider, "unknown") if provider else None,
        http_status=int(http_status) if http_status is not None else None,
        phase=_safe_kind(phase, "unknown"),
        detail=_safe_unresolved_detail(detail) if persist_detail else None,
    )
    self.error_kind = canonical.error_kind
    self.provider = canonical.provider
    self.http_status = canonical.http_status
    self.phase = canonical.phase
    self.detail = canonical.detail
    super().__init__(
        f"unscored execution error ({self.phase}/{self.error_kind}): {detail}"
    )

  def unresolved_failure_record(
      self, *, include_detail: bool = False
  ) -> Dict[str, Any]:
    detail = self.detail
    if include_detail and detail is None:
      detail = _safe_unresolved_detail(str(self))
    return UnresolvedFailure(
        error_kind=self.error_kind,
        provider=self.provider,
        http_status=self.http_status,
        phase=self.phase,
        detail=detail,
    ).to_record()


class HarnessInternalError(UnscoredExecutionError):
  """Typed, unscored harness/protocol correctness failure."""

  def __init__(self, *, harness: str, error_kind: str):
    self.harness = _safe_kind(harness, "unknown")
    canonical_kind = _safe_kind(error_kind, "unknown")
    super().__init__(
        error_kind=canonical_kind,
        phase=f"{self.harness}_harness",
        detail=f"harness internal failure ({self.harness}/{canonical_kind})",
    )


class ScoreableModelError(RuntimeError):
  """A typed model-produced terminal failure that remains scoreable.

  Free-form exception text is diagnostic only.  The bounded ``error_kind``
  field is the authority used by the execution engine. Source-owned provider,
  harness, policy, and deadline terminations use ``UnscoredExecutionError``
  instead. Clearly attributable model failures such as malformed tool-call
  JSON and exhaustion of the model's context window remain ordinary scored
  outcomes.
  """

  _ALLOWED_ERROR_KINDS = frozenset({
      "context_window",
      "content_filter",
      "json_decode",
      "malformed",
      "output_limit",
      "policy_block",
  })

  def __init__(self, *, error_kind: str, detail: str):
    if error_kind not in self._ALLOWED_ERROR_KINDS:
      raise ValueError(f"Unsupported scoreable model error: {error_kind!r}")
    self.error_kind = error_kind
    super().__init__(detail)


def provider_infra_disposition_from_exception(
    exc: BaseException,
    *,
    provider: Optional[str] = None,
    allow_generic_transport: bool = False,
) -> Optional[Dict[str, Any]]:
  """Classify only structural exception evidence, never message prose.

  The original exception and its explicit cause chain are still in hand here. Known
  provider exception classes and numeric upstream statuses are admissible;
  strings such as ``service unavailable`` are intentionally ignored.
  """
  # A provider stack commonly wraps the precise upstream exception in a less
  # precise compatibility exception.  LiteLLM, for example, can expose an
  # outer 403 while preserving Google's structured 429/RESOURCE_EXHAUSTED as
  # its cause.  Returning the first recognizable exception makes the wrapper
  # win and turns a retryable quota failure into a setup failure.  Inspect the
  # complete trusted chain and select the strongest machine signal instead.
  candidates = []
  seen = set()
  pending: list[tuple[BaseException, int]] = [(exc, 0)]
  while pending:
    current, depth = pending.pop(0)
    if id(current) in seen:
      continue
    seen.add(id(current))
    if isinstance(current, EvaluationDispositionError):
      return current.disposition_record()

    name = type(current).__name__
    low_name = name.lower()
    module = type(current).__module__.lower()
    remote_module = _trusted_remote_provider_module(current)
    status = _provider_http_status(current)
    structured_status, structured_codes = _structured_provider_signal(current)
    if structured_status is not None:
      status = structured_status
    requested_provider = _safe_kind(provider, "unknown") if provider else None
    provider_hint = (
        None if requested_provider in {None, "unknown"} else provider
    )
    kind = None
    disposition = "transient_infra"
    specificity = 0
    if requested_provider == "openrouter" and status == 403:
      # OpenRouter's 403 and permission_denied categories cover both account
      # permissions and policy blocks. This exception contributes no skip
      # candidate; a separate, more precise cause (for example 429) can still
      # be classified below when the chain traversal reaches it.
      pass
    elif status == 429 and (
        structured_status == 429
        or structured_codes.intersection(
            {"RESOURCE_EXHAUSTED", "RATE_LIMIT", "RATE_LIMITED"}
        )
    ):
      kind = "rate_limit"
      specificity = 100
    elif "ratelimit" in low_name or "resourceexhausted" in low_name:
      kind = "rate_limit"
      status = status or 429
      specificity = 90
    elif "internalserver" in low_name or "serviceunavailable" in low_name:
      kind = "upstream_5xx"
      specificity = 90
    elif "apitimeout" in low_name:
      kind = "timeout"
      specificity = 90
    elif low_name in {
        "connecttimeout",
        "pooltimeout",
        "readtimeout",
        "timeoutexception",
        "writetimeout",
    } and module.startswith(("httpx", "httpcore")):
      kind = "timeout"
      status = status or 408
      specificity = 90
    elif "apiconnection" in low_name or "serverdisconnected" in low_name:
      kind = "connection"
      specificity = 90
    elif low_name in {
        "connecterror",
        "networkerror",
        "protocolerror",
        "readerror",
        "remoteprotocolerror",
        "writeerror",
    } and module.startswith(("httpx", "httpcore")):
      kind = "connection"
      status = status or 503
      specificity = 90
    elif low_name in {
        "geminiworkerconnectionerror",
        "geminiworkerremoteconnectionerror",
    }:
      kind = "connection"
      specificity = 90
    elif low_name in {
        "geminiworkerdeadlineerror",
        "geminiworkerremotetimeout",
    }:
      kind = "timeout"
      specificity = 90
    elif low_name == "geminiworkerunreapederror":
      kind = "worker_unreaped"
      specificity = 90
    elif module == "google.auth.exceptions" and low_name == "transporterror":
      kind = "connection"
      specificity = 95
    elif (
        module == "google.auth.exceptions"
        and low_name == "defaultcredentialserror"
    ):
      kind = "authentication"
      disposition = "setup_infra"
      specificity = 95
    elif module == "google.auth.exceptions" and low_name == "refresherror":
      if getattr(current, "retryable", None) is True:
        kind = "credential_refresh"
      else:
        kind = "authentication"
        disposition = "setup_infra"
      specificity = 95
    elif _is_google_403(
        status, requested_provider, module, remote_module
    ) and structured_codes.intersection(_GOOGLE_TERMINAL_403_REASONS):
      # A 403 whose reason names a suspended consumer, disabled service, or
      # blocked/invalid credential state is terminal for the run even though
      # it travels with the same PERMISSION_DENIED status as quota pressure.
      kind = "authentication"
      disposition = "setup_infra"
      specificity = 100
    elif _is_google_403(
        status, requested_provider, module, remote_module
    ) and not structured_codes.intersection(
        _STRUCTURED_AUTH_CODES - {"PERMISSION_DENIED"}
    ):
      # Google expresses shared-key quota storms as intermittent 403s carrying
      # only PERMISSION_DENIED. A bad key surfaces API_KEY_INVALID/401 and
      # keeps its setup_infra authority below.
      if _quota_403_retry_exhausted(current, exc):
        # Either every key in a multi-key pool was cooling or the owning
        # retry loop spent its bounded attempt budget. This is more than one
        # lane's intermittent pressure: stop re-queuing it indefinitely.
        kind = "quota_permission_exhausted"
        disposition = "setup_infra"
      else:
        kind = "quota_permission"
        disposition = "transient_infra"
      specificity = 95
    elif structured_codes.intersection(_STRUCTURED_AUTH_CODES):
      kind = "authentication"
      disposition = "setup_infra"
      specificity = 100
    elif low_name in {
        "authenticationerror",
        "unauthenticated",
        "permissiondenied",
    }:
      kind = "authentication"
      disposition = "setup_infra"
      specificity = 90
    elif status in {401, 402, 403}:
      kind = {
          401: "authentication",
          402: "billing",
          403: "permission",
      }[status]
      disposition = "setup_infra"
      specificity = 80
    elif status == 400 and _has_structured_auth_code(current):
      kind = "authentication"
      disposition = "setup_infra"
      specificity = 100
    elif status == 408:
      kind = "timeout"
      specificity = 80
    elif status == 429:
      kind = "rate_limit"
      specificity = 80
    elif status is not None and (500 <= status <= 599 or status == 529):
      kind = "upstream_5xx"
      specificity = 80

    # Class names are admitted only from provider/client libraries. A model-
    # controlled RuntimeError named by benchmark code cannot acquire trust.
    trusted_modules = (
        "anthropic",
        "openai",
        "litellm",
        "google.api_core",
        "google.auth",
        "google.genai",
        "google.generativeai",
        "google.cloud.aiplatform",
    )
    if allow_generic_transport:
      trusted_modules += ("httpx", "httpcore", "grpc")
    provider_module = any(
        source == prefix or source.startswith(prefix + ".")
        for source in (module, remote_module)
        if source
        for prefix in trusted_modules
    )
    trusted_worker_type = (
        module == "multiverse.providers.gemini_client"
        and low_name
        in {
            "geminiworkerconnectionerror",
            "geminiworkerdeadlineerror",
            "geminiworkerremoteconnectionerror",
            "geminiworkerremotetimeout",
            "geminiworkerunreapederror",
        }
    )
    if kind and (provider_module or trusted_worker_type):
      trusted_source = next(
          (
              source
              for source in (module, remote_module)
              if source
              if any(
                  source == prefix or source.startswith(prefix + ".")
                  for prefix in trusted_modules
              )
          ),
          module,
      )
      resolved_provider = provider_hint or (
          "gemini" if trusted_worker_type else trusted_source.split(".")[0]
      )
      record = EvaluationDisposition(
          disposition=disposition,
          error_kind=kind,
          provider=_safe_kind(resolved_provider, "unknown"),
          http_status=status,
          phase="model_call",
          provider_reason=_provider_reason_token(structured_codes),
      ).to_record()
      candidates.append((specificity, depth, record))
    for nested in (
        current.__cause__,
        getattr(current, "original_exception", None),
    ):
      if isinstance(nested, BaseException) and id(nested) not in seen:
        pending.append((nested, depth + 1))
  if not candidates:
    return None
  # A deeper trusted exception is the provider root preserved by its wrapper;
  # use signal specificity only to break ties at the same depth.  Otherwise a
  # named compatibility-layer 403 can still hide a generic inner SDK 429.
  return max(candidates, key=lambda candidate: (candidate[1], candidate[0]))[2]


# Google ``ErrorInfo.reason`` values that describe a disabled/suspended/blocked
# credential or project. They arrive as 403/PERMISSION_DENIED like quota
# pressure but never recover by waiting or rotating keys.
_GOOGLE_TERMINAL_403_REASONS = frozenset({
    "ACCESS_TOKEN_SCOPE_INSUFFICIENT",
    "ACCOUNT_STATE_INVALID",
    "API_KEY_ANDROID_APP_BLOCKED",
    "API_KEY_HTTP_REFERRER_BLOCKED",
    "API_KEY_IOS_APP_BLOCKED",
    "API_KEY_SERVICE_BLOCKED",
    "BILLING_DISABLED",
    "CONSUMER_INVALID",
    "CONSUMER_SUSPENDED",
    "SERVICE_DISABLED",
})
_STRUCTURED_AUTH_CODES = frozenset({
    "API_KEY_INVALID",
    "AUTHENTICATION_ERROR",
    "INVALID_API_KEY",
    "PERMISSION_DENIED",
    "UNAUTHENTICATED",
}).union(_GOOGLE_TERMINAL_403_REASONS)


def _is_google_403(
    status: Optional[int],
    requested_provider: Optional[str],
    module: str,
    remote_module: Optional[str],
) -> bool:
  """Whether this node is a Google-sourced HTTP 403 (structural evidence)."""
  return status == 403 and (
      requested_provider in {"google", "gemini"}
      or any(
          source.startswith("google.")
          for source in (module, remote_module)
          if source
      )
  )


def _quota_403_retry_exhausted(*nodes: BaseException) -> bool:
  """Whether rotation or the owning retry loop exhausted a Google 403."""
  return any(
      getattr(node, marker, False) is True
      for node in nodes
      for marker in (KEY_POOL_EXHAUSTED_ATTR, RETRY_BUDGET_EXHAUSTED_ATTR)
  )


_STRUCTURED_CODE_FIELDS = {"code", "reason", "status", "type"}
_PROVIDER_REASON_ENUM_RE = re.compile(r"^[A-Z][A-Z0-9_]{2,60}$")


def _provider_reason_token(structured_codes: set) -> Optional[str]:
  """Pick the provider's reason enum (e.g. RESOURCE_EXHAUSTED) as a token.

  The structured signal set also carries detail type names such as
  ``google.rpc.RetryInfo``; only UPPER_SNAKE enum values are reasons.
  """
  reasons = sorted(
      code
      for code in structured_codes
      if isinstance(code, str) and _PROVIDER_REASON_ENUM_RE.fullmatch(code)
  )
  if not reasons:
    return None
  # Google uses PERMISSION_DENIED as the outer status even when ErrorInfo
  # carries a more precise terminal reason. Preserve the reason that decided
  # the disposition instead of letting alphabetical order select the envelope.
  terminal_reasons = sorted(
      set(reasons).intersection(_GOOGLE_TERMINAL_403_REASONS)
  )
  selected = terminal_reasons[0] if terminal_reasons else reasons[0]
  return _safe_kind(selected, "unknown")


def is_structured_auth_code(value: object) -> bool:
  """Whether ``value`` is one exact allowlisted provider auth code."""
  return (
      isinstance(value, str)
      and value.upper() == value
      and value in _STRUCTURED_AUTH_CODES
  )


def _provider_http_status(exc: BaseException) -> Optional[int]:
  """Read a numeric provider status without inspecting exception prose."""
  values = [getattr(exc, "status_code", None), getattr(exc, "code", None)]
  response = getattr(exc, "response", None)
  if response is not None:
    values.append(getattr(response, "status_code", None))
  for value in values:
    if isinstance(value, bool):
      continue
    try:
      status = int(value)
    except (TypeError, ValueError):
      continue
    if 100 <= status <= 599:
      return status
  return None


_PROVIDER_SDK_MODULE_PREFIXES = (
    "anthropic",
    "openai",
    "litellm",
    "google.api_core",
    "google.auth",
    "google.genai",
    "google.generativeai",
    "google.cloud.aiplatform",
)

_TRUSTED_REMOTE_PROVIDER_WRAPPERS = frozenset({
    (
        "multiverse.providers.gemini_client",
        "geminiworkerremoteconnectionerror",
    ),
    ("multiverse.providers.gemini_client", "geminiworkerremoteerror"),
    ("multiverse.providers.gemini_client", "geminiworkerremotetimeout"),
})


def _trusted_remote_provider_module(exc: BaseException) -> Optional[str]:
  """Return a remote SDK module only for MultiVerse's exact worker wrappers.

  Ordinary Python exceptions can be assigned arbitrary attributes. Trusting a
  bare ``remote_module`` attribute therefore lets unrelated local code acquire
  provider-classification authority. The Gemini subprocess is the sole place
  where MultiVerse intentionally reconstructs a provider exception across a
  process boundary, and its three bounded wrapper types are exact here.
  """
  identity = (
      (type(exc).__module__ or "").lower(),
      type(exc).__name__.lower(),
  )
  if identity not in _TRUSTED_REMOTE_PROVIDER_WRAPPERS:
    return None
  remote_module = getattr(exc, "remote_module", None)
  return remote_module.lower() if isinstance(remote_module, str) else None


def provider_unresolved_failure_from_exception(
    exc: BaseException,
    *,
    error_kind: str,
    phase: str,
    provider: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
  """Return bounded evidence for an unclassified provider-SDK failure.

  This helper establishes ownership only.  It deliberately excludes generic
  transports such as httpx/httpcore/grpc: outside the exact provider request
  boundary those types do not reveal which component made the request.  It
  walks only explicit causes and SDK ``original_exception`` links, never
  implicit exception context or message prose.
  """
  seen = set()
  pending = [exc]
  while pending:
    current = pending.pop(0)
    if id(current) in seen:
      continue
    seen.add(id(current))
    if isinstance(
        current, (EvaluationDispositionError, UnscoredExecutionError)
    ):
      return None
    module = (type(current).__module__ or "").lower()
    remote_module = _trusted_remote_provider_module(current)
    trusted_source = next(
        (
            source
            for source in (module, remote_module)
            if source
            if any(
                source == prefix or source.startswith(prefix + ".")
                for prefix in _PROVIDER_SDK_MODULE_PREFIXES
            )
        ),
        None,
    )
    if trusted_source is not None:
      resolved_provider = provider or trusted_source.split(".")[0]
      if resolved_provider == "google":
        resolved_provider = "google"
      return UnresolvedFailure(
          error_kind=_safe_kind(error_kind, "provider_unclassified"),
          provider=_safe_kind(resolved_provider, "unknown"),
          http_status=_provider_http_status(current),
          phase=_safe_kind(phase, "unknown"),
      ).to_record()
    for nested in (
        current.__cause__,
        getattr(current, "original_exception", None),
    ):
      if isinstance(nested, BaseException) and id(nested) not in seen:
        pending.append(nested)
  return None


def _connector_documents_raise(connector: object, exc_type: type) -> bool:
  """Whether the connector's own docstring lists ``exc_type`` under Raises:."""
  if not callable(connector):
    return False
  try:
    doc = inspect.getdoc(inspect.unwrap(connector)) or ""
  except ValueError:
    return False
  in_raises = False
  for line in doc.splitlines():
    stripped = line.strip()
    if not in_raises:
      in_raises = stripped in ("Raises:", "Raises")
      continue
    if stripped and not line[:1].isspace():
      break  # the next section (e.g. Returns:) starts unindented
    if re.match(rf"{re.escape(exc_type.__name__)}\s*:", stripped):
      return True
  return False


def connector_failure_outcome_from_exception(
    exc: BaseException, *, tool_name: str, connector: object = None
) -> Optional[BaseException]:
  """Translate one exception raised by the exact connector invocation.

  Ordinary connector validation and business-domain exceptions return
  ``None`` so the caller can expose them as tool feedback.  Only structural
  provider evidence receives a typed, non-score outcome.  No provider message
  or response body is copied into that outcome.
  """
  if isinstance(exc, (EvaluationDispositionError, UnscoredExecutionError)):
    return exc
  provider_owned = provider_unresolved_failure_from_exception(
      exc,
      error_kind="tool_provider_unclassified",
      phase="tool_call",
  )
  if provider_owned is not None:
    disposition = provider_infra_disposition_from_exception(exc)
    if disposition is not None:
      return ProviderInfrastructureError(
          provider=disposition.get("provider") or "unknown",
          error_kind=disposition["error_kind"],
          http_status=disposition.get("http_status"),
          phase="tool_call",
          disposition=disposition["disposition"],
          failure_scope=disposition.get("failure_scope"),
          failure_subtype=disposition.get("failure_subtype"),
          provider_reason=disposition.get("provider_reason"),
          detail=(
              f"{_safe_kind(tool_name, 'unknown_tool')} provider call failed"
          ),
      )
    return UnscoredExecutionError(
        error_kind=provider_owned["error_kind"],
        provider=provider_owned.get("provider"),
        http_status=provider_owned.get("http_status"),
        phase=provider_owned["phase"],
        detail=f"{_safe_kind(tool_name, 'unknown_tool')} provider call failed",
    )

  # A connector may use a generic HTTP client directly. At this exact call
  # boundary transport liveness is trustworthy, but the client type still
  # does not identify a provider. In particular, a raw 401/403 must not be
  # promoted to selected-provider setup infrastructure.
  from multiverse.tool_server.infra import classify_infra_exception
  from multiverse.tool_server.infra import http_status_from_exception

  if classify_infra_exception(exc) is not None:
    return TransientInfrastructureError(
        error_kind="tool_transport",
        phase="tool_call",
        detail=f"{_safe_kind(tool_name, 'unknown_tool')} transport failed",
        http_status=http_status_from_exception(exc),
    )
  status = http_status_from_exception(exc)
  if status in {401, 403}:
    return UnscoredExecutionError(
        error_kind="tool_http_status_unclassified",
        phase="tool_call",
        http_status=status,
        detail=f"{_safe_kind(tool_name, 'unknown_tool')} HTTP auth failed",
    )
  if type(exc) is RuntimeError and _connector_documents_raise(
      connector, RuntimeError
  ):
    # Some connectors use RuntimeError as a documented business outcome
    # (zira.get_server_info: "Raised if server_info is missing"). Only a raise
    # the connector itself documents is shown to the model as tool feedback.
    return None
  if type(exc) in {AssertionError, MemoryError, RuntimeError, SystemError}:
    # Exact built-in internal failures carry no connector-defined business
    # semantics. Custom connector exception subclasses remain model-visible.
    return UnscoredExecutionError(
        error_kind="tool_connector_internal",
        phase="tool_call",
        detail=f"{_safe_kind(tool_name, 'unknown_tool')} failed internally",
    )
  return None


def _structured_provider_signal(
    exc: BaseException,
) -> tuple[Optional[int], set[str]]:
  """Extract exact status/code fields from provider-owned payload objects."""
  statuses = []
  codes = set()

  def visit(value: object) -> None:
    if isinstance(value, Mapping):
      for key, child in value.items():
        normalized_key = str(key).lower()
        if normalized_key in _STRUCTURED_CODE_FIELDS:
          if isinstance(child, int) and not isinstance(child, bool):
            if 100 <= child <= 599:
              statuses.append(child)
          elif isinstance(child, str):
            codes.add(child.upper())
        if isinstance(child, (Mapping, list, tuple)):
          visit(child)
    elif isinstance(value, (list, tuple)):
      for child in value:
        visit(child)

  for attribute in ("body", "details"):
    visit(getattr(exc, attribute, None))
  # The Gemini subprocess deliberately transports only this one bounded,
  # allowlisted field from the provider-owned error payload. It is attached
  # only to a trusted GeminiWorkerRemote* exception by the parent decoder.
  transported_auth_code = getattr(exc, "structured_auth_code", None)
  if is_structured_auth_code(transported_auth_code):
    codes.add(transported_auth_code)
  # google-genai also exposes the provider's exact machine status separately
  # from ``details``. It is not exception prose and remains subject to the
  # provider-module trust gate in the caller.
  provider_status = getattr(exc, "status", None)
  if isinstance(provider_status, str):
    codes.add(provider_status.upper())
  # Prefer a retryable structured status when wrappers contain several nested
  # status objects; otherwise retain the first exact status in the payload.
  status = 429 if 429 in statuses else (statuses[0] if statuses else None)
  return status, codes


def structured_auth_code_from_exception(
    exc: BaseException,
) -> Optional[str]:
  """Return one exact auth code suitable for a bounded worker DTO.

  No provider message or raw response body crosses this helper. Unknown text
  is intentionally discarded.
  """
  _, codes = _structured_provider_signal(exc)
  matches = sorted(codes.intersection(_STRUCTURED_AUTH_CODES))
  terminal_matches = sorted(
      set(matches).intersection(_GOOGLE_TERMINAL_403_REASONS)
  )
  return (
      terminal_matches[0]
      if terminal_matches
      else (matches[0] if matches else None)
  )


def has_terminal_google_403_reason(exc: BaseException) -> bool:
  """Whether a Google payload names a non-retryable 403 reason.

  Callers must establish the provider/module and HTTP status before using this
  signal. This helper only inspects exact structured fields; provider prose is
  never admitted into retry policy.
  """
  _, codes = _structured_provider_signal(exc)
  return bool(codes.intersection(_GOOGLE_TERMINAL_403_REASONS))


def _has_structured_auth_code(exc: BaseException) -> bool:
  """Read exact machine fields from SDK payloads, never exception prose."""

  def contains(value: object) -> bool:
    if isinstance(value, dict):
      for key, child in value.items():
        if (
            str(key).lower() in _STRUCTURED_CODE_FIELDS
            and isinstance(child, str)
            and child.upper() in _STRUCTURED_AUTH_CODES
        ):
          return True
        if isinstance(child, (dict, list, tuple)) and contains(child):
          return True
    elif isinstance(value, (list, tuple)):
      return any(contains(child) for child in value)
    return False

  return is_structured_auth_code(
      getattr(exc, "structured_auth_code", None)
  ) or any(
      contains(getattr(exc, attribute, None))
      for attribute in ("body", "details")
  )


class MaxToolLimitExceeded(Exception):
  """Custom exception for exceeding the maximum allowed tool calls."""

  def __init__(self, length=None, message="Maximum tool limit exceeded."):
    self.length = length
    if length is not None:
      self.message = f"{message} Current length: {length}"
    else:
      self.message = message
    super().__init__(self.message)


class DBInitializationError(Exception):
  """Custom exception for database initialization failures."""

  def __init__(self, message="Database initialization failed."):
    self.message = message
    super().__init__(self.message)


class OtherError(Exception):
  """Custom exception for program execution failures."""

  def __init__(self, message="Program execution failed."):
    self.message = message
    super().__init__(self.message)


class NativeTraceInfraError(EvaluationDispositionError):
  """A trusted native trace could not be read after bounded retry."""

  def __init__(self, code: str):
    self.code = code
    super().__init__(
        f"native trace unavailable: {code}",
        disposition="transient_infra",
        error_kind=code,
        phase="native_trace",
    )


class NativeTraceMalformedError(UnscoredExecutionError):
  """A completed harness turn produced unusable native trace evidence.

  Unlike ``NativeTraceInfraError``, this does not claim a transient outage. It
  means the completed turn cannot be scored safely and must be retried.
  """

  def __init__(self, code: str, diagnostic: str | None = None):
    self.code = code
    detail = f"native trace is malformed: {code}"
    if diagnostic:
      detail = f"{detail} ({diagnostic})"
    super().__init__(
        error_kind=code,
        phase="native_trace",
        detail=detail,
    )


class HarnessSecurityError(EvaluationDispositionError):
  """A secured harness could not prove trace or boundary integrity."""

  def __init__(
      self,
      code: str,
      *,
      diagnostic: Optional[Mapping[str, object]] = None,
  ):
    self.code = code
    self._diagnostic = self._validate_diagnostic(diagnostic)
    super().__init__(
        f"harness security: {code}",
        disposition="security_failure",
        error_kind=code,
        phase="harness_boundary",
    )

  @staticmethod
  def _validate_diagnostic(
      diagnostic: Optional[Mapping[str, object]],
  ) -> Dict[str, Any]:
    if diagnostic is None:
      return {}
    if not isinstance(diagnostic, Mapping):
      raise TypeError("security diagnostic must be a mapping")
    unknown = set(diagnostic) - _SECURITY_DIAGNOSTIC_FIELDS
    if unknown:
      raise ValueError(
          "unsupported security diagnostic fields: "
          + ", ".join(sorted(str(field) for field in unknown))
      )
    safe: Dict[str, Any] = {}
    for field, value in diagnostic.items():
      if value is None:
        continue
      if isinstance(value, bool):
        safe[field] = value
      elif isinstance(value, int):
        safe[field] = value
      elif isinstance(value, str) and _SECURITY_DIAGNOSTIC_TOKEN_RE.fullmatch(
          value
      ):
        safe[field] = value
      else:
        raise ValueError(f"invalid security diagnostic {field}: {value!r}")
    return safe

  def diagnostic_record(self) -> Dict[str, Any]:
    """Return bounded, schema-limited evidence that never grants authority."""
    return {
        "version": 1,
        "error_kind": self.error_kind,
        "evidence": dict(self._diagnostic),
    }


def validate_security_diagnostic_record(
    candidate: object, *, error_kind: Optional[str] = None
) -> Optional[Dict[str, Any]]:
  """Validate optional bounded security evidence without granting authority."""
  if not isinstance(candidate, Mapping) or set(candidate) != {
      "version",
      "error_kind",
      "evidence",
  }:
    return None
  if type(candidate.get("version")) is not int or candidate["version"] != 1:
    return None
  candidate_kind = candidate.get("error_kind")
  if not isinstance(candidate_kind, str) or not candidate_kind:
    return None
  if error_kind is not None and candidate_kind != error_kind:
    return None
  try:
    canonical = HarnessSecurityError(
        candidate_kind, diagnostic=candidate.get("evidence")
    ).diagnostic_record()
  except (TypeError, ValueError):
    return None
  return canonical if canonical == dict(candidate) else None


class UnsupportedSampleCapabilityError(Exception):
  """The sample requires a capability this benchmark does not support.

  Image input is unsupported: automatic URL probing/download would expose
  an SSRF and unbounded-download surface, and no canonical dataset uses it.
  Text `additional_data` is fully supported and passed
  through verbatim — only an explicit non-text attachment (e.g. the
  `current_uploaded_file` marker) is rejected, and loudly, so such a sample
  can never be silently degraded to a text-only run and scored as if the
  attachment had been seen.
  """

  def __init__(self, capability: str):
    self.capability = capability
    super().__init__(
        f"Sample requires unsupported capability: {capability}. Image/file"
        " attachment input is not supported; only text additional_data is"
        " supported."
    )


_EXPECTED_AGENT_ABORT_RE = re.compile(
    r"^(?:Error: )?(?:OpenCode|OpenClaw|OpenHands|Hermes) "
    r"(?:"
    r"model-call budget exceeded "
    r"\(budget: [0-9]+, used: [0-9]+\)"
    r")$"
)


def is_expected_scored_agent_abort(exc: BaseException) -> bool:
  """Whether ``exc`` is one of the benchmark's own scoreable aborts.

  These exact messages are emitted by the harness watchdogs. Keeping
  the allowlist anchored prevents an arbitrary ``RuntimeError`` (for example,
  a serialization regression) from being charged to the model merely because
  it crossed the agent boundary.
  """
  if not isinstance(exc, RuntimeError):
    return False
  text = str(exc)
  if text.startswith(
      "[error_gate] malformed: untrusted response classifier reported"
  ):
    return True
  return _EXPECTED_AGENT_ABORT_RE.fullmatch(text) is not None
