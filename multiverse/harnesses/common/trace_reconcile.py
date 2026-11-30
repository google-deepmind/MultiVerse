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

"""Strict reconciliation of harness-native and trusted MultiVerse traces."""

from __future__ import annotations

from multiverse.harnesses.common.protocol import HarnessTurn


def _log_reconcile_refusal(harness: str, reason: str, detail: str = "") -> None:
  """Make every reconciliation refusal auditable.

  Include the reason and, where available, the offending ID or turn so a
  strict trace-matching failure can be diagnosed from the saved logs.
  """
  suffix = f" ({detail})" if detail else ""
  print(f"{harness}: native trace reconciliation refused: {reason}{suffix}")


def _match_native_to_trusted_calls(
    turns: list[dict],
    calls: list[dict],
    request_args_by_id: dict,
    *,
    harness: str,
) -> dict[int, int] | None:
  """Match trusted calls to native calls without inventing trace structure.

  OpenCode and OpenHands may record harness-local validation/control tools in
  addition to calls that reached MultiVerse. Those extra native calls remain
  valid audit evidence. The returned mapping is from trusted-call index to
  native-call index. A missing trusted call is deliberately absent from the
  mapping so the caller can reject an incompletely ordered native trace.

  Match exact raw request arguments and consume duplicate calls one-for-one.
  Ordering is deliberately irrelevant because calls emitted in one parallel
  batch can reach the MultiVerse server in a different order. OpenCode prefixes
  MCP tool names with ``multiverse_``; remove exactly that transport-owned
  prefix for comparison. OpenHands records its own ``security_risk`` and
  ``summary`` annotations in the native tool call before removing annotations
  that are not real tool parameters; ignore those keys only when the trusted
  request proves they were not forwarded to MultiVerse. No semantic argument is
  aliased, reconstructed, or dropped.
  Return ``None`` only when the native trace itself has an invalid shape.
  """
  candidates = []
  native_call_ids = set()
  for turn in turns:
    if not isinstance(turn, dict):
      _log_reconcile_refusal(harness, "native turn is not a mapping")
      return None
    native_calls = turn.get("calls")
    if not isinstance(native_calls, list):
      _log_reconcile_refusal(harness, "native turn calls is not a list")
      return None
    for candidate in native_calls:
      if not isinstance(candidate, dict):
        _log_reconcile_refusal(harness, "native call is not a mapping")
        return None
      call_id = candidate.get("id")
      if not isinstance(call_id, str) or not call_id:
        _log_reconcile_refusal(
            harness, "native call id is missing or not a string"
        )
        return None
      if call_id in native_call_ids:
        _log_reconcile_refusal(
            harness, "duplicate native call id", detail=call_id
        )
        return None
      native_call_ids.add(call_id)
      name = candidate.get("name")
      if (
          harness == "opencode"
          and isinstance(name, str)
          and name.startswith("multiverse_")
      ):
        name = name.split("_", 1)[1]
      candidates.append({"name": name, "args": candidate.get("args")})

  unused = set(range(len(candidates)))
  matches = {}
  for trusted_index, call in enumerate(calls):
    if not isinstance(call, dict):
      _log_reconcile_refusal(harness, "trusted call is not a mapping")
      return None
    request_args = request_args_by_id.get(call.get("id"), call.get("args"))

    def _args_match(candidate_args):
      if candidate_args == request_args:
        return True
      if (
          harness != "openhands"
          or not isinstance(candidate_args, dict)
          or not isinstance(request_args, dict)
      ):
        return False
      normalized = dict(candidate_args)
      for annotation in ("security_risk", "summary"):
        if annotation not in request_args:
          normalized.pop(annotation, None)
      return normalized == request_args

    match = next(
        (
            index
            for index in unused
            if candidates[index]["name"] == call.get("name")
            and _args_match(candidates[index]["args"])
        ),
        None,
    )
    if match is None:
      continue
    unused.remove(match)
    matches[trusted_index] = match
  return matches


def native_turns_cover_trusted_calls(
    turns: list[dict],
    calls: list[dict],
    request_args_by_id: dict,
    *,
    harness: str,
) -> bool:
  """Return whether a native trace contains every trusted MultiVerse call."""
  matches = _match_native_to_trusted_calls(
      turns, calls, request_args_by_id, harness=harness
  )
  return matches is not None and len(matches) == len(calls)


