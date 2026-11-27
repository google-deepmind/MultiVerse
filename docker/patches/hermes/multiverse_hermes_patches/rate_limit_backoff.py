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

"""Make Hermes' 429 retry waits use the unified exponential backoff instead
of the provider's Retry-After header.

Hermes' rate-limit retry path (`agent/conversation_loop.py:3383-3395` at
git@023149f6) prefers the 429 response's Retry-After header and only falls
back to `jittered_backoff` when the header is absent:

    wait_time = _retry_after if _retry_after else jittered_backoff(...)

Short Retry-After values can exhaust the retry budget before an organization
recovers from a sustained per-minute token limit under concurrent load.
The shared exponential backoff gives these rate limits more time to clear.

The header-honor branch is inline in a 4000-line function, so instead of
patching hermes we strip the header at its source: both provider SDKs
(`openai`, `anthropic` — Stainless-generated, same architecture) construct
every HTTP-status error through the single choke point
`_base_client.BaseClient._make_status_error_from_response`. Wrapping it to
delete Retry-After from 429 error objects makes hermes' `_retry_after`
resolve to None, so the loop falls through to `jittered_backoff` — which
`multiverse_hermes_patches.retry_unify` already forces to the unified policy
(base 1s, cap 30s, full jitter): ~2-3.5 min cumulative over 10 attempts.

Scope notes:
  - Only 429 errors are touched; every other status keeps its headers.
  - The SDKs' own *internal* retries (which also honor Retry-After) happen
    before the exception is constructed and are unaffected.
  - The header is stripped from the exception's response object only after
    the SDK is done with it, so nothing upstream re-reads it.

Idempotent. Installed at Python startup via the `multiverse_hermes_patches.pth`
file dropped into site-packages (same mechanism as retry_unify).
"""

from __future__ import annotations

import json
import sys
import threading
from typing import Any

_STRIP_HEADERS = ("retry-after", "retry-after-ms")
_DISPOSITION_PREFIX = "MULTIVERSE_PROVIDER_DISPOSITION_V1:"
_CAPTURE_LOCK = threading.Lock()
_ACTIVE_CAPTURE = None
_ATTEMPT_LOCAL = threading.local()
_NEXT_ATTEMPT_ORDINAL = 0
_STRUCTURED_AUTH_CODES = {
    "API_KEY_INVALID",
    "AUTHENTICATION_ERROR",
    "INVALID_API_KEY",
    "PERMISSION_DENIED",
    "UNAUTHENTICATED",
}
_STRUCTURED_RATE_LIMIT_CODES = {
    "RATE_LIMIT",
    "RATE_LIMITED",
    "RESOURCE_EXHAUSTED",
}
_STRUCTURED_CONTEXT_CODES = {
    "CONTEXT_LENGTH_EXCEEDED",
    "CONTEXT_WINDOW_EXCEEDED",
    "MAX_TOKENS_EXCEEDED",
    "PROMPT_TOO_LARGE",
}
_STRUCTURED_CODE_FIELDS = {"code", "reason", "status", "type"}
_PROVIDER_ALIASES = {
    "anthropic": "anthropic",
    "gemini": "google",
    "google": "google",
    "openai": "openai",
    "openai-api": "openai",
    # OpenRouter uses the OpenAI-compatible SDK/transport in Hermes. The
    # benchmark's outer adapter retains the selected model provider; this
    # sideband names the SDK family whose structured error was observed.
    "openrouter": "openai",
}
_CHAT_TERMINAL_REASONS = {
    "content_filter",
    "length",
    "stop",
    "tool_calls",
}
_GOOGLE_MALFORMED_FUNCTION_CALL_REASON = "malformed_function_call"
_ANTHROPIC_TERMINAL_REASONS = {
    "end_turn",
    "max_tokens",
    "model_context_window_exceeded",
    "refusal",
    "stop_sequence",
    "tool_use",
}
_EVENT_COPY_FIELDS = {
    "attempt_ordinal",
    "source_response",
    "source_error",
    "sdk_family",
    "response_type",
    "response_kind",
    "provider_terminal_reason",
    "has_error",
    "content_present",
    "provider_failure",
    "provider_context_code",
}
_MISSING = object()


