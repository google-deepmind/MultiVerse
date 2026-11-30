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

"""Lossless Gemini response-part replay for pinned OpenHands/LiteLLM.

LiteLLM flattens a Gemini response before OpenHands persists it.  That
loses the positions of function calls and signed ordinary/empty text parts;
``thought_signatures`` retains only an unassociated list of signatures.  A
later request can therefore replay different provider history.

For the exact reviewed Gemini model IDs, this module captures the provider's
part order before flattening.  The durable sidecar contains text records and
inert function-call markers (normalized call ID, name, and signature) only.
Function arguments remain exclusively in OpenHands' normal ``tool_calls`` and
are reconstructed from that canonical record at request time.
"""

from __future__ import annotations

import copy
from functools import wraps
import json
import threading
from typing import Any
from typing import Mapping
from typing import Sequence
import uuid

from multiverse.exceptions import HarnessInternalError

_SIDECAR_SCHEMA = "multiverse.openhands.gemini_parts.v1"
_SIDECAR_FIELD = "multiverse_gemini_parts"
_WIRE_MARKER_PREFIX = "__multiverse_gemini_part_v1__"

_PATCH_LOCK = threading.Lock()
_CAPTURE_MODELS: set[str] = set()
_PATCH_INSTALLED = False


def _fail(error_kind: str) -> HarnessInternalError:
  return HarnessInternalError(harness="openhands", error_kind=error_kind)


def _selected_gemini_info(model: str | None, model_info=None):
  """The loaded registry entry for ``model`` when it is a Google thinking
  model, else None. Read at run time, so an uncommitted config counts."""
  # Import lazily so this module remains importable in reduced test
  # environments without OpenHands or LiteLLM.
  from multiverse.providers.litellm_gemini_contract import uses_gemini_thinking_contract
  from multiverse.utils.model_utils import _effective_adapter_info

  if not model:
    return None
  info = _effective_adapter_info(model.strip(), model_info)
  return info if uses_gemini_thinking_contract(info) else None


def _is_reviewed_gemini_reasoning_model(model: str | None) -> bool:
  # A model installed for this process (possibly from a selected record the
  # registry lookup cannot see) or any loaded Google thinking model.
  return _capture_enabled(model) or _selected_gemini_info(model) is not None


def _model_aliases(model: str) -> set[str]:
  normalized = model.strip().lower()
  aliases = {normalized}
  if "/" in normalized:
    aliases.add(normalized.rsplit("/", 1)[1])
  bare = normalized.rsplit("/", 1)[-1]
  aliases.add(f"models/{bare}")
  return aliases


def _capture_enabled(model: object) -> bool:
  if not isinstance(model, str):
    return False
  return bool(_model_aliases(model) & _CAPTURE_MODELS)


def _is_google_ai_studio_transform(
    args: tuple[object, ...], kwargs: Mapping[str, object]
) -> bool:
  litellm_params = kwargs.get("litellm_params")
  if litellm_params is None and len(args) > 7:
    litellm_params = args[7]
  return isinstance(litellm_params, Mapping) and (
      litellm_params.get("custom_llm_provider") == "gemini"
  )


def _as_mapping(value: object, *, error_kind: str) -> dict[str, Any]:
  if isinstance(value, Mapping):
    return dict(value)
  model_dump = getattr(value, "model_dump", None)
  if callable(model_dump):
    dumped = model_dump()
    if isinstance(dumped, Mapping):
      return dict(dumped)
  raise _fail(error_kind)


def _as_sequence(value: object, *, error_kind: str) -> list[Any]:
  if isinstance(value, Sequence) and not isinstance(
      value, (str, bytes, bytearray)
  ):
    return list(value)
  raise _fail(error_kind)


def _plain_tool_call(tool_call: object) -> dict[str, Any]:
  call = _as_mapping(
      tool_call, error_kind="gemini_reasoning_tool_call_contract_drift"
  )
  function = _as_mapping(
      call.get("function"),
      error_kind="gemini_reasoning_tool_call_contract_drift",
  )
  call_id = call.get("id")
  name = function.get("name")
  arguments = function.get("arguments")
  if (
      not isinstance(call_id, str)
      or not call_id
      or not isinstance(name, str)
      or not name
      or not isinstance(arguments, (str, Mapping))
  ):
    raise _fail("gemini_reasoning_tool_call_contract_drift")
  return {
      "id": call_id,
      "type": "function",
      "function": {"name": name, "arguments": arguments},
  }


