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

"""OpenCode session-message decoding into canonical native turns."""

from __future__ import annotations

import re
from typing import Any
from typing import Callable

from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.tool_server.infra import classify_infra_exception

_MCP_TRANSPORT_MARKER_KEY = "multiverseMcpTransport"
_MCP_TRANSPORT_MARKER_V2_REQUIRED_FIELDS = {
    "version",
    "outcome",
    "category",
}
_MCP_TRANSPORT_MARKER_V2_OPTIONAL_FIELDS = {"cause", "code", "status"}
_MCP_TRANSPORT_CATEGORIES = {
    "aborted",
    "connection",
    "protocol",
    "timeout",
    "unknown",
}
_MCP_TRANSPORT_SAFE_TOKEN = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")


class OpenCodeMCPTransportMarkerError(ValueError):
  """The patched runtime emitted a malformed reserved transport marker."""


def _message_info(message: dict) -> dict:
  """Return OpenCode's message metadata from either supported wire layout."""
  info = message.get("info")
  return info if isinstance(info, dict) else message


def completed_overflow_assistant_positions(messages: list) -> frozenset[int]:
  """Locate source-proven, completed context-overflow assistant records.

  OpenCode 1.14.48 creates an assistant record before starting a provider
  stream.  If that stream raises ``ContextOverflowError`` before emitting a
  normal part, the processor completes the empty assistant record and appends
  an automatic overflow-compaction user marker.  The compactor then writes one
  same-session summary assistant whose parent is that marker.

  An arbitrary completed empty assistant is not sufficient evidence.  Admit
  only the exact runtime-owned lineage described above.  The normal prompt API
  cannot submit a ``compaction`` part, so the marker is not model-authored.
  Returned values are positions in the complete message list, not assistant
  ordinals.
  """
  admitted: set[int] = set()
  for position, message in enumerate(messages):
    if not isinstance(message, dict):
      continue
    info = _message_info(message)
    parts = message.get("parts")
    time_info = info.get("time")
    if not (
        info.get("role") == "assistant"
        and isinstance(parts, list)
        and not parts
        and isinstance(time_info, dict)
        and type(time_info.get("completed")) in (int, float)
        and info.get("finish") is None
        and info.get("error") is None
        and info.get("summary") is not True
        and info.get("mode") != "compaction"
        and info.get("agent") != "compaction"
        and position + 2 < len(messages)
    ):
      continue

    session_id = info.get("sessionID")
    marker = messages[position + 1]
    summary = messages[position + 2]
    if not isinstance(marker, dict) or not isinstance(summary, dict):
      continue
    marker_info = _message_info(marker)
    marker_parts = marker.get("parts")
    if not (
        isinstance(session_id, str)
        and session_id
        and marker_info.get("role") == "user"
        and marker_info.get("sessionID") == session_id
        and isinstance(marker_info.get("id"), str)
        and marker_info.get("id")
        and isinstance(marker_parts, list)
        and len(marker_parts) == 1
    ):
      continue
    compaction = marker_parts[0]
    marker_id = marker_info["id"]
    if not (
        isinstance(compaction, dict)
        and compaction.get("type") == "compaction"
        and compaction.get("auto") is True
        and compaction.get("overflow") is True
        and compaction.get("messageID") == marker_id
        and compaction.get("sessionID") == session_id
    ):
      continue

    summary_info = _message_info(summary)
    summary_time = summary_info.get("time")
    if not (
        summary_info.get("role") == "assistant"
        and summary_info.get("sessionID") == session_id
        and summary_info.get("parentID") == marker_id
        and summary_info.get("summary") is True
        and summary_info.get("mode") == "compaction"
        and summary_info.get("agent") == "compaction"
        and isinstance(summary_time, dict)
        and type(summary_time.get("completed")) in (int, float)
    ):
      continue

    children = 0
    for candidate in messages:
      if not isinstance(candidate, dict):
        continue
      candidate_info = _message_info(candidate)
      if (
          candidate_info.get("role") == "assistant"
          and candidate_info.get("parentID") == marker_id
          and candidate_info.get("summary") is True
          and candidate_info.get("mode") == "compaction"
          and candidate_info.get("agent") == "compaction"
      ):
        children += 1
    if children == 1:
      admitted.add(position)
  return frozenset(admitted)


