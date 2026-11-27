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

"""Decode OpenClaw transcripts into the shared harness turn contract."""

from __future__ import annotations

import json
import os
import re
import shlex
import time
from typing import Mapping
from urllib.parse import urlsplit

from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.openclaw.projection import group_native_turn_calls
from multiverse.harnesses.openclaw.projection import ValidatedGateCall

OPENCLAW_CONTEXT_ID_RE = re.compile(r"[A-Za-z0-9._:/|-]{1,256}\Z")
OPENCLAW_HEX_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_SECURITY_DIAGNOSTIC_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")


def _bounded_id_token(value: object) -> str:
  """Return a diagnostic-safe representation of a (possibly bad) call id.

  Empty `{}` evidence made every native_trace_ids_invalid occurrence
  unauditable; even a malformed id must survive into the diagnostic in a
  bounded, token-safe form.
  """
  if not isinstance(value, str):
    return f"non_string:{type(value).__name__}"
  sanitized = re.sub(r"[^A-Za-z0-9_.:/@+-]", "_", value)[:120]
  return sanitized or "empty"


def _native_tool_violation_diagnostic(
    *,
    status: str,
    tool_name: object = None,
    native_call_id: object = None,
    turn_id: object = None,
) -> dict[str, object]:
  """Retain bounded identifiers without copying native args/results."""
  diagnostic: dict[str, object] = {
      "harness": "openclaw",
      "status": status,
  }
  for field, value in (
      ("tool_name", tool_name),
      ("native_call_id", native_call_id),
      ("turn_id", turn_id),
  ):
    if isinstance(value, int) and not isinstance(value, bool):
      diagnostic[field] = value
    elif isinstance(value, str) and _SECURITY_DIAGNOSTIC_TOKEN_RE.fullmatch(
        value
    ):
      diagnostic[field] = value
  return diagnostic


def openclaw_block_text(content):
  """Join text and thinking blocks from an OpenClaw message or result."""
  if isinstance(content, str):
    return content
  parts = []
  for block in content or []:
    if not isinstance(block, dict):
      continue
    if block.get("type") == "text":
      parts.append(block.get("text", "") or "")
    elif block.get("type") == "thinking":
      parts.append(block.get("thinking", "") or "")
  return "".join(parts)


def split_openclaw_blocks(content):
  """Return user-facing narration and private reasoning separately."""
  if isinstance(content, str):
    return content, ""
  narration_parts, reasoning_parts = [], []
  for block in content or []:
    if not isinstance(block, dict):
      continue
    if block.get("type") == "text":
      narration_parts.append(block.get("text", "") or "")
    elif block.get("type") == "thinking":
      reasoning_parts.append(block.get("thinking", "") or "")
  return "".join(narration_parts), "".join(reasoning_parts)


def _openclaw_simple_command(command, start):
  """Extract one shell command without interpreting surrounding shell."""
  quote = None
  escaped = False
  for index in range(start, len(command)):
    char = command[index]
    if escaped:
      escaped = False
      continue
    if quote == "'":
      if char == "'":
        quote = None
      continue
    if quote == '"':
      if char == "\\":
        escaped = True
      elif char == '"':
        quote = None
      continue
    if char == "\\":
      escaped = True
    elif char in {"'", '"'}:
      quote = char
    elif char == "\n" or char in {";", "&", "|"}:
      return command[start:index]
  if quote is not None or escaped:
    return None
  return command[start:]


def _openclaw_stdin_heredoc_body(command):
  """Return curl stdin for a narrow ``-d @- <<TAG`` invocation."""
  marker = re.compile(
      r"<<-?(?P<quote>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_-]*)" r"(?P=quote)"
  )
  lines = command.splitlines()
  candidates = []
  for line_index, line in enumerate(lines):
    if not re.search(r"(?:^|[;&|])[ \t]*curl(?=[ \t])", line):
      continue
    match = marker.search(line)
    if match is not None:
      candidates.append((line_index, match.group("tag")))
  if len(candidates) != 1:
    return None
  line_index, terminator = candidates[0]
  for end_index in range(line_index + 1, len(lines)):
    if lines[end_index].strip() == terminator:
      return "\n".join(lines[line_index + 1 : end_index])
  return None