def _json_arguments(arguments: object) -> dict[str, Any]:
  try:
    value = json.loads(arguments) if isinstance(arguments, str) else arguments
  except (TypeError, ValueError) as error:
    raise _fail("gemini_reasoning_tool_arguments_invalid") from error
  if not isinstance(value, Mapping):
    raise _fail("gemini_reasoning_tool_arguments_invalid")
  return dict(value)


def _gemini_function_part(tool_call: object, *, model: str) -> dict[str, Any]:
  try:
    from litellm.litellm_core_utils.prompt_templates.factory import convert_to_gemini_tool_call_invoke
    from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

    provider_model = model.rsplit("/", 1)[-1]
    parts = convert_to_gemini_tool_call_invoke(
        {"role": "assistant", "tool_calls": [_plain_tool_call(tool_call)]},
        model=provider_model,
        forward_function_call_id=VertexGeminiConfig._forward_gemini_function_call_id(
            provider_model
        ),
    )
  except HarnessInternalError:
    raise
  except Exception as error:
    raise _fail("gemini_reasoning_tool_conversion_drift") from error
  if len(parts) != 1:
    raise _fail("gemini_reasoning_tool_conversion_drift")
  part = _as_mapping(
      parts[0], error_kind="gemini_reasoning_tool_conversion_drift"
  )
  function_call = part.get("function_call")
  if not isinstance(function_call, Mapping):
    raise _fail("gemini_reasoning_tool_conversion_drift")
  return part


def _normalized_message(response: object) -> object:
  try:
    choices = response["choices"]  # type: ignore[index]
    return choices[0]["message"]
  except (IndexError, KeyError, TypeError) as error:
    raise _fail("gemini_reasoning_response_contract_drift") from error


def _message_member(message: object, name: str) -> object:
  if isinstance(message, Mapping):
    return message.get(name)
  return getattr(message, name, None)


def _validate_signature(signature: object) -> str | None:
  if signature is None:
    return None
  if (
      not isinstance(signature, str)
      or not signature
      or signature.startswith(_WIRE_MARKER_PREFIX)
  ):
    raise _fail("gemini_reasoning_signature_contract_drift")
  return signature


