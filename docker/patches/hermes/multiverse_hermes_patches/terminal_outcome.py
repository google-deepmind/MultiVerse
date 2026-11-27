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

"""Give MultiVerse a structured terminal outcome for every Hermes turn.

Hermes 0.15.1's ACP adapter converts both a failed ``run_conversation`` return
and an escaping exception into an ordinary final-response string followed by
``stop_reason=end_turn``. Once that happens, the client cannot distinguish
model output from harness-generated error prose.

This patch wraps the exact ownership boundary instead: the pinned
``agent.conversation_loop.run_conversation`` function. Every Python return or
exception appends exactly one versioned JSON record to a private sideband file
created by the MultiVerse bridge. The record is bound to the bridge process
nonce, the ACP root session (``task_id``), the current Hermes session (which
may be a validated compression descendant), and a monotonically increasing
per-root turn index.

Only the exact normal exit ``text_response(finish_reason=stop)`` is accepted
as a healthy model response. Provider failures are derived from SDK-boundary
facts captured across Hermes's bridge-serialized provider helper threads by
``rate_limit_backoff``; error strings in Hermes's returned dict are never
classification evidence. Other failed, interrupted, or otherwise non-healthy
returns are execution errors. They are never transported as model answers and
never enter the scored denominator. Escaping non-provider exceptions are
harness failures, which are likewise unscored by the evaluator.

The original return value and exception semantics are preserved. A missing or
malformed sideband is detected and rejected by the bridge, so an emission
failure can never silently turn an ambiguous turn into a successful answer.
"""

from __future__ import annotations

import functools
import json
import os
import stat
import sys
import threading
from typing import Any

from multiverse_hermes_patches import mcp_transport_outcome
from multiverse_hermes_patches import model_call_deadline
from multiverse_hermes_patches import rate_limit_backoff

_SIDEBAND_PATH_ENV = "MULTIVERSE_HERMES_TERMINAL_SIDEBAND"
_SIDEBAND_NONCE_ENV = "MULTIVERSE_HERMES_TERMINAL_NONCE"
_RECORD_TYPE = "multiverse_hermes_terminal_outcome"
_RECORD_VERSION = 3
_TERMINAL_ATTEMPT_KEY = "_multiverse_terminal_provider_attempt_ordinal"
_HEALTHY_EXIT_REASON = "text_response(finish_reason=stop)"
_ACTIONLESS_EXIT_REASON = "actionless_model_response"
_INVALID_TOOL_EXIT_REASON = "invalid_tool_call_retries_exhausted"
_PROVIDER_RETRY_EXHAUSTED_REASON = "all_retries_exhausted_no_response"
_HERMES_EXIT_REASONS = {
    "actionless_model_response",
    "all_retries_exhausted_no_response",
    "budget_exhausted",
    "error_near_max_iterations",
    "fallback_prior_turn_content",
    "guardrail_halt",
    "interrupted_by_user",
    "interrupted_during_api_call",
    "invalid_tool_call_retries_exhausted",
    "max_iterations_reached",
    "ollama_runtime_context_too_small",
    "other",
    "partial_stream_recovery",
    "text_response(finish_reason=content_filter)",
    "text_response(finish_reason=length)",
    "text_response(finish_reason=stop)",
    "text_response(finish_reason=tool_calls)",
    "unknown",
}
_SDK_RESPONSE_TYPES = {
    "anthropic": {
        "anthropic_message",
        "sdk_exception",
        "provider_error_response",
    },
    "google": {
        "google_chat_completion",
        "sdk_exception",
        "provider_error_response",
    },
    "openai": {
        "openai_chat_completion",
        "openai_response",
        "sdk_exception",
        "provider_error_response",
    },
}
_POLICY_REASONS = {
    "anthropic": "refusal",
    "google": "content_filter",
    "openai": "content_filter",
}
_NORMAL_STOP_REASONS = {
    "anthropic": "end_turn",
    "google": "stop",
    "openai": "stop",
}
_TOOL_CALL_REASONS = {
    "anthropic": "tool_use",
    "google": "tool_calls",
    "openai": "tool_calls",
}
_OUTPUT_LIMIT_REASONS = {
    "anthropic": "max_tokens",
    "google": "length",
    "openai": "length",
}
_PROVIDER_TERMINAL_REASONS = {
    "anthropic": {
        "end_turn",
        "max_tokens",
        "model_context_window_exceeded",
        "other",
        "refusal",
        "stop_sequence",
        "tool_use",
    },
    "google": {
        "content_filter",
        "length",
        "malformed_function_call",
        "other",
        "stop",
        "tool_calls",
    },
    "openai": {"content_filter", "length", "other", "stop", "tool_calls"},
}
_WRITE_LOCK = threading.Lock()
_TURN_INDICES: dict[str, int] = {}


