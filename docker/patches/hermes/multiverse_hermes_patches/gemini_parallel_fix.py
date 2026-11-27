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

"""Monkey-patches for pinned hermes-agent's native Gemini adapter.

Corrects `agent.gemini_native_adapter.translate_stream_event`, where N
parallel `functionCall` parts to the same tool name (each delivered in its
own SSE event) get merged into a single OpenAI streaming `tool_call` whose
`arguments` field is the concatenation of the individual JSON arg blobs.

Symptom (`agent.message_sanitization` log line):

  Unrepairable tool_call arguments for tool_search — replaced with empty
  object (was: {"query":"a"}{"query":"b"}{"query":"c"}{"query":"d"})

After three retries the run ends with `stop_reason=end_turn` and no text.
The conflicting stream identity is constructed as:

  call_key = json.dumps({"part_index": part_index, "name": name,
                         "thought_signature": thought_signature}, ...)

`part_index` is the index within the CURRENT SSE event's parts array — it
resets to 0 on each event. So parallel calls to the same tool across
multiple events all hash to the same `call_key`, reuse the same
`tool_call_indices` slot, and emit args on the same streaming `index`.
OpenAI's streaming consumer merges deltas on the same index by
concatenation → unrepairable JSON.

The patch uses Gemini's provider-issued function-call ID as the stream
identity when one is present. For a response without that ID, when the incoming
`args_str` neither matches the slot's `last_arguments` nor is a prefix
extension of it, it's a new call to the same tool — mint a fresh slot under a
unique key with a new index. The real "this is an incremental continuation"
cases (prefix-extension / duplicate-event) are preserved.

Hermes 0.15.1 has a second continuity bug in the same adapter. It flattens
Gemini ``thought`` parts into ``reasoning_content`` and ordinary text parts
into ``content`` while retaining signatures only on ``functionCall`` parts.
``_build_gemini_contents`` therefore loses both thought-part signatures, a
``thoughtSignature`` attached to ordinary final text, and the provider's
interleaving of text with function calls. This patch stores exact text parts
plus inert, call-ID-bound function markers in the already-persisted
``reasoning_details`` field. The next request reconstructs each function part
from Hermes's normalized ``tool_calls`` at the marker's original position, so
raw arguments never bypass Hermes's existing persistence/redaction boundary.
``thought: true`` remains provider-private and is never promoted into visible
content. A strict namespaced envelope prevents another provider's details from
being mistaken for Gemini input.

Installed via a `.pth` file that imports this module at Python startup,
so the patch is in place before `hermes acp` constructs `AIAgent`.
Reverse-engineered from agent/gemini_native_adapter.py at git@023149f6.
Upstream tracking: NousResearch/hermes-agent#6841 (PR #7159 proposes a
broader rewrite of the tool-call-corruption surface, not merged).
"""

from __future__ import annotations

import copy
import functools
import hashlib
import inspect
import json
import re
import sys
from typing import Any
from typing import Dict
from typing import List
import uuid

from . import model_policy

_GEMINI_DETAIL_NAMESPACE = "multiverse.google_gemini_"
_GEMINI_PROVIDER_PART_DETAIL_TYPE = "multiverse.google_gemini_part.v3"
_GEMINI_VISIBLE_TEXT_DIGEST_TYPE = (
    "multiverse.google_gemini_visible_text_digest.v1"
)
_GEMINI_COMPACTION_PREFIX_TYPE = "multiverse.google_gemini_compaction_prefix.v1"
# Every detail type this module writes. Inside the namespace no other type is
# valid; details outside it belong to another provider and are left alone.
_GEMINI_DETAIL_TYPES = frozenset({
    _GEMINI_PROVIDER_PART_DETAIL_TYPE,
    _GEMINI_VISIBLE_TEXT_DIGEST_TYPE,
    _GEMINI_COMPACTION_PREFIX_TYPE,
})
# Gemini wire names whose registration declares `supports_sampling=False`.
# Generated from the Model enum into model_policy.json; this module runs in the
# vendored Hermes venv and cannot import multiverse.
_NO_SAMPLING_GOOGLE_MODELS = frozenset(
    model_policy.policy_entries("no_sampling_google_models")
)


def _bare_model_name(model) -> str:
  """The served name Hermes passes to the native adapter.

  Hermes normally hands this adapter a bare name, but a `provider/name`
  reference must resolve to the same policy entry rather than silently keeping
  sampling parameters the model rejects.
  """
  if not isinstance(model, str):
    return ""
  return model.strip().split("/")[-1].lower()


_GEMINI_MALFORMED_FUNCTION_CALL_REASON = "malformed_function_call"
_GEMINI_CANDIDATE_POLICY_REASONS = frozenset({
    "BLOCKLIST",
    "IMAGE_SAFETY",
    "PROHIBITED_CONTENT",
    "RECITATION",
    "SAFETY",
    "SPII",
})
_GEMINI_PROMPT_POLICY_REASONS = frozenset({
    "BLOCKLIST",
    "IMAGE_SAFETY",
    "OTHER",
    "PROHIBITED_CONTENT",
    "SAFETY",
})


_DIAGNOSTIC_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")


class PersistedGeminiSessionInvariantError(ValueError):
  """A persisted Gemini session violated a replay invariant.

  This is deterministic local state corruption, not a provider fault. It is a
  ``ValueError`` so pinned Hermes treats it as non-retryable local validation
  instead of repeating the same request ten times. The message carries only
  bounded, non-secret detail so the divergent pair is identifiable from the
  ACP failure log without re-running the sample.
  """


def _bounded_token(value: object) -> str:
  """Return the value itself only when it is a safe short token."""
  if isinstance(value, str) and _DIAGNOSTIC_TOKEN_RE.fullmatch(value):
    return value
  raw = value if isinstance(value, str) else repr(value)
  digest = hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()
  return f"len={len(raw)},sha256={digest}"


def _text_sha256(value: str) -> str:
  return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()


