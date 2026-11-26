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

"""Content-free response evidence for the pinned OpenHands SDK.

OpenHands 1.40.1 keeps the normalized ``LLMResponse`` only while dispatching
an agent step.  Its persisted events retain response IDs and message content,
but not the provider finish reason.  The runtime therefore subclasses the
pinned LLM at construction time: it marks logical-call entry before provider
parsing, then observes successful return values before the SDK flattens them.
The response observer is part of the terminal-outcome boundary: a successful
SDK return is summarized before OpenHands can flatten away the provider's
finish reason/status.  Losing that summary is therefore a typed harness
failure, while call-entry accounting remains mandatory model-budget evidence.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import copy
from functools import wraps
import threading
from typing import Any
from typing import Callable
from typing import Iterator
from typing import Mapping

from multiverse.credentials.rotation import mark_google_quota_403_retry_exhausted
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import provider_unresolved_failure_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.response_diagnostics import bounded_enum
from multiverse.harnesses.common.response_diagnostics import bounded_item_count
from multiverse.harnesses.common.response_diagnostics import bounded_type_counts
from multiverse.harnesses.common.response_diagnostics import safe_member
from multiverse.harnesses.openhands.gemini_reasoning import normalize_gemini_reasoning_chat_messages
from multiverse.harnesses.openhands.gemini_reasoning import persist_gemini_reasoning_sidecar

_CONTENT_PART_TYPES = ("text", "image")
_RAW_OUTPUT_PART_TYPES = ("message", "function_call", "reasoning")
_FINISH_REASONS = (
    "stop",
    "length",
    "tool_calls",
    "content_filter",
    "function_call",
    "error",
    "cancelled",
    "max_output_tokens",
)
_RESPONSE_STATUSES = (
    "completed",
    "failed",
    "error",
    "incomplete",
    "cancelled",
    "in_progress",
    "queued",
)


_condensation_failures: ContextVar[list[Callable[[], None]] | None] = (
    ContextVar("openhands_condensation_failures", default=None)
)


_gemini_malformed_finish: ContextVar[bool | None] = ContextVar(
    "openhands_gemini_malformed_finish", default=None
)


def _malformed_without_tool_calls(raw_response) -> bool:
  try:
    candidates = raw_response.json().get("candidates") or []
  except Exception:
    return False
  return any(
      isinstance(candidate, dict)
      and candidate.get("finishReason") == "MALFORMED_FUNCTION_CALL"
      and not any(
          isinstance(part, dict) and "functionCall" in part
          for part in (candidate.get("content") or {}).get("parts") or []
      )
      for candidate in candidates
  )


def install_openhands_gemini_finish_capture() -> None:
  """Keep Gemini's malformed-call finish, which LiteLLM drops.

  LiteLLM reports it as a normal stop, or as no choices at all when the
  candidate has no content, which the SDK would retry. A response that still
  carries valid tool calls proceeds as tool use, as in the other harnesses.
  OpenHands runs here without streaming, so the raw response is complete.
  """
  from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

  original = VertexGeminiConfig.transform_response
  if getattr(original, "_multiverse_malformed_capture", False):
    return

  @wraps(original)
  def transform_response(self, *args, **kwargs):
    raw_response = kwargs.get("raw_response")
    if raw_response is None and len(args) > 1:
      raw_response = args[1]
    if _gemini_malformed_finish.get() is not None and (
        _malformed_without_tool_calls(raw_response)
    ):
      _gemini_malformed_finish.set(True)
    return original(self, *args, **kwargs)

  transform_response._multiverse_malformed_capture = True
  VertexGeminiConfig.transform_response = transform_response


def in_openhands_condensation() -> bool:
  return _condensation_failures.get() is not None


@contextmanager
def capture_openhands_condensation() -> Iterator[None]:
  """Let native condensation recover before latching its provider failures.

  A normal return includes the SDK's soft fallback to the original view.
  An unsuccessful hard reset still records the original provider exception,
  which the SDK can otherwise hide behind its condenser exception.
  """
  failures = []
  token = _condensation_failures.set(failures)
  recovered = False
  try:
    yield
    recovered = True
  finally:
    _condensation_failures.reset(token)
    if not recovered:
      for record_failure in failures:
        record_failure()


def install_openhands_condensation_capture(condenser_class) -> None:
  """Observe sync condensation and recover empty summaries using native policy.

  Reject an empty summary before its Condensation can remove events from the
  model view. Native soft fallback and hard-reset retries remain unchanged,
  as do summary extraction and acceptance of nonempty truncated responses.
  """
  native_condense = condenser_class.condense
  if getattr(native_condense, "_multiverse_condensation_capture", False):
    return
  native_generate = condenser_class._generate_condensation

  @wraps(native_generate)
  def generate_condensation(self, *args, **kwargs):
    result = native_generate(self, *args, **kwargs)
    if result.summary is None or not result.summary.strip():
      from openhands.sdk.context.condenser.base import NoCondensationAvailableException

      raise NoCondensationAvailableException(
          "Summarization returned no visible text; retaining original events"
      )
    return result

  @wraps(native_condense)
  def condense(self, *args, **kwargs):
    with capture_openhands_condensation():
      return native_condense(self, *args, **kwargs)

  condense._multiverse_condensation_capture = True
  condenser_class._generate_condensation = generate_condensation
  condenser_class.condense = condense


class OpenHandsModelFailureLatch:
  """Retain a logical model-call exception swallowed during one SDK turn."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._active = False
    self._error: BaseException | None = None
    self._provider: str | None = None

  @contextmanager
  def capture_turn(self, *, provider: str | None) -> Iterator[None]:
    with self._lock:
      if self._active:
        raise HarnessInternalError(
            harness="openhands",
            error_kind="concurrent_model_failure_capture",
        )
      self._active = True
      self._error = None
      self._provider = provider
    try:
      yield
    finally:
      with self._lock:
        self._active = False

  def record(self, error: BaseException) -> None:
    with self._lock:
      if self._active and self._error is None:
        self._error = error

  def raise_if_failed(self) -> None:
    with self._lock:
      error = self._error
      provider = self._provider
    if error is None:
      return
    if isinstance(
        error,
        (
            EvaluationDispositionError,
            ScoreableModelError,
            UnscoredExecutionError,
        ),
    ):
      raise error
    # The callback feeding this latch sits outside OpenHands' own retry loop;
    # reaching it means that SDK retry budget has already been exhausted.
    mark_google_quota_403_retry_exhausted(error)
    disposition = provider_infra_disposition_from_exception(
        error, provider=provider, allow_generic_transport=True
    )
    if disposition is not None:
      raise EvaluationDispositionError(
          "OpenHands swallowed a structured provider failure",
          **disposition,
      ) from error
    # An unclassifiable provider failure is still owned by a provider SDK, and
    # its numeric status is trusted structural evidence even when the status
    # alone cannot decide a disposition.  Recording it keeps a deliberately
    # ambiguous outcome (an OpenRouter 403, for example) distinguishable from
    # an opaque harness fault, which otherwise costs a whole run's diagnosis.
    provider_owned = provider_unresolved_failure_from_exception(
        error,
        error_kind="openhands_model_call_recovered",
        phase="openhands_model_call",
        provider=provider,
    )
    http_status = provider_owned.get("http_status") if provider_owned else None
    raise UnscoredExecutionError(
        error_kind=(
            f"openhands_model_call_recovered_{http_status}"
            if http_status is not None
            else "openhands_model_call_recovered"
        ),
        phase="openhands_model_call",
        provider=provider,
        http_status=http_status,
        detail=(
            "OpenHands recovered from a logical model-call exception without"
            " preserving a successful result for that call"
        ),
    ) from error