def _capture_part_envelope(
    *, raw_payload: object, response: object, model: str
) -> dict[str, Any] | None:
  payload = _as_mapping(
      raw_payload, error_kind="gemini_reasoning_response_contract_drift"
  )
  candidates = payload.get("candidates")
  if not isinstance(candidates, list) or not candidates:
    return None
  candidate = _as_mapping(
      candidates[0], error_kind="gemini_reasoning_response_contract_drift"
  )
  content = candidate.get("content")
  if content is None:
    return None
  content_dict = _as_mapping(
      content, error_kind="gemini_reasoning_response_contract_drift"
  )
  raw_parts = _as_sequence(
      content_dict.get("parts"),
      error_kind="gemini_reasoning_response_contract_drift",
  )
  if not raw_parts:
    return None

  message = _normalized_message(response)
  normalized_tool_calls = _message_member(message, "tool_calls") or []
  normalized_tool_calls = _as_sequence(
      normalized_tool_calls,
      error_kind="gemini_reasoning_tool_call_contract_drift",
  )
  normalized_call_index = 0
  records: list[dict[str, Any]] = []
  visible_parts: list[str] = []
  thought_parts: list[str] = []
  raw_signatures: list[str] = []

  for raw_part_value in raw_parts:
    raw_part = _as_mapping(
        raw_part_value,
        error_kind="gemini_reasoning_provider_part_contract_drift",
    )
    if "text" in raw_part:
      if not set(raw_part).issubset({"text", "thought", "thoughtSignature"}):
        raise _fail("gemini_reasoning_provider_part_contract_drift")
      text = raw_part.get("text")
      thought = raw_part.get("thought") if "thought" in raw_part else None
      if not isinstance(text, str) or thought not in (None, False, True):
        raise _fail("gemini_reasoning_provider_part_contract_drift")
      signature = _validate_signature(raw_part.get("thoughtSignature"))
      records.append({
          "kind": "text",
          "text": text,
          "thought": thought,
          "signature": signature,
      })
      if thought is True:
        thought_parts.append(text)
      else:
        visible_parts.append(text)
      if signature is not None:
        raw_signatures.append(signature)
      continue

    if "functionCall" not in raw_part or not set(raw_part).issubset(
        {"functionCall", "thoughtSignature"}
    ):
      raise _fail("gemini_reasoning_provider_part_contract_drift")
    raw_function = _as_mapping(
        raw_part.get("functionCall"),
        error_kind="gemini_reasoning_provider_part_contract_drift",
    )
    if not set(raw_function).issubset({"name", "args", "id"}):
      raise _fail("gemini_reasoning_provider_part_contract_drift")
    raw_name = raw_function.get("name")
    raw_args = raw_function.get("args")
    raw_id = raw_function.get("id") if "id" in raw_function else None
    if (
        not isinstance(raw_name, str)
        or not raw_name
        or not isinstance(raw_args, Mapping)
        or (raw_id is not None and (not isinstance(raw_id, str) or not raw_id))
    ):
      raise _fail("gemini_reasoning_provider_part_contract_drift")
    if normalized_call_index >= len(normalized_tool_calls):
      raise _fail("gemini_reasoning_tool_call_alignment_drift")
    normalized_call = normalized_tool_calls[normalized_call_index]
    normalized_call_index += 1
    plain_call = _plain_tool_call(normalized_call)
    normalized_args = _json_arguments(plain_call["function"]["arguments"])
    signature = _validate_signature(raw_part.get("thoughtSignature"))
    provider_fields = _message_member(
        normalized_call, "provider_specific_fields"
    )
    normalized_signature = None
    if provider_fields is not None:
      normalized_signature = _as_mapping(
          provider_fields,
          error_kind="gemini_reasoning_tool_call_contract_drift",
      ).get("thought_signature")
    if (
        plain_call["function"]["name"] != raw_name
        or normalized_args != dict(raw_args)
        or normalized_signature != signature
    ):
      raise _fail("gemini_reasoning_tool_call_projection_mismatch")
    canonical_part = _gemini_function_part(normalized_call, model=model)
    canonical_function = _as_mapping(
        canonical_part.get("function_call"),
        error_kind="gemini_reasoning_tool_conversion_drift",
    )
    if raw_id is not None and canonical_function.get("id") != raw_id:
      raise _fail("gemini_reasoning_tool_call_projection_mismatch")
    records.append({
        "kind": "function",
        "tool_call_id": plain_call["id"],
        "name": raw_name,
        "signature": signature,
        "provider_call_id": raw_id,
    })
    if signature is not None:
      raw_signatures.append(signature)

  if normalized_call_index != len(normalized_tool_calls):
    raise _fail("gemini_reasoning_tool_call_alignment_drift")
  visible = "".join(visible_parts)
  reasoning = "".join(thought_parts)
  normalized_content = _message_member(message, "content")
  normalized_reasoning = _message_member(message, "reasoning_content")
  if (normalized_content is not None and normalized_content != visible) or (
      normalized_content is None and visible
  ):
    raise _fail("gemini_reasoning_content_projection_mismatch")
  if (
      normalized_reasoning is not None and normalized_reasoning != reasoning
  ) or (normalized_reasoning is None and reasoning):
    raise _fail("gemini_reasoning_projection_mismatch")
  provider_fields = _message_member(message, "provider_specific_fields")
  if provider_fields is not None:
    fields = _as_mapping(
        provider_fields,
        error_kind="gemini_reasoning_response_contract_drift",
    )
    signatures = fields.get("thought_signatures")
    if signatures is not None and signatures != raw_signatures:
      raise _fail("gemini_reasoning_signature_projection_mismatch")

  return {
      "schema": _SIDECAR_SCHEMA,
      "envelope_id": uuid.uuid4().hex,
      "parts": records,
  }


def _attach_capture(
    *, raw_payload: object, response: object, model: str
) -> object:
  envelope = _capture_part_envelope(
      raw_payload=raw_payload, response=response, model=model
  )
  if envelope is None:
    return response
  message = _normalized_message(response)
  fields_value = _message_member(message, "provider_specific_fields")
  fields = (
      {}
      if fields_value is None
      else _as_mapping(
          fields_value,
          error_kind="gemini_reasoning_response_contract_drift",
      )
  )
  if _SIDECAR_FIELD in fields:
    raise _fail("gemini_reasoning_sidecar_collision")
  fields[_SIDECAR_FIELD] = envelope
  try:
    message["provider_specific_fields"] = fields  # type: ignore[index]
  except (TypeError, KeyError) as error:
    raise _fail("gemini_reasoning_response_contract_drift") from error
  return response