def _visible_text_projection(entries: List[Dict[str, Any]]) -> str:
  return "".join(
      str(entry["part"]["text"])
      for entry in entries
      if entry["kind"] == "text" and entry["part"].get("thought") is not True
  ).strip()


def _persisted_visible_text_digest(details: object) -> str | None:
  if not isinstance(details, list):
    return None
  found = []
  for detail in details:
    if not isinstance(detail, dict) or detail.get("type") != (
        _GEMINI_VISIBLE_TEXT_DIGEST_TYPE
    ):
      continue
    if set(detail) != {"type", "sha256"}:
      raise PersistedGeminiSessionInvariantError(
          "persisted Gemini visible-text digest has extra fields"
      )
    digest = detail.get("sha256")
    if (
        not isinstance(digest, str)
        or len(digest) != 64
        or any(char not in "0123456789abcdef" for char in digest)
    ):
      raise PersistedGeminiSessionInvariantError(
          "persisted Gemini visible-text digest is malformed"
      )
    found.append(digest)
  if len(found) > 1:
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini visible-text digest is duplicated"
    )
  return found[0] if found else None


def _with_visible_text_digest(
    details: List[Dict[str, Any]], entries: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
  # Validate any existing metadata before replacing it, which makes the
  # persistence wrapper idempotent without silently accepting malformed data.
  _persisted_visible_text_digest(details)
  retained = [
      detail
      for detail in details
      if not isinstance(detail, dict)
      or detail.get("type") != _GEMINI_VISIBLE_TEXT_DIGEST_TYPE
  ]
  retained.append({
      "type": _GEMINI_VISIBLE_TEXT_DIGEST_TYPE,
      "sha256": _text_sha256(_visible_text_projection(entries)),
  })
  return retained


def _first_divergence(left: str, right: str) -> int:
  for index, (left_char, right_char) in enumerate(zip(left, right)):
    if left_char != right_char:
      return index
  return min(len(left), len(right))


def _candidate_finish_reason(raw_reason: object, *, has_tools: bool) -> str:
  """Map only the finite Gemini terminal enum used by the pinned adapter."""
  reason = raw_reason.strip().upper() if isinstance(raw_reason, str) else ""
  if reason in _GEMINI_CANDIDATE_POLICY_REASONS:
    return "content_filter"
  if reason == "STOP":
    return "tool_calls" if has_tools else "stop"
  if reason == "MAX_TOKENS":
    return "length"
  if reason == "MALFORMED_FUNCTION_CALL":
    return _GEMINI_MALFORMED_FUNCTION_CALL_REASON
  return "other"


def _prompt_finish_reason(response: object) -> str | None:
  """Return policy/unknown for an explicit prompt block, else no terminal."""
  if not isinstance(response, dict):
    return "other"
  feedback = response.get("promptFeedback")
  if not isinstance(feedback, dict):
    return None
  reason = feedback.get("blockReason")
  normalized = reason.strip().upper() if isinstance(reason, str) else ""
  if not normalized or normalized == "BLOCK_REASON_UNSPECIFIED":
    return None
  if normalized in _GEMINI_PROMPT_POLICY_REASONS:
    return "content_filter"
  return "other"


def _validate_provider_part(part: object) -> str:
  """Validate one inert text/thought or function-call provider part."""
  if not isinstance(part, dict):
    raise RuntimeError("Gemini provider part is not an object")
  is_text = isinstance(part.get("text"), str)
  function_call = part.get("functionCall")
  is_function_call = isinstance(function_call, dict)
  if is_text == is_function_call:
    raise RuntimeError(
        "Gemini provider part must contain exactly one supported payload"
    )
  signature = part.get("thoughtSignature")
  if signature is not None and (
      not isinstance(signature, str) or not signature
  ):
    raise RuntimeError("Gemini thoughtSignature is not a nonempty string")
  if is_text:
    unexpected = set(part).difference({"text", "thought", "thoughtSignature"})
    if unexpected:
      raise RuntimeError(
          f"Gemini text part has unsupported fields: {sorted(unexpected)}"
      )
    thought = part.get("thought")
    if thought is not None and not isinstance(thought, bool):
      raise RuntimeError("Gemini thought marker is not a boolean")
    forbidden = {"functionResponse", "inlineData", "fileData"}
    if forbidden.intersection(part):
      raise RuntimeError("Gemini text part contains active data")
    part_kind = "text"
  else:
    assert isinstance(function_call, dict)
    unexpected = set(part).difference({"functionCall", "thoughtSignature"})
    if unexpected:
      raise RuntimeError(
          "Gemini functionCall part has unsupported fields:"
          f" {sorted(unexpected)}"
      )
    unexpected_call_fields = set(function_call).difference(
        {"name", "args", "id"}
    )
    if unexpected_call_fields:
      raise RuntimeError(
          "Gemini functionCall has unsupported fields:"
          f" {sorted(unexpected_call_fields)}"
      )
    name = function_call.get("name")
    if not isinstance(name, str) or not name:
      raise RuntimeError("Gemini functionCall has no nonempty name")
    args = function_call.get("args")
    if args is not None and not isinstance(args, dict):
      raise RuntimeError("Gemini functionCall args are not an object")
    call_id = function_call.get("id")
    if call_id is not None and (not isinstance(call_id, str) or not call_id):
      raise RuntimeError("Gemini functionCall id is not a nonempty string")
    forbidden = {"thought", "functionResponse", "inlineData", "fileData"}
    if forbidden.intersection(part):
      raise RuntimeError("Gemini functionCall part contains conflicting data")
    part_kind = "function_call"
  try:
    json.dumps(part, ensure_ascii=False)
  except (TypeError, ValueError) as error:
    raise RuntimeError(
        "Gemini provider part is not JSON-serializable"
    ) from error
  return part_kind


def _provider_part_detail_from_part(
    part: object, *, tool_call_id: str | None = None
) -> Dict[str, Any]:
  """Return one inert ordering envelope.

  Exact text/thought parts are safe to retain. Function-call arguments are
  deliberately *not* copied into ``reasoning_details``: the envelope stores
  only an inert marker bound to Hermes's normalized call ID, name, and opaque
  signature. Replay reconstructs the call from persisted ``tool_calls`` at the
  marker's position, preserving the existing argument evidence/redaction
  boundary. Streaming snapshots reuse the call ID and coalesce at first
  position without ever duplicating their raw arguments here.
  """
  part_kind = _validate_provider_part(part)
  if part_kind == "function_call":
    if not isinstance(tool_call_id, str) or not tool_call_id:
      raise RuntimeError("Gemini functionCall detail has no normalized call ID")
    assert isinstance(part, dict)
    function_call = part["functionCall"]
    marker = {
        "tool_call_id": tool_call_id,
        "name": function_call["name"],
    }
    signature = part.get("thoughtSignature")
    if signature is not None:
      marker["thought_signature"] = signature
    provider_call_id = function_call.get("id")
    if provider_call_id is not None:
      marker["provider_call_id"] = provider_call_id
    return {
        "type": _GEMINI_PROVIDER_PART_DETAIL_TYPE,
        "function_call": marker,
    }
  if tool_call_id is not None:
    raise RuntimeError("Gemini text detail unexpectedly has a tool call ID")
  return {
      "type": _GEMINI_PROVIDER_PART_DETAIL_TYPE,
      "part": copy.deepcopy(part),
  }


def _provider_entries_from_details(details: object) -> List[Dict[str, Any]]:
  """Extract the validated provider parts of one message, in provider order.

  A text entry carries the exact text or thought part. A function entry is an
  inert marker, never a raw provider call. Together they describe every part
  of the provider response. The result is empty for a message without Gemini
  provider parts. A detail in this module's namespace whose type the module
  does not write is rejected; details of other providers are skipped.
  """
  if details is None:
    return []
  if not isinstance(details, list):
    raise RuntimeError("Gemini reasoning_details is not a list")
  entries: List[Dict[str, Any]] = []
  function_call_positions: Dict[str, int] = {}
  for detail in details:
    if not isinstance(detail, dict):
      continue
    detail_type = detail.get("type")
    if detail_type != _GEMINI_PROVIDER_PART_DETAIL_TYPE:
      if (
          isinstance(detail_type, str)
          and detail_type.startswith(_GEMINI_DETAIL_NAMESPACE)
          and detail_type not in _GEMINI_DETAIL_TYPES
      ):
        raise RuntimeError("persisted Gemini detail has an unsupported type")
      continue
    if "function_call" in detail:
      if set(detail) != {"type", "function_call"}:
        raise RuntimeError("persisted Gemini function marker has extra fields")
      marker = detail.get("function_call")
      if not isinstance(marker, dict):
        raise RuntimeError("persisted Gemini function marker is not an object")
      allowed_marker_fields = {
          "tool_call_id",
          "name",
          "thought_signature",
          "provider_call_id",
      }
      if set(marker).difference(allowed_marker_fields):
        raise RuntimeError("persisted Gemini function marker has extra data")
      tool_call_id = marker.get("tool_call_id")
      name = marker.get("name")
      signature = marker.get("thought_signature")
      provider_call_id = marker.get("provider_call_id")
      if not isinstance(tool_call_id, str) or not tool_call_id:
        raise RuntimeError("persisted Gemini function marker has no call ID")
      if not isinstance(name, str) or not name:
        raise RuntimeError("persisted Gemini function marker has no name")
      if signature is not None and (
          not isinstance(signature, str) or not signature
      ):
        raise RuntimeError(
            "persisted Gemini function marker has an invalid signature"
        )
      if provider_call_id is not None and (
          not isinstance(provider_call_id, str) or not provider_call_id
      ):
        raise RuntimeError(
            "persisted Gemini function marker has an invalid provider call ID"
        )
      entry = {
          "kind": "function_call",
          "tool_call_id": tool_call_id,
          "name": name,
          "thought_signature": signature,
          "provider_call_id": provider_call_id,
      }
      if tool_call_id in function_call_positions:
        # Streaming can repeat or extend one call snapshot. Keep the final
        # inert marker at the position where that logical call first arrived.
        position = function_call_positions[tool_call_id]
        entries[position] = entry
        continue
      function_call_positions[tool_call_id] = len(entries)
      entries.append(entry)
      continue
    expected_fields = {"type", "part"}
    if set(detail) != expected_fields:
      raise RuntimeError("persisted Gemini text detail has extra fields")
    part = detail.get("part")
    part_kind = _validate_provider_part(part)
    if part_kind != "text":
      raise RuntimeError("persisted Gemini text detail is not a text part")
    entries.append({"kind": "text", "part": copy.deepcopy(part)})
  return entries


def _details_for_persisted_tool_calls(
    details: object, tool_calls: object
) -> object:
  """Remove provider markers for calls Hermes intentionally discarded.

  Hermes deduplicates identical calls before building the assistant message.
  The provider-part details originate on the pre-deduplication response, so
  they must be projected onto the call IDs that are actually persisted and
  executed. Text/thought parts and retained markers remain byte-for-byte
  unchanged. Any non-subset or order mismatch still fails closed.
  """
  if not isinstance(details, list) or not any(
      isinstance(detail, dict)
      and detail.get("type") == _GEMINI_PROVIDER_PART_DETAIL_TYPE
      for detail in details
  ):
    # The assistant-message builder is shared by every provider. Do not parse
    # or constrain another provider's private reasoning representation.
    return details
  entries = _provider_entries_from_details(details)
  if not isinstance(tool_calls, list):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini tool_calls is not a list"
    )
  retained_ids = [
      str(call.get("id") or call.get("call_id") or "")
      for call in tool_calls
      if isinstance(call, dict)
  ]
  if len(retained_ids) != len(tool_calls) or any(
      not item for item in retained_ids
  ):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini tool_calls contain an invalid call ID"
    )
  marker_ids = [
      entry["tool_call_id"]
      for entry in entries
      if entry["kind"] == "function_call"
  ]
  if marker_ids == retained_ids:
    return _with_visible_text_digest(details, entries)
  retained_set = set(retained_ids)
  if len(retained_set) != len(retained_ids):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini tool call IDs are not unique"
    )
  if not retained_set.issubset(marker_ids):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini call IDs are absent from provider markers"
    )

  assert isinstance(details, list)
  filtered = []
  for detail in details:
    marker = detail.get("function_call") if isinstance(detail, dict) else None
    if (
        isinstance(marker, dict)
        and detail.get("type") == _GEMINI_PROVIDER_PART_DETAIL_TYPE
        and marker.get("tool_call_id") not in retained_set
    ):
      continue
    filtered.append(detail)
  filtered_entries = _provider_entries_from_details(filtered)
  filtered_marker_ids = [
      entry["tool_call_id"]
      for entry in filtered_entries
      if entry["kind"] == "function_call"
  ]
  if not filtered_entries or filtered_marker_ids != retained_ids:
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini provider marker order does not match retained calls"
    )
  return _with_visible_text_digest(filtered, filtered_entries)