def _safe_value(value: object, name: str, default=None):
  """Read one SDK field without trusting user-defined attribute access."""
  try:
    if isinstance(value, dict):
      return value.get(name, default)
    return getattr(value, name, default)
  except Exception:  # noqa: BLE001 - hostile SDK objects are unresolved
    return default


def _safe_text(value: object) -> str | None:
  # SDK enums are normalized before this boundary. Reject subclasses so a
  # hostile ``strip``/``lower`` override cannot escape terminal capture.
  return value if type(value) is str else None


def _safe_list(value: object) -> list | None:
  if not isinstance(value, (list, tuple)):
    return None
  try:
    if len(value) > 256:
      return None
    return list(value)
  except Exception:  # noqa: BLE001 - hostile container subclasses
    return None


def _next_attempt_ordinal() -> int:
  global _NEXT_ATTEMPT_ORDINAL
  with _CAPTURE_LOCK:
    ordinal = _NEXT_ATTEMPT_ORDINAL
    _NEXT_ATTEMPT_ORDINAL += 1
  return ordinal


def _canonical_provider(provider: str, error=None) -> str:
  module_root = (
      type(error).__module__.split(".", 1)[0] if error is not None else ""
  )
  if module_root in {"anthropic", "google", "openai"}:
    return module_root
  return _PROVIDER_ALIASES.get(provider, "unknown")


def sdk_family_for_agent(agent: object) -> str:
  """Resolve the SDK parser from Hermes's explicit transport selection."""
  provider = str(_safe_value(agent, "provider", "") or "").strip().lower()
  api_mode = str(_safe_value(agent, "api_mode", "") or "").strip().lower()
  if provider in {"gemini", "google"}:
    return "google"
  if provider == "anthropic" or api_mode == "anthropic_messages":
    return "anthropic"
  if api_mode in {"chat_completions", "codex_responses"}:
    return "openai"
  return _PROVIDER_ALIASES.get(provider, "unknown")


def _structured_provider_codes(err) -> set[str]:
  """Read exact provider-owned machine fields, never error-message prose."""
  codes: set[str] = set()
  roots = (
      [err]
      if isinstance(err, dict)
      else [
          _safe_value(err, "body", None),
          _safe_value(err, "details", None),
      ]
  )
  pending = [(root, 0) for root in roots]
  seen: set[int] = set()
  visited = 0
  while pending and visited < 128:
    value, depth = pending.pop()
    if depth > 8 or id(value) in seen:
      continue
    seen.add(id(value))
    visited += 1
    if isinstance(value, dict):
      try:
        items = list(value.items())[:128]
      except Exception:  # noqa: BLE001 - hostile mapping subclass
        continue
      for key, child in items:
        if (
            type(key) is str
            and key.lower() in _STRUCTURED_CODE_FIELDS
            and type(child) is str
            and len(child) <= 128
        ):
          codes.add(child.upper())
        if isinstance(child, (dict, list, tuple)):
          pending.append((child, depth + 1))
    elif isinstance(value, (list, tuple)):
      try:
        children = list(value)[:128]
      except Exception:  # noqa: BLE001 - hostile container subclass
        continue
      pending.extend((child, depth + 1) for child in children)
  status = _safe_value(err, "status", None)
  if type(status) is str and len(status) <= 128:
    codes.add(status.upper())
  return codes