def _parse_envelope(value: object) -> dict[str, Any]:
  if isinstance(value, str):
    try:
      value = json.loads(value)
    except (TypeError, ValueError) as error:
      raise _fail("gemini_reasoning_sidecar_invalid") from error
  envelope = _as_mapping(value, error_kind="gemini_reasoning_sidecar_invalid")
  if set(envelope) != {"schema", "envelope_id", "parts"}:
    raise _fail("gemini_reasoning_sidecar_invalid")
  envelope_id = envelope.get("envelope_id")
  if (
      envelope.get("schema") != _SIDECAR_SCHEMA
      or not isinstance(envelope_id, str)
      or len(envelope_id) != 32
      or any(character not in "0123456789abcdef" for character in envelope_id)
  ):
    raise _fail("gemini_reasoning_sidecar_invalid")
  parts = _as_sequence(
      envelope.get("parts"), error_kind="gemini_reasoning_sidecar_invalid"
  )
  if not parts:
    raise _fail("gemini_reasoning_sidecar_invalid")
  parsed_parts: list[dict[str, Any]] = []
  seen_call_ids: set[str] = set()
  for part_value in parts:
    part = _as_mapping(
        part_value, error_kind="gemini_reasoning_sidecar_invalid"
    )
    kind = part.get("kind")
    if kind == "text":
      if set(part) != {"kind", "text", "thought", "signature"}:
        raise _fail("gemini_reasoning_sidecar_invalid")
      if not isinstance(part.get("text"), str) or part.get("thought") not in (
          None,
          False,
          True,
      ):
        raise _fail("gemini_reasoning_sidecar_invalid")
      _validate_signature(part.get("signature"))
    elif kind == "function":
      if set(part) != {
          "kind",
          "tool_call_id",
          "name",
          "signature",
          "provider_call_id",
      }:
        raise _fail("gemini_reasoning_sidecar_invalid")
      call_id = part.get("tool_call_id")
      name = part.get("name")
      provider_call_id = part.get("provider_call_id")
      if (
          not isinstance(call_id, str)
          or not call_id
          or call_id in seen_call_ids
          or not isinstance(name, str)
          or not name
          or (
              provider_call_id is not None
              and (
                  not isinstance(provider_call_id, str) or not provider_call_id
              )
          )
      ):
        raise _fail("gemini_reasoning_sidecar_invalid")
      seen_call_ids.add(call_id)
      _validate_signature(part.get("signature"))
    else:
      raise _fail("gemini_reasoning_sidecar_invalid")
    parsed_parts.append(part)
  return {
      "schema": _SIDECAR_SCHEMA,
      "envelope_id": envelope_id,
      "parts": parsed_parts,
  }


def _canonical_envelope_json(envelope: object) -> str:
  return json.dumps(
      _parse_envelope(envelope),
      ensure_ascii=False,
      separators=(",", ":"),
      sort_keys=True,
  )


def persist_gemini_reasoning_sidecar(
    result: object, raw_response: object, *, model: str | None
) -> object:
  """Move a captured provider envelope into an inert OpenHands block."""
  if not _is_reviewed_gemini_reasoning_model(model):
    return result
  message = _normalized_message(raw_response)
  provider_fields = _message_member(message, "provider_specific_fields")
  if provider_fields is None:
    return result
  fields = _as_mapping(
      provider_fields,
      error_kind="gemini_reasoning_response_contract_drift",
  )
  envelope_value = fields.get(_SIDECAR_FIELD)
  if envelope_value is None:
    return result
  encoded = _canonical_envelope_json(envelope_value)
  envelope = _parse_envelope(encoded)

  result_message = getattr(result, "message", None)
  if result_message is None:
    raise _fail("gemini_reasoning_response_contract_drift")
  tool_calls = list(getattr(result_message, "tool_calls", None) or [])
  markers = [
      part for part in envelope["parts"] if part.get("kind") == "function"
  ]
  if len(tool_calls) != len(markers):
    raise _fail("gemini_reasoning_tool_call_alignment_drift")
  for marker, tool_call in zip(markers, tool_calls):
    call = _as_mapping(
        tool_call, error_kind="gemini_reasoning_tool_call_contract_drift"
    )
    if (
        call.get("id") != marker["tool_call_id"]
        or call.get("name") != marker["name"]
    ):
      raise _fail("gemini_reasoning_tool_call_projection_mismatch")

  try:
    from openhands.sdk.llm.message import RedactedThinkingBlock

    new_message = result_message.model_copy(
        update={"thinking_blocks": [RedactedThinkingBlock(data=encoded)]}
    )
    return result.model_copy(update={"message": new_message})
  except HarnessInternalError:
    raise
  except Exception as error:
    raise _fail("gemini_reasoning_persistence_contract_drift") from error