def _openclaw_heredoc_body(command, target_path):
  """Return a JSON @file body created by a simple ``cat <<TAG >path``."""
  if not isinstance(target_path, str) or not target_path:
    return None
  escaped_path = re.escape(target_path)
  marker = (
      r"<<-?(?P<quote>['\"]?)(?P<tag>[A-Za-z_][A-Za-z0-9_-]*)" r"(?P=quote)"
  )
  redirection = rf">\s*['\"]?{escaped_path}['\"]?"
  patterns = (
      re.compile(rf"^\s*cat\s+{marker}\s*{redirection}\s*$"),
      re.compile(rf"^\s*cat\s+{redirection}\s*{marker}\s*$"),
  )
  lines = command.splitlines()
  for line_index, line in enumerate(lines):
    match = next(
        (pattern.match(line) for pattern in patterns if pattern.match(line)),
        None,
    )
    if match is None:
      continue
    terminator = match.group("tag")
    for end_index in range(line_index + 1, len(lines)):
      if lines[end_index].strip() == terminator:
        return "\n".join(lines[line_index + 1 : end_index])
  return None


def translate_openclaw_exec(name, args, harness_url=None):
  """Translate one simple MultiVerse curl exec into its semantic tool call."""
  if name != "exec" or not isinstance(args, dict):
    return name, args
  command = args.get("command", "")
  if not isinstance(command, str):
    return name, args

  normalized = re.sub(r"\\\r?\n", " ", command)
  curl_starts = list(
      re.finditer(r"(?m)(?:^|[;&|])[ \t]*(curl)(?=[ \t])", normalized)
  )
  if len(curl_starts) != 1:
    return name, args
  curl_start = curl_starts[0].start(1)
  shell_prefix = normalized[:curl_start]
  if re.search(
      r"(?m)^[ \t]*(?:for|while|until|if|case|select|function)\b",
      shell_prefix,
  ) or re.search(
      r"(?m)^[ \t]*[A-Za-z_][A-Za-z0-9_]*\s*\(\)\s*\{",
      shell_prefix,
  ):
    return name, args
  curl_command = _openclaw_simple_command(normalized, curl_start)
  if curl_command is None:
    return name, args
  try:
    curl_tokens = shlex.split(curl_command)
  except ValueError:
    return name, args

  expected_origin = None
  if harness_url:
    try:
      expected = urlsplit(harness_url)
      expected_origin = (expected.scheme, expected.hostname, expected.port)
    except ValueError:
      return name, args

  harness_urls = []
  for token in curl_tokens[1:]:
    if not token.startswith(("http://", "https://")):
      continue
    try:
      parsed = urlsplit(token.rstrip(",);"))
      origin = (parsed.scheme, parsed.hostname, parsed.port)
    except ValueError:
      continue
    if expected_origin is not None and origin != expected_origin:
      continue
    if expected_origin is None and parsed.hostname not in {
        "localhost",
        "127.0.0.1",
        "::1",
        "host.docker.internal",
    }:
      continue
    path = parsed.path.strip("/")
    if path:
      harness_urls.append(path)
  if len(harness_urls) != 1:
    return name, args
  path = harness_urls[0]
  if path.split("/")[0] in {"discover", "_control"}:
    return name, args
  tool_name = path.replace("/", "_")

  data_value = None
  data_flags = {"-d", "--data", "--data-raw", "--data-binary", "--json"}
  for index, token in enumerate(curl_tokens):
    if token in data_flags and index + 1 < len(curl_tokens):
      data_value = curl_tokens[index + 1]
      break
    for prefix in ("--data=", "--data-raw=", "--data-binary=", "--json="):
      if token.startswith(prefix):
        data_value = token[len(prefix) :]
        break
    if data_value is not None:
      break

  tool_args = {}
  if data_value:
    body = data_value
    if data_value.startswith("@"):
      if data_value == "@-":
        body = _openclaw_stdin_heredoc_body(command)
      else:
        body = _openclaw_heredoc_body(command, data_value[1:])
      if body is None:
        return name, args
    try:
      tool_args = json.loads(body)
    except (TypeError, ValueError):
      tool_args = {"_raw_body": body}
  return tool_name, tool_args


