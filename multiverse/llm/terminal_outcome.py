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

"""Source-owned terminal status validation for direct model clients."""

from __future__ import annotations

import re
from typing import Mapping

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError

_TOKEN_RE = re.compile(r"[^a-z0-9_.-]+")
_NORMAL_STATUSES = {
    "adk": frozenset({"completed"}),
    "anthropic": frozenset({"end_turn", "stop_sequence", "tool_use"}),
    "gemini": frozenset({"stop"}),
    "hermes": frozenset({"completed"}),
    "openai_chat": frozenset({"function_call", "stop", "tool_calls"}),
    "openai_responses": frozenset({"completed"}),
    "openclaw": frozenset({"completed"}),
    "opencode": frozenset({"completed"}),
    "openhands": frozenset({"completed"}),
}
_OUTPUT_LIMIT_STATUSES = frozenset({
    "length",
    "max_output_tokens",
    "max_tokens",
})
_POLICY_STATUSES = frozenset({
    "blocklist",
    "content_filter",
    "image_prohibited_content",
    "image_recitation",
    "image_safety",
    "jailbreak",
    "model_armor",
    "policy_block",
    "prohibited_content",
    "recitation",
    "refusal",
    "safety",
    "spii",
})
_CANCELLED_STATUSES = frozenset({"aborted", "cancelled", "interrupted"})
_FAILED_STATUSES = frozenset({"error", "failed"})
_EXPLICIT_MALFORMED_RESPONSE_STATUSES = frozenset({
    "malformed_function_call",
    "malformed_response",
    "unexpected_tool_call",
})
_CONTEXT_WINDOW_STATUSES = frozenset({
    "context_window_exceeded",
    "model_context_window_exceeded",
})


def terminal_token(value: object) -> str | None:
  """Return a bounded enum-like token without retaining provider prose."""
  if value is None:
    return None
  name = getattr(value, "name", None)
  text = str(name if isinstance(name, str) and name else value).strip().lower()
  text = _TOKEN_RE.sub("_", text).strip("_")
  return text[:80] or None


def terminal_outcome(
    *,
    source: str,
    status: object,
    detail_code: object = None,
    provider: object = None,
) -> dict:
  """Build the small trusted record attached by a concrete SDK parser."""
  record = {"source": terminal_token(source), "status": terminal_token(status)}
  detail = terminal_token(detail_code)
  provider_token = terminal_token(provider)
  if detail is not None:
    record["detail_code"] = detail
  if provider_token is not None:
    record["provider"] = provider_token
  return record


def enforce_terminal_outcome(record: object) -> None:
  """Reject one source-owned terminal record that is not proven normal."""
  if not isinstance(record, Mapping) or not set(record).issubset(
      {"source", "status", "detail_code", "provider"}
  ):
    raise UnscoredExecutionError(
        error_kind="terminal_metadata_invalid",
        phase="model_call",
        detail="direct model client returned malformed terminal metadata",
    )

  source = terminal_token(record.get("source"))
  status = terminal_token(record.get("status"))
  detail_code = terminal_token(record.get("detail_code"))
  provider = terminal_token(record.get("provider"))
  if source not in _NORMAL_STATUSES:
    raise UnscoredExecutionError(
        error_kind="terminal_source_unknown",
        phase="model_call",
        detail="direct model client returned an unknown terminal source",
        provider=provider,
    )
  if source == "gemini" and status in _EXPLICIT_MALFORMED_RESPONSE_STATUSES:
    # These provider enums attribute the failure to malformed generated output
    # (including attempted tool calls), unlike a
    # safety refusal, transport failure, or ambiguous missing terminal record.
    if detail_code in {None, status}:
      raise ScoreableModelError(
          error_kind="malformed",
          detail=f"{source} reported {status}",
      )
    raise UnscoredExecutionError(
        error_kind="terminal_metadata_conflict",
        phase="model_call",
        detail="malformed response status contradicted other terminal evidence",
        provider=provider,
    )
  if status is None and detail_code in _POLICY_STATUSES:
    error_kind = "policy_block"
  elif status is None:
    error_kind = "terminal_status_missing"
  elif status in _FAILED_STATUSES:
    # The terminal status has higher authority than a provider-specific detail
    # code (for example failed/server_error). Do not turn every new detail code
    # into another taxonomy entry.
    error_kind = "model_call_failed"
  elif status in _CANCELLED_STATUSES:
    error_kind = "model_call_cancelled"
  elif status in _NORMAL_STATUSES[source]:
    if detail_code in _POLICY_STATUSES:
      error_kind = "policy_block"
    elif detail_code is None:
      return
    else:
      error_kind = "terminal_metadata_conflict"
  # A recognized source-owned status outranks a generic detail marker. This is
  # important for SDKs that attach an error message to authoritative statuses
  # such as SAFETY or MAX_TOKENS. Only consult the detail code after the status
  # itself is not one of the known classes.
  elif status in _OUTPUT_LIMIT_STATUSES:
    error_kind = "output_limit"
  elif status in _POLICY_STATUSES:
    error_kind = "policy_block"
  elif status in _CONTEXT_WINDOW_STATUSES:
    error_kind = "context_window"
  elif detail_code in _OUTPUT_LIMIT_STATUSES:
    error_kind = "output_limit"
  elif detail_code in _POLICY_STATUSES:
    error_kind = "policy_block"
  elif detail_code in _CANCELLED_STATUSES:
    error_kind = "model_call_cancelled"
  elif detail_code in _CONTEXT_WINDOW_STATUSES:
    error_kind = "context_window"
  else:
    effective = detail_code or status
    error_kind = f"terminal_status_{effective or 'unknown'}"[:80]
  if error_kind in {"context_window", "output_limit", "policy_block"}:
    raise ScoreableModelError(
        error_kind=error_kind,
        detail=f"{source} ended with scoreable model outcome {error_kind}",
    )
  raise UnscoredExecutionError(
      error_kind=error_kind,
      phase="model_call",
      detail=(
          f"{source} ended without a normal terminal status"
          f" ({status or 'missing'})"
      ),
      provider=provider,
  )


def enforce_message_terminal_outcome(
    message: object, *, required: bool = False
) -> None:
  """Validate terminal metadata attached by an official model client.

  Messages without this record remain compatible with custom/local model
  objects. The response body is never inspected and therefore cannot make a
  task remove itself from scoring.
  """
  record = getattr(message, "terminal_outcome", None)
  if record is None:
    if required:
      raise UnscoredExecutionError(
          error_kind="terminal_metadata_missing",
          phase="model_call",
          detail="built-in model client omitted terminal metadata",
      )
    return
  enforce_terminal_outcome(record)


def is_normal_terminal_outcome(record: object) -> bool:
  """Whether a trusted record proves an ordinary completed model outcome."""
  try:
    enforce_terminal_outcome(record)
  except (ScoreableModelError, UnscoredExecutionError):
    return False
  return True


__all__ = [
    "enforce_message_terminal_outcome",
    "enforce_terminal_outcome",
    "is_normal_terminal_outcome",
    "terminal_outcome",
    "terminal_token",
]
