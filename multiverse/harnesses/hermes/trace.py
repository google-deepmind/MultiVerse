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

"""Decode Hermes bridge traces into the shared harness turn contract."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from typing import Any
from typing import Callable

from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.hermes.dispatch_admission import canonical_args_sha256
from multiverse.tool_server.infra import classify_infra_exception

_TURN_LOG_TRACE_VERSIONS = {1, 2}
_TURN_LOG_ENVELOPE_FIELDS = {
    "trace_version",
    "status",
    "session_id",
    "latest_turn_id",
    "assistant_turn_count",
    "turns",
}
_TURN_LOG_RECORD_FIELDS_V1 = {
    "turn_id",
    "kind",
    "name",
    "args",
    "text",
    "native_call_id",
    "native_result_present",
    "native_result",
}
_TURN_LOG_RECORD_FIELDS_V2 = _TURN_LOG_RECORD_FIELDS_V1 | {
    "dispatch_args_sha256"
}
_SELF_IMPROVING_NATIVE_TOOLS = {
    "skill_manage",
    "skill_view",
    "skills_list",
}
_NATIVE_DENIAL_PREFIX = "MULTIVERSE_NATIVE_TOOL_DENIED_V1:"
_UNTRUSTED_RESULT_CLOSE = "\n</untrusted_tool_result>"
_SECURITY_DIAGNOSTIC_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")
_STRICT_JSON_NUMBER_RE = re.compile(
    r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?"
)


def _normalize_alignment_key_value(value: Any) -> Any:
  """Collapse JSON scalar spellings that lax tool validation treats alike."""
  if isinstance(value, dict):
    return {
        key: _normalize_alignment_key_value(item) for key, item in value.items()
    }
  if isinstance(value, list):
    return [_normalize_alignment_key_value(item) for item in value]
  if isinstance(value, float):
    return int(value) if math.isfinite(value) and value.is_integer() else value
  if not isinstance(value, str):
    return value

  if value in {"true", "false", "null"}:
    return json.loads(value)
  if _STRICT_JSON_NUMBER_RE.fullmatch(value) is None:
    return value
  parsed = json.loads(value)
  if isinstance(parsed, float):
    if not math.isfinite(parsed):
      return value
    if parsed.is_integer():
      return int(parsed)
  return parsed


def _native_tool_violation_diagnostic(
    record: dict, *, status: str, observed: str | None = None
) -> dict[str, object]:
  """Retain bounded identifiers without copying args/results into evidence.

  ``observed`` carries the non-canonical native result. Its exact character
  count and full SHA-256 digest prove repeatability across occurrences
  without persisting the content itself, which may embed user/task/tool
  data.
  """
  diagnostic: dict[str, object] = {
      "harness": "hermes",
      "turn_id": record["turn_id"],
      "status": status,
  }
  for field, source in (
      ("tool_name", "name"),
      ("native_call_id", "native_call_id"),
  ):
    value = record.get(source)
    if isinstance(value, str) and _SECURITY_DIAGNOSTIC_TOKEN_RE.fullmatch(
        value
    ):
      diagnostic[field] = value
  if observed is not None:
    diagnostic["observed_count"] = len(observed)
    diagnostic["observed_digest"] = hashlib.sha256(
        observed.encode("utf-8")
    ).hexdigest()
  return diagnostic


def _native_denial_result(tool_name: str) -> str:
  return (
      f"{_NATIVE_DENIAL_PREFIX}{tool_name}: Tool '{tool_name}' is disabled"
      " in this MCP-only evaluation."
  )


def _is_exact_persisted_native_denial(result: str, tool_name: str) -> bool:
  """Recognize the real Hermes state.db representation of a hook denial.

  Hermes's executor wraps the pre-tool hook string as a one-key JSON error
  object before persisting the tool message. Live state databases confirm
  that shape. Requiring both the exact wrapper and typed value avoids
  treating arbitrary tool output containing the marker as proof of denial.
  """
  try:
    parsed = json.loads(result)
  except (TypeError, ValueError):
    return False
  return (
      isinstance(parsed, dict)
      and set(parsed) == {"error"}
      and parsed["error"] == _native_denial_result(tool_name)
  )


def _canonical_alignment_result(
    value: Any, *, tool_name: str | None = None
) -> str:
  """Return a semantic result key used only to break alignment ties.

  Hermes wraps sufficiently long MCP results before storing them in its
  session database.  MultiVerse's trusted result log retains the original JSON
  value.  Unwrap only the exact, source-bound Hermes envelope, then parse JSON
  when possible; ordinary strings remain strings.  A malformed or foreign
  envelope is deliberately treated as opaque and therefore cannot create a
  false match.

  Inside that envelope, Hermes's MCP handler persists a successful text-only
  call as ``json.dumps({"result": <text>})``, where ``<text>`` is the JSON our
  MCP server sent. On the native side only, unwrap that exact single-key
  object and parse its text, so a persisted success compares equal to the
  trusted result. Error shapes (``{"error": ...}``) and any other object
  stay opaque.
  """
  if isinstance(value, str) and tool_name:
    opening = f'<untrusted_tool_result source="mcp_multiverse_{tool_name}">\n'
    if value.startswith(opening) and value.endswith(_UNTRUSTED_RESULT_CLOSE):
      header_and_payload = value[len(opening) : -len(_UNTRUSTED_RESULT_CLOSE)]
      separator = header_and_payload.find("\n\n")
      if separator >= 0:
        value = header_and_payload[separator + 2 :]

  if isinstance(value, str):
    try:
      value = json.loads(value)
    except (TypeError, ValueError):
      pass
  if tool_name and isinstance(value, dict) and set(value) == {"result"}:
    value = value["result"]
    if isinstance(value, str):
      try:
        value = json.loads(value)
      except (TypeError, ValueError):
        pass
  return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _alignment_failure_diagnostic(
    candidates: list[dict],
    calls: list[dict],
    request_args_by_id: dict,
    results_by_id: dict | None = None,
) -> str:
  """Return bounded, content-free evidence for one alignment failure.

  Reports tool names plus digests of the argument and canonical-result keys, so
  an ambiguous repeat (same name, same args, same result) is distinguishable
  from a genuine mismatch. Argument and result values never appear.
  """
  from collections import Counter

  results_by_id = results_by_id or {}
  uses_dispatch_digest = any(
      "dispatch_args_sha256" in record for record in candidates
  )

  def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:10]

  def _arg_key(name, args, dispatch_digest=None):
    if isinstance(dispatch_digest, str) and dispatch_digest:
      return name, dispatch_digest[:10]
    normalized = _normalize_alignment_key_value(args)
    encoded = json.dumps(normalized, sort_keys=True, separators=(",", ":"))
    return name, _digest(encoded)

  native = Counter()
  native_results = Counter()
  denied = 0
  for record in candidates:
    if record.get("kind") != "multiverse":
      denied += 1
      continue
    key = _arg_key(
        record.get("name"),
        record.get("args"),
        record.get("dispatch_args_sha256"),
    )
    native[key] += 1
    if record.get("native_result_present"):
      native_results[
          key
          + (
              _digest(
                  _canonical_alignment_result(
                      record.get("native_result"),
                      tool_name=record.get("name"),
                  )
              ),
          )
      ] += 1
  call_keys = Counter(
      _arg_key(
          call.get("name"),
          request_args_by_id.get(call.get("id"), call.get("args")),
          (
              canonical_args_sha256(
                  request_args_by_id.get(call.get("id"), call.get("args"))
              )
              if uses_dispatch_digest
              else None
          ),
      )
      for call in calls
  )
  ambiguous = sorted(
      f"{name}@{arg}x{count}"
      for (name, arg), count in native.items()
      if count > 1 and call_keys.get((name, arg), 0) < count
  )[:5]
  indistinguishable = sum(
      count - 1 for count in native_results.values() if count > 1
  )
  return (
      f"native_multiverse={sum(native.values())} native_denied={denied}"
      f" calls={len(calls)}"
      f" repeated_keys=[{';'.join(ambiguous) or 'none'}]"
      f" indistinguishable_repeats={indistinguishable}"
      f" unmatched_calls={sum((call_keys - native).values())}"
  )


def _unique_ordered_trace_alignment(
    candidates: list[dict],
    calls: list[dict],
    request_args_by_id: dict,
    results_by_id: dict | None = None,
) -> dict[int, int] | None:
  """Return the sole exact turn-ordered native/trusted alignment.

  Calls from different assistant generations remain ordered. Calls inside one
  assistant generation are an unordered parallel batch, because MultiVerse's
  request-arrival order need not match Hermes's tool-call array order. Native
  names and request arguments must still match exactly; redaction placeholders
  are never guessed. Exact persisted results are used only to disambiguate
  otherwise-identical calls across turns.
  """
  from collections import Counter
  from functools import lru_cache

  results_by_id = results_by_id or {}
  uses_dispatch_digest = any(
      "dispatch_args_sha256" in candidate for candidate in candidates
  )
  request_args = [
      request_args_by_id.get(call.get("id"), call.get("args")) for call in calls
  ]

  def key(name, args, dispatch_digest=None):
    if isinstance(dispatch_digest, str) and dispatch_digest:
      return name, dispatch_digest
    normalized_args = _normalize_alignment_key_value(args)
    return name, json.dumps(
        normalized_args, sort_keys=True, separators=(",", ":")
    )

  call_keys = [
      key(
          call.get("name"),
          request_args[i],
          (
              canonical_args_sha256(request_args[i])
              if uses_dispatch_digest
              else None
          ),
      )
      for i, call in enumerate(calls)
  ]
  groups: list[list[int]] = []
  for native_index, candidate in enumerate(candidates):
    turn_id = candidate.get("turn_id", native_index)
    if (
        not groups
        or candidates[groups[-1][0]].get("turn_id", groups[-1][0]) != turn_id
    ):
      groups.append([])
    groups[-1].append(native_index)

  def group_option(indices: list[int], call_start: int, count: int):
    segment = list(range(call_start, call_start + count))
    native_by_key: dict[tuple, list[int]] = {}
    for native_index in indices:
      candidate = candidates[native_index]
      if candidate.get("kind") != "multiverse":
        continue
      native_by_key.setdefault(
          key(
              candidate.get("name"),
              candidate.get("args"),
              candidate.get("dispatch_args_sha256"),
          ),
          [],
      ).append(native_index)
    if Counter(call_keys[i] for i in segment) - Counter(
        {k: len(v) for k, v in native_by_key.items()}
    ):
      return None

    alignment = {}
    score = 0
    available = {k: list(v) for k, v in native_by_key.items()}
    for call_index in segment:
      bucket = available[call_keys[call_index]]
      trusted = results_by_id.get(calls[call_index].get("id"), {}).get(
          "response"
      )
      trusted_result_key = _canonical_alignment_result(trusted)
      exact = next(
          (
              native_index
              for native_index in bucket
              if candidates[native_index].get("native_result_present")
              and _canonical_alignment_result(
                  candidates[native_index].get("native_result"),
                  tool_name=candidates[native_index].get("name"),
              )
              == trusted_result_key
          ),
          None,
      )
      native_index = exact if exact is not None else bucket[0]
      if exact is not None:
        score += 1
      bucket.remove(native_index)
      alignment[native_index] = call_index
    return score, alignment

  @lru_cache(maxsize=None)
  def solve(group_index: int, call_index: int):
    if group_index == len(groups):
      return (0, 1, {}) if call_index == len(calls) else None
    best_score = -1
    best_count = 0
    best_alignment = None
    max_take = min(len(calls) - call_index, len(groups[group_index]))
    for take in range(max_take + 1):
      option = group_option(groups[group_index], call_index, take)
      if option is None:
        continue
      suffix = solve(group_index + 1, call_index + take)
      if suffix is None:
        continue
      option_score, option_alignment = option
      suffix_score, suffix_count, suffix_alignment = suffix
      total = option_score + suffix_score
      if total > best_score:
        best_score = total
        best_count = suffix_count
        best_alignment = {**option_alignment, **suffix_alignment}
      elif total == best_score:
        best_count = min(2, best_count + suffix_count)
    if best_score < 0:
      return None
    return best_score, best_count, best_alignment

  solved = solve(0, 0)
  if solved is None or solved[1] != 1:
    return None
  return solved[2]


_TURN_LOG_FETCH_ATTEMPTS = 4
_TURN_LOG_FETCH_TIMEOUT_SECONDS = 15
_TURN_LOG_RETRY_BACKOFF_SECONDS = (1.0, 3.0, 6.0)


def _fetch_turn_log_with_retry(
    harness_url: str, turn_base: int | None, request_get, log
):
  """GET the bridge's ``/turn_log`` with bounded retries.

  Retry transport failures and retryable statuses with a short backoff so
  a temporary bridge failure does not discard a completed agent turn.
  Authentication and other non-retryable statuses return immediately to the
  caller's classification.
  """
  last_error = None
  last_response = None
  after_turn_id = -1 if turn_base is None else turn_base
  turn_log_url = f"{harness_url}/turn_log?after_turn_id={after_turn_id}"
  for attempt in range(_TURN_LOG_FETCH_ATTEMPTS):
    try:
      response = request_get(
          turn_log_url, timeout=_TURN_LOG_FETCH_TIMEOUT_SECONDS
      )
    except Exception as error:  # noqa: BLE001 — classified by the caller
      if classify_infra_exception(error) is None:
        raise
      last_error = error
    else:
      status = response.status_code
      if not (
          status in {408, 429}
          or (isinstance(status, int) and 500 <= status <= 599)
      ):
        return response
      last_error = None
      last_response = response
    if attempt + 1 < _TURN_LOG_FETCH_ATTEMPTS:
      delay = _TURN_LOG_RETRY_BACKOFF_SECONDS[
          min(attempt, len(_TURN_LOG_RETRY_BACKOFF_SECONDS) - 1)
      ]
      log(
          "Hermes: /turn_log fetch attempt"
          f" {attempt + 1}/{_TURN_LOG_FETCH_ATTEMPTS} failed; retrying in"
          f" {delay:g}s"
      )
      time.sleep(delay)
  if last_error is not None:
    raise last_error
  return last_response


def read_hermes_native_turns(
    *,
    harness_url: str,
    turn_base: int | None,
    tool_calls: list[dict],
    tool_results: list[dict],
    tool_call_request_args: dict,
    request_get: Callable[..., Any],
    trace_session_id: str | None = None,
    self_improving: bool = False,
    log: Callable[[str], None] = print,
) -> tuple[list[dict], int, str]:
  """Fetch and reconcile one Hermes bridge trace window.

  Hermes' persistent ``/turn_log`` can contain native MCP attempts that fail
  before MultiVerse receives them. Exact turn-ordered alignment (with unordered
  parallel calls inside a turn) keeps those attempts as non-scoring native
  activity while pairing successful calls with trusted MultiVerse IDs,
  normalized arguments, and results. The returned cursor is the newest native
  turn consumed from an initialized persistent session.
  """
  try:
    response = _fetch_turn_log_with_retry(
        harness_url, turn_base, request_get, log
    )
    status = response.status_code
    if status in {401, 403}:
      raise SetupInfrastructureError(
          error_kind="control_authentication",
          phase="native_trace",
          detail="Hermes turn-log endpoint rejected its control token",
          http_status=status,
      )
    if status in {408, 429} or (
        isinstance(status, int) and 500 <= status <= 599
    ):
      raise NativeTraceInfraError("native_trace_unavailable")
    if status != 200:
      raise NativeTraceMalformedError("native_trace_http_status")
    payload = response.json()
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
    log(
        f"Hermes: could not fetch /turn_log from bridge: {type(error).__name__}"
    )
    if classify_infra_exception(error) is not None:
      raise NativeTraceInfraError("native_trace_unavailable") from error
    raise NativeTraceMalformedError(
        "native_trace_request_unclassified"
    ) from error

  if not isinstance(payload, dict) or set(payload) != _TURN_LOG_ENVELOPE_FIELDS:
    raise HarnessSecurityError("native_trace_envelope_malformed")
  trace_version = payload.get("trace_version")
  if (
      trace_version not in _TURN_LOG_TRACE_VERSIONS
      or payload.get("status") != "ok"
  ):
    raise HarnessSecurityError("native_trace_envelope_malformed")
  session_id = payload.get("session_id")
  latest_turn_id = payload.get("latest_turn_id")
  assistant_turn_count = payload.get("assistant_turn_count")
  turn_data = payload.get("turns")
  if (
      not isinstance(session_id, str)
      or not session_id
      or isinstance(latest_turn_id, bool)
      or not isinstance(latest_turn_id, int)
      or isinstance(assistant_turn_count, bool)
      or not isinstance(assistant_turn_count, int)
      or assistant_turn_count < 0
      or latest_turn_id != assistant_turn_count - 1
      or not isinstance(turn_data, list)
  ):
    raise HarnessSecurityError("native_trace_envelope_malformed")
  if trace_session_id is not None and session_id != trace_session_id:
    raise HarnessSecurityError("native_session_envelope_mismatch")
  effective_base = -1 if turn_base is None else turn_base
  if latest_turn_id <= effective_base:
    raise NativeTraceMalformedError("native_trace_turn_incomplete")

  seen_ids = set()
  expected_record_fields = (
      _TURN_LOG_RECORD_FIELDS_V2
      if trace_version == 2
      else _TURN_LOG_RECORD_FIELDS_V1
  )
  for record in turn_data:
    if not isinstance(record, dict) or set(record) != expected_record_fields:
      raise HarnessSecurityError("native_trace_record_malformed")
    record_turn_id = record.get("turn_id")
    native_call_id = record.get("native_call_id")
    if (
        isinstance(record_turn_id, bool)
        or not isinstance(record_turn_id, int)
        or record_turn_id < 0
        or record_turn_id > latest_turn_id
        or record.get("kind")
        not in {"multiverse", "native", "unadmitted_multiverse"}
        or (
            trace_version == 1 and record.get("kind") == "unadmitted_multiverse"
        )
        or not isinstance(record.get("name"), str)
        or not record.get("name")
        or not isinstance(record.get("args"), dict)
        or not isinstance(record.get("text"), str)
        or not isinstance(native_call_id, str)
        or not native_call_id
        or native_call_id in seen_ids
        or not isinstance(record.get("native_result_present"), bool)
        or not isinstance(record.get("native_result"), str)
        or (
            not record.get("native_result_present")
            and bool(record.get("native_result"))
        )
        or (
            trace_version == 2
            and (
                not isinstance(record.get("dispatch_args_sha256"), str)
                or (
                    record.get("kind") == "multiverse"
                    and (
                        len(record["dispatch_args_sha256"]) != 64
                        or any(
                            char not in "0123456789abcdef"
                            for char in record["dispatch_args_sha256"]
                        )
                    )
                )
                or (
                    record.get("kind") != "multiverse"
                    and record["dispatch_args_sha256"] != ""
                )
            )
        )
    ):
      raise HarnessSecurityError("native_trace_record_malformed")
    seen_ids.add(native_call_id)

  calls = list(tool_calls)
  results_by_id = {result["id"]: result for result in tool_results}
  candidates = [
      record
      for record in turn_data
      if isinstance(record, dict)
      and isinstance(record.get("turn_id"), int)
      and (turn_base is None or record["turn_id"] > turn_base)
  ]
  if not candidates:
    if calls:
      raise NativeTraceMalformedError("native_trace_incomplete")
    return [], latest_turn_id, session_id

  allowed_native_tools = (
      _SELF_IMPROVING_NATIVE_TOOLS if self_improving else set()
  )
  for record in candidates:
    if record["kind"] != "native" or record["name"] in allowed_native_tools:
      continue
    if not record["native_result_present"]:
      raise HarnessSecurityError(
          "unexpected_native_tool_result_missing",
          diagnostic=_native_tool_violation_diagnostic(
              record, status="result_missing"
          ),
      )
    if not _is_exact_persisted_native_denial(
        record["native_result"], record["name"]
    ):
      # A present-but-noncanonical result proves the denial contract was not
      # honored, not that the tool succeeded; the kind states exactly that
      # while the disposition stays quarantined.
      raise HarnessSecurityError(
          "unexpected_native_tool_result",
          diagnostic=_native_tool_violation_diagnostic(
              record,
              status="result_not_canonical_denial",
              observed=record["native_result"],
          ),
      )

  native_matches = _unique_ordered_trace_alignment(
      candidates, calls, tool_call_request_args, results_by_id
  )
  if native_matches is None:
    raise NativeTraceMalformedError(
        "native_trace_unreconciled",
        diagnostic=_alignment_failure_diagnostic(
            candidates, calls, tool_call_request_args, results_by_id
        ),
    )

  if turn_base is None and native_matches:
    first_matched_turn = min(
        candidates[index]["turn_id"] for index in native_matches
    )
    candidates = [
        record
        for record in candidates
        if record["turn_id"] >= first_matched_turn
    ]
    native_matches = _unique_ordered_trace_alignment(
        candidates, calls, tool_call_request_args, results_by_id
    )
    if native_matches is None:
      raise NativeTraceMalformedError(
          "native_trace_unreconciled",
          diagnostic=_alignment_failure_diagnostic(
              candidates, calls, tool_call_request_args, results_by_id
          ),
      )

  turns_by_id: dict = {}
  for native_index, record in enumerate(candidates):
    turn_id = record["turn_id"]
    if turn_id not in turns_by_id:
      turns_by_id[turn_id] = {
          "text": "",
          "narration": str(record.get("text") or ""),
          "calls": [],
          "native_activity": [],
      }
    call_index = native_matches.get(native_index)
    if call_index is None:
      native_id = str(record.get("native_call_id") or "")
      if not native_id:
        native_id = f"hermes-native-{turn_id}-{native_index}"
      turns_by_id[turn_id]["native_activity"].append({
          "name": str(record.get("name") or ""),
          "args": record.get("args") or {},
          "id": native_id,
          "result": str(record.get("native_result") or ""),
      })
      continue
    call = calls[call_index]
    result_entry = results_by_id.get(call["id"])
    turns_by_id[turn_id]["calls"].append({
        "name": call["name"],
        "args": call["args"],
        "id": call["id"],
        "result": result_entry["response"] if result_entry else "",
    })

  turns = [turns_by_id[key] for key in sorted(turns_by_id)]
  log(f"Hermes: reconstructed {len(turns)} turn(s) from bridge /turn_log")
  if not turns and calls:
    log(
        "Hermes: no turns reconstructed but call log is non-empty;"
        " falling back to flat reconstruction."
    )
    raise NativeTraceMalformedError("native_trace_incomplete")
  return turns, latest_turn_id, session_id


__all__ = ["read_hermes_native_turns"]