def _compaction_prefixes(details: object) -> List[str]:
  """Read only prefixes recorded by the native compressor's merge hook."""
  if not isinstance(details, list):
    return []
  matches = [
      detail
      for detail in details
      if isinstance(detail, dict)
      and detail.get("type") == _GEMINI_COMPACTION_PREFIX_TYPE
  ]
  if not matches:
    return []
  if len(matches) != 1 or set(matches[0]) != {"type", "prefixes"}:
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini compaction prefix metadata is malformed"
    )
  prefixes = matches[0]["prefixes"]
  if (
      not isinstance(prefixes, list)
      or not prefixes
      or any(not isinstance(prefix, str) or not prefix for prefix in prefixes)
  ):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini compaction prefixes must be nonempty strings"
    )
  return prefixes


def _resolve_compaction_prefixes(content, prefixes):
  """Return the recorded summary text that Hermes actually retained.

  SessionDB sanitizes and strips scalar content on reload, but leaves list
  content alone. Accept only an exact recorded prefix or that same native
  cleanup, never an arbitrary content diff. Replay the matching text rather
  than restoring anything Hermes removed. Original provider parts are not
  involved in this normalization.
  """
  if not prefixes:
    return [], content
  if isinstance(content, str):
    combined = "".join(prefixes)
    if content.startswith(combined):
      return prefixes, content[len(combined) :]
    if content == combined.strip():
      return [content], ""
    from agent.memory_manager import sanitize_context

    # Sanitize the whole unsigned span so fencing can cross two summaries.
    cleaned = sanitize_context(combined)
    if cleaned != combined:
      if content.startswith(cleaned):
        return [cleaned], content[len(cleaned) :]
      if content == cleaned.strip():
        return [content], ""
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini compaction prefix does not match message content"
    )
  for prefix in prefixes:
    if (
        isinstance(content, list)
        and content
        and content[0] == {"type": "text", "text": prefix}
    ):
      content = content[1:]
    else:
      raise PersistedGeminiSessionInvariantError(
          "persisted Gemini compaction prefix does not match message content"
      )
  return prefixes, content