def reconcile_native_turns_with_trusted_calls(
    turns: list[dict],
    calls: list[dict],
    results: list[dict],
    request_args_by_id: dict,
    *,
    harness: str,
) -> list[dict] | None:
  """Keep proven native groups only when every trusted call is represented.

  Native calls that match the trusted MultiVerse log preserve harness-owned
  IDs, narration, and parallel groups, while their result is replaced with
  MultiVerse's trusted response. Harness SDKs may truncate or redact results;
  verifier-visible result data must come from the execution authority.
  A trusted call missing from the native trace proves execution but not its
  position relative to native turns. Refuse reconciliation instead of
  fabricating a trailing position that can change order-sensitive scoring.

  ``None`` selects the complete flat fallback for malformed native traces or
  incomplete trusted call/result pairs.
  """
  matches = _match_native_to_trusted_calls(
      turns, calls, request_args_by_id, harness=harness
  )
  if matches is None:
    return None

  try:
    tuple(HarnessTurn.from_mapping(turn) for turn in turns)
  except ValueError as error:
    _log_reconcile_refusal(
        harness, "native turn failed protocol validation", detail=str(error)
    )
    return None

  # An explicitly empty trusted receipt proves that no native attempt reached
  # MultiVerse. Preserve those attempts as audit activity, never as semantic
  # API calls. This commonly captures local schema-validation failures.
  if not calls:
    return [
        {
            **turn,
            "calls": [],
            "native_activity": [
                *turn.get("native_activity", []),
                *turn["calls"],
            ],
            **(
                {"semantic_call_groups": []}
                if "semantic_call_groups" in turn
                else {}
            ),
        }
        for turn in turns
    ]

  results_by_id = {
      result.get("id"): result for result in results if isinstance(result, dict)
  }
  trusted_response_by_native_index = {}
  for trusted_index, native_index in matches.items():
    call = calls[trusted_index]
    call_id = call.get("id") if isinstance(call, dict) else None
    result = results_by_id.get(call_id)
    if result is None or "response" not in result:
      _log_reconcile_refusal(
          harness,
          "trusted call has no paired result",
          detail=str(call_id),
      )
      return None
    trusted_response_by_native_index[native_index] = result["response"]

  missing_indexes = [
      index for index in range(len(calls)) if index not in matches
  ]
  if missing_indexes:
    missing_names = [
        str(calls[index].get("name"))
        for index in missing_indexes
        if isinstance(calls[index], dict)
    ]
    _log_reconcile_refusal(
        harness,
        f"native trace omitted {len(missing_indexes)} trusted call(s);"
        " refusing to invent their turn order",
        detail="names=" + ",".join(missing_names[:10]),
    )
    return None
  native_call_count = sum(len(turn["calls"]) for turn in turns)
  matched_native_indexes = set(matches.values())
  # Only calls proven against MultiVerse remain scorer-visible semantic calls.
  # A namespaced MCP attempt can fail inside a harness before reaching
  # MultiVerse; it is useful audit evidence, but it is not an executed API
  # call. Keep it as native activity and filter any explicit groups without
  # changing the relative/grouped structure of the calls that did match.
  reconciled_turns = []
  native_index = 0
  for turn in turns:
    semantic_calls = []
    unmatched_calls = []
    for call in turn["calls"]:
      if native_index in matched_native_indexes:
        semantic_calls.append({
            **call,
            "result": trusted_response_by_native_index[native_index],
        })
      else:
        unmatched_calls.append(call)
      native_index += 1

    reconciled_turn = {
        **turn,
        "calls": semantic_calls,
        "native_activity": [
            *turn.get("native_activity", []),
            *unmatched_calls,
        ],
    }
    if "semantic_call_groups" in turn:
      semantic_by_id = {call["id"]: call for call in semantic_calls}
      reconciled_turn["semantic_call_groups"] = [
          [
              semantic_by_id[call["id"]]
              for call in group
              if call["id"] in semantic_by_id
          ]
          for group in turn["semantic_call_groups"]
          if any(call["id"] in semantic_by_id for call in group)
      ]
    reconciled_turns.append(reconciled_turn)

  unmatched_native_count = native_call_count - len(matched_native_indexes)
  if unmatched_native_count:
    print(
        f"{harness}: retained {unmatched_native_count} unmatched native"
        " call(s) as non-scoring audit activity."
    )
  return reconciled_turns


__all__ = [
    "native_turns_cover_trusted_calls",
    "reconcile_native_turns_with_trusted_calls",
]