def invoke_captured_agent_provider_call(
    agent: object, provider_call, /, *args, **kwargs
):
  """Invoke one direct Hermes provider call with deadline and typed capture."""
  provider = rate_limit_backoff.sdk_family_for_agent(agent)
  token = rate_limit_backoff.begin_provider_attempt(provider)
  try:
    response = model_call_deadline.invoke_agent_provider_call(
        agent, provider_call, *args, **kwargs
    )
  except BaseException as error:
    ordinal = rate_limit_backoff.finish_provider_attempt(token, error=error)
    setattr(agent, "_multiverse_direct_provider_attempt_ordinal", ordinal)
    raise
  ordinal = rate_limit_backoff.finish_provider_attempt(token, response=response)
  setattr(agent, "_multiverse_direct_provider_attempt_ordinal", ordinal)
  return response


def _next_turn_index(root_session_id: str) -> int:
  with _WRITE_LOCK:
    index = _TURN_INDICES.get(root_session_id, 0)
    _TURN_INDICES[root_session_id] = index + 1
    return index


def _event_for_ordinal(captured: list[dict], ordinal: object) -> dict | None:
  """Resolve one explicit terminal binding; list position has no authority."""
  if isinstance(ordinal, bool) or not isinstance(ordinal, int) or ordinal < 0:
    return None
  matches = [
      event
      for event in captured
      if isinstance(event, dict) and event.get("attempt_ordinal") == ordinal
  ]
  return dict(matches[0]) if len(matches) == 1 else None


def _valid_provider_failure(candidate: object, sdk_family: object) -> bool:
  if not isinstance(candidate, dict) or set(candidate) != {
      "disposition",
      "error_kind",
      "http_status",
      "provider",
  }:
    return False
  if candidate.get("provider") != sdk_family:
    return False
  disposition = candidate.get("disposition")
  kind = candidate.get("error_kind")
  status = candidate.get("http_status")
  if isinstance(status, bool) or not isinstance(status, int):
    return False
  return (
      disposition == "transient_infra"
      and (
          (kind == "rate_limit" and status == 429)
          or (kind == "timeout" and status == 408)
          or (kind == "connection" and status == 503)
          or (kind == "upstream_5xx" and 500 <= status <= 599)
      )
  ) or (
      disposition == "setup_infra"
      and kind == "auth"
      and status in {400, 401, 403}
  )


def _valid_bound_event(event: object) -> bool:
  if not isinstance(event, dict):
    return False
  sdk_family = event.get("sdk_family")
  response_type = event.get("response_type")
  return (
      sdk_family in _SDK_RESPONSE_TYPES
      and response_type in _SDK_RESPONSE_TYPES[sdk_family]
      and event.get("response_kind")
      in {
          "text_stop",
          "empty_stop",
          "malformed_tool_call",
          "tool_call",
          "policy",
          "provider_error",
          "unknown",
      }
      and isinstance(event.get("has_error"), bool)
      and (
          event.get("content_present") is None
          or isinstance(event.get("content_present"), bool)
      )
      and (
          event.get("provider_terminal_reason") is None
          or event.get("provider_terminal_reason")
          in _PROVIDER_TERMINAL_REASONS[sdk_family]
      )
      and (
          event.get("provider_context_code") is None
          or event.get("provider_context_code")
          in {
              "CONTEXT_LENGTH_EXCEEDED",
              "CONTEXT_WINDOW_EXCEEDED",
              "MAX_TOKENS_EXCEEDED",
              "PROMPT_TOO_LARGE",
          }
      )
  )