def restore_compaction_prefix_after_reload(message, raw_content) -> None:
  """Align summary metadata with Hermes's actual whole-message cleanup.

  Called by SessionDB after it restores and sanitizes a message. A removed
  memory block can start in the summary and end in provider-visible text,
  so sanitizing the summary alone cannot recover its surviving boundary.
  Track that boundary through Hermes's own removal patterns instead. Only
  our private summary metadata changes; native content and provider parts
  remain untouched.
  """
  if message.get("role") != "assistant" or not isinstance(raw_content, str):
    return
  details = message.get("reasoning_details")
  prefixes = _compaction_prefixes(details)
  if not prefixes:
    return
  if not _provider_entries_from_details(details):
    raise PersistedGeminiSessionInvariantError(
        "persisted Gemini compaction prefix lacks provider parts"
    )
  prefixes, _ = _resolve_compaction_prefixes(raw_content, prefixes)
  boundary = len("".join(prefixes))

  from agent import memory_manager

  cleaned = raw_content
  for pattern in (
      memory_manager._INTERNAL_CONTEXT_RE,
      memory_manager._INTERNAL_NOTE_RE,
      memory_manager._FENCE_TAG_RE,
  ):
    removed_before_boundary = sum(
        max(0, min(match.end(), boundary) - match.start())
        for match in pattern.finditer(cleaned)
    )
    cleaned = pattern.sub("", cleaned)
    boundary -= removed_before_boundary
  boundary -= len(cleaned) - len(cleaned.lstrip())
  cleaned = cleaned.strip()
  boundary = max(0, min(boundary, len(cleaned)))
  # Guard the pinned sanitizer contract against drift. Do not infer a prefix
  # by comparing arbitrary strings or rewrite Hermes's retained content.
  if cleaned != message.get("content"):
    raise PersistedGeminiSessionInvariantError(
        "Hermes restored content does not match native context cleanup"
    )
  retained_prefix = cleaned[:boundary]
  replacement = [
      detail
      for detail in details
      if not isinstance(detail, dict)
      or detail.get("type") != _GEMINI_COMPACTION_PREFIX_TYPE
  ]
  if retained_prefix:
    replacement.append({
        "type": _GEMINI_COMPACTION_PREFIX_TYPE,
        "prefixes": [retained_prefix],
    })
  message["reasoning_details"] = replacement