def _read_secured_openclaw_transcript(transcript_path: str) -> list[dict]:
  """Read an exact secured transcript after a short bounded flush retry."""
  last_error = None
  for attempt in range(3):
    try:
      records = []
      with open(transcript_path) as transcript:
        for line in transcript:
          if not line.strip():
            continue
          record = json.loads(line)
          if not isinstance(record, dict):
            raise ValueError("transcript record is not an object")
          records.append(record)
      return records
    except (OSError, ValueError) as error:
      last_error = error
      if attempt < 2:
        time.sleep(0.05)
  if isinstance(last_error, FileNotFoundError):
    raise NativeTraceInfraError("transcript_unreadable") from last_error
  if isinstance(last_error, PermissionError):
    raise SetupInfrastructureError(
        error_kind="transcript_permission",
        phase="native_trace",
        detail="OpenClaw transcript path is not readable",
    ) from last_error
  raise NativeTraceMalformedError("transcript_unreadable") from last_error


def _validated_active_openclaw_records(
    records: list[dict], *, session_id: str
) -> list[dict]:
  """Validate the physical transcript and return its final active branch.

  OpenClaw preserves superseded records when it rewrites session history (for
  example, after context compaction).  Those records remain security-relevant
  physical evidence, so every record ID and parent reference is validated.
  Model-call semantics, however, belong to the ancestry of the final appended
  leaf: superseded branches can legitimately replay the same native tool-call
  IDs into their replacement branch.

  Session metadata such as ``model_change`` is a parentless root in OpenClaw's
  JSONL format, while a transcript may also parent the first message directly
  to the session header.  Both forms terminate a valid ancestry walk.
  """
  record_by_id: dict[str, dict] = {session_id: records[0]}
  for record in records[1:]:
    record_id = record.get("id")
    if not isinstance(record_id, str) or not record_id:
      raise HarnessSecurityError("native_record_id_invalid")
    if record_id in record_by_id:
      raise HarnessSecurityError(
          "native_record_id_duplicated",
          diagnostic={"harness": "openclaw", "record_id": record_id},
      )
    parent_id = record.get("parentId")
    if parent_id is not None and parent_id not in record_by_id:
      raise HarnessSecurityError(
          "native_parent_invalid",
          diagnostic={"harness": "openclaw", "record_id": record_id},
      )
    record_by_id[record_id] = record

  if len(records) == 1:
    return []

  active_reversed = []
  active_id = records[-1]["id"]
  while active_id != session_id:
    active_record = record_by_id[active_id]
    active_reversed.append(active_record)
    parent_id = active_record.get("parentId")
    if parent_id is None:
      break
    active_id = parent_id
  active_reversed.reverse()
  return active_reversed


def read_secured_openclaw_terminal_error(
    *,
    transcript_path: str,
    session_id: str,
    assistant_base: int,
) -> str | None:
  """Return the final current-turn gateway error, if the turn ended in one.

  OpenClaw can retry a provider failure inside one gateway request.  Those
  intermediate failures are persisted as assistant records with
  ``stopReason=error`` and may be followed by a successful generation, so an
  ``any(error)`` check would incorrectly discard successful tasks.  Only the
  last assistant record on the final active branch in the exact pre-bound
  session window is terminal.

  The returned text comes from OpenClaw's ``errorMessage`` field, not from an
  assistant content block or the OpenAI-compatible response body.  Callers
  may therefore use it as adapter-owned error evidence.  Full parent/call
  integrity is still checked by ``read_secured_openclaw_native_turns``; a
  later security failure takes precedence over any typed provider outcome.
  """
  records = []
  for flush_attempt in range(3):
    records = _read_secured_openclaw_transcript(transcript_path)
    if not records:
      raise HarnessSecurityError("native_trace_empty")
    session = records[0]
    if session.get("type") != "session" or session.get("id") != session_id:
      raise HarnessSecurityError("native_session_envelope_mismatch")
    active_records = _validated_active_openclaw_records(
        records, session_id=session_id
    )
    assistants = [
        record["message"]
        for record in active_records
        if isinstance(record.get("message"), dict)
        and record["message"].get("role") == "assistant"
    ]
    if len(assistants) > assistant_base:
      break
    if flush_attempt < 2:
      time.sleep(0.05)
  else:
    raise NativeTraceInfraError("native_trace_turn_incomplete")

  terminal = assistants[-1]
  if terminal.get("stopReason") != "error":
    return None
  error_message = terminal.get("errorMessage")
  if not isinstance(error_message, str) or not error_message.strip():
    raise NativeTraceMalformedError("native_terminal_error_malformed")
  return error_message.strip()


