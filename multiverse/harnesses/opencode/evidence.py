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

"""Bounded certification of OpenCode's persisted terminal message."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable
from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Any
from typing import Optional

import aiohttp
import ijson

from multiverse.exceptions import HarnessInternalError
from multiverse.harnesses.opencode.trace import completed_overflow_assistant_positions
from multiverse.harnesses.opencode.trace import current_turn_mcp_transport_diagnostics
from multiverse.harnesses.opencode.trace import has_current_turn_mcp_transport_failure
from multiverse.harnesses.opencode.trace import OpenCodeMCPTransportMarkerError

# This phase begins only after the blocking POST and its model-call watchdog
# have both stopped. One outer timeout owns connection acquisition, response
# headers, every retry, body streaming, decoding, and client cleanup.
OPENCODE_EVIDENCE_DEADLINE_SECONDS = 2.0
OPENCODE_EVIDENCE_ATTEMPT_SECONDS = 0.5
OPENCODE_EVIDENCE_RETRY_DELAY_SECONDS = 0.05

# The pinned OpenCode endpoint is local and returns JSON. Keep its control-plane
# response bounded independently of model output and reject compression so the
# byte cap applies to the exact bytes read inside the cancellation scope.
OPENCODE_EVIDENCE_MAX_HEADER_BYTES = 32 * 1024
OPENCODE_EVIDENCE_MAX_HEADER_LINE_BYTES = 8 * 1024
OPENCODE_EVIDENCE_MAX_BODY_BYTES = 16 * 1024 * 1024
OPENCODE_EVIDENCE_READ_CHUNK_BYTES = 64 * 1024
OPENCODE_EVIDENCE_DECODE_CHUNK_BYTES = 4 * 1024
OPENCODE_EVIDENCE_MAX_REPORTED_ATTEMPTS = 64

OPENCODE_ASSISTANT_ERROR_NAMES = frozenset({
    "ProviderAuthError",
    "UnknownError",
    "MessageOutputLengthError",
    "MessageAbortedError",
    "StructuredOutputError",
    "ContextOverflowError",
    "APIError",
})
OPENCODE_TERMINAL_FINISHES = frozenset({
    "stop",
    "length",
    "content-filter",
})
OPENCODE_RESPONSE_PART_TYPES = (
    "text",
    "reasoning",
    "tool",
    "step-start",
    "step-finish",
)
_OPENCODE_PERSISTED_FINISHES = frozenset({
    *OPENCODE_TERMINAL_FINISHES,
    "tool-calls",
    "error",
    "unknown",
})


class OpenCodeProtocolError(HarnessInternalError):
  """OpenCode returned an envelope the pinned adapter cannot certify."""

  def __init__(self, code: str, detail: str):
    # Detail is useful at the local call site, but source-controlled protocol
    # codes are the only safe cross-process evidence. In particular, never
    # retain message IDs or provider prose in this exception.
    del detail
    self.code = code
    super().__init__(harness="opencode", error_kind=code)


@dataclass(frozen=True)
class NormalizedOpenCodeAssistant:
  """The trusted fields shared by POST and persisted GET records."""

  info: dict[str, Any]
  parts: list[dict[str, Any]]
  message_id: str
  finish: Optional[str]
  terminal_error: Optional[dict[str, Any]]
  terminal_shape: Optional[tuple[Any, ...]]


@dataclass(frozen=True)
class OpenCodeEvidenceFetch:
  """One bounded GET result without raw response data in diagnostics."""

  messages: Optional[list[Any]]
  category: str


@dataclass(frozen=True)
class OpenCodeEvidenceResult:
  """Final persisted-window decision and bounded replay telemetry."""

  complete: bool
  model_calls: int
  mcp_transport_failure: bool
  attempts: int
  elapsed_bucket: str
  last_category: str
  mcp_transport_diagnostics: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _WindowInspection:
  complete: bool
  model_calls: int
  mcp_transport_failure: bool
  category: str
  current_assistant_ids: tuple[str, ...]
  mcp_transport_diagnostics: tuple[dict[str, Any], ...] = ()


def _require_error_string(data: dict[str, Any], field: str, name: str) -> str:
  value = data.get(field)
  if not isinstance(value, str):
    raise OpenCodeProtocolError(
        "terminal_error_shape_invalid",
        f"OpenCode {name}.{field} is not a string",
    )
  return value


def optional_http_status(value: Any, *, name: str) -> Optional[int]:
  if value is None:
    return None
  if (
      isinstance(value, bool)
      or not isinstance(value, int)
      or not 100 <= value <= 599
  ):
    raise OpenCodeProtocolError(
        "terminal_error_shape_invalid",
        f"OpenCode {name}.statusCode is not a valid HTTP status",
    )
  return value


def _optional_string_map(data: dict[str, Any], field: str, name: str) -> bool:
  value = data.get(field)
  if value is None:
    return False
  if not isinstance(value, dict) or any(
      not isinstance(key, str) or not isinstance(item, str)
      for key, item in value.items()
  ):
    raise OpenCodeProtocolError(
        "terminal_error_shape_invalid",
        f"OpenCode {name}.{field} is not a string map",
    )
  return True


def _normalize_error_shape(error: dict[str, Any]) -> tuple[Any, ...]:
  name = error.get("name")
  data = error.get("data")
  if name not in OPENCODE_ASSISTANT_ERROR_NAMES or not isinstance(data, dict):
    raise OpenCodeProtocolError(
        "terminal_error_shape_invalid",
        "OpenCode info.error has an unknown name or non-object data",
    )

  if name == "ProviderAuthError":
    provider_id = _require_error_string(data, "providerID", name)
    _require_error_string(data, "message", name)
    return name, provider_id

  if name == "UnknownError":
    _require_error_string(data, "message", name)
    return (name,)

  if name == "MessageOutputLengthError":
    return (name,)

  if name == "MessageAbortedError":
    _require_error_string(data, "message", name)
    return (name,)

  if name == "StructuredOutputError":
    _require_error_string(data, "message", name)
    retries = data.get("retries")
    if isinstance(retries, bool) or not isinstance(retries, int) or retries < 0:
      raise OpenCodeProtocolError(
          "terminal_error_shape_invalid",
          "OpenCode StructuredOutputError.retries is invalid",
      )
    return name, retries

  if name == "ContextOverflowError":
    _require_error_string(data, "message", name)
    response_body = data.get("responseBody")
    if response_body is not None and not isinstance(response_body, str):
      raise OpenCodeProtocolError(
          "terminal_error_shape_invalid",
          "OpenCode ContextOverflowError.responseBody is not a string",
      )
    return name, response_body is not None

  if name == "APIError":
    _require_error_string(data, "message", name)
    retryable = data.get("isRetryable")
    if not isinstance(retryable, bool):
      raise OpenCodeProtocolError(
          "terminal_error_shape_invalid",
          "OpenCode APIError.isRetryable is not a boolean",
      )
    status = optional_http_status(data.get("statusCode"), name=name)
    response_body = data.get("responseBody")
    if response_body is not None and not isinstance(response_body, str):
      raise OpenCodeProtocolError(
          "terminal_error_shape_invalid",
          "OpenCode APIError.responseBody is not a string",
      )
    headers_present = _optional_string_map(data, "responseHeaders", name)
    metadata_present = _optional_string_map(data, "metadata", name)
    return (
        name,
        status,
        retryable,
        response_body is not None,
        headers_present,
        metadata_present,
    )

  # The exact union above is exhaustive. Keep a guard for future edits.
  raise OpenCodeProtocolError(
      "terminal_error_name_unknown",
      "OpenCode returned an unsupported terminal error",
  )


def normalize_opencode_assistant_envelope(
    payload: dict[str, Any],
    *,
    require_terminal: bool,
) -> NormalizedOpenCodeAssistant:
  """Normalize the same trusted assistant shape from POST or persisted GET."""

  info = payload.get("info")
  if not isinstance(info, dict):
    raise OpenCodeProtocolError(
        "terminal_info_invalid",
        "OpenCode assistant response has no object-valued info field",
    )
  if info.get("role") != "assistant":
    raise OpenCodeProtocolError(
        "terminal_role_invalid",
        "OpenCode assistant response info.role is not assistant",
    )

  raw_parts = payload.get("parts")
  if not isinstance(raw_parts, list):
    raise OpenCodeProtocolError(
        "terminal_parts_invalid",
        "OpenCode assistant response parts is not a list",
    )
  parts: list[dict[str, Any]] = []
  for part in raw_parts:
    if not isinstance(part, dict) or not isinstance(part.get("type"), str):
      raise OpenCodeProtocolError(
          "terminal_part_invalid",
          "OpenCode assistant response contains a malformed part",
      )
    if part["type"] == "text" and not isinstance(part.get("text"), str):
      raise OpenCodeProtocolError(
          "terminal_text_part_invalid",
          "OpenCode terminal text part has no string-valued text field",
      )
    parts.append(part)

  finish = info.get("finish")
  if finish is not None and (not isinstance(finish, str) or not finish.strip()):
    raise OpenCodeProtocolError(
        "terminal_finish_invalid",
        "OpenCode assistant response has a malformed finish field",
    )
  if finish is not None and finish not in _OPENCODE_PERSISTED_FINISHES:
    raise OpenCodeProtocolError(
        "terminal_finish_unknown",
        "OpenCode returned an unsupported assistant finish",
    )

  error = info.get("error")
  if error is not None and not isinstance(error, dict):
    raise OpenCodeProtocolError(
        "terminal_error_invalid",
        "OpenCode assistant response has a malformed error field",
    )
  error_shape = _normalize_error_shape(error) if error is not None else None
  if error is not None and finish not in {None, "error", "unknown"}:
    raise OpenCodeProtocolError(
        "terminal_outcome_contradictory",
        "OpenCode assistant response contains contradictory outcome fields",
    )
  if error is None and finish in {"error", "unknown"}:
    raise OpenCodeProtocolError(
        "terminal_error_evidence_missing",
        "OpenCode assistant finish has no structured info.error",
    )

  terminal_shape: Optional[tuple[Any, ...]]
  if error_shape is not None:
    terminal_shape = ("error", finish, *error_shape)
  elif finish is not None:
    terminal_shape = ("finish", finish)
  else:
    terminal_shape = None

  if require_terminal:
    if terminal_shape is None:
      raise OpenCodeProtocolError(
          "terminal_outcome_missing",
          "OpenCode terminal response contains neither error nor finish",
      )
    if error is None and finish == "tool-calls":
      raise OpenCodeProtocolError(
          "terminal_tool_loop_incomplete",
          "OpenCode returned while its terminal finish still requested tools",
      )
    if error is None and finish not in OPENCODE_TERMINAL_FINISHES:
      raise OpenCodeProtocolError(
          "terminal_finish_unknown",
          "OpenCode returned an unsupported terminal finish",
      )

  # Check the identity after the shape checks above, so that a malformed
  # response reports their precise protocol codes first.
  message_id = info.get("id")
  if not isinstance(message_id, str) or not message_id.strip():
    raise OpenCodeProtocolError(
        "terminal_message_id_invalid",
        "OpenCode assistant response has no non-empty message ID",
    )

  return NormalizedOpenCodeAssistant(
      info=info,
      parts=parts,
      message_id=message_id,
      finish=finish,
      terminal_error=error,
      terminal_shape=terminal_shape,
  )


def validate_opencode_terminal_envelope(
    payload: dict[str, Any],
) -> NormalizedOpenCodeAssistant:
  return normalize_opencode_assistant_envelope(
      payload,
      require_terminal=True,
  )


def _completed_timestamp(info: dict[str, Any]) -> bool:
  time_info = info.get("time")
  if not isinstance(time_info, dict):
    return False
  completed = time_info.get("completed")
  return not isinstance(completed, bool) and isinstance(completed, (int, float))


def _is_complete_assistant(
    record: NormalizedOpenCodeAssistant,
    *,
    message_position: int,
    overflow_positions: frozenset[int],
) -> bool:
  if not _completed_timestamp(record.info):
    return False
  if message_position in overflow_positions:
    return True
  if record.terminal_shape is not None:
    return True
  # Automatic compaction summaries are completed assistant records even though
  # OpenCode does not assign them an ordinary finish value.
  return (
      record.info.get("summary") is True
      and record.info.get("mode") == "compaction"
      and record.info.get("agent") == "compaction"
  )


def _model_calls_for_assistant(
    record: NormalizedOpenCodeAssistant,
    *,
    message_position: int,
    overflow_positions: frozenset[int],
) -> int:
  starts = sum(1 for part in record.parts if part.get("type") == "step-start")
  if starts:
    return starts
  if any(
      part.get("type") in ("text", "reasoning", "tool") for part in record.parts
  ):
    return 1
  if message_position in overflow_positions:
    return 1
  if record.terminal_shape is not None:
    return 1
  return 0


def inspect_opencode_evidence_window(
    messages: list[Any],
    *,
    assistant_base: int,
    terminal: NormalizedOpenCodeAssistant,
) -> _WindowInspection:
  """Check one persisted snapshot without guessing that a foreign ID is final."""

  overflow_positions = completed_overflow_assistant_positions(messages)
  assistant_index = 0
  current: list[tuple[int, int, NormalizedOpenCodeAssistant]] = []
  terminal_positions: list[tuple[int, int]] = []

  for message_position, message in enumerate(messages):
    if not isinstance(message, dict):
      raise OpenCodeProtocolError(
          "evidence_message_shape_invalid",
          "OpenCode persisted a non-object message",
      )
    info = message.get("info")
    if not isinstance(info, dict) or info.get("role") not in {
        "user",
        "assistant",
    }:
      raise OpenCodeProtocolError(
          "evidence_message_shape_invalid",
          "OpenCode persisted a message with invalid info or role",
      )
    if info["role"] != "assistant":
      continue

    this_index = assistant_index
    assistant_index += 1
    message_id = info.get("id")
    if message_id == terminal.message_id:
      terminal_positions.append((this_index, message_position))
    if this_index < assistant_base:
      continue
    normalized = normalize_opencode_assistant_envelope(
        message,
        require_terminal=False,
    )
    current.append((this_index, message_position, normalized))

  current_ids = tuple(record.message_id for _, _, record in current)
  if assistant_index < assistant_base:
    return _WindowInspection(
        complete=False,
        model_calls=0,
        mcp_transport_failure=False,
        category="cursor_regressed",
        current_assistant_ids=current_ids,
    )
  if len(terminal_positions) > 1:
    raise OpenCodeProtocolError(
        "evidence_terminal_id_duplicate",
        "OpenCode persisted the terminal message ID more than once",
    )
  if terminal_positions and terminal_positions[0][0] < assistant_base:
    raise OpenCodeProtocolError(
        "evidence_terminal_id_before_cursor",
        "OpenCode terminal message ID appeared before the current turn",
    )
  if not terminal_positions:
    # Validate every reserved marker even while persistence is incomplete. A
    # valid earlier rejection is retained only after the exact window arrives.
    try:
      for _, _, record in current:
        has_current_turn_mcp_transport_failure(record.parts)
    except OpenCodeMCPTransportMarkerError as error:
      raise OpenCodeProtocolError(
          "mcp_transport_marker_invalid",
          "OpenCode persisted a malformed reserved MCP marker",
      ) from error
    return _WindowInspection(
        complete=False,
        model_calls=0,
        mcp_transport_failure=False,
        category=("empty_window" if not current else "terminal_id_absent"),
        current_assistant_ids=current_ids,
    )

  terminal_position = terminal_positions[0][1]
  prefix = [item for item in current if item[1] <= terminal_position]
  exact = next(record for _, pos, record in prefix if pos == terminal_position)
  if exact.terminal_shape is None:
    return _WindowInspection(
        complete=False,
        model_calls=0,
        mcp_transport_failure=False,
        category="terminal_incomplete",
        current_assistant_ids=current_ids,
    )
  if exact.terminal_shape != terminal.terminal_shape:
    raise OpenCodeProtocolError(
        "evidence_terminal_shape_conflict",
        "OpenCode persisted a conflicting terminal message shape",
    )

  model_calls = 0
  mcp_transport_diagnostics: list[dict[str, Any]] = []
  prefix_complete = True
  try:
    for _, message_position, record in prefix:
      mcp_transport_diagnostics.extend(
          current_turn_mcp_transport_diagnostics(record.parts)
      )
      prefix_complete = (
          _is_complete_assistant(
              record,
              message_position=message_position,
              overflow_positions=overflow_positions,
          )
          and prefix_complete
      )
      model_calls += _model_calls_for_assistant(
          record,
          message_position=message_position,
          overflow_positions=overflow_positions,
      )
  except OpenCodeMCPTransportMarkerError as error:
    raise OpenCodeProtocolError(
        "mcp_transport_marker_invalid",
        "OpenCode persisted a malformed reserved MCP marker",
    ) from error

  if not prefix_complete:
    return _WindowInspection(
        complete=False,
        model_calls=0,
        mcp_transport_failure=False,
        category="prefix_incomplete",
        current_assistant_ids=current_ids,
    )
  return _WindowInspection(
      complete=True,
      model_calls=model_calls,
      mcp_transport_failure=bool(mcp_transport_diagnostics),
      category="complete",
      current_assistant_ids=current_ids,
      mcp_transport_diagnostics=tuple(mcp_transport_diagnostics),
  )


class _BoundedAsyncJSONStream:
  """Give ijson small cancellable reads over an aiohttp response body."""

  def __init__(self, content: Any):
    self._content = content
    self._bytes_read = 0

  async def read(self, requested: int = -1) -> bytes:
    # ijson probes read(0) to learn whether the stream returns bytes or text.
    if requested == 0:
      return b""

    # A buffered aiohttp read can finish without yielding control. Yield here
    # so the outer asyncio timeout can cancel long JSON decoding even when the
    # complete response body has already reached memory.
    await asyncio.sleep(0)
    size = OPENCODE_EVIDENCE_DECODE_CHUNK_BYTES
    if requested > 0:
      size = min(size, requested)
    chunk = await self._content.read(size)
    if not isinstance(chunk, bytes):
      raise OpenCodeProtocolError(
          "evidence_response_body_type_invalid",
          "OpenCode evidence response did not provide bytes",
      )
    self._bytes_read += len(chunk)
    if self._bytes_read > OPENCODE_EVIDENCE_MAX_BODY_BYTES:
      raise OpenCodeProtocolError(
          "evidence_response_body_oversized",
          "OpenCode evidence response exceeded the body byte cap",
      )
    return chunk


async def _decode_opencode_evidence_json(content: Any) -> list[Any]:
  """Incrementally decode one JSON value with a cancellation point per chunk."""

  values = []
  try:
    async for value in ijson.items_async(
        _BoundedAsyncJSONStream(content),
        "",
        buf_size=OPENCODE_EVIDENCE_DECODE_CHUNK_BYTES,
        use_float=True,
    ):
      values.append(value)
  except OpenCodeProtocolError:
    raise
  except (ijson.JSONError, UnicodeError, OverflowError, ValueError):
    # Do not chain the parser error. Some parser messages include a snippet of
    # the source body, which is not safe cross-process diagnostic material.
    raise OpenCodeProtocolError(
        "evidence_response_json_invalid",
        "OpenCode evidence response was not valid bounded UTF-8 JSON",
    ) from None

  if len(values) != 1:
    raise OpenCodeProtocolError(
        "evidence_response_json_invalid",
        "OpenCode evidence response did not contain exactly one JSON value",
    )
  payload = values[0]
  if not isinstance(payload, list):
    raise OpenCodeProtocolError(
        "evidence_response_shape_invalid",
        "OpenCode evidence response must be a JSON list",
    )
  return payload


class _OpenCodeEvidenceHTTPClient:
  """One cancellation-friendly, response-bounded local HTTP client."""

  def __init__(self, url: str):
    self._url = url
    self._session: Optional[aiohttp.ClientSession] = None

  async def __aenter__(self) -> "_OpenCodeEvidenceHTTPClient":
    timeout = aiohttp.ClientTimeout(
        total=None,
        connect=None,
        sock_connect=None,
        sock_read=None,
    )
    connector = aiohttp.TCPConnector(
        limit=1,
        force_close=True,
        ttl_dns_cache=0,
    )
    self._session = aiohttp.ClientSession(
        connector=connector,
        timeout=timeout,
        auto_decompress=False,
        trust_env=False,
        headers={"Accept-Encoding": "identity"},
        read_bufsize=OPENCODE_EVIDENCE_READ_CHUNK_BYTES,
        max_line_size=OPENCODE_EVIDENCE_MAX_HEADER_LINE_BYTES,
        max_field_size=OPENCODE_EVIDENCE_MAX_HEADER_LINE_BYTES,
    )
    return self

  async def __aexit__(self, *_args: Any) -> None:
    if self._session is not None:
      await self._session.close()
      self._session = None

  async def fetch(self) -> OpenCodeEvidenceFetch:
    if self._session is None:
      raise RuntimeError("OpenCode evidence client is not open")
    try:
      async with self._session.get(
          self._url,
          allow_redirects=False,
      ) as response:
        status = response.status
        if status != 200:
          return OpenCodeEvidenceFetch(
              messages=None,
              category=("http_5xx" if 500 <= status <= 599 else "http_non_200"),
          )

        header_bytes = sum(
            len(name) + len(value) + 4 for name, value in response.raw_headers
        )
        if header_bytes > OPENCODE_EVIDENCE_MAX_HEADER_BYTES:
          raise OpenCodeProtocolError(
              "evidence_response_headers_oversized",
              "OpenCode evidence response headers exceeded the byte cap",
          )
        content_encoding = (
            response.headers.get("Content-Encoding", "identity").strip().lower()
        )
        if content_encoding not in {"", "identity"}:
          raise OpenCodeProtocolError(
              "evidence_response_content_encoding_invalid",
              "OpenCode evidence response used unexpected content encoding",
          )
        content_type = response.headers.get("Content-Type", "")
        if content_type.split(";", 1)[0].strip().lower() != "application/json":
          raise OpenCodeProtocolError(
              "evidence_response_content_type_invalid",
              "OpenCode evidence response was not application/json",
          )
        content_length = response.headers.get("Content-Length")
        if content_length is not None:
          try:
            declared_length = int(content_length)
          except ValueError as error:
            raise OpenCodeProtocolError(
                "evidence_response_content_length_invalid",
                "OpenCode evidence response had invalid Content-Length",
            ) from error
          if (
              declared_length < 0
              or declared_length > OPENCODE_EVIDENCE_MAX_BODY_BYTES
          ):
            raise OpenCodeProtocolError(
                "evidence_response_body_oversized",
                "OpenCode evidence response exceeded the body byte cap",
            )

        payload = await _decode_opencode_evidence_json(response.content)
    except OpenCodeProtocolError:
      raise
    except (aiohttp.ClientError, OSError):
      return OpenCodeEvidenceFetch(
          messages=None,
          category="transport_error",
      )

    return OpenCodeEvidenceFetch(messages=payload, category="ok")


def _elapsed_bucket(elapsed: float) -> str:
  if elapsed < 0.1:
    return "lt_100ms"
  if elapsed < 0.5:
    return "lt_500ms"
  if elapsed < 1.0:
    return "lt_1s"
  if elapsed < OPENCODE_EVIDENCE_DEADLINE_SECONDS:
    return "lt_deadline"
  return "deadline"


def _unavailable_result(
    *,
    attempts: int,
    started: float,
    clock: Callable[[], float],
    last_category: str,
) -> OpenCodeEvidenceResult:
  return OpenCodeEvidenceResult(
      complete=False,
      model_calls=0,
      mcp_transport_failure=False,
      attempts=min(attempts, OPENCODE_EVIDENCE_MAX_REPORTED_ATTEMPTS),
      elapsed_bucket=_elapsed_bucket(max(0.0, clock() - started)),
      last_category=last_category,
  )


async def poll_opencode_terminal_evidence(
    *,
    url: str,
    assistant_base: int,
    terminal: NormalizedOpenCodeAssistant,
    deadline: float,
    fetch_window: Optional[
        Callable[[], Awaitable[OpenCodeEvidenceFetch]]
    ] = None,
    client_factory: Optional[Callable[[str], Any]] = None,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> OpenCodeEvidenceResult:
  """Poll until exact persisted evidence is complete or one deadline expires."""

  started = clock()
  outer_remaining = deadline - started
  if outer_remaining <= 0:
    return _unavailable_result(
        attempts=0,
        started=started,
        clock=clock,
        last_category="deadline",
    )

  attempts = 0
  last_category = "not_started"
  observed_ids: Optional[tuple[str, ...]] = None

  async def run_loop(
      fetch: Callable[[], Awaitable[OpenCodeEvidenceFetch]],
  ) -> OpenCodeEvidenceResult:
    nonlocal attempts, last_category, observed_ids
    while True:
      remaining = deadline - clock()
      if remaining <= 0:
        break
      attempts += 1
      try:
        async with asyncio.timeout(
            min(OPENCODE_EVIDENCE_ATTEMPT_SECONDS, remaining)
        ):
          fetched = await fetch()
      except TimeoutError:
        last_category = "attempt_timeout"
      except OpenCodeProtocolError:
        raise
      except Exception:  # noqa: BLE001 — untrusted injected/local transport
        last_category = "transport_error"
      else:
        # A synchronous decoder or injected test transport can return only
        # after the monotonic boundary. Never accept that late result even if
        # the event loop could not deliver cancellation while it was running.
        if clock() >= deadline:
          last_category = "deadline"
          break
        last_category = fetched.category
        if fetched.messages is not None:
          inspection = inspect_opencode_evidence_window(
              fetched.messages,
              assistant_base=assistant_base,
              terminal=terminal,
          )
          ids = inspection.current_assistant_ids
          if observed_ids is not None:
            if len(ids) < len(observed_ids) and observed_ids[: len(ids)] == ids:
              last_category = "window_regressed"
            elif ids[: len(observed_ids)] != observed_ids:
              raise OpenCodeProtocolError(
                  "evidence_window_identity_conflict",
                  "OpenCode persisted a non-monotonic assistant identity list",
              )
            else:
              observed_ids = ids
              last_category = inspection.category
          else:
            observed_ids = ids
            last_category = inspection.category

          if last_category != "window_regressed" and inspection.complete:
            if clock() >= deadline:
              last_category = "deadline"
              break
            return OpenCodeEvidenceResult(
                complete=True,
                model_calls=inspection.model_calls,
                mcp_transport_failure=inspection.mcp_transport_failure,
                attempts=min(attempts, OPENCODE_EVIDENCE_MAX_REPORTED_ATTEMPTS),
                elapsed_bucket=_elapsed_bucket(max(0.0, clock() - started)),
                last_category="complete",
                mcp_transport_diagnostics=(
                    inspection.mcp_transport_diagnostics
                ),
            )

      remaining = deadline - clock()
      if remaining <= 0:
        break
      await sleep(min(OPENCODE_EVIDENCE_RETRY_DELAY_SECONDS, remaining))

    return _unavailable_result(
        attempts=attempts,
        started=started,
        clock=clock,
        last_category=(
            "deadline" if last_category == "not_started" else last_category
        ),
    )

  try:
    async with asyncio.timeout(outer_remaining):
      if fetch_window is not None:
        return await run_loop(fetch_window)
      factory = client_factory or _OpenCodeEvidenceHTTPClient
      async with factory(url) as client:
        return await run_loop(client.fetch)
  except TimeoutError:
    return _unavailable_result(
        attempts=attempts,
        started=started,
        clock=clock,
        last_category=(
            "deadline" if last_category == "not_started" else last_category
        ),
    )


def run_opencode_terminal_evidence_poll(
    **kwargs: Any,
) -> OpenCodeEvidenceResult:
  """Run the cancellation scope from the synchronous harness turn."""

  try:
    asyncio.get_running_loop()
  except RuntimeError:
    return asyncio.run(poll_opencode_terminal_evidence(**kwargs))
  raise OpenCodeProtocolError(
      "evidence_event_loop_conflict",
      "OpenCode synchronous turn was called from a running event loop",
  )


def make_injected_sync_evidence_fetch(
    request_client: Any,
    url: str,
) -> Callable[[], Awaitable[OpenCodeEvidenceFetch]]:
  """Adapt the existing immediate fake client used by contract tests.

  Production always uses ``_OpenCodeEvidenceHTTPClient``. This adapter keeps
  the long-standing ``request_client=`` test seam without pretending a
  blocking third-party network client can satisfy the cancellation contract.
  """

  async def fetch() -> OpenCodeEvidenceFetch:
    await asyncio.sleep(0)
    try:
      response = request_client.get(
          url,
          timeout=OPENCODE_EVIDENCE_ATTEMPT_SECONDS,
      )
      if not getattr(response, "ok", False):
        status = getattr(response, "status_code", None)
        return OpenCodeEvidenceFetch(
            messages=None,
            category=(
                "http_5xx"
                if isinstance(status, int) and 500 <= status <= 599
                else "http_non_200"
            ),
        )
      payload = response.json()
    except Exception:  # noqa: BLE001 — deterministic fake-client boundary
      return OpenCodeEvidenceFetch(
          messages=None,
          category="transport_error",
      )
    if not isinstance(payload, list):
      raise OpenCodeProtocolError(
          "evidence_response_shape_invalid",
          "OpenCode evidence response must be a JSON list",
      )
    return OpenCodeEvidenceFetch(messages=payload, category="ok")

  return fetch