def annotate_compaction_prefix(message, prefix) -> None:
  """Record a native summary merge without changing Hermes's conversation.

  Called immediately after the stock compressor prepends ``prefix`` to the
  first retained message. Gemini assistant replay uses original provider
  parts, so retain this framework-added text separately in the existing
  persisted metadata field. All models using that replay path are covered.
  No roles, content, tool calls, signatures, or compression bounds change.
  """
  if message.get("role") != "assistant":
    return
  details = message.get("reasoning_details")
  if not isinstance(details, list) or not any(
      isinstance(detail, dict)
      and detail.get("type") == _GEMINI_PROVIDER_PART_DETAIL_TYPE
      for detail in details
  ):
    return
  if not isinstance(prefix, str) or not prefix:
    raise PersistedGeminiSessionInvariantError(
        "Gemini compaction prefix must be a nonempty string"
    )
  # An older summary may already have been cleaned by a session reload.
  # Resolve it separately: the new prepend has not gone through that cleanup.
  _, tail = _resolve_compaction_prefixes(message.get("content"), [prefix])
  old_prefixes, _ = _resolve_compaction_prefixes(
      tail, _compaction_prefixes(details)
  )
  prefixes = [prefix, *old_prefixes]
  # The native compressor makes a shallow message copy. Never mutate its
  # shared details list or the provider-owned entries in the original input.
  message["reasoning_details"] = [
      detail
      for detail in details
      if not isinstance(detail, dict)
      or detail.get("type") != _GEMINI_COMPACTION_PREFIX_TYPE
  ] + [{"type": _GEMINI_COMPACTION_PREFIX_TYPE, "prefixes": prefixes}]


def _patched_build_gemini_contents(messages):
  """Pinned builder with exact ordered Gemini provider-part replay added."""
  from agent import gemini_native_adapter as _gna

  system_text_parts: List[str] = []
  contents: List[Dict[str, Any]] = []
  tool_name_by_call_id: Dict[str, str] = {}
  # Populated below as assistant turns with function markers are replayed, and
  # consulted when a later tool/function-role message answers that same call --
  # neither upstream _translate_tool_call_to_gemini nor
  # _translate_tool_result_to_gemini ever sets/reads an "id" field
  # themselves (verified against the pinned adapter source), so a
  # provider-issued call ID captured on the way in has nowhere to survive
  # to the outgoing request without this.
  provider_call_id_by_call_id: Dict[str, str] = {}

  for msg in messages:
    if not isinstance(msg, dict):
      continue
    role = str(msg.get("role") or "user")

    if role == "system":
      system_text_parts.append(_gna._coerce_content_to_text(msg.get("content")))
      continue

    if role in {"tool", "function"}:
      result_part = _gna._translate_tool_result_to_gemini(
          msg, tool_name_by_call_id=tool_name_by_call_id
      )
      # Gemini's function-calling contract requires a functionResponse to
      # carry the same provider-issued id as its functionCall. Upstream
      # never sets this field, so restore it from the id captured when the
      # matching call was replayed above, if this call had one.
      result_tool_call_id = str(msg.get("tool_call_id") or "")
      provider_call_id = provider_call_id_by_call_id.get(result_tool_call_id)
      if provider_call_id:
        result_part["functionResponse"]["id"] = provider_call_id
      contents.append({
          "role": "user",
          "parts": [result_part],
      })
      continue

    gemini_role = "model" if role == "assistant" else "user"
    parts: List[Dict[str, Any]] = []

    # Provider parts completely describe the message's text and function
    # calls, so a message that has them is replayed from them alone.
    has_provider_parts = False
    replay_entries: List[Dict[str, Any]] = []
    if role == "assistant":
      replay_entries = _provider_entries_from_details(
          msg.get("reasoning_details")
      )
      has_provider_parts = bool(replay_entries)
      prefixes = _compaction_prefixes(msg.get("reasoning_details"))
      if prefixes and not has_provider_parts:
        raise PersistedGeminiSessionInvariantError(
            "persisted Gemini compaction prefix lacks provider parts"
        )
      prefixes, original_content = _resolve_compaction_prefixes(
          msg.get("content"), prefixes
      )
      # Same assistant message and summary position as native Hermes, but
      # never merge unsigned framework text into a signed provider part.
      parts.extend({"text": prefix} for prefix in prefixes)
      if has_provider_parts:
        # Reconcile both flattened text projections, visible and thought,
        # before trusting the provider-owned sequence for replay.
        visible_text = "".join(
            str(entry["part"]["text"])
            for entry in replay_entries
            if entry["kind"] == "text"
            and entry["part"].get("thought") is not True
        )
        thought_text = "".join(
            str(entry["part"]["text"])
            for entry in replay_entries
            if entry["kind"] == "text" and entry["part"].get("thought") is True
        )
        flattened_visible_text = _gna._coerce_content_to_text(original_content)
        # Hermes strips outer whitespace and redacts secret-like text in
        # assistant content after preserving reasoning_details. A record with
        # a persist-time digest binds the raw signed projection to it; a
        # record without one uses the strict visible-content comparison.
        projected_visible_text = visible_text.strip()
        expected_digest = _persisted_visible_text_digest(
            msg.get("reasoning_details")
        )
        projected_digest = _text_sha256(projected_visible_text)
        if expected_digest is not None:
          if projected_digest != expected_digest:
            raise PersistedGeminiSessionInvariantError(
                "persisted Gemini text details do not match raw projection:"
                f" projected_len={len(projected_visible_text)}"
                f" projected_sha256={projected_digest}"
                f" expected_sha256={expected_digest}"
            )
        elif projected_visible_text != flattened_visible_text:
          persisted_digest = _text_sha256(flattened_visible_text)
          raise PersistedGeminiSessionInvariantError(
              "persisted Gemini text details do not match visible content:"
              f" projected_len={len(projected_visible_text)}"
              f" projected_sha256={projected_digest}"
              f" persisted_len={len(flattened_visible_text)}"
              f" persisted_sha256={persisted_digest}"
              " first_divergence="
              f"{_first_divergence(projected_visible_text, flattened_visible_text)}"
          )
        persisted_reasoning = msg.get("reasoning_content")
        flattened_reasoning = (
            persisted_reasoning if isinstance(persisted_reasoning, str) else ""
        )
        if thought_text != flattened_reasoning:
          raise RuntimeError(
              "persisted Gemini parts do not match reasoning content"
          )
      else:
        # A message without Gemini provider parts has only flattened text.
        # No signature can be recovered, but the real text is still replayed.
        reasoning_content = msg.get("reasoning_content")
        if isinstance(reasoning_content, str) and reasoning_content:
          parts.append({"thought": True, "text": reasoning_content})

    if not has_provider_parts:
      content_parts = _gna._extract_multimodal_parts(msg.get("content"))
      parts.extend(content_parts)

    tool_calls = msg.get("tool_calls") or []
    normalized_call_ids: List[str] = []
    normalized_call_parts: List[Dict[str, Any]] = []
    if isinstance(tool_calls, list):
      for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
          if has_provider_parts:
            raise RuntimeError("normalized Gemini tool call is not an object")
          continue
        tool_call_id = str(
            tool_call.get("id") or tool_call.get("call_id") or ""
        )
        tool_name = str(((tool_call.get("function") or {}).get("name") or ""))
        if tool_call_id and tool_name:
          tool_name_by_call_id[tool_call_id] = tool_name
        normalized_part = _gna._translate_tool_call_to_gemini(tool_call)
        normalized_call_ids.append(tool_call_id)
        normalized_call_parts.append(normalized_part)
        if not has_provider_parts:
          parts.append(normalized_part)
    elif has_provider_parts:
      raise RuntimeError("normalized Gemini tool_calls is not a list")

    if has_provider_parts:
      marker_call_ids = [
          entry["tool_call_id"]
          for entry in replay_entries
          if entry["kind"] == "function_call"
      ]
      if marker_call_ids != normalized_call_ids:
        raise PersistedGeminiSessionInvariantError(
            "persisted Gemini parts do not match normalized tool call IDs:"
            f" marker_count={len(marker_call_ids)}"
            f" normalized_count={len(normalized_call_ids)}"
        )
      if len(set(normalized_call_ids)) != len(normalized_call_ids):
        raise RuntimeError("normalized Gemini tool call IDs are not unique")
      normalized_parts_by_id = dict(
          zip(normalized_call_ids, normalized_call_parts)
      )
      ordered_parts: List[Dict[str, Any]] = []
      for entry in replay_entries:
        if entry["kind"] == "text":
          ordered_parts.append(entry["part"])
          continue
        normalized_part = normalized_parts_by_id[entry["tool_call_id"]]
        normalized_call = normalized_part["functionCall"]
        if entry["name"] != normalized_call["name"]:
          raise PersistedGeminiSessionInvariantError(
              "persisted Gemini function marker does not match normalized"
              " name:"
              f" call_id={_bounded_token(entry['tool_call_id'])}"
              f" marker_name={_bounded_token(entry['name'])}"
              f" normalized_name={_bounded_token(normalized_call['name'])}"
          )
        if entry.get("thought_signature") != normalized_part.get(
            "thoughtSignature"
        ):
          raise RuntimeError(
              "persisted Gemini function marker does not match normalized"
              " signature"
          )
        # Arguments come only from the normalized persisted tool call. The
        # inert marker controls placement, never argument content. Upstream
        # never sets an "id" on this dict, so restore the provider-issued
        # one here -- required for the matching functionResponse below and
        # for Gemini's own request-shape contract on the replayed call.
        provider_call_id = entry.get("provider_call_id")
        if provider_call_id is not None:
          normalized_call["id"] = provider_call_id
          provider_call_id_by_call_id[entry["tool_call_id"]] = provider_call_id
        ordered_parts.append(normalized_part)
      parts.extend(ordered_parts)

    if parts:
      contents.append({"role": gemini_role, "parts": parts})

  system_instruction = None
  joined_system = "\n".join(part for part in system_text_parts if part).strip()
  if joined_system:
    system_instruction = {"parts": [{"text": joined_system}]}
  return contents, system_instruction