def _provider_disposition(err, sdk_name: str):
  """Build trusted failure metadata at the provider SDK boundary."""
  structured_codes = _structured_provider_codes(err)
  status = _safe_value(err, "status_code", None)
  if status is None and isinstance(err, dict):
    status = _safe_value(err, "status", None)
  if status is None:
    status = _safe_value(err, "code", None)
  try:
    status = int(status)
  except Exception:  # noqa: BLE001 - hostile SDK scalar conversion
    # Connection and timeout exceptions do not carry HTTP status codes. This
    # function is also called at Hermes's API-error catch boundary (not on
    # arbitrary model text), so exception identity is trusted evidence here.
    name = type(err).__name__
    if isinstance(err, TimeoutError) or name in {
        "APITimeoutError",
        "ConnectTimeout",
        "PoolTimeout",
        "ReadTimeout",
        "TimeoutError",
        "TimeoutException",
        "WriteTimeout",
    }:
      return {
          "disposition": "transient_infra",
          "error_kind": "timeout",
          "http_status": 408,
          "provider": sdk_name,
      }
    if name in {
        "APIConnectionError",
        "ConnectError",
        "ConnectionError",
        "NetworkError",
        "ProtocolError",
        "ProxyError",
        "ReadError",
        "RemoteProtocolError",
        "WriteError",
    }:
      return {
          "disposition": "transient_infra",
          "error_kind": "connection",
          "http_status": 503,
          "provider": sdk_name,
      }
    return None
  if status == 429:
    kind = "rate_limit"
    disposition = "transient_infra"
  elif status == 408:
    kind = "timeout"
    disposition = "transient_infra"
  elif 500 <= status <= 599:
    kind = "upstream_5xx"
    disposition = "transient_infra"
  elif status in {401, 403}:
    kind = "auth"
    disposition = "setup_infra"
  elif status == 400:
    if structured_codes.intersection(_STRUCTURED_AUTH_CODES):
      kind = "auth"
      disposition = "setup_infra"
    elif structured_codes.intersection(_STRUCTURED_RATE_LIMIT_CODES):
      kind = "rate_limit"
      disposition = "transient_infra"
    else:
      return None
  else:
    return None
  return {
      "disposition": disposition,
      "error_kind": kind,
      "http_status": status,
      "provider": sdk_name,
  }


def _provider_context_code(err) -> str | None:
  """Return one exact context code, or no authority for an ambiguous value."""
  matches = _structured_provider_codes(err).intersection(
      _STRUCTURED_CONTEXT_CODES
  )
  return next(iter(matches)) if len(matches) == 1 else None


def _valid_openai_tool_call(call: object) -> bool:
  call_id = _safe_text(_safe_value(call, "id"))
  function = _safe_value(call, "function", _MISSING)
  name = _safe_text(_safe_value(function, "name"))
  arguments = _safe_text(_safe_value(function, "arguments"))
  return bool(call_id and name and arguments is not None)


def _valid_anthropic_tool_call(block: object) -> bool:
  call_id = _safe_text(_safe_value(block, "id"))
  name = _safe_text(_safe_value(block, "name"))
  arguments = _safe_value(block, "input", _MISSING)
  return bool(call_id and name and type(arguments) is dict)


def _unknown_response_event(
    *, response: object, sdk_family: str, response_type: str
) -> dict[str, Any]:
  return {
      "source_response": response,
      "source_error": None,
      "sdk_family": sdk_family,
      "response_type": response_type,
      "response_kind": "unknown",
      "provider_terminal_reason": None,
      "has_error": False,
      "content_present": None,
      "provider_failure": None,
      "provider_context_code": None,
  }