def _sidecar_from_source(source: object) -> tuple[str, dict[str, Any]] | None:
  blocks = list(getattr(source, "thinking_blocks", None) or [])
  sidecars: list[tuple[str, dict[str, Any]]] = []
  for block_value in blocks:
    block = _as_mapping(
        block_value, error_kind="gemini_reasoning_block_contract_drift"
    )
    if block.get("type") != "redacted_thinking":
      continue
    data = block.get("data")
    if not isinstance(data, str):
      raise _fail("gemini_reasoning_block_contract_drift")
    try:
      decoded = json.loads(data)
    except (TypeError, ValueError):
      continue
    if (
        isinstance(decoded, Mapping)
        and decoded.get("schema") == _SIDECAR_SCHEMA
    ):
      sidecars.append((data, _parse_envelope(decoded)))
  if not sidecars:
    return None
  if len(sidecars) != 1 or len(blocks) != 1:
    raise _fail("gemini_reasoning_sidecar_multiplicity_drift")
  return sidecars[0]


def _formatted_text(content: object) -> str:
  if content is None:
    return ""
  if isinstance(content, str):
    return content
  items = _as_sequence(
      content, error_kind="gemini_reasoning_serializer_contract_drift"
  )
  pieces: list[str] = []
  for item_value in items:
    item = _as_mapping(
        item_value, error_kind="gemini_reasoning_serializer_contract_drift"
    )
    if item.get("type") != "text" or not isinstance(item.get("text"), str):
      raise _fail("gemini_reasoning_serializer_contract_drift")
    pieces.append(item["text"])
  return "".join(pieces)


def _wire_marker(envelope_id: str, index: int) -> str:
  return f"{_WIRE_MARKER_PREFIX}{envelope_id}_{index}"


def normalize_gemini_reasoning_chat_messages(
    source_messages: Sequence[object],
    formatted_messages: Sequence[Mapping[str, Any]],
    *,
    model: str | None,
) -> list[dict[str, Any]]:
  """Expand durable Gemini sidecars into exact ordered request parts."""
  formatted = copy.deepcopy(list(formatted_messages))
  if not _is_reviewed_gemini_reasoning_model(model):
    return formatted
  if len(source_messages) != len(formatted):
    raise _fail("gemini_reasoning_message_alignment_drift")
  assert model is not None

  for source, target in zip(source_messages, formatted):
    if not isinstance(target, dict):
      raise _fail("gemini_reasoning_chat_shape_drift")
    sidecar = _sidecar_from_source(source)
    if sidecar is None:
      if getattr(source, "role", None) == "assistant" and (
          getattr(source, "reasoning_content", None)
          or getattr(source, "thinking_blocks", None)
      ):
        raise _fail("gemini_reasoning_sidecar_missing")
      continue
    encoded_sidecar, envelope = sidecar
    if (
        getattr(source, "role", None) != "assistant"
        or target.get("role") != "assistant"
    ):
      raise _fail("gemini_reasoning_role_alignment_drift")
    if target.get("thinking_blocks") != [{
        "type": "redacted_thinking",
        "data": encoded_sidecar,
    }]:
      raise _fail("gemini_reasoning_serializer_contract_drift")

    records = envelope["parts"]
    expected_visible = "".join(
        part["text"]
        for part in records
        if part["kind"] == "text" and part["thought"] is not True
    )
    expected_reasoning = "".join(
        part["text"]
        for part in records
        if part["kind"] == "text" and part["thought"] is True
    )
    if _formatted_text(target.get("content")) != expected_visible:
      raise _fail("gemini_reasoning_content_projection_mismatch")
    source_reasoning = getattr(source, "reasoning_content", None)
    if (source_reasoning or "") != expected_reasoning:
      raise _fail("gemini_reasoning_projection_mismatch")
    formatted_reasoning = target.get("reasoning_content")
    if (
        formatted_reasoning is not None
        and formatted_reasoning != expected_reasoning
    ):
      raise _fail("gemini_reasoning_serializer_contract_drift")

    target_tool_calls = list(target.get("tool_calls") or [])
    markers = [part for part in records if part["kind"] == "function"]
    if len(target_tool_calls) != len(markers):
      raise _fail("gemini_reasoning_tool_call_alignment_drift")
    tool_calls_by_id: dict[str, object] = {}
    target_call_ids: list[str] = []
    for tool_call in target_tool_calls:
      plain = _plain_tool_call(tool_call)
      if plain["id"] in tool_calls_by_id:
        raise _fail("gemini_reasoning_tool_call_alignment_drift")
      tool_calls_by_id[plain["id"]] = tool_call
      target_call_ids.append(plain["id"])
    marker_call_ids = [marker["tool_call_id"] for marker in markers]
    if target_call_ids != marker_call_ids:
      raise _fail("gemini_reasoning_tool_call_alignment_drift")

    synthetic_blocks: list[dict[str, str]] = [{
        "type": "redacted_thinking",
        "data": encoded_sidecar,
    }]
    seen_calls: list[str] = []
    for index, record in enumerate(records):
      if record["kind"] == "text":
        payload: dict[str, Any] = {"text": record["text"]}
        if record["thought"] is not None:
          payload["thought"] = record["thought"]
      else:
        call = tool_calls_by_id[record["tool_call_id"]]
        plain = _plain_tool_call(call)
        if plain["function"]["name"] != record["name"]:
          raise _fail("gemini_reasoning_tool_call_projection_mismatch")
        canonical_part = _gemini_function_part(call, model=model)
        function_call = _as_mapping(
            canonical_part.get("function_call"),
            error_kind="gemini_reasoning_tool_conversion_drift",
        )
        payload = {"function_call": function_call}
        seen_calls.append(record["tool_call_id"])
      synthetic_blocks.append({
          "type": "thinking",
          "thinking": json.dumps(
              payload,
              ensure_ascii=False,
              separators=(",", ":"),
              sort_keys=True,
          ),
          "signature": _wire_marker(envelope["envelope_id"], index),
      })
    if seen_calls != [marker["tool_call_id"] for marker in markers]:
      raise _fail("gemini_reasoning_tool_call_alignment_drift")

    target.pop("content", None)
    target.pop("reasoning_content", None)
    target["thinking_blocks"] = synthetic_blocks

  return formatted