def _patched_translate_stream_event(event, model, tool_call_indices):
  """Drop-in replacement for `agent.gemini_native_adapter.translate_stream_event`.

  Identical to upstream except for the slot-allocation block — see the
  module docstring for the upstream defect and the inline comments for the
  correction.
  """
  from types import SimpleNamespace

  from agent.gemini_native_adapter import _GeminiStreamChunk
  from agent.gemini_native_adapter import _make_stream_chunk
  from agent.gemini_native_adapter import _tool_call_extra_from_part

  candidates = event.get("candidates") or []
  if not candidates:
    prompt_finish = _prompt_finish_reason(event)
    if prompt_finish is not None:
      return [_make_stream_chunk(model=model, finish_reason=prompt_finish)]
    return []
  cand = candidates[0] if isinstance(candidates[0], dict) else {}
  parts = (
      ((cand.get("content") or {}).get("parts") or [])
      if isinstance(cand, dict)
      else []
  )
  chunks: List[_GeminiStreamChunk] = []

  for part_index, part in enumerate(parts):
    if not isinstance(part, dict):
      raise RuntimeError("Gemini stream contained a non-object provider part")
    if part.get("thought") is True and isinstance(part.get("text"), str):
      chunk = _make_stream_chunk(model=model, reasoning=part["text"])
      # Hermes's streaming aggregator already persists ``reasoning_details``;
      # attach the exact native part there rather than flattening its signature
      # into text.  Empty-text thought parts still get a metadata-only chunk.
      detail = _provider_part_detail_from_part(part)
      chunk.choices[0].delta.reasoning_details = [detail]
      chunks.append(chunk)
      continue
    if isinstance(part.get("text"), str):
      detail = _provider_part_detail_from_part(part)
      chunk = _make_stream_chunk(model=model, content=part["text"])
      chunk.choices[0].delta.reasoning_details = [detail]
      chunks.append(chunk)
      continue
    fc = part.get("functionCall")
    if isinstance(fc, dict) and fc.get("name"):
      name = str(fc["name"])
      try:
        args_str = json.dumps(
            fc.get("args") or {}, ensure_ascii=False, sort_keys=True
        )
      except (TypeError, ValueError):
        args_str = "{}"
      thought_signature = (
          part.get("thoughtSignature")
          if isinstance(part.get("thoughtSignature"), str)
          else ""
      )
      provider_call_id = fc.get("id")
      has_provider_call_id = isinstance(provider_call_id, str) and bool(
          provider_call_id
      )
      effective_thought_signature = thought_signature
      if has_provider_call_id:
        call_key = json.dumps(
            {"provider_call_id": provider_call_id}, sort_keys=True
        )
      else:
        call_key = json.dumps(
            {
                "part_index": part_index,
                "name": name,
                "thought_signature": thought_signature,
            },
            sort_keys=True,
        )
      slot = tool_call_indices.get(call_key)

      # ── PATCH ────────────────────────────────────────────────────────
      # Detect "new parallel call to the same tool" vs "incremental
      # continuation of an existing call." If the new args neither match
      # the slot's last_arguments nor extend them as a prefix, treat as
      # a distinct call and mint a fresh slot under a unique key with a
      # new index. Without this, parallel calls to the same tool name
      # all reuse the same slot/index and the OpenAI-streaming consumer
      # concatenates their args into `{"q":"a"}{"q":"b"}...` (the
      # "Unrepairable tool_call arguments" shape from
      # agent.message_sanitization.
      #
      # A provider-issued call ID resolves the otherwise ambiguous
      # identical-name/identical-arguments case. A response without an ID
      # keeps upstream's heuristic exactly.
      if slot is not None and has_provider_call_id:
        last_arguments = str(slot.get("last_arguments") or "")
        if slot.get("provider_name") != name:
          raise RuntimeError(
              "Gemini provider call ID changed tool name within one stream"
          )
        stored_thought_signature = str(
            slot.get("provider_thought_signature") or ""
        )
        if (
            stored_thought_signature
            and thought_signature
            and stored_thought_signature != thought_signature
        ):
          raise RuntimeError(
              "Gemini provider call ID changed thought signature within one"
              " stream"
          )
        effective_thought_signature = (
            thought_signature or stored_thought_signature
        )
        if (
            last_arguments
            and args_str != last_arguments
            and not args_str.startswith(last_arguments)
        ):
          raise RuntimeError(
              "Gemini provider call ID changed arguments incompatibly within"
              " one stream"
          )
        slot["provider_thought_signature"] = effective_thought_signature
      elif slot is not None:
        _last = str(slot.get("last_arguments") or "")
        if _last and args_str != _last and not args_str.startswith(_last):
          slot = None
          _suffix = 1
          while f"{call_key}#{_suffix}" in tool_call_indices:
            _suffix += 1
          call_key = f"{call_key}#{_suffix}"
      # ── END PATCH ────────────────────────────────────────────────────

      if slot is None:
        # Use max+1 (not len) so a freshly minted slot under a #N suffix
        # never collides with an existing slot's index.
        next_index = (
            max((s["index"] for s in tool_call_indices.values()), default=-1)
            + 1
        )
        slot = {
            "index": next_index,
            "id": f"call_{uuid.uuid4().hex[:12]}",
            "last_arguments": "",
        }
        if has_provider_call_id:
          slot["provider_name"] = name
          slot["provider_thought_signature"] = thought_signature
        tool_call_indices[call_key] = slot
      effective_part = part
      if (
          effective_thought_signature != thought_signature
          and part.get("thoughtSignature") is None
      ):
        effective_part = dict(part)
        effective_part["thoughtSignature"] = effective_thought_signature
      emitted_arguments = args_str
      last_arguments = str(slot.get("last_arguments") or "")
      if last_arguments:
        if args_str == last_arguments:
          emitted_arguments = ""
        elif args_str.startswith(last_arguments):
          emitted_arguments = args_str[len(last_arguments) :]
      slot["last_arguments"] = args_str
      chunk = _make_stream_chunk(
          model=model,
          tool_call_delta={
              "index": slot["index"],
              "id": slot["id"],
              "name": name,
              "arguments": emitted_arguments,
              "extra_content": _tool_call_extra_from_part(effective_part),
          },
      )
      detail = _provider_part_detail_from_part(
          effective_part, tool_call_id=slot["id"]
      )
      chunk.choices[0].delta.reasoning_details = [detail]
      chunks.append(chunk)
      continue
    _provider_part_detail_from_part(part)

  finish_reason_raw = str(cand.get("finishReason") or "")
  if finish_reason_raw:
    mapped = _candidate_finish_reason(
        finish_reason_raw, has_tools=bool(tool_call_indices)
    )
    finish_chunk = _make_stream_chunk(model=model, finish_reason=mapped)
    usage_meta = event.get("usageMetadata") or {}
    if usage_meta:
      finish_chunk.usage = SimpleNamespace(
          prompt_tokens=int(usage_meta.get("promptTokenCount") or 0),
          completion_tokens=int(usage_meta.get("candidatesTokenCount") or 0),
          total_tokens=int(usage_meta.get("totalTokenCount") or 0),
          prompt_tokens_details=SimpleNamespace(
              cached_tokens=int(usage_meta.get("cachedContentTokenCount") or 0),
          ),
      )
    chunks.append(finish_chunk)
  return chunks