def _normalize_chat_response(response: object, sdk_family: str) -> dict:
  response_type = (
      "google_chat_completion"
      if sdk_family == "google"
      else "openai_chat_completion"
  )
  event = _unknown_response_event(
      response=response,
      sdk_family=sdk_family,
      response_type=response_type,
  )
  choices = _safe_list(_safe_value(response, "choices", _MISSING))
  if choices is None or len(choices) != 1:
    return event
  choice = choices[0]
  reason = _safe_text(_safe_value(choice, "finish_reason"))
  message = _safe_value(choice, "message", _MISSING)
  if reason is None or message is _MISSING:
    return event
  reason = reason.strip().lower()
  bounded_reason = (
      reason
      if reason in _CHAT_TERMINAL_REASONS
      or (
          sdk_family == "google"
          and reason == _GOOGLE_MALFORMED_FUNCTION_CALL_REASON
      )
      else "other"
  )
  content = _safe_value(message, "content", None)
  if content is not None:
    content = _safe_text(content)
    if content is None:
      return event
  calls_value = _safe_value(message, "tool_calls", None)
  calls = [] if calls_value is None else _safe_list(calls_value)
  if calls is None:
    return event
  calls_valid = bool(calls) and all(_valid_openai_tool_call(c) for c in calls)
  content_present = bool(content and content.strip())
  event.update({
      "provider_terminal_reason": bounded_reason,
      "content_present": content_present,
  })
  if reason == "content_filter" and not calls:
    event["response_kind"] = "policy"
  elif reason == "stop" and not calls:
    event["response_kind"] = "text_stop" if content_present else "empty_stop"
  elif reason == "tool_calls" and calls_valid:
    event["response_kind"] = "tool_call"
  elif (
      sdk_family == "google"
      and reason == _GOOGLE_MALFORMED_FUNCTION_CALL_REASON
      and not calls
  ):
    event["response_kind"] = "malformed_tool_call"
  return event


def _normalize_anthropic_response(response: object) -> dict:
  event = _unknown_response_event(
      response=response,
      sdk_family="anthropic",
      response_type="anthropic_message",
  )
  reason = _safe_text(_safe_value(response, "stop_reason"))
  blocks = _safe_list(_safe_value(response, "content", _MISSING))
  if reason is None or blocks is None:
    return event
  reason = reason.strip().lower()
  bounded_reason = reason if reason in _ANTHROPIC_TERMINAL_REASONS else "other"
  text_parts: list[str] = []
  tool_blocks: list[object] = []
  for block in blocks:
    block_type = _safe_text(_safe_value(block, "type"))
    if block_type == "text":
      text = _safe_text(_safe_value(block, "text"))
      if text is None:
        return event
      text_parts.append(text)
    elif block_type == "tool_use":
      tool_blocks.append(block)
    elif block_type in {"thinking", "redacted_thinking"}:
      continue
    else:
      return event
  calls_valid = bool(tool_blocks) and all(
      _valid_anthropic_tool_call(block) for block in tool_blocks
  )
  content_present = bool("".join(text_parts).strip())
  event.update({
      "provider_terminal_reason": bounded_reason,
      "content_present": content_present,
  })
  if reason == "refusal" and not tool_blocks:
    event["response_kind"] = "policy"
  elif reason == "end_turn" and not tool_blocks:
    event["response_kind"] = "text_stop" if content_present else "empty_stop"
  elif reason == "tool_use" and calls_valid:
    event["response_kind"] = "tool_call"
  return event


def _normalize_openai_responses_response(response: object) -> dict:
  """Normalize the pinned Codex Responses transport without SDK prose."""
  event = _unknown_response_event(
      response=response,
      sdk_family="openai",
      response_type="openai_response",
  )
  status = _safe_text(_safe_value(response, "status"))
  output = _safe_list(_safe_value(response, "output", _MISSING))
  if status is None or output is None:
    return event
  reason = status.strip().lower()
  bounded_reason = reason if reason in {"completed", "incomplete"} else "other"
  text_parts: list[str] = []
  calls_valid = True
  call_count = 0
  for item in output:
    item_type = _safe_text(_safe_value(item, "type"))
    item_status = _safe_text(_safe_value(item, "status"))
    if item_status in {"queued", "in_progress", "incomplete"}:
      return event
    if item_type == "message":
      content_items = _safe_list(_safe_value(item, "content", _MISSING))
      if content_items is None:
        return event
      for content_item in content_items:
        content_type = _safe_text(_safe_value(content_item, "type"))
        if content_type in {"output_text", "text"}:
          text = _safe_text(_safe_value(content_item, "text"))
          if text is None:
            return event
          text_parts.append(text)
        elif content_type == "refusal":
          # Codex refusal content has no stable finish-reason agreement in the
          # pinned loop, so it remains unresolved rather than guessed.
          return event
        else:
          return event
    elif item_type in {"function_call", "custom_tool_call"}:
      name = _safe_text(_safe_value(item, "name"))
      arguments_field = (
          "input" if item_type == "custom_tool_call" else "arguments"
      )
      arguments = _safe_value(item, arguments_field, _MISSING)
      if not name or type(arguments) not in {str, dict}:
        calls_valid = False
      call_count += 1
    elif item_type == "reasoning":
      continue
    else:
      return event
  if not text_parts:
    output_text = _safe_text(_safe_value(response, "output_text"))
    if output_text:
      text_parts.append(output_text)
  content_present = bool("".join(text_parts).strip())
  event.update({
      "provider_terminal_reason": bounded_reason,
      "content_present": content_present,
  })
  if reason == "completed" and not call_count:
    event["response_kind"] = "text_stop" if content_present else "empty_stop"
    # Hermes translates a completed Responses result to finish_reason=stop.
    event["provider_terminal_reason"] = "stop"
  elif reason == "completed" and call_count and calls_valid:
    event["response_kind"] = "tool_call"
    event["provider_terminal_reason"] = "tool_calls"
  return event