def _exception_chain_ids(error: BaseException) -> set[int]:
  """Return identities in the explicit ``raise ... from ...`` chain.

  Python also assigns ``__context__`` when a handler raises a new error. That
  is not a claim that the old error caused the new one, and ``raise ... from
  None`` explicitly suppresses it. Only ``__cause__`` is trusted binding.
  """
  identities: set[int] = set()
  pending = [error]
  while pending:
    current = pending.pop()
    if id(current) in identities:
      continue
    identities.add(id(current))
    cause = getattr(current, "__cause__", None)
    if isinstance(cause, BaseException):
      pending.append(cause)
  return identities


def _captured_event_for_exception(
    captured: list[dict], error: BaseException
) -> dict | None:
  """Match exactly one provider event to the explicit exception cause chain."""
  chain_ids = _exception_chain_ids(error)
  matches = [
      event
      for event in captured
      if isinstance(event, dict)
      and event.get("source_error") is not None
      and id(event.get("source_error")) in chain_ids
  ]
  return dict(matches[0]) if len(matches) == 1 else None


def _root_session_id(
    agent: object, task_id: object, kwargs: dict[str, Any]
) -> str:
  candidate = task_id
  if candidate is None:
    candidate = kwargs.get("task_id")
  if not isinstance(candidate, str) or not candidate:
    candidate = os.environ.get("HERMES_SESSION_ID")
  if not isinstance(candidate, str) or not candidate:
    candidate = getattr(agent, "session_id", "")
  return candidate if isinstance(candidate, str) else ""


def _base_record(
    *, agent: object, root_session_id: str, turn_index: int
) -> dict[str, Any]:
  agent_session_id = getattr(agent, "session_id", "")
  return {
      "record_type": _RECORD_TYPE,
      "record_version": _RECORD_VERSION,
      "stream_nonce": os.environ.get(_SIDEBAND_NONCE_ENV, ""),
      "root_session_id": root_session_id,
      "agent_session_id": (
          agent_session_id if isinstance(agent_session_id, str) else ""
      ),
      "turn_index": turn_index,
      "outcome": "harness_failure",
      "hermes_turn_exit_reason": None,
      "completed": False,
      "failed": True,
      "partial": False,
      "interrupted": False,
      "compression_exhausted": False,
      "final_response_shape": "none",
      "response_text": None,
      "terminal_provider_attempt_ordinal": None,
      "sdk_family": None,
      "provider_response_type": None,
      "provider_response_kind": None,
      "provider_terminal_reason": None,
      "provider_has_error": None,
      "provider_content_present": None,
      "provider_context_code": None,
      "provider_failure": None,
      "mcp_failure": None,
      "exception_type": None,
  }


def _final_response_shape(response: object) -> str:
  if response is None:
    return "none"
  if not isinstance(response, str):
    return "unknown"
  if response == "(empty)":
    return "multiverse_empty_sentinel"
  return "nonempty" if response.strip() else "empty"


def _bounded_hermes_exit_reason(reason: object) -> str | None:
  if reason is None:
    return None
  if not isinstance(reason, str):
    return "other"
  if reason in _HERMES_EXIT_REASONS:
    return reason
  if reason.startswith("max_iterations_reached("):
    return "max_iterations_reached"
  if reason.startswith("error_near_max_iterations("):
    return "error_near_max_iterations"
  return "other"


def _bounded_exception_type(error: BaseException) -> str:
  candidate = f"{type(error).__module__}.{type(error).__qualname__}"
  return candidate if len(candidate) <= 256 else "unclassified_exception"