def _first_item(items: Any) -> Any:
  if items is None:
    return None
  try:
    return next(iter(items))
  except (StopIteration, TypeError):
    return None
  except Exception:  # Diagnostics must never change completion behavior.
    return None


def summarize_openhands_llm_response(response: Any) -> dict[str, Any]:
  """Return bounded structural facts without reading model/provider prose."""
  message = safe_member(response, "message")
  content_summary = bounded_type_counts(
      safe_member(message, "content"), allowed_types=_CONTENT_PART_TYPES
  )
  tool_calls, tool_calls_truncated = bounded_item_count(
      safe_member(message, "tool_calls")
  )
  thinking_blocks, _thinking_blocks_truncated = bounded_item_count(
      safe_member(message, "thinking_blocks")
  )
  reasoning_observed = any((
      safe_member(message, "reasoning_content") is not None,
      thinking_blocks > 0,
      safe_member(message, "responses_reasoning_item") is not None,
  ))

  if tool_calls:
    response_shape = "tool_calls"
  elif content_summary["observed"]:
    response_shape = "content"
  elif reasoning_observed:
    response_shape = "reasoning_only"
  else:
    response_shape = "empty"

  raw_response = safe_member(response, "raw_response")
  choices = safe_member(raw_response, "choices")
  first_choice = _first_item(choices)
  raw_output = safe_member(raw_response, "output")
  response_status_value = safe_member(raw_response, "status")
  if choices is not None:
    response_api = "chat_completion"
    finish_value = (
        safe_member(first_choice, "finish_reason")
        if first_choice is not None
        else None
    )
  elif raw_output is not None or response_status_value is not None:
    response_api = "responses"
    incomplete = safe_member(raw_response, "incomplete_details")
    finish_value = safe_member(incomplete, "reason")
  else:
    response_api = "unknown"
    finish_value = None

  output_summary = bounded_type_counts(
      raw_output, allowed_types=_RAW_OUTPUT_PART_TYPES
  )
  return {
      "llm_response_api": response_api,
      "llm_response_shape": response_shape,
      "llm_finish_reason": bounded_enum(finish_value, _FINISH_REASONS),
      "llm_response_status": bounded_enum(
          response_status_value, _RESPONSE_STATUSES
      ),
      "llm_content_parts": content_summary["observed"],
      "llm_content_parts_truncated": content_summary["truncated"],
      "llm_content_part_types": content_summary["types"],
      "llm_tool_calls": tool_calls,
      "llm_tool_calls_truncated": tool_calls_truncated,
      "llm_output_parts": output_summary["observed"],
      "llm_output_parts_truncated": output_summary["truncated"],
      "llm_output_part_types": output_summary["types"],
      "llm_reasoning_observed": reasoning_observed,
  }