def _normalize_provider_response(response: object, provider: str) -> dict:
  sdk_family = _canonical_provider(provider, response)
  error = _safe_value(response, "error", None)
  if error is not None:
    disposition = _provider_disposition(error, sdk_family)
    return {
        "source_response": response,
        "source_error": error,
        "sdk_family": sdk_family,
        "response_type": "provider_error_response",
        "response_kind": "provider_error",
        "provider_terminal_reason": None,
        "has_error": True,
        "content_present": None,
        "provider_failure": (
            dict(disposition) if disposition is not None else None
        ),
        "provider_context_code": _provider_context_code(error),
    }
  if sdk_family == "anthropic":
    return _normalize_anthropic_response(response)
  if sdk_family in {"openai", "google"}:
    choices = _safe_value(response, "choices", _MISSING)
    if choices is not _MISSING:
      return _normalize_chat_response(response, sdk_family)
    if sdk_family == "openai":
      return _normalize_openai_responses_response(response)
  return _unknown_response_event(
      response=response,
      sdk_family=sdk_family,
      response_type="unknown",
  )


def _normalize_provider_error(error: BaseException, provider: str) -> dict:
  sdk_family = _canonical_provider(provider, error)
  disposition = _provider_disposition(error, sdk_family)
  return {
      "source_response": None,
      "source_error": error,
      "sdk_family": sdk_family,
      "response_type": "sdk_exception",
      "response_kind": "provider_error",
      "provider_terminal_reason": None,
      "has_error": True,
      "content_present": None,
      "provider_failure": (
          dict(disposition) if disposition is not None else None
      ),
      "provider_context_code": _provider_context_code(error),
  }


def _emit_provider_disposition(err, sdk_name: str) -> None:
  disposition = _provider_disposition(err, sdk_name)
  if disposition is None:
    return
  print(
      _DISPOSITION_PREFIX
      + json.dumps(disposition, sort_keys=True, separators=(",", ":")),
      file=sys.stderr,
      flush=True,
  )


def begin_provider_disposition_capture(root_session_id: str = ""):
  """Start the one bridge-serialized provider-disposition capture window."""
  global _ACTIVE_CAPTURE
  token = object()
  with _CAPTURE_LOCK:
    if _ACTIVE_CAPTURE is not None:
      raise RuntimeError("overlapping Hermes provider disposition capture")
    _ACTIVE_CAPTURE = {
        "token": token,
        "root_session_id": root_session_id,
        "events": [],
    }
  return token


def begin_provider_attempt(provider: str) -> dict:
  """Begin one logical provider attempt, coalescing nested Hermes wrappers."""
  depth = int(getattr(_ATTEMPT_LOCAL, "depth", 0))
  outermost = depth == 0
  if outermost:
    ordinal = _next_attempt_ordinal()
    _ATTEMPT_LOCAL.ordinal = ordinal
    _ATTEMPT_LOCAL.provider = provider
  else:
    ordinal = int(_ATTEMPT_LOCAL.ordinal)
  _ATTEMPT_LOCAL.depth = depth + 1
  return {"outermost": outermost, "attempt_ordinal": ordinal}