def read_secured_openclaw_native_turns(
    *,
    transcript_path: str,
    session_id: str,
    assistant_base: int,
    tool_calls: list[dict],
    tool_results: list[dict],
    tool_call_evidence: list[dict],
    projection_calls: Mapping[str, ValidatedGateCall],
) -> tuple[list[dict], int, dict[str, object]]:
  """Bind trusted REST children to exact native exec parents."""
  records = []
  for flush_attempt in range(3):
    records = _read_secured_openclaw_transcript(transcript_path)
    if not records:
      raise HarnessSecurityError("native_trace_empty")
    session = records[0]
    if session.get("type") != "session" or session.get("id") != session_id:
      raise HarnessSecurityError("native_session_envelope_mismatch")
    active_records = _validated_active_openclaw_records(
        records, session_id=session_id
    )
    assistant_count = sum(
        1
        for record in active_records
        if isinstance(record.get("message"), dict)
        and record["message"].get("role") == "assistant"
    )
    if assistant_count > assistant_base:
      break
    if flush_attempt < 2:
      time.sleep(0.05)
  else:
    raise NativeTraceInfraError("native_trace_turn_incomplete")

  # Structural validation above covers every physical record.  Semantic
  # validation and current-turn decoding intentionally use only the final
  # active ancestry, because OpenClaw history rewrites leave superseded
  # branches in the append-only JSONL file.
  records = [session, *active_records]

  assistant_index = 0
  current_turns = []
  native_parent_to_turn = {}
  native_activity_by_id = {}
  all_native_ids = set()
  current_native_exec_ids = set()
  current_native_nonexec_ids = set()
  native_result_records = []
  native_turn_by_record_id = {}
  native_assistant_index_by_record_id = {}
  projection_call_by_semantic_id: dict[str, ValidatedGateCall] = {}
  current_assistant_records: list[tuple[str, int]] = []

  for record in records[1:]:
    record_id = record["id"]
    parent_turn = native_turn_by_record_id.get(record.get("parentId"))
    if parent_turn is not None:
      native_turn_by_record_id[record_id] = parent_turn
    parent_assistant_index = native_assistant_index_by_record_id.get(
        record.get("parentId")
    )
    if parent_assistant_index is not None:
      native_assistant_index_by_record_id[record_id] = parent_assistant_index
    message = record.get("message")
    if not isinstance(message, dict):
      continue
    role = message.get("role")
    if role == "toolResult":
      result_id = message.get("toolCallId")
      if not isinstance(result_id, str) or not result_id:
        raise HarnessSecurityError(
            "native_result_pairing_invalid",
            diagnostic=_native_tool_violation_diagnostic(
                status="result_id_missing",
                native_call_id=_bounded_id_token(result_id),
                turn_id=record_id,
            ),
        )
      native_result_records.append((
          result_id,
          openclaw_block_text(message.get("content")),
          message,
          record_id,
          len(native_result_records),
      ))
      continue
    if role != "assistant":
      continue

    this_index = assistant_index
    assistant_index += 1
    if this_index >= assistant_base:
      current_assistant_records.append((record_id, this_index))
    native_assistant_index_by_record_id[record_id] = this_index
    content = message.get("content")
    if not isinstance(content, list):
      raise HarnessSecurityError("native_assistant_shape_invalid")
    narration, reasoning = split_openclaw_blocks(content)
    turn = {
        "text": reasoning,
        "narration": narration,
        "calls": [],
        "native_activity": [],
        "native_turn_id": record_id,
        "native_turn_index": this_index,
    }
    if this_index >= assistant_base:
      current_turns.append(turn)
      native_turn_by_record_id[record_id] = turn

    for block in content:
      if not isinstance(block, dict) or block.get("type") != "toolCall":
        continue
      native_id = block.get("id")
      if (
          not isinstance(native_id, str)
          or OPENCLAW_CONTEXT_ID_RE.fullmatch(native_id) is None
          or native_id in all_native_ids
      ):
        if not isinstance(native_id, str):
          id_status = "non_string"
        elif OPENCLAW_CONTEXT_ID_RE.fullmatch(native_id) is None:
          id_status = "malformed"
        else:
          id_status = "duplicate"
        raise HarnessSecurityError(
            "native_trace_ids_invalid",
            diagnostic={
                **_native_tool_violation_diagnostic(
                    status=id_status,
                    tool_name=block.get("name"),
                    native_call_id=_bounded_id_token(native_id),
                    turn_id=record_id,
                ),
                "observed_count": len(all_native_ids),
            },
        )
      all_native_ids.add(native_id)
      native_name = block.get("name")
      native_activity = {
          "name": native_name if isinstance(native_name, str) else "",
          "args": block.get("arguments", {}),
          "id": native_id,
          "result": "",
      }
      native_activity_by_id[native_id] = native_activity
      if this_index >= assistant_base:
        if native_name == "exec":
          current_native_exec_ids.add(native_id)
        else:
          current_native_nonexec_ids.add(native_id)
        native_parent_to_turn[native_id] = turn
        turn["native_activity"].append(native_activity)

  paired_native_result_ids = set()
  for (
      native_id,
      result,
      result_message,
      result_record_id,
      result_order,
  ) in native_result_records:
    native_activity = native_activity_by_id.get(native_id)
    if native_activity is not None:
      if native_id in paired_native_result_ids:
        raise HarnessSecurityError(
            "native_result_pairing_invalid",
            diagnostic=_native_tool_violation_diagnostic(
                status="duplicate_result",
                tool_name=native_activity.get("name"),
                native_call_id=_bounded_id_token(native_id),
                turn_id=result_record_id,
            ),
        )
      paired_native_result_ids.add(native_id)
      if (
          native_id in current_native_nonexec_ids
          and result_message.get("isError") is not True
      ):
        parent_turn = native_parent_to_turn.get(native_id) or {}
        raise HarnessSecurityError(
            "unexpected_native_tool_succeeded",
            diagnostic=_native_tool_violation_diagnostic(
                status="unexpected_success",
                tool_name=native_activity.get("name"),
                native_call_id=native_id,
                turn_id=parent_turn.get("native_turn_id"),
            ),
        )
      native_activity["result"] = result
      native_activity["result_order"] = result_order
      continue

    result_turn = native_turn_by_record_id.get(result_record_id)
    if result_turn is None:
      result_assistant_index = native_assistant_index_by_record_id.get(
          result_record_id
      )
      if (
          result_assistant_index is not None
          and result_assistant_index < assistant_base
      ):
        continue
      raise HarnessSecurityError(
          "native_result_pairing_invalid",
          diagnostic=_native_tool_violation_diagnostic(
              status="result_unpaired",
              native_call_id=_bounded_id_token(native_id),
              turn_id=result_record_id,
          ),
      )
    if result_message.get("isError") is not True:
      raise HarnessSecurityError(
          "unexpected_native_tool_succeeded",
          diagnostic=_native_tool_violation_diagnostic(
              status="unexpected_success",
              tool_name=result_message.get("toolName"),
              native_call_id=native_id,
              turn_id=result_record_id,
          ),
      )
    orphan_activity = {
        "name": (
            result_message.get("toolName")
            if isinstance(result_message.get("toolName"), str)
            else ""
        ),
        "args": None,
        "id": result_record_id,
        "result": result,
    }
    orphan_activity["result_order"] = result_order
    result_turn["native_activity"].append(orphan_activity)

  if current_native_nonexec_ids - paired_native_result_ids:
    missing_native_id = sorted(
        current_native_nonexec_ids - paired_native_result_ids
    )[0]
    missing_activity = native_activity_by_id[missing_native_id]
    missing_turn = native_parent_to_turn.get(missing_native_id) or {}
    raise HarnessSecurityError(
        "unexpected_native_tool_result_missing",
        diagnostic={
            **_native_tool_violation_diagnostic(
                status="result_missing",
                tool_name=missing_activity.get("name"),
                native_call_id=missing_native_id,
                turn_id=missing_turn.get("native_turn_id"),
            ),
            "expected_count": len(current_native_nonexec_ids),
            "observed_count": len(
                current_native_nonexec_ids & paired_native_result_ids
            ),
        },
    )

  if len(tool_calls) != len(tool_results) or len(tool_calls) != len(
      tool_call_evidence
  ):
    raise HarnessSecurityError("call_log_result_pairing_invalid")
  results_by_id = {}
  for result in tool_results:
    result_id = result.get("id") if isinstance(result, dict) else None
    if not isinstance(result_id, str) or result_id in results_by_id:
      raise HarnessSecurityError("call_log_result_pairing_invalid")
    results_by_id[result_id] = result
  if set(results_by_id) != {call.get("id") for call in tool_calls}:
    raise HarnessSecurityError("call_log_result_pairing_invalid")

  for call, gate_evidence in zip(tool_calls, tool_call_evidence):
    native_id = gate_evidence["native_call_id"]
    if native_id not in current_native_exec_ids:
      raise HarnessSecurityError(
          "native_call_log_parent_mismatch",
          diagnostic={
              "harness": "openclaw",
              "call_id": call["id"],
              "native_call_id": native_id,
          },
      )
    result = results_by_id[call["id"]]
    semantic_call_id = gate_evidence["gate_call_id"]
    semantic_call = {
        "name": call["name"],
        "args": call["args"],
        # Required projections use the gate-owned identifier as the
        # scorer-visible join key.  The host can therefore prove that the
        # persisted trace contains exactly the calls in the sealed ledger;
        # the evaluator-local call-log identifier is not replay-sufficient.
        "id": semantic_call_id,
        "result": result["response"],
    }
    native_parent_to_turn[native_id]["calls"].append(semantic_call)
    projected = projection_calls.get(gate_evidence["gate_call_id"])
    if (
        projected is None
        or projected.gate_call_id != gate_evidence["gate_call_id"]
        or projected.lease_id != gate_evidence["lease_id"]
        or projected.native_call_id != native_id
    ):
      raise HarnessSecurityError("projection_call_log_context_mismatch")
    projection_call_by_semantic_id[semantic_call_id] = projected

  for turn in current_turns:
    if any(
        call["id"] not in projection_call_by_semantic_id
        for call in turn["calls"]
    ):
      raise HarnessSecurityError("projection_call_evidence_missing")
    turn["calls"].sort(
        key=lambda call: projection_call_by_semantic_id[
            call["id"]
        ].commit_sequence
    )
    projected_groups = group_native_turn_calls(
        [projection_call_by_semantic_id[call["id"]] for call in turn["calls"]],
        native_call_order=[
            activity["id"] for activity in turn["native_activity"]
        ],
    )
    calls_by_id = {call["id"]: call for call in turn["calls"]}
    groups = [
        [calls_by_id[projected.gate_call_id] for projected in group]
        for group in projected_groups
    ]
    turn["semantic_call_groups"] = groups
    last_batch_by_native_parent = {}
    for batch_index, group in enumerate(groups):
      for call in group:
        projected = projection_call_by_semantic_id[call["id"]]
        last_batch_by_native_parent[projected.native_call_id] = batch_index
    running_boundary = -1
    activities_by_result_order = sorted(
        enumerate(turn["native_activity"]),
        key=lambda item: (
            item[1].get("result_order", len(turn["native_activity"])),
            item[0],
        ),
    )
    for _, activity in activities_by_result_order:
      own_boundary = last_batch_by_native_parent.get(activity["id"])
      if own_boundary is not None:
        running_boundary = max(running_boundary, own_boundary)
      activity["result_after_semantic_batch"] = running_boundary

  if not current_assistant_records:
    raise NativeTraceInfraError("native_trace_turn_incomplete")
  final_record_id, final_turn_index = current_assistant_records[-1]
  turns = [
      turn
      for turn in current_turns
      if turn["calls"]
      or turn["native_activity"]
      or turn["native_turn_id"] != final_record_id
  ]
  print(
      f"OpenClaw: reconciled {len(tool_calls)} trusted MultiVerse call(s) into"
      f" {len(turns)} native assistant turn(s)"
  )
  projected_final = next(
      (turn for turn in turns if turn["native_turn_id"] == final_record_id),
      None,
  )
  return (
      turns,
      assistant_index,
      {
          "native_turn_id": final_record_id,
          "native_turn_index": final_turn_index,
          "already_projected": projected_final is not None,
          "semantic_batch_count": (
              len(projected_final["semantic_call_groups"])
              if projected_final is not None
              else 0
          ),
      },
  )