def _bind_event(record: dict[str, Any], event: dict | None) -> None:
  if not _valid_bound_event(event):
    return
  assert isinstance(event, dict)
  record.update({
      "terminal_provider_attempt_ordinal": event.get("attempt_ordinal"),
      "sdk_family": event.get("sdk_family"),
      "provider_response_type": event.get("response_type"),
      "provider_response_kind": event.get("response_kind"),
      "provider_terminal_reason": event.get("provider_terminal_reason"),
      "provider_has_error": event.get("has_error"),
      "provider_content_present": event.get("content_present"),
      "provider_context_code": event.get("provider_context_code"),
      "provider_failure": (
          dict(event["provider_failure"])
          if isinstance(event.get("provider_failure"), dict)
          else None
      ),
  })


def _normal_return_flags(record: dict[str, Any]) -> bool:
  return (
      record["completed"]
      and not record["failed"]
      and not record["partial"]
      and not record["interrupted"]
  )


def _failed_return_flags(record: dict[str, Any]) -> bool:
  return (
      not record["completed"]
      and record["failed"]
      and not record["partial"]
      and not record["interrupted"]
  )


def _partial_return_flags(record: dict[str, Any]) -> bool:
  return (
      not record["completed"]
      and not record["failed"]
      and record["partial"]
      and not record["interrupted"]
  )


_EXECUTION_ERROR_DIAGNOSTIC_KEYS = (
    "hermes_turn_exit_reason",
    "completed",
    "failed",
    "partial",
    "interrupted",
    "compression_exhausted",
    "final_response_shape",
    "sdk_family",
    "provider_response_type",
    "provider_response_kind",
    "provider_terminal_reason",
    "provider_has_error",
    "provider_content_present",
    "provider_context_code",
    "exception_type",
)


def _log_execution_error_record(record: dict[str, Any]) -> None:
  """Emit the structural fields behind one unclassified terminal outcome.

  ``execution_error`` is the fall-through of the provider/Hermes agreement
  table, so a sample landing there otherwise carries no evidence of which
  agreement failed. Only allowlisted enum/bool fields are written: never
  response text, provider prose, session identifiers or the stream nonce.
  """
  try:
    fields = {key: record.get(key) for key in _EXECUTION_ERROR_DIAGNOSTIC_KEYS}
    fields["provider_failure_present"] = (
        record.get("provider_failure") is not None
    )
    fields["mcp_failure_present"] = record.get("mcp_failure") is not None
    sys.stderr.write(
        "[hermes-patch] terminal_outcome execution_error record: "
        + json.dumps(fields, sort_keys=True, default=str)[:600]
        + "\n"
    )
  except Exception:  # Diagnostics must never change terminal behavior.
    pass