def finish_provider_attempt(
    token: dict,
    *,
    response: object = _MISSING,
    error: BaseException | object = _MISSING,
) -> int:
  """Finish one logical attempt and append exactly one normalized event."""
  depth = int(getattr(_ATTEMPT_LOCAL, "depth", 0))
  if depth < 1:
    raise RuntimeError("Hermes provider attempt nesting underflow")
  _ATTEMPT_LOCAL.depth = depth - 1
  ordinal = token.get("attempt_ordinal")
  if isinstance(ordinal, bool) or not isinstance(ordinal, int):
    raise RuntimeError("Hermes provider attempt token is malformed")
  if not token.get("outermost"):
    return ordinal
  provider = getattr(_ATTEMPT_LOCAL, "provider", "unknown")
  try:
    if (response is _MISSING) == (error is _MISSING):
      raise RuntimeError("provider attempt requires exactly one terminal value")
    try:
      event = (
          _normalize_provider_error(error, provider)
          if error is not _MISSING
          else _normalize_provider_response(response, provider)
      )
    except Exception:  # noqa: BLE001 - capture cannot alter Hermes behavior
      event = None
    if event is not None:
      event["attempt_ordinal"] = ordinal
      with _CAPTURE_LOCK:
        if _ACTIVE_CAPTURE is not None:
          _ACTIVE_CAPTURE["events"].append(event)
  finally:
    for name in ("ordinal", "provider"):
      try:
        delattr(_ATTEMPT_LOCAL, name)
      except AttributeError:
        pass
  return ordinal


def capture_provider_error(error, provider: str) -> int:
  """Record one non-nested provider exception as a complete attempt."""
  token = begin_provider_attempt(provider)
  return finish_provider_attempt(token, error=error)


def capture_provider_response(response, provider: str) -> int:
  """Record one non-nested provider response as a complete attempt."""
  token = begin_provider_attempt(provider)
  return finish_provider_attempt(token, response=response)


def provider_attempt_ordinal(source: object) -> int | None:
  """Return the exact captured ordinal for this response/exception object."""
  if source is None:
    return None
  with _CAPTURE_LOCK:
    events = _ACTIVE_CAPTURE.get("events", []) if _ACTIVE_CAPTURE else []
    matches = [
        event.get("attempt_ordinal")
        for event in events
        if event.get("source_response") is source
        or event.get("source_error") is source
    ]
  valid = [value for value in matches if isinstance(value, int)]
  return valid[0] if len(valid) == 1 else None


def finish_provider_disposition_capture(token) -> list[dict]:
  """Return ordered, process-private boundary facts and close the window."""
  global _ACTIVE_CAPTURE
  with _CAPTURE_LOCK:
    if _ACTIVE_CAPTURE is None or _ACTIVE_CAPTURE.get("token") is not token:
      raise RuntimeError("Hermes provider disposition capture token mismatch")
    captured = list(_ACTIVE_CAPTURE["events"])
    _ACTIVE_CAPTURE = None
  copied = []
  for item in captured:
    event = {key: item.get(key) for key in _EVENT_COPY_FIELDS}
    if isinstance(event.get("provider_failure"), dict):
      event["provider_failure"] = dict(event["provider_failure"])
    copied.append(event)
  return copied


def _make_stripping_wrapper(original, sdk_name: str):
  """Wrap `_make_status_error_from_response` to de-header 429 errors."""

  def _patched(self, response):
    err = original(self, response)
    try:
      if getattr(err, "status_code", None) == 429:
        headers = getattr(getattr(err, "response", None), "headers", None)
        if headers is not None:
          for name in _STRIP_HEADERS:
            # httpx.Headers is case-insensitive; `del` removes all matches.
            if name in headers:
              del headers[name]
    except Exception:  # noqa: BLE001 — never break error construction
      pass
    # Emit the fixed stderr marker for operator diagnostics. The bridge
    # derives skip authority only from the run_conversation sideband's
    # bridge-serialized capture, never from stderr.
    try:
      _emit_provider_disposition(err, sdk_name)
    except Exception:  # noqa: BLE001 — never break provider error handling
      pass
    return err

  _patched.__wrapped__ = original  # for inspection / future re-patching
  return _patched