def _sidecars_in_wire_messages(
    messages: Sequence[object],
) -> dict[str, tuple[dict[str, Any], dict[str, Any]]]:
  markers: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
  envelope_ids: set[str] = set()
  for message_value in messages:
    message = _as_mapping(
        message_value, error_kind="gemini_reasoning_chat_shape_drift"
    )
    blocks = _as_sequence(
        message.get("thinking_blocks") or [],
        error_kind="gemini_reasoning_block_contract_drift",
    )
    parsed_blocks = [
        _as_mapping(
            block_value,
            error_kind="gemini_reasoning_block_contract_drift",
        )
        for block_value in blocks
    ]
    sidecar_blocks: list[tuple[int, dict[str, Any]]] = []
    prefixed_marker_indexes: list[int] = []
    for block_index, block in enumerate(parsed_blocks):
      signature = block.get("signature")
      if isinstance(signature, str) and signature.startswith(
          _WIRE_MARKER_PREFIX
      ):
        prefixed_marker_indexes.append(block_index)
      if block.get("type") != "redacted_thinking":
        continue
      data = block.get("data")
      if not isinstance(data, str):
        continue
      try:
        decoded = json.loads(data)
      except (TypeError, ValueError):
        continue
      if (
          isinstance(decoded, Mapping)
          and decoded.get("schema") == _SIDECAR_SCHEMA
      ):
        sidecar_blocks.append((block_index, _parse_envelope(decoded)))

    if not sidecar_blocks:
      if prefixed_marker_indexes:
        raise _fail("gemini_reasoning_wire_marker_mismatch")
      continue
    if len(sidecar_blocks) != 1:
      raise _fail("gemini_reasoning_sidecar_collision")
    sidecar_index, envelope = sidecar_blocks[0]
    if sidecar_index != 0 or len(parsed_blocks) != 1 + len(envelope["parts"]):
      raise _fail("gemini_reasoning_wire_marker_mismatch")

    envelope_id = envelope["envelope_id"]
    if envelope_id in envelope_ids:
      raise _fail("gemini_reasoning_sidecar_collision")
    envelope_ids.add(envelope_id)
    expected_marker_sequence = [
        _wire_marker(envelope_id, index)
        for index in range(len(envelope["parts"]))
    ]
    actual_marker_sequence: list[str] = []
    synthetic_payloads: list[dict[str, Any]] = []
    for expected_marker, synthetic in zip(
        expected_marker_sequence, parsed_blocks[1:]
    ):
      signature = synthetic.get("signature")
      thinking = synthetic.get("thinking")
      if (
          synthetic.get("type") != "thinking"
          or signature != expected_marker
          or not isinstance(thinking, str)
      ):
        raise _fail("gemini_reasoning_wire_marker_mismatch")
      actual_marker_sequence.append(signature)
      try:
        payload = json.loads(thinking)
      except (TypeError, ValueError) as error:
        raise _fail("gemini_reasoning_wire_marker_mismatch") from error
      if not isinstance(payload, Mapping):
        raise _fail("gemini_reasoning_wire_marker_mismatch")
      synthetic_payloads.append(dict(payload))
    if actual_marker_sequence != expected_marker_sequence:
      raise _fail("gemini_reasoning_wire_marker_mismatch")

    for index, (record, payload) in enumerate(
        zip(envelope["parts"], synthetic_payloads)
    ):
      marker = expected_marker_sequence[index]
      if marker in markers:
        raise _fail("gemini_reasoning_sidecar_collision")
      markers[marker] = (record, payload)
  return markers