def _classify_bound_return(record: dict[str, Any]) -> str:
  """Apply the finite provider/Hermes agreement table."""
  reason = record["hermes_turn_exit_reason"]
  kind = record["provider_response_kind"]
  sdk_family = record["sdk_family"]
  provider_reason = record["provider_terminal_reason"]
  shape = record["final_response_shape"]

  policy = (
      kind == "policy"
      and record["provider_has_error"] is False
      and _POLICY_REASONS.get(sdk_family) == provider_reason
      and record["provider_failure"] is None
      and record["provider_context_code"] is None
  )
  if policy and _normal_return_flags(record):
    text_policy = (
        reason == "text_response(finish_reason=content_filter)"
        and record["provider_content_present"] is True
        and shape == "nonempty"
    )
    empty_policy = (
        reason == _ACTIONLESS_EXIT_REASON
        and record["provider_content_present"] is False
        and shape in {"empty", "multiverse_empty_sentinel"}
    )
    if text_policy or empty_policy:
      return "provider_policy"
  failed_anthropic_refusal = (
      policy
      and sdk_family == "anthropic"
      and record["provider_response_type"] == "anthropic_message"
      and record["provider_content_present"] is False
      and reason is None
      and shape == "none"
      and _failed_return_flags(record)
  )
  if failed_anthropic_refusal:
    return "provider_policy"

  output_limit = (
      kind == "unknown"
      and record["provider_has_error"] is False
      and _OUTPUT_LIMIT_REASONS.get(sdk_family) == provider_reason
      and record["provider_failure"] is None
      and record["provider_context_code"] is None
      and reason is None
      and shape in {"none", "nonempty"}
      and (_partial_return_flags(record) or _failed_return_flags(record))
  )
  if output_limit:
    return "model_output_limit"

  provider_failure = record["provider_failure"]
  infra_shape = _failed_return_flags(record) or (
      reason == _PROVIDER_RETRY_EXHAUSTED_REASON
      and not record["completed"]
      and not record["failed"]
      and not record["partial"]
      and not record["interrupted"]
  )
  if (
      kind == "provider_error"
      and record["provider_has_error"] is True
      and _valid_provider_failure(provider_failure, sdk_family)
      and infra_shape
      and shape != "unknown"
  ):
    return "provider_failure"

  if (
      kind == "provider_error"
      and record["provider_has_error"] is True
      and record["provider_context_code"] is not None
      and provider_failure is None
      and _failed_return_flags(record)
      and shape != "unknown"
  ):
    return "model_context_window"

  if (
      kind == "text_stop"
      and record["provider_has_error"] is False
      and _NORMAL_STOP_REASONS.get(sdk_family) == provider_reason
      and record["provider_content_present"] is True
      and reason == _HEALTHY_EXIT_REASON
      and shape == "nonempty"
      and _normal_return_flags(record)
  ):
    return "model_response"

  empty_stop = (
      kind == "empty_stop"
      and record["provider_has_error"] is False
      and _NORMAL_STOP_REASONS.get(sdk_family) == provider_reason
      and record["provider_content_present"] is False
      and _normal_return_flags(record)
  )
  if empty_stop and (
      (reason == _HEALTHY_EXIT_REASON and shape == "empty")
      or (
          reason == _ACTIONLESS_EXIT_REASON
          and shape == "multiverse_empty_sentinel"
      )
  ):
    return "model_malformed"

  if (
      kind == "malformed_tool_call"
      and sdk_family == "google"
      and record["provider_response_type"] == "google_chat_completion"
      and record["provider_has_error"] is False
      and provider_reason == "malformed_function_call"
      and record["provider_failure"] is None
      and record["provider_context_code"] is None
      and (
          (
              record["provider_content_present"] is False
              and reason == _ACTIONLESS_EXIT_REASON
              and shape == "multiverse_empty_sentinel"
          )
          or (
              record["provider_content_present"] is True
              and reason == "other"
              and shape == "nonempty"
          )
      )
      and _normal_return_flags(record)
  ):
    return "model_malformed"

  if (
      kind == "tool_call"
      and record["provider_has_error"] is False
      and _TOOL_CALL_REASONS.get(sdk_family) == provider_reason
      and reason == _INVALID_TOOL_EXIT_REASON
      and not record["completed"]
      and not record["failed"]
      and record["partial"]
      and not record["interrupted"]
      and shape == "none"
  ):
    return "model_malformed"
  return "execution_error"