def current_turn_mcp_transport_diagnostics(
    parts: list[dict],
) -> tuple[dict[str, Any], ...]:
  """Validate and return bounded source-owned MCP rejection evidence.

  OpenCode's patched MCP adapter attaches this marker only when the
  ``client.callTool`` promise rejects. A resolved MCP ``isError`` result and a
  local model/schema validation error do not cross that boundary and therefore
  have no marker. Scan every reserved marker so a valid entry cannot hide a
  later malformed one. Only version 2 markers are valid.
  """

  diagnostics: list[dict[str, Any]] = []
  for part in parts:
    if not isinstance(part, dict) or part.get("type") != "tool":
      continue
    state = part.get("state")
    if not isinstance(state, dict):
      continue
    metadata = state.get("metadata")
    if not isinstance(metadata, dict):
      continue
    if _MCP_TRANSPORT_MARKER_KEY not in metadata:
      continue
    marker = metadata[_MCP_TRANSPORT_MARKER_KEY]
    if state.get("status") != "error" or not isinstance(marker, dict):
      raise OpenCodeMCPTransportMarkerError(
          "reserved OpenCode MCP transport marker is malformed"
      )
    version = marker.get("version")
    if (
        type(version) is not int
        or version != 2
        or marker.get("outcome") != "rejected"
    ):
      raise OpenCodeMCPTransportMarkerError(
          "reserved OpenCode MCP transport marker is malformed"
      )
    fields = set(marker)
    if (
        not _MCP_TRANSPORT_MARKER_V2_REQUIRED_FIELDS.issubset(fields)
        or not fields.issubset(
            _MCP_TRANSPORT_MARKER_V2_REQUIRED_FIELDS
            | _MCP_TRANSPORT_MARKER_V2_OPTIONAL_FIELDS
        )
        or marker.get("category") not in _MCP_TRANSPORT_CATEGORIES
    ):
      raise OpenCodeMCPTransportMarkerError(
          "reserved OpenCode MCP transport marker is malformed"
      )
    for field in ("cause", "code"):
      value = marker.get(field)
      if value is not None and (
          not isinstance(value, str)
          or _MCP_TRANSPORT_SAFE_TOKEN.fullmatch(value) is None
      ):
        raise OpenCodeMCPTransportMarkerError(
            "reserved OpenCode MCP transport marker is malformed"
        )
    status = marker.get("status")
    if status is not None and (
        isinstance(status, bool)
        or not isinstance(status, int)
        or not 100 <= status <= 599
    ):
      raise OpenCodeMCPTransportMarkerError(
          "reserved OpenCode MCP transport marker is malformed"
      )
    diagnostics.append({
        "version": 2,
        "category": marker["category"],
        **({"cause": marker["cause"]} if "cause" in marker else {}),
        **({"code": marker["code"]} if "code" in marker else {}),
        **({"status": marker["status"]} if "status" in marker else {}),
    })
  return tuple(diagnostics)


def has_current_turn_mcp_transport_failure(parts: list[dict]) -> bool:
  """Return whether one turn contains validated MCP rejection evidence."""

  return bool(current_turn_mcp_transport_diagnostics(parts))