def _patched_translate_gemini_response(original, response, model):
  """Preserve policy terminals and exact parts in non-streaming responses."""
  translated = original(response, model)
  candidates = response.get("candidates") or []
  candidate = (
      candidates[0] if candidates and isinstance(candidates[0], dict) else {}
  )
  content = candidate.get("content") if isinstance(candidate, dict) else {}
  parts = content.get("parts") if isinstance(content, dict) else []
  try:
    normalized_tool_calls = translated.choices[0].message.tool_calls or []
  except (AttributeError, IndexError, TypeError) as error:
    if parts:
      raise RuntimeError(
          "pinned Hermes Gemini response shape changed before part persistence"
      ) from error
    raise RuntimeError(
        "pinned Hermes Gemini response lost its normalized choice"
    ) from error
  if not candidates:
    translated.choices[0].finish_reason = (
        _prompt_finish_reason(response) or "other"
    )
  else:
    translated.choices[0].finish_reason = _candidate_finish_reason(
        candidate.get("finishReason"), has_tools=bool(normalized_tool_calls)
    )
  details = []
  normalized_call_index = 0
  for part in parts or []:
    tool_call_id = None
    if isinstance(part, dict) and isinstance(part.get("functionCall"), dict):
      if normalized_call_index >= len(normalized_tool_calls):
        raise RuntimeError(
            "Gemini provider parts exceed normalized tool call count"
        )
      tool_call_id = getattr(
          normalized_tool_calls[normalized_call_index], "id", None
      )
      normalized_call_index += 1
    details.append(
        _provider_part_detail_from_part(part, tool_call_id=tool_call_id)
    )
  if normalized_call_index != len(normalized_tool_calls):
    raise RuntimeError("Gemini normalized tool calls exceed provider parts")
  if details:
    try:
      translated.choices[0].message.reasoning_details = details
    except (AttributeError, IndexError, TypeError) as error:
      raise RuntimeError(
          "pinned Hermes Gemini response shape changed before replay"
          " persistence"
      ) from error
  return translated