def _record_for_return(
    *,
    agent: object,
    root_session_id: str,
    turn_index: int,
    result: object,
    captured: list[dict],
    mcp_failure: dict | None,
) -> dict[str, Any]:
  record = _base_record(
      agent=agent,
      root_session_id=root_session_id,
      turn_index=turn_index,
  )
  if not isinstance(result, dict):
    record["exception_type"] = "InvalidRunConversationReturn"
    return record

  reason = _bounded_hermes_exit_reason(result.get("turn_exit_reason"))
  completed = result.get("completed") is True
  failed = result.get("failed") is True
  partial = result.get("partial") is True
  interrupted = result.get("interrupted") is True
  compression_exhausted = result.get("compression_exhausted") is True
  response = result.get("final_response")
  record.update({
      "hermes_turn_exit_reason": reason,
      "completed": completed,
      "failed": failed,
      "partial": partial,
      "interrupted": interrupted,
      "compression_exhausted": compression_exhausted,
      "final_response_shape": _final_response_shape(response),
  })

  terminal_ordinal = result.get(_TERMINAL_ATTEMPT_KEY)
  event = _event_for_ordinal(captured, terminal_ordinal)
  _bind_event(record, event)

  if mcp_failure is not None:
    # The exact MCP handler boundary proved that at least one tool result in
    # this turn was harness-generated transport JSON. Even if Hermes later
    # produced a normal-looking answer, scoring that answer would blame or
    # reward the model for an infrastructure-contaminated trajectory.
    record["outcome"] = "mcp_transport_failure"
    record["mcp_failure"] = dict(mcp_failure)
    return record

  source_context_exhausted = (
      terminal_ordinal is None
      and compression_exhausted
      and failed
      and not completed
      and not partial
      and not interrupted
      and record["final_response_shape"] != "unknown"
  )
  if source_context_exhausted:
    # Hermes sets this machine field only after its own context compression
    # recovery is exhausted. Trust the source-owned state instead of parsing
    # the accompanying human-readable error string.
    record["outcome"] = "model_context_window"
    return record

  if event is None or not _valid_bound_event(event):
    record["outcome"] = "execution_error"
    _log_execution_error_record(record)
    return record
  record["outcome"] = _classify_bound_return(record)
  if record["outcome"] == "execution_error":
    _log_execution_error_record(record)
  if record["outcome"] == "model_response" and isinstance(response, str):
    record["response_text"] = response
  return record


def _record_for_exception(
    *,
    agent: object,
    root_session_id: str,
    turn_index: int,
    error: BaseException,
    captured: list[dict],
    mcp_failure: dict | None,
) -> dict[str, Any]:
  record = _base_record(
      agent=agent,
      root_session_id=root_session_id,
      turn_index=turn_index,
  )
  record["exception_type"] = _bounded_exception_type(error)
  if mcp_failure is not None:
    record["outcome"] = "mcp_transport_failure"
    record["mcp_failure"] = dict(mcp_failure)
    return record
  # An exception terminates a different control path from an ordinary failed
  # return. A captured event authorizes classification only when its exact
  # exception object is the escaping error or appears in its explicit cause
  # chain. An earlier recovered provider failure cannot relabel a later,
  # unrelated Hermes bug as retryable infrastructure.
  event = _captured_event_for_exception(captured, error)
  _bind_event(record, event)
  if (
      event is not None
      and record["provider_response_kind"] == "provider_error"
      and record["provider_response_type"] == "sdk_exception"
      and record["provider_has_error"] is True
      and _valid_provider_failure(
          record["provider_failure"], record["sdk_family"]
      )
  ):
    record["outcome"] = "provider_failure"
  return record


def _write_record(record: dict[str, Any]) -> None:
  path = os.environ.get(_SIDEBAND_PATH_ENV, "")
  if not path:
    # Outside MultiVerse, preserve normal Hermes behavior without creating a
    # new file. The bridge sets this variable and fails closed if absent.
    return
  encoded = (
      json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
  ).encode("utf-8")
  flags = os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  fd = os.open(path, flags)
  try:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
    ):
      raise RuntimeError("unsafe Hermes terminal sideband target")
    with _WRITE_LOCK:
      view = memoryview(encoded)
      while view:
        written = os.write(fd, view)
        if written <= 0:
          raise OSError("short Hermes terminal sideband write")
        view = view[written:]
      os.fsync(fd)
  finally:
    os.close(fd)