def _wire_marker_envelope_and_index(marker: str) -> tuple[str, int]:
  envelope_id, _, index_str = marker[len(_WIRE_MARKER_PREFIX) :].rpartition("_")
  return envelope_id, int(index_str)


def _first_function_markers_by_envelope(
    markers: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
) -> set[str]:
  """Return each envelope's earliest function-call marker.

  Google's Gemini 3 contract requires a thought_signature only on the
  *first* functionCall part in a step; later parallel calls in that same
  step legitimately carry none. "First" is scoped per envelope (one
  envelope == one captured API response/step), not globally.
  """
  first_by_envelope: dict[str, tuple[str, int]] = {}
  for marker, (record, _payload) in markers.items():
    if record["kind"] != "function":
      continue
    envelope_id, index = _wire_marker_envelope_and_index(marker)
    current = first_by_envelope.get(envelope_id)
    if current is None or index < current[1]:
      first_by_envelope[envelope_id] = (marker, index)
  return {marker for marker, _index in first_by_envelope.values()}


def _signatures_for_calls_after_text(
    markers: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
) -> dict[str, str]:
  """Give unsigned calls that follow visible text their step's signature.

  Gemini sometimes returns visible text between a step's signed first call
  and its unsigned later calls, then rejects that exact replay with "Function
  call is missing a thought_signature". It accepts the same parts when the
  later calls carry the first call's signature. Thought parts between calls
  are accepted as they are, so only visible text triggers the copy.
  """
  steps: dict[str, list[tuple[int, str, dict[str, Any]]]] = {}
  for marker, (record, _payload) in markers.items():
    envelope_id, index = _wire_marker_envelope_and_index(marker)
    steps.setdefault(envelope_id, []).append((index, marker, record))
  copies: dict[str, str] = {}
  for parts in steps.values():
    first_call = None
    after_text = False
    for _index, marker, record in sorted(parts, key=lambda part: part[0]):
      if first_call is None:
        if record["kind"] == "function":
          first_call = record
      elif record["kind"] == "text":
        after_text = after_text or record["thought"] is not True
      elif (
          after_text
          and record["signature"] is None
          and first_call["signature"] is not None
      ):
        copies[marker] = first_call["signature"]
  return copies