def _install_for(sdk_name: str) -> bool:
  try:
    base_client = __import__(
        f"{sdk_name}._base_client", fromlist=["BaseClient"]
    )
  except ImportError:
    return False
  cls = base_client.BaseClient
  if getattr(cls, "_multiverse_429_strip_installed", False):
    return True
  cls._make_status_error_from_response = _make_stripping_wrapper(
      cls._make_status_error_from_response, sdk_name
  )
  cls._multiverse_429_strip_installed = True
  return True


def _install_lazy_anthropic_hook() -> bool:
  """Install the SDK hook after Hermes lazily downloads/imports Anthropic.

  Hermes 0.15.1 can start without the Anthropic package installed. Its
  ``_get_anthropic_sdk`` helper may install that dependency on the first
  Claude turn, after this startup patch has already run. Wrapping the helper
  closes that timing hole without forcing every benchmark user to install an
  unused provider SDK.
  """
  try:
    from agent import anthropic_adapter
  except ImportError:
    return False
  if getattr(
      anthropic_adapter, "_multiverse_lazy_provider_hook_installed", False
  ):
    return True
  original = anthropic_adapter._get_anthropic_sdk

  def _patched_get_anthropic_sdk(*args, **kwargs):
    sdk = original(*args, **kwargs)
    if sdk is not None:
      _install_for("anthropic")
    return sdk

  _patched_get_anthropic_sdk.__wrapped__ = original
  anthropic_adapter._get_anthropic_sdk = _patched_get_anthropic_sdk
  anthropic_adapter._multiverse_lazy_provider_hook_installed = True
  return True


def _install_google() -> bool:
  try:
    from google.genai import errors
  except ImportError:
    return False
  cls = errors.APIError
  if getattr(cls, "_multiverse_disposition_installed", False):
    return True
  cls.__init__ = _make_error_init_wrapper(cls.__init__, "google")
  cls._multiverse_disposition_installed = True
  return True


def _make_error_init_wrapper(original, provider: str):
  def _patched(self, *args, **kwargs):
    original(self, *args, **kwargs)
    try:
      _emit_provider_disposition(self, provider)
    except Exception:  # noqa: BLE001 — never break provider error handling
      pass

  _patched.__wrapped__ = original
  return _patched


def _install_native_gemini() -> bool:
  """Instrument Hermes' pinned httpx-based native Gemini adapter."""
  try:
    from agent.gemini_native_adapter import GeminiAPIError
  except ImportError:
    return False
  if getattr(GeminiAPIError, "_multiverse_disposition_installed", False):
    return True
  GeminiAPIError.__init__ = _make_error_init_wrapper(
      GeminiAPIError.__init__, "google"
  )
  GeminiAPIError._multiverse_disposition_installed = True
  return True


def install() -> None:
  """Install retry and trusted-disposition hooks. Idempotent."""
  patched = [name for name in ("openai", "anthropic") if _install_for(name)]
  lazy_anthropic = _install_lazy_anthropic_hook()
  if _install_google():
    patched.append("google")
  if _install_native_gemini():
    patched.append("hermes-native-gemini")
  if patched:
    print(
        "[hermes-patch] 429 Retry-After header stripped in"
        f" {'/'.join(patched)} so rate-limit waits use the unified"
        " jittered_backoff (see retry_unify)",
        file=sys.stderr,
        flush=True,
    )
  if lazy_anthropic:
    print(
        "[hermes-patch] Anthropic lazy SDK loader instrumented",
        file=sys.stderr,
        flush=True,
    )


install()