def install() -> None:
  try:
    from agent import conversation_loop
    import run_agent
  except ImportError:
    return
  original = conversation_loop.run_conversation
  if getattr(original, "_multiverse_terminal_outcome_installed", False):
    return

  for method_name in (
      "_interruptible_streaming_api_call",
      "_interruptible_api_call",
  ):
    original_call = getattr(run_agent.AIAgent, method_name)
    if getattr(original_call, "_multiverse_provider_capture_installed", False):
      continue

    @functools.wraps(original_call)
    def _captured_provider_call(
        self, *args, __original=original_call, **kwargs
    ):
      provider = rate_limit_backoff.sdk_family_for_agent(self)
      token = rate_limit_backoff.begin_provider_attempt(provider)
      try:
        response = __original(self, *args, **kwargs)
      except BaseException as error:
        ordinal = rate_limit_backoff.finish_provider_attempt(token, error=error)
        setattr(self, "_multiverse_provider_attempt_ordinal", ordinal)
        raise
      ordinal = rate_limit_backoff.finish_provider_attempt(
          token, response=response
      )
      setattr(self, "_multiverse_provider_attempt_ordinal", ordinal)
      return response

    _captured_provider_call._multiverse_provider_capture_installed = True
    setattr(run_agent.AIAgent, method_name, _captured_provider_call)

  try:
    from agent import context_compressor
  except ImportError:
    context_compressor = None
  if context_compressor is not None:
    original_compression_call = context_compressor.call_llm
    if not getattr(
        original_compression_call,
        "_multiverse_provider_capture_installed",
        False,
    ):

      @functools.wraps(original_compression_call)
      def _captured_compression_call(*args, **kwargs):
        provider = model_call_deadline._compression_provider(args, kwargs)
        token = rate_limit_backoff.begin_provider_attempt(provider)
        try:
          response = original_compression_call(*args, **kwargs)
        except BaseException as error:
          rate_limit_backoff.finish_provider_attempt(token, error=error)
          raise
        rate_limit_backoff.finish_provider_attempt(token, response=response)
        return response

      _captured_compression_call._multiverse_provider_capture_installed = True
      context_compressor.call_llm = _captured_compression_call

  @functools.wraps(original)
  def _patched(
      agent,
      user_message,
      system_message=None,
      conversation_history=None,
      task_id=None,
      stream_callback=None,
      persist_user_message=None,
  ):
    root_session_id = _root_session_id(agent, task_id, {})
    turn_index = _next_turn_index(root_session_id)
    capture_token = rate_limit_backoff.begin_provider_disposition_capture(
        root_session_id
    )
    mcp_capture_token = mcp_transport_outcome.begin_turn_capture(
        enabled=bool(os.environ.get(_SIDEBAND_PATH_ENV, "")),
        on_timeout=getattr(agent, "interrupt", None),
    )
    try:
      result = original(
          agent,
          user_message,
          system_message=system_message,
          conversation_history=conversation_history,
          task_id=task_id,
          stream_callback=stream_callback,
          persist_user_message=persist_user_message,
      )
    except BaseException as error:
      captured = rate_limit_backoff.finish_provider_disposition_capture(
          capture_token
      )
      mcp_failure = mcp_transport_outcome.finish_turn_capture(mcp_capture_token)
      _write_record(
          _record_for_exception(
              agent=agent,
              root_session_id=root_session_id,
              turn_index=turn_index,
              error=error,
              captured=captured,
              mcp_failure=mcp_failure,
          )
      )
      model_call_deadline.emit_turn_end()
      raise
    else:
      captured = rate_limit_backoff.finish_provider_disposition_capture(
          capture_token
      )
      mcp_failure = mcp_transport_outcome.finish_turn_capture(mcp_capture_token)
      _write_record(
          _record_for_return(
              agent=agent,
              root_session_id=root_session_id,
              turn_index=turn_index,
              result=result,
              captured=captured,
              mcp_failure=mcp_failure,
          )
      )
      if isinstance(result, dict):
        # This process-private binding is only for the sideband classifier. It
        # is not part of Hermes's public run_conversation return contract.
        result.pop(_TERMINAL_ATTEMPT_KEY, None)
      model_call_deadline.emit_turn_end()
      return result

  _patched._multiverse_terminal_outcome_installed = True
  conversation_loop.run_conversation = _patched
  print(
      "[hermes-patch] structured run_conversation terminal sideband installed",
      file=sys.stderr,
      flush=True,
  )


install()