def _restore_wire_signatures(
    contents: object,
    markers: Mapping[str, tuple[dict[str, Any], dict[str, Any]]],
) -> object:
  observed: list[str] = []
  first_function_markers = _first_function_markers_by_envelope(markers)
  calls_after_text = _signatures_for_calls_after_text(markers)
  for content_value in _as_sequence(
      contents, error_kind="gemini_reasoning_wire_contract_drift"
  ):
    content = _as_mapping(
        content_value, error_kind="gemini_reasoning_wire_contract_drift"
    )
    parts = _as_sequence(
        content.get("parts"), error_kind="gemini_reasoning_wire_contract_drift"
    )
    for part_value in parts:
      if not isinstance(part_value, dict):
        raise _fail("gemini_reasoning_wire_contract_drift")
      marker = part_value.get("thoughtSignature")
      if not isinstance(marker, str) or not marker.startswith(
          _WIRE_MARKER_PREFIX
      ):
        continue
      if marker not in markers or marker in observed:
        raise _fail("gemini_reasoning_wire_marker_mismatch")
      observed.append(marker)
      record, expected_payload = markers[marker]
      actual_payload = dict(part_value)
      actual_payload.pop("thoughtSignature", None)
      if actual_payload != expected_payload:
        raise _fail("gemini_reasoning_wire_contract_drift")
      if record["kind"] == "text":
        expected_keys = {"text", "thoughtSignature"}
        if record["thought"] is not None:
          expected_keys.add("thought")
        if set(part_value) != expected_keys:
          raise _fail("gemini_reasoning_wire_contract_drift")
        if part_value.get("text") != record["text"] or (
            record["thought"] is not None
            and part_value.get("thought") is not record["thought"]
        ):
          raise _fail("gemini_reasoning_wire_contract_drift")
      else:
        if set(part_value) != {"function_call", "thoughtSignature"}:
          raise _fail("gemini_reasoning_wire_contract_drift")
        function_call = _as_mapping(
            part_value.get("function_call"),
            error_kind="gemini_reasoning_wire_contract_drift",
        )
        if function_call.get("name") != record["name"]:
          raise _fail("gemini_reasoning_tool_call_projection_mismatch")
        provider_call_id = record["provider_call_id"]
        if provider_call_id is None:
          function_call.pop("id", None)
        elif function_call.get("id") != provider_call_id:
          raise _fail("gemini_reasoning_tool_call_projection_mismatch")
        part_value["function_call"] = function_call
      signature = record["signature"] or calls_after_text.get(marker)
      if signature is None:
        if record["kind"] == "function" and marker in first_function_markers:
          # Gemini's own contract requires a signature on the first
          # functionCall part of a step -- replaying one without it is a
          # guaranteed hard 400 (INVALID_ARGUMENT: "Function call is
          # missing a thought_signature"), not graceful degradation like a
          # missing signature on a plain-text turn. Fail the sample now,
          # the same way every other captured-part contract violation in
          # this module does, instead of shipping a request already known
          # to be rejected. Later parallel calls in the same step
          # legitimately have no signature and keep the silent strip below.
          raise _fail("gemini_reasoning_function_signature_missing")
        part_value.pop("thoughtSignature", None)
      else:
        part_value["thoughtSignature"] = signature
  if observed != list(markers):
    raise _fail("gemini_reasoning_wire_marker_mismatch")
  return contents


def install_gemini_reasoning_part_replay(
    model: str | None, model_info=None
) -> None:
  """Install the exact-model response capture and request replay hooks."""
  info = _selected_gemini_info(model, model_info)
  if info is None:
    return
  assert model is not None
  from multiverse.providers.litellm_gemini_contract import install_litellm_gemini_contract

  install_litellm_gemini_contract(model, info)
  global _PATCH_INSTALLED
  with _PATCH_LOCK:
    _CAPTURE_MODELS.update(_model_aliases(model))
    if _PATCH_INSTALLED:
      return
    try:
      from importlib.metadata import version

      if (
          version("litellm") != "1.100.4"
          or version("openhands-sdk") != "1.40.1"
      ):
        raise _fail("gemini_reasoning_patch_version_drift")
      from litellm.llms.gemini.chat import transformation
      from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig
    except HarnessInternalError:
      raise
    except Exception as error:
      raise _fail("gemini_reasoning_patch_contract_drift") from error

    if (
        transformation.GoogleAIStudioGeminiConfig.transform_response
        is not VertexGeminiConfig.transform_response
    ):
      raise _fail("gemini_reasoning_patch_contract_drift")
    original_transform = VertexGeminiConfig.transform_response
    original_convert = transformation._gemini_convert_messages_with_history

    @wraps(original_transform)
    def transform_response(self, *args, **kwargs):
      call_model = kwargs.get("model")
      if call_model is None and args:
        call_model = args[0]
      response = original_transform(self, *args, **kwargs)
      if not _capture_enabled(call_model) or not _is_google_ai_studio_transform(
          args, kwargs
      ):
        return response
      raw_response = kwargs.get("raw_response")
      if raw_response is None and len(args) > 1:
        raw_response = args[1]
      try:
        raw_payload = raw_response.json()
      except Exception as error:
        raise _fail("gemini_reasoning_response_contract_drift") from error
      return _attach_capture(
          raw_payload=raw_payload,
          response=response,
          model=str(call_model),
      )

    @wraps(original_convert)
    def convert_messages(
        messages,
        model=None,
        litellm_params=None,
        custom_llm_provider=None,
    ):
      markers = _sidecars_in_wire_messages(messages)
      contents = original_convert(
          messages=messages,
          model=model,
          litellm_params=litellm_params,
          custom_llm_provider=custom_llm_provider,
      )
      return _restore_wire_signatures(contents, markers)

    VertexGeminiConfig.transform_response = transform_response
    transformation._gemini_convert_messages_with_history = convert_messages
    _PATCH_INSTALLED = True


__all__ = [
    "install_gemini_reasoning_part_replay",
    "normalize_gemini_reasoning_chat_messages",
    "persist_gemini_reasoning_sidecar",
]