def read_opencode_native_turns(
    *,
    harness_url: str,
    session_id: str | None,
    assistant_base: int,
    has_trusted_calls: bool,
    request_get: Callable[..., Any],
    log: Callable[[str], None] = print,
) -> tuple[list[dict] | None, int, int | None]:
  """Fetch and group one OpenCode session window into native turns.

  ``step-start`` parts delimit model generations. Tool parts between two
  markers therefore remain one parallel call batch. The returned cursor is
  the number of assistant messages observed across the complete persistent
  session, including text-only generations. The third return value is the
  exact number of model steps in the newly consumed window; ``None`` means
  session enumeration was unavailable and no exact count can be certified.

  ``request_get`` is explicit so the eval-side caller owns its HTTP client
  and tests can freeze the transport without a process-global monkeypatch.
  """
  if not session_id:
    return None, assistant_base, None
  try:
    response = request_get(
        f"{harness_url}/session/{session_id}/message",
        timeout=30,
    )
    status = response.status_code
    if status in {401, 403}:
      raise SetupInfrastructureError(
          error_kind="control_authentication",
          phase="native_trace",
          detail="OpenCode session endpoint rejected its control request",
          http_status=status,
      )
    if status in {408, 429} or (
        isinstance(status, int) and 500 <= status <= 599
    ):
      raise NativeTraceInfraError("native_trace_unavailable")
    if status != 200:
      raise NativeTraceMalformedError("native_trace_http_status")
  except Exception as error:
    if isinstance(
        error,
        (
            NativeTraceInfraError,
            NativeTraceMalformedError,
            SetupInfrastructureError,
        ),
    ):
      raise
    log(f"OpenCode: could not GET session messages: {type(error).__name__}")
    if classify_infra_exception(error) is not None:
      raise NativeTraceInfraError("native_trace_unavailable") from error
    raise NativeTraceMalformedError(
        "native_trace_request_unclassified"
    ) from error

  try:
    messages = response.json()
  except (TypeError, ValueError) as error:
    raise NativeTraceMalformedError("native_trace_json_invalid") from error

  if not isinstance(messages, list):
    raise NativeTraceMalformedError("native_trace_shape_invalid")

  try:
    type_counts = {}
    roles = []
    for message in messages:
      info = message.get("info", message) if isinstance(message, dict) else {}
      roles.append(info.get("role"))
      for part in message.get("parts", []) or []:
        part_type = part.get("type")
        type_counts[part_type] = type_counts.get(part_type, 0) + 1
    log(
        f"OpenCode GET /message: {len(messages)} msgs roles={roles} "
        f"part_types={type_counts}"
    )
  except Exception:
    pass

  assistant_index = 0
  model_calls = 0
  model_calls_complete = True
  turns = []
  overflow_assistant_positions = completed_overflow_assistant_positions(
      messages
  )
  for message_position, message in enumerate(messages):
    if not isinstance(message, dict):
      continue
    info = message.get("info", message)
    if info.get("role") != "assistant":
      continue
    current_index = assistant_index
    assistant_index += 1
    if current_index < assistant_base:
      continue
    parts = message.get("parts", []) or []
    step_starts = sum(
        1
        for part in parts
        if isinstance(part, dict) and part.get("type") == "step-start"
    )
    if step_starts:
      model_calls += step_starts
    elif any(
        isinstance(part, dict)
        and part.get("type") in ("text", "reasoning", "tool")
        for part in parts
    ):
      model_calls += 1
    elif message_position in overflow_assistant_positions:
      # This provider attempt emitted no normal part because OpenCode itself
      # recovered it through the exact automatic-overflow compaction lineage.
      model_calls += 1
    else:
      # A newly persisted assistant placeholder with no step/content is not
      # proof that the completed POST used zero model calls. Keep the trace
      # window for fallback/reconciliation, but do not certify its count.
      model_calls_complete = False
    current = None

    def new_turn():
      return {
          "text": "",
          "narration": "",
          "calls": [],
          "native_activity": [],
      }

    for part in parts:
      part_type = part.get("type")
      if part_type == "step-start":
        if current:
          turns.append(current)
        current = new_turn()
      elif part_type in ("text", "reasoning"):
        if current is None:
          current = new_turn()
        key = "narration" if part_type == "text" else "text"
        current[key] += part.get("text", "") or ""
      elif part_type == "tool":
        if current is None:
          current = new_turn()
        state = part.get("state", {}) or {}
        status = state.get("status")
        if status == "completed":
          result = state.get("output", "")
        elif status == "error":
          result = state.get("error", "")
        else:
          result = ""
        call = {
            "name": part.get("tool", ""),
            "args": state.get("input", {}) or {},
            "id": part.get("callID", ""),
            "result": result,
        }
        # OpenCode namespaces tools supplied by the configured ``multiverse``
        # MCP server as ``multiverse_<name>``. Its own built-ins use different
        # names. Preserve those local actions (including denied attempts) as
        # native audit evidence, but never expose them to the scorer as
        # MultiVerse API calls.
        if call["name"].startswith("multiverse_"):
          current["calls"].append(call)
        else:
          current["native_activity"].append(call)
    if current:
      turns.append(current)

  if assistant_index <= assistant_base:
    log(
        "OpenCode: session enumeration contained no new assistant window;"
        " keeping the model-call count incomplete."
    )
    return None, assistant_base, None

  turns = [turn for turn in turns if turn["calls"] or turn["native_activity"]]
  if not any(turn["calls"] for turn in turns) and has_trusted_calls:
    log(
        "OpenCode: native parts contained no tool calls but the call log"
        " is non-empty; preserving native activity for trusted"
        " reconciliation."
    )
  return (
      turns,
      assistant_index,
      model_calls if model_calls_complete else None,
  )


__all__ = [
    "completed_overflow_assistant_positions",
    "current_turn_mcp_transport_diagnostics",
    "OpenCodeMCPTransportMarkerError",
    "has_current_turn_mcp_transport_failure",
    "read_opencode_native_turns",
]