def _load_recovered_sdk_error_types() -> dict[str, type[BaseException]]:
  """Load exact pinned SDK classes without making OpenHands a CLI dependency."""
  try:
    from openhands.sdk.llm.exceptions import FunctionCallValidationError
    from openhands.sdk.llm.exceptions import LLMContentPolicyViolationError
    from openhands.sdk.llm.exceptions import LLMContextWindowExceedError
    from openhands.sdk.llm.exceptions import LLMMalformedConversationHistoryError
    from openhands.sdk.llm.exceptions import LLMNoResponseError
  except ModuleNotFoundError as error:
    if error.name == "openhands" or str(error.name).startswith("openhands."):
      return {}
    raise
  except ImportError as error:
    raise HarnessInternalError(
        harness="openhands",
        error_kind="llm_exception_contract_drift",
    ) from error
  return {
      "content_policy": LLMContentPolicyViolationError,
      "context_window": LLMContextWindowExceedError,
      "function_call_validation": FunctionCallValidationError,
      "malformed_history": LLMMalformedConversationHistoryError,
      "no_response": LLMNoResponseError,
  }


def build_observed_openhands_llm_class(
    base_class,
    observer,
    before_call=None,
    on_error=None,
    *,
    recovered_sdk_error_types: Mapping[str, type[BaseException]] | None = None,
    chat_request_overrides: Mapping[str, Any] | None = None,
    reasoning_replay_model: str | None = None,
):
  """Wrap OpenHands 1.40.1's two synchronous completion entry points.

  The signatures intentionally mirror ``openhands.sdk.LLM.completion`` and
  ``LLM.responses`` from the pinned 1.40.1 image.  ``Conversation.run()`` uses
  these synchronous methods; async SDK paths are not used by this runtime.
  ``before_call`` is optional; when given, it runs once at method entry,
  before provider parsing can fail or omit an event ID.
  """
  if recovered_sdk_error_types is None:
    recovered_sdk_error_types = _load_recovered_sdk_error_types()
  no_response_type = recovered_sdk_error_types.get("no_response")
  fixed_chat_request_overrides = copy.deepcopy(
      dict(chat_request_overrides or {})
  )

  def notify_before_call():
    if before_call is None:
      return
    # This is accounting authority, not best-effort diagnostics. A failure
    # before provider invocation must surface as an internal harness failure;
    # silently continuing would certify an undercount.
    try:
      before_call()
    except Exception as error:
      # Accounting is integration-owned, not a recoverable summary request.
      observe_error(error)
      raise

  def observe_response(response):
    try:
      observer(response)
    except (
        EvaluationDispositionError,
        ScoreableModelError,
        UnscoredExecutionError,
    ):
      raise
    except Exception as error:
      # The observer preserves source-owned terminal evidence. Continuing
      # without it could turn a provider failure into a scored model answer.
      raise HarnessInternalError(
          harness="openhands",
          error_kind="llm_response_evidence_capture_failed",
      ) from error
    return response

  def observe_error(error: BaseException) -> None:
    if on_error is None:
      return
    try:
      on_error(error)
    except Exception as callback_error:
      raise HarnessInternalError(
          harness="openhands",
          error_kind="llm_error_evidence_capture_failed",
      ) from callback_error

  def classify_caught_sdk_error(
      error: Exception,
      *,
      recovery_exhausted: bool = False,
  ) -> tuple[BaseException, bool]:
    """Stop the SDK from recovering exact source-owned terminal failures.

    OpenHands catches these exact SDK exceptions inside ``Agent.step`` and
    either sends a corrective prompt or condenses the history. Those recovery
    paths hide the failed turn from the caller. Match imported class identity
    (never exception names or prose) before those catches run.
    """
    if isinstance(
        error,
        (
            EvaluationDispositionError,
            ScoreableModelError,
            UnscoredExecutionError,
        ),
    ):
      return error, True
    condensation_failures = _condensation_failures.get()
    if condensation_failures is not None:
      # The native condenser owns recovery of its SDK/provider exceptions.
      # Do not convert their types or make a recovered summary call terminal.
      # Integration failures above remain authoritative even in this scope.
      def record_unrecovered_failure():
        terminal_error, should_record = classify_caught_sdk_error(
            error, recovery_exhausted=True
        )
        if should_record:
          observe_error(terminal_error)

      condensation_failures.append(record_unrecovered_failure)
      return error, False
    if not recovery_exhausted:
      for recoverable_name in ("function_call_validation", "context_window"):
        recoverable_type = recovered_sdk_error_types.get(recoverable_name)
        if recoverable_type is not None and type(error) is recoverable_type:
          # Pinned Agent.step owns these two exact recovery protocols: malformed
          # function calls receive a corrective model-visible event, and context
          # overflow invokes the configured condenser. A later successful call
          # therefore remains scoreable.
          return error, False
    content_policy_type = recovered_sdk_error_types.get("content_policy")
    if content_policy_type is not None and type(error) is content_policy_type:
      return (
          ScoreableModelError(
              error_kind="content_filter",
              detail="OpenHands reported a provider content-policy failure",
          ),
          True,
      )
    malformed_history_type = recovered_sdk_error_types.get("malformed_history")
    if (
        malformed_history_type is not None
        and type(error) is malformed_history_type
    ):
      return (
          UnscoredExecutionError(
              error_kind="openhands_malformed_conversation_history",
              phase="openhands_model_call",
              detail=(
                  "OpenHands reported structurally invalid conversation history"
              ),
          ),
          True,
      )
    return error, True

  class ObservedOpenHandsLLM(base_class):

    def _transport_call(self, *args, **kwargs):
      # Read by _validate_chat_response, which the SDK calls right after.
      _gemini_malformed_finish.set(False)
      return super()._transport_call(*args, **kwargs)

    def _validate_chat_response(self, resp, **kwargs):
      malformed = _gemini_malformed_finish.get()
      _gemini_malformed_finish.set(None)
      if not malformed:
        return super()._validate_chat_response(resp, **kwargs)
      try:
        # Records the call's usage like any other response.
        super()._validate_chat_response(resp, **kwargs)
      except Exception as error:
        # Only the SDK's empty-response error is expected (it would otherwise
        # retry an empty malformed response). Any other failure is real.
        if not isinstance(error, no_response_type or ()):
          raise
      # Scored like the other harnesses, before the agent can treat the
      # malformed generation as a normal stop.
      raise ScoreableModelError(
          error_kind="malformed",
          detail="gemini reported malformed_function_call",
      )

    def _build_completion_result(self, response):
      result = super()._build_completion_result(response)
      return persist_gemini_reasoning_sidecar(
          result,
          response,
          model=reasoning_replay_model,
      )

    def _to_chat_dicts(self, messages):
      formatted = super()._to_chat_dicts(messages)
      return normalize_gemini_reasoning_chat_messages(
          messages,
          formatted,
          model=reasoning_replay_model,
      )

    @wraps(base_class.completion)
    def completion(
        self,
        messages,
        tools=None,
        add_security_risk_prediction=False,
        on_token=None,
        call_context=None,
        **kwargs,
    ):
      if self.uses_responses_api():
        # Auxiliary calls (context condensation) use completion(); keep them
        # on the same Responses protocol as the agent's own steps. Chat-only
        # options have no Responses meaning, so refuse them explicitly.
        if kwargs:
          raise TypeError(
              "OpenHands completion on the Responses path got unsupported"
              f" options: {sorted(kwargs)}"
          )
        return self.responses(
            messages,
            tools=tools,
            include=None,
            store=False,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
        )
      notify_before_call()
      try:
        # Apply the reviewed provider request shape at the last MultiVerse
        # boundary before OpenHands normalizes kwargs.  A fresh deep copy keeps
        # mutable LiteLLM transforms from contaminating later attempts.
        kwargs.update(copy.deepcopy(fixed_chat_request_overrides))
        response = super().completion(
            messages,
            tools=tools,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )
        return observe_response(response)
      except Exception as error:
        terminal_error, should_record = classify_caught_sdk_error(error)
        if should_record:
          observe_error(terminal_error)
        if terminal_error is not error:
          raise terminal_error from error
        raise

    @wraps(base_class.responses)
    def responses(
        self,
        messages,
        tools=None,
        include=None,
        store=None,
        add_security_risk_prediction=False,
        on_token=None,
        call_context=None,
        **kwargs,
    ):
      notify_before_call()
      try:
        response = super().responses(
            messages,
            tools=tools,
            include=include,
            store=store,
            add_security_risk_prediction=add_security_risk_prediction,
            on_token=on_token,
            call_context=call_context,
            **kwargs,
        )
        return observe_response(response)
      except Exception as error:
        terminal_error, should_record = classify_caught_sdk_error(error)
        if should_record:
          observe_error(terminal_error)
        if terminal_error is not error:
          raise terminal_error from error
        raise

  return ObservedOpenHandsLLM


__all__ = [
    "OpenHandsModelFailureLatch",
    "build_observed_openhands_llm_class",
    "summarize_openhands_llm_response",
]