def _require_pinned_adapter_shape(module) -> None:
  """Fail closed if the pinned Hermes functions this patch replaces drift."""
  checks = {
      "_build_gemini_contents": (
          "parts.extend(content_parts)",
          "parts.append(_translate_tool_call_to_gemini(tool_call))",
          "return contents, system_instruction",
      ),
      "translate_gemini_response": (
          'part.get("thought") is True',
          "reasoning_details=None",
          "return SimpleNamespace(",
      ),
      "translate_stream_event": (
          'part.get("thought") is True',
          'part.get("thoughtSignature")',
          "tool_call_indices.get(call_key)",
      ),
  }
  expected_parameters = {
      "_build_gemini_contents": ("messages",),
      "translate_gemini_response": ("resp", "model"),
      "translate_stream_event": ("event", "model", "tool_call_indices"),
  }
  for name, markers in checks.items():
    function = getattr(module, name, None)
    if function is None:
      raise RuntimeError(f"pinned Hermes Gemini adapter lost {name}")
    parameters = tuple(inspect.signature(function).parameters)
    if parameters != expected_parameters[name]:
      raise RuntimeError(
          f"pinned Hermes Gemini adapter changed {name} parameters:"
          f" {parameters}"
      )
    try:
      source = inspect.getsource(function)
    except (OSError, TypeError) as error:
      raise RuntimeError(
          f"cannot verify pinned Hermes Gemini adapter source for {name}"
      ) from error
    missing = [marker for marker in markers if marker not in source]
    if missing:
      raise RuntimeError(
          f"pinned Hermes Gemini adapter drifted in {name}; missing {missing}"
      )


def install() -> None:
  """Install parallel-call and exact reasoning-replay patches. Idempotent."""
  try:
    import agent.gemini_native_adapter as _gna
  except ImportError:
    return
  if getattr(_gna, "_multiverse_parallel_fix_installed", False):
    return
  _require_pinned_adapter_shape(_gna)
  import agent.chat_completion_helpers as _chat_helpers

  original_build_assistant_message = _chat_helpers.build_assistant_message
  parameters = tuple(
      inspect.signature(original_build_assistant_message).parameters
  )
  if parameters != ("agent", "assistant_message", "finish_reason"):
    raise RuntimeError(
        "pinned Hermes assistant-message builder changed parameters:"
        f" {parameters}"
    )
  source = inspect.getsource(original_build_assistant_message)
  for marker in (
      'msg["reasoning_details"] = preserved',
      'msg["tool_calls"] = tool_calls',
  ):
    if marker not in source:
      raise RuntimeError(
          f"pinned Hermes assistant-message builder drifted; missing {marker}"
      )

  @functools.wraps(original_build_assistant_message)
  def _build_assistant_message(agent, assistant_message, finish_reason):
    message = original_build_assistant_message(
        agent, assistant_message, finish_reason
    )
    if "reasoning_details" in message:
      message["reasoning_details"] = _details_for_persisted_tool_calls(
          message["reasoning_details"], message.get("tool_calls") or []
      )
    return message

  original_translate_response = _gna.translate_gemini_response
  original_create = _gna.GeminiNativeClient._create_chat_completion

  @functools.wraps(original_create)
  def _create_chat_completion(self, **kwargs):
    # Both action calls and auxiliary compression use this native adapter.
    # These Flash versions do not support configurable sampling. Omit the
    # fields without changing the selected thinking policy or older models.
    # Membership comes from the enum (`supports_sampling=False` on the
    # registration) via the generated policy, so a new no-sampling Flash
    # release is covered by its registration and never by an edit here.
    if _bare_model_name(kwargs.get("model")) in _NO_SAMPLING_GOOGLE_MODELS:
      for name in ("temperature", "top_p", "top_k"):
        kwargs.pop(name, None)
    return original_create(self, **kwargs)

  @functools.wraps(original_translate_response)
  def _translate_response(response, model):
    return _patched_translate_gemini_response(
        original_translate_response, response, model
    )

  _gna._build_gemini_contents = _patched_build_gemini_contents
  _gna.translate_gemini_response = _translate_response
  _gna.translate_stream_event = _patched_translate_stream_event
  _gna.GeminiNativeClient._create_chat_completion = _create_chat_completion
  _gna._multiverse_parallel_fix_installed = True
  _gna._multiverse_gemini_reasoning_replay_installed = True
  _chat_helpers.build_assistant_message = _build_assistant_message
  print(
      "[hermes-patch] gemini native request/response translation replaced"
      " (parallel-call merge + exact ordered provider-part replay)",
      file=sys.stderr,
      flush=True,
  )


install()