def read_unsecured_openclaw_native_turns(
    *,
    transcript_path: str,
    assistant_base: int,
    has_trusted_calls: bool,
    harness_url: str | None,
) -> tuple[list[dict] | None, int]:
  """Decode the transcript of a manual or non-secured run."""
  records = []
  try:
    with open(transcript_path) as transcript:
      for line in transcript:
        line = line.strip()
        if not line:
          continue
        try:
          records.append(json.loads(line))
        except ValueError:
          continue
  except OSError as error:
    print(f"OpenClaw: cannot read transcript {transcript_path}: {error}")
    return None, assistant_base

  results = {}
  for record in records:
    message = record.get("message")
    if isinstance(message, dict) and message.get("role") == "toolResult":
      results[message.get("toolCallId")] = openclaw_block_text(
          message.get("content")
      )

  assistant_index = 0
  turns = []
  for record in records:
    message = record.get("message")
    if not isinstance(message, dict) or message.get("role") != "assistant":
      continue
    this_index = assistant_index
    assistant_index += 1
    if this_index < assistant_base:
      continue
    content = message.get("content")
    if not isinstance(content, list):
      continue
    narration, reasoning = split_openclaw_blocks(content)
    calls = []
    for block in content:
      if not isinstance(block, dict) or block.get("type") != "toolCall":
        continue
      args = block.get("arguments", {})
      if isinstance(args, str):
        try:
          args = json.loads(args)
        except ValueError:
          args = {"_raw_arguments": args}
      call_id = block.get("id", "")
      name, args = translate_openclaw_exec(
          block.get("name", ""), args, harness_url
      )
      calls.append({
          "name": name,
          "args": args or {},
          "id": call_id,
          "result": results.get(call_id, ""),
      })
    if calls:
      turns.append({"text": reasoning, "narration": narration, "calls": calls})

  print(
      f"OpenClaw: parsed {len(turns)} tool-call turn(s) this turn from"
      f" transcript {os.path.basename(transcript_path)}"
  )
  if not turns and has_trusted_calls:
    print(
        "OpenClaw: transcript surfaced no tool calls but the call log is"
        " non-empty; falling back to flat reconstruction."
    )
    return None, assistant_index
  return turns, assistant_index


__all__ = [
    "OPENCLAW_CONTEXT_ID_RE",
    "OPENCLAW_HEX_ID_RE",
    "openclaw_block_text",
    "read_secured_openclaw_native_turns",
    "read_secured_openclaw_terminal_error",
    "read_unsecured_openclaw_native_turns",
    "split_openclaw_blocks",
    "translate_openclaw_exec",
]
