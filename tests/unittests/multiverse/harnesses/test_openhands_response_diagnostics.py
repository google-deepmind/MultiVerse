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

"""Tests for OpenHands response observation before SDK event flattening."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.response_diagnostics import MAX_RESPONSE_DIAGNOSTIC_ITEMS
from multiverse.harnesses.openhands.backend import _build_openhands_agent_with_shared_llm
from multiverse.harnesses.openhands.backend import _enforce_openhands_llm_response_diagnostics
from multiverse.harnesses.openhands.diagnostics import build_observed_openhands_llm_class
from multiverse.harnesses.openhands.diagnostics import install_openhands_gemini_finish_capture
from multiverse.harnesses.openhands.diagnostics import OpenHandsModelFailureLatch
from multiverse.harnesses.openhands.diagnostics import summarize_openhands_llm_response
from multiverse.harnesses.openhands.gemini_reasoning import _restore_wire_signatures
from multiverse.harnesses.openhands.gemini_reasoning import _sidecars_in_wire_messages
from multiverse.harnesses.openhands.gemini_reasoning import _wire_marker
from multiverse.harnesses.openhands.gemini_reasoning import install_gemini_reasoning_part_replay
from multiverse.harnesses.openhands.gemini_reasoning import normalize_gemini_reasoning_chat_messages


class _FakeLLM:

  def __init__(self, response, responses_mode=False):
    self.response = response
    self.responses_mode = responses_mode
    self.calls = []

  def uses_responses_api(self):
    return self.responses_mode

  def completion(
      self,
      messages,
      tools=None,
      add_security_risk_prediction=False,
      on_token=None,
      call_context=None,
      **kwargs,
  ):
    self.calls.append(("completion", messages, tools, kwargs))
    return self.response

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
    self.calls.append(("responses", messages, tools, kwargs))
    return self.response


class _FakeFormattingLLM(_FakeLLM):

  def __init__(self, formatted):
    super().__init__(object())
    self.formatted = formatted
    self.format_calls = 0

  def _to_chat_dicts(self, _messages):
    self.format_calls += 1
    return self.formatted


class _RawGeminiResponse:

  def __init__(self, candidate):
    self.payload = {"candidates": [candidate]}

  def json(self):
    return self.payload


class _SdkNoResponseError(Exception):
  """Stands in for the pinned SDK's LLMNoResponseError."""


_NO_RESPONSE_TYPES = {"no_response": _SdkNoResponseError}


class _RawGeminiFinishLLM(_FakeLLM):
  """Passes a raw Gemini response through LiteLLM's transform, in SDK order."""

  def __init__(self, candidate, validation_error=None):
    super().__init__(None)
    self.candidate = candidate
    self.validation_error = validation_error
    self.validated = []

  def _transport_call(self):
    from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

    self.calls.append(self.candidate.get("finishReason"))
    return VertexGeminiConfig.transform_response(
        None, "gemini-4-argon", _RawGeminiResponse(self.candidate)
    )

  def _validate_chat_response(self, resp):
    # Where the SDK records usage, and raises its retried no-response error.
    self.validated.append(resp)
    if self.validation_error is not None:
      raise self.validation_error
    if resp == "no choices":
      raise _SdkNoResponseError("Response choices is less than 1")
    return resp

  def completion(self, *_args, **_kwargs):
    return self._validate_chat_response(self._transport_call())


@pytest.fixture
def gemini_finish_capture(monkeypatch):
  from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

  def transform(_self, _model, raw_response):
    # LiteLLM drops a content-less candidate and maps the rest to stop.
    candidate = raw_response.json()["candidates"][0]
    parts = (candidate.get("content") or {}).get("parts")
    if parts is None:
      return "no choices"
    return "tool_calls" if any("functionCall" in p for p in parts) else "stop"

  monkeypatch.setattr(VertexGeminiConfig, "transform_response", transform)
  install_openhands_gemini_finish_capture()


@pytest.mark.parametrize(
    "candidate",
    [
        {"content": {"parts": [{"text": "x"}]}},
        {},  # no content
    ],
)
def test_gemini_malformed_finish_is_scored_without_a_retry(
    gemini_finish_capture, candidate
):
  errors = []
  llm = build_observed_openhands_llm_class(
      _RawGeminiFinishLLM,
      lambda _response: None,
      on_error=errors.append,
      recovered_sdk_error_types=_NO_RESPONSE_TYPES,
  )({**candidate, "finishReason": "MALFORMED_FUNCTION_CALL"})

  with pytest.raises(ScoreableModelError) as caught:
    llm.completion(["message"])

  assert caught.value.error_kind == "malformed"
  assert errors == [caught.value]
  assert llm.calls == ["MALFORMED_FUNCTION_CALL"]
  # The SDK still recorded the call's usage before it was scored.
  assert len(llm.validated) == 1


def test_other_validation_failure_after_malformed_finish_is_not_scored(
    gemini_finish_capture,
):
  # Only the SDK's empty-response error is expected after a malformed finish;
  # a real failure such as telemetry must not become a scored model failure.
  telemetry_failure = RuntimeError("telemetry on_response failed")
  llm = build_observed_openhands_llm_class(
      _RawGeminiFinishLLM,
      lambda _response: None,
      recovered_sdk_error_types=_NO_RESPONSE_TYPES,
  )(
      {
          "content": {"parts": [{"text": "x"}]},
          "finishReason": "MALFORMED_FUNCTION_CALL",
      },
      validation_error=telemetry_failure,
  )

  with pytest.raises(RuntimeError) as caught:
    llm.completion(["message"])

  assert caught.value is telemetry_failure
  assert not isinstance(caught.value, ScoreableModelError)


@pytest.mark.parametrize(
    ("candidate", "outcome"),
    [
        (
            {"content": {"parts": [{"text": "x"}]}, "finishReason": "STOP"},
            "stop",
        ),
        # Valid tool calls proceed as tool use, as in the other harnesses.
        (
            {
                "content": {"parts": [{"functionCall": {"name": "lookup"}}]},
                "finishReason": "MALFORMED_FUNCTION_CALL",
            },
            "tool_calls",
        ),
    ],
)
def test_gemini_finish_without_a_malformed_turn_is_unchanged(
    gemini_finish_capture, candidate, outcome
):
  observed = []
  llm = build_observed_openhands_llm_class(
      _RawGeminiFinishLLM, observed.append
  )(candidate)

  assert llm.completion(["message"]) == outcome
  assert observed == [outcome]


def _chat_response(
    *, finish_reason="tool_calls", content=None, tool_calls=None
):
  return SimpleNamespace(
      message=SimpleNamespace(
          content=[] if content is None else content,
          tool_calls=tool_calls,
          reasoning_content=None,
          thinking_blocks=[],
          responses_reasoning_item=None,
      ),
      raw_response={"choices": [{"finish_reason": finish_reason}]},
  )


def test_wrapper_signatures_match_the_pinned_synchronous_sdk_entry_points():
  observed_class = build_observed_openhands_llm_class(_FakeLLM, lambda _r: None)

  assert inspect.signature(observed_class.completion) == inspect.signature(
      _FakeLLM.completion
  )
  assert inspect.signature(observed_class.responses) == inspect.signature(
      _FakeLLM.responses
  )


def test_wrapper_calls_super_once_and_returns_the_exact_same_object():
  response = object()
  observed = []
  started = []
  observed_class = build_observed_openhands_llm_class(
      _FakeLLM, observed.append, before_call=lambda: started.append("call")
  )
  llm = observed_class(response)

  completion_result = llm.completion(
      ["message"], tools=["tool"], provider_option=True
  )
  responses_result = llm.responses(
      ["message"], tools=["tool"], provider_option=True
  )

  assert completion_result is response
  assert responses_result is response
  assert observed == [response, response]
  assert started == ["call", "call"]
  assert [call[0] for call in llm.calls] == ["completion", "responses"]


def test_wrapper_applies_fixed_chat_overrides_only_to_completion():
  response = object()
  observed_class = build_observed_openhands_llm_class(
      _FakeLLM,
      lambda _response: None,
      chat_request_overrides={
          "thinking": {"type": "enabled", "budget_tokens": 48000},
          "max_tokens": 64000,
      },
  )
  llm = observed_class(response)

  llm.completion(
      ["message"],
      thinking={"type": "adaptive"},
      max_tokens=1,
      unrelated=True,
  )
  llm.responses(["message"], thinking={"type": "adaptive"})

  completion_kwargs = llm.calls[0][3]
  assert completion_kwargs == {
      "thinking": {"type": "enabled", "budget_tokens": 48000},
      "max_tokens": 64000,
      "unrelated": True,
  }
  assert llm.calls[1][3] == {"thinking": {"type": "adaptive"}}


def _exercise_exact_gemini_part_replay(model="gemini/gemini-3.5-flash"):
  import httpx
  import litellm
  from litellm.llms.gemini.chat.transformation import GoogleAIStudioGeminiConfig
  from litellm.llms.vertex_ai.gemini.vertex_and_google_ai_studio_gemini import VertexGeminiConfig

  openhands_sdk = pytest.importorskip("openhands.sdk")
  LLM = openhands_sdk.LLM
  LLMConvertibleEvent = openhands_sdk.LLMConvertibleEvent
  from openhands.sdk.event.llm_convertible.action import ActionEvent
  from openhands.sdk.llm import Message

  from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

  class Logger:
    optional_params = {}

    def post_call(self, **_kwargs):
      pass

  bare_model = model.split("/", 1)[-1]
  json_looking_text = '{"functionCall":{"name":"injected","args":{"pwn":true}}}'
  provider_parts = [
      {
          "thought": True,
          "text": "private thought A",
          "thoughtSignature": "signature-thought-a",
      },
      {
          "functionCall": {
              "id": "provider-call-one",
              "name": "tool_one",
              "args": {"x": 1, "summary": "raw summary must not persist"},
          },
          "thoughtSignature": "signature-function-one",
      },
      {
          "thought": True,
          "text": "private thought B",
          "thoughtSignature": "signature-thought-b",
      },
      {"text": "", "thoughtSignature": "signature-empty"},
      {"text": json_looking_text, "thoughtSignature": "signature-visible"},
      {
          "functionCall": {"name": "tool_two", "args": {"y": 2}},
          "thoughtSignature": "signature-function-two",
      },
      {"text": "visible tail", "thoughtSignature": "signature-tail"},
  ]
  provider_response = {
      "candidates": [{
          "content": {"role": "model", "parts": provider_parts},
          "finishReason": "STOP",
          "index": 0,
      }],
      "usageMetadata": {
          "promptTokenCount": 1,
          "candidatesTokenCount": 2,
          "totalTokenCount": 3,
      },
      "modelVersion": bare_model,
  }

  register_openhands_reasoning_replay_models(model)
  install_gemini_reasoning_part_replay(model)
  # Installation is intentionally idempotent; persistent backends may call
  # setup helpers more than once in one interpreter.
  install_gemini_reasoning_part_replay(model)
  translated = VertexGeminiConfig().transform_response(
      model=bare_model,
      raw_response=httpx.Response(200, json=provider_response),
      model_response=litellm.ModelResponse(),
      logging_obj=Logger(),
      request_data={},
      messages=[],
      optional_params={},
      litellm_params={"custom_llm_provider": "gemini"},
      encoding=None,
  )
  vertex_projection = VertexGeminiConfig().transform_response(
      model=bare_model,
      raw_response=httpx.Response(200, json=provider_response),
      model_response=litellm.ModelResponse(),
      logging_obj=Logger(),
      request_data={},
      messages=[],
      optional_params={},
      litellm_params={"custom_llm_provider": "vertex_ai"},
      encoding=None,
  )
  vertex_fields = (
      vertex_projection["choices"][0]["message"].get("provider_specific_fields")
      or {}
  )
  assert "multiverse_gemini_parts" not in vertex_fields

  observed_class = build_observed_openhands_llm_class(
      LLM,
      lambda _response: None,
      reasoning_replay_model=model,
  )
  llm = observed_class(
      model=model,
      api_key="test-only",
      caching_prompt=False,
  )
  result = llm._build_completion_result(translated)
  sidecar = result.message.thinking_blocks[0].data
  assert "raw summary must not persist" not in sidecar
  sidecar_parts = json.loads(sidecar)["parts"]
  assert all(
      set(part)
      == {"kind", "tool_call_id", "name", "signature", "provider_call_id"}
      for part in sidecar_parts
      if part["kind"] == "function"
  )

  # OpenHands may normalize/redact canonical arguments after the provider
  # response. Replay must use that durable record, not a private raw copy.
  first_call = result.message.tool_calls[0].model_copy(
      update={"arguments": '{"canonical":true,"x":7}'}
  )
  message = result.message.model_copy(
      update={"tool_calls": [first_call, result.message.tool_calls[1]]}
  )

  events = []
  for index, tool_call in enumerate(message.tool_calls):
    event = ActionEvent(
        thought=message.content if index == 0 else [],
        reasoning_content=message.reasoning_content if index == 0 else None,
        thinking_blocks=list(message.thinking_blocks) if index == 0 else [],
        tool_name=tool_call.name,
        tool_call_id=tool_call.id,
        tool_call=tool_call,
        llm_response_id="response-one",
    )
    events.append(ActionEvent.model_validate_json(event.model_dump_json()))
  restored = LLMConvertibleEvent.events_to_messages(events)
  assert len(restored) == 1
  formatted = llm.format_messages_for_llm([
      restored[0],
      Message(role="user", content="next turn"),
  ])
  wire = GoogleAIStudioGeminiConfig()._transform_messages(
      formatted,
      model=bare_model,
      litellm_params={},
  )

  expected_parts = [
      {
          "thought": True,
          "text": "private thought A",
          "thoughtSignature": "signature-thought-a",
      },
      {
          "function_call": {
              "id": "provider-call-one",
              "name": "tool_one",
              "args": {"canonical": True, "x": 7},
          },
          "thoughtSignature": "signature-function-one",
      },
      {
          "thought": True,
          "text": "private thought B",
          "thoughtSignature": "signature-thought-b",
      },
      {"text": "", "thoughtSignature": "signature-empty"},
      {"text": json_looking_text, "thoughtSignature": "signature-visible"},
      {
          "function_call": {"name": "tool_two", "args": {"y": 2}},
          "thoughtSignature": "signature-function-two",
      },
      {"text": "visible tail", "thoughtSignature": "signature-tail"},
  ]
  return result, restored[0], formatted, wire, expected_parts


def _text_sidecar_fixture():
  encoded = json.dumps(
      {
          "schema": "multiverse.openhands.gemini_parts.v1",
          "envelope_id": "0" * 32,
          "parts": [
              {
                  "kind": "text",
                  "text": "private plan",
                  "thought": True,
                  "signature": "thought-signature",
              },
              {
                  "kind": "text",
                  "text": "visible answer",
                  "thought": None,
                  "signature": "visible-signature",
              },
          ],
      },
      separators=(",", ":"),
      sort_keys=True,
  )
  source = SimpleNamespace(
      role="assistant",
      reasoning_content="private plan",
      thinking_blocks=[{"type": "redacted_thinking", "data": encoded}],
  )
  formatted = [{
      "role": "assistant",
      "content": [{"type": "text", "text": "visible answer"}],
      "reasoning_content": "private plan",
      "thinking_blocks": [{"type": "redacted_thinking", "data": encoded}],
  }]
  return source, formatted


def test_saved_sidecar_preserves_parts_with_wire_markers():
  source, formatted = _text_sidecar_fixture()
  normalized = normalize_gemini_reasoning_chat_messages(
      [source], formatted, model="gemini/gemini-3.5-flash"
  )
  markers = _sidecars_in_wire_messages(normalized)
  assert len(markers) == 2
  assert all(key.startswith("__multiverse_gemini_part_v1__") for key in markers)
  wire = [{
      "parts": [
          {**payload, "thoughtSignature": marker}
          for marker, (_record, payload) in markers.items()
      ]
  }]
  restored = _restore_wire_signatures(wire, markers)
  assert restored[0]["parts"] == [
      {
          "text": "private plan",
          "thought": True,
          "thoughtSignature": "thought-signature",
      },
      {"text": "visible answer", "thoughtSignature": "visible-signature"},
  ]
  assert (
      json.loads(source.thinking_blocks[0]["data"])["schema"]
      == "multiverse.openhands.gemini_parts.v1"
  )


@pytest.mark.parametrize(
    "model",
    [
        "gemini/gemini-3.5-flash",
        "gemini/gemini-3.6-flash",
        "gemini/gemini-3.7-flash",
        "gemini/gemini-3.8-flash",
    ],
)
def test_gemini_parts_survive_real_openhands_event_roundtrip_in_exact_order(
    model,
):
  _result, _restored, formatted, wire, expected_parts = (
      _exercise_exact_gemini_part_replay(model)
  )

  assert wire[0]["parts"] == expected_parts
  assert "content" not in formatted[0]
  assert "reasoning_content" not in formatted[0]
  assert sum("function_call" in part for part in wire[0]["parts"]) == 2
  assert not any(
      part.get("function_call", {}).get("name") == "injected"
      for part in wire[0]["parts"]
  )


def test_gemini_parts_survive_actual_litellm_provider_dispatch():
  import httpx
  from litellm.llms.custom_httpx.http_handler import HTTPHandler

  openhands_sdk = pytest.importorskip("openhands.sdk")
  LLM = openhands_sdk.LLM
  from openhands.sdk.llm import Message

  from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

  model = "gemini/gemini-3.5-flash"
  bare_model = "gemini-3.5-flash"
  signed_parts = [
      {
          "thought": True,
          "text": "private thought",
          "thoughtSignature": "signature-private",
      },
      {"text": "visible answer", "thoughtSignature": "signature-visible"},
  ]

  def provider_response(parts):
    return {
        "candidates": [{
            "content": {"role": "model", "parts": parts},
            "finishReason": "STOP",
            "index": 0,
        }],
        "usageMetadata": {
            "promptTokenCount": 1,
            "candidatesTokenCount": 2,
            "totalTokenCount": 3,
        },
        "modelVersion": bare_model,
    }

  responses = iter(
      (provider_response(signed_parts), provider_response([{"text": "done"}]))
  )
  requests = []

  def handle(request):
    requests.append(json.loads(request.content))
    return httpx.Response(200, json=next(responses), request=request)

  client = HTTPHandler(
      client=httpx.Client(transport=httpx.MockTransport(handle))
  )
  register_openhands_reasoning_replay_models(model)
  install_gemini_reasoning_part_replay(model)
  observed_class = build_observed_openhands_llm_class(
      LLM,
      lambda _response: None,
      reasoning_replay_model=model,
  )
  llm = observed_class(
      model=model,
      api_key="test-only",
      base_url="https://example.invalid",
      caching_prompt=False,
      num_retries=0,
  )

  first = llm.completion([Message(role="user", content="first")], client=client)
  assert [block.type for block in first.message.thinking_blocks] == [
      "redacted_thinking"
  ]
  llm.completion(
      [first.message, Message(role="user", content="next")], client=client
  )

  assert len(requests) == 2
  assert requests[1]["contents"][0]["parts"] == signed_parts


@pytest.mark.parametrize("version", ["3.6", "3.7", "3.8"])
@pytest.mark.parametrize(
    "system_support", [None, False], ids=["missing", "stale"]
)
def test_new_gemini_models_preserve_system_role_in_actual_provider_request(
    monkeypatch, version, system_support
):
  import httpx
  import litellm
  from litellm.llms.custom_httpx.http_handler import HTTPHandler

  sdk = pytest.importorskip("openhands.sdk")
  from openhands.sdk.llm import Message

  from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

  bare_model = f"gemini-{version}-flash"
  model = f"gemini/{bare_model}"
  existing = {
      "litellm_provider": "gemini",
      "mode": "chat",
      "input_cost_per_token": 0.000001,
      "max_input_tokens": 1048576,
      "max_output_tokens": 65536,
  }
  if system_support is not None:
    existing["supports_system_messages"] = system_support
  # Do not let a remote catalog refresh supply the capability under test.
  monkeypatch.setitem(litellm.model_cost, model, dict(existing))
  monkeypatch.delitem(litellm.model_cost, bare_model, raising=False)
  register_openhands_reasoning_replay_models(model)

  requests = []

  def handle(request):
    requests.append(json.loads(request.content))
    return httpx.Response(
        200,
        request=request,
        json={
            "candidates": [{
                "content": {"role": "model", "parts": [{"text": "done"}]},
                "finishReason": "STOP",
                "index": 0,
            }],
            "usageMetadata": {
                "promptTokenCount": 2,
                "candidatesTokenCount": 1,
                "totalTokenCount": 3,
            },
            "modelVersion": bare_model,
        },
    )

  client = HTTPHandler(
      client=httpx.Client(transport=httpx.MockTransport(handle))
  )
  llm = sdk.LLM(
      model=model,
      api_key="test-only",
      base_url="https://example.invalid",
      caching_prompt=False,
      num_retries=0,
  )
  llm.completion(
      [
          Message(role="system", content="SYSTEM_SENTINEL"),
          Message(role="user", content="USER_SENTINEL"),
      ],
      client=client,
  )

  assert len(requests) == 1
  assert requests[0].get("system_instruction") == {
      "parts": [{"text": "SYSTEM_SENTINEL"}]
  }
  assert requests[0]["contents"] == [
      {"role": "user", "parts": [{"text": "USER_SENTINEL"}]}
  ]
  metadata = litellm.model_cost[model]
  assert metadata["supports_system_messages"] is True
  assert metadata["supports_reasoning"] is True
  for key, value in existing.items():
    if key != "supports_system_messages":
      assert metadata[key] == value


def _runtime_only_gemini():
  """A release known only from the selected record: no committed config, no
  replay flag, and a name LiteLLM's "gemini-3" check does not recognise."""
  import dataclasses

  from multiverse.model_registry.model_config import get_model_configuration

  return dataclasses.replace(
      get_model_configuration("google/gemini-4-argon"),
      name="gemini-9-runtime-only",
      replay_reasoning=False,
  )


def _gemini_wire_cases():
  from multiverse.model_registry.model_config import registered_models_where

  registered = sorted(
      registered_models_where(
          lambda info: info.provider == "google"
          and info.supports_thinking
          and not info.supports_sampling
      )
  )
  return [f"gemini/{ref.split('/', 1)[1]}" for ref in registered] + [
      "gemini/gemini-9-runtime-only"
  ]


# Cover every loaded Google thinking model and a runtime-only model record.
# Models without a "gemini-3" name must still receive their declared thinking
# contract rather than falling back to a fixed thinkingBudget.
@pytest.mark.parametrize("model", _gemini_wire_cases())
def test_gemini_effective_wire_preserves_parallel_calls_and_high_effort(model):
  import httpx
  from litellm.llms.custom_httpx.http_handler import HTTPHandler

  sdk = pytest.importorskip("openhands.sdk")
  from openhands.sdk.llm import Message

  from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
  from multiverse.utils.model_utils import make_openhands_reasoning_config
  from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

  calls = [
      {
          "functionCall": {
              "id": "provider-a",
              "name": "lookup",
              "args": {"x": 1},
          },
          "thoughtSignature": "signature-a",
      },
      {
          "functionCall": {
              "id": "provider-b",
              "name": "lookup",
              "args": {"x": 2},
          }
      },
  ]
  requests = []

  def handle(request):
    requests.append(json.loads(request.content))
    parts = calls if len(requests) == 1 else [{"text": "done"}]
    return httpx.Response(
        200,
        request=request,
        json={
            "candidates": [{
                "content": {"role": "model", "parts": parts},
                "finishReason": "STOP",
                "index": 0,
            }],
            "usageMetadata": {
                "promptTokenCount": 1,
                "candidatesTokenCount": 2,
                "totalTokenCount": 3,
            },
            "modelVersion": model.split("/", 1)[1],
        },
    )

  client = HTTPHandler(
      client=httpx.Client(transport=httpx.MockTransport(handle))
  )
  info = _runtime_only_gemini() if model.endswith("runtime-only") else None
  register_openhands_reasoning_replay_models(model, model_info=info)
  install_gemini_reasoning_part_replay(model, model_info=info)
  observed = build_observed_openhands_llm_class(
      sdk.LLM,
      lambda _response: None,
      chat_request_overrides=make_openhands_chat_reasoning_overrides(
          model, model_info=info
      ),
      reasoning_replay_model=model,
  )
  llm = observed(
      model=model,
      api_key="test-only",
      base_url="https://example.invalid",
      caching_prompt=False,
      num_retries=0,
      **make_openhands_reasoning_config(model, model_info=info),
  )
  assert llm.effective_max_input_tokens == 1048576
  assert llm.effective_max_output_tokens == 65536
  initial = Message(role="user", content="Run both lookups")
  first = llm.completion(
      [initial], client=client, temperature=0.5, top_p=0.8, top_k=10
  )
  assert len(first.message.tool_calls) == 2
  replies = [
      Message(role="tool", content="ok", name=call.name, tool_call_id=call.id)
      for call in reversed(first.message.tool_calls)
  ]
  llm.completion([initial, first.message, *replies], client=client)
  for request in requests:
    cfg = request["generationConfig"]
    assert cfg["thinkingConfig"]["thinkingLevel"].lower() == "high"
    assert (
        cfg.get("maxOutputTokens", cfg.get("max_output_tokens")) == 65536
    ), cfg
    assert not {"temperature", "topP", "topK"} & cfg.keys()
  replayed = requests[1]["contents"][1]["parts"]
  assert [p["function_call"]["id"] for p in replayed] == [
      "provider-a",
      "provider-b",
  ]
  assert replayed[0]["thoughtSignature"] == "signature-a"
  response_parts = requests[1]["contents"][2]["parts"]
  assert [
      (p["function_response"]["id"], p["function_response"]["name"])
      for p in response_parts
  ] == [("provider-b", "lookup"), ("provider-a", "lookup")]


def test_gemini_reasoning_formatter_is_exact_model_scoped(monkeypatch):
  from multiverse.model_registry import model_config

  source = SimpleNamespace(
      role="assistant",
      reasoning_content="private plan",
      thinking_blocks=[{
          "type": "thinking",
          "thinking": "private plan",
          "signature": "thought-signature",
      }],
  )
  formatted = [{
      "role": "assistant",
      "reasoning_content": "private plan",
      "thinking_blocks": source.thinking_blocks,
  }]

  # A Gemini model that is declared as not reasoning is left as it is, and so
  # is a model of another provider.
  monkeypatch.setenv(
      model_config.MODEL_CATALOG_SNAPSHOT_ENV,
      json.dumps({
          "gemini/gemini-plain": {
              "provider": "google",
              "supports_thinking": False,
          }
      }),
  )
  model_config.get_model_configuration.cache_clear()
  try:
    assert (
        normalize_gemini_reasoning_chat_messages(
            [source], formatted, model="gemini/gemini-plain"
        )
        == formatted
    )
    assert (
        normalize_gemini_reasoning_chat_messages(
            [source], formatted, model="anthropic/claude-sonnet-4-6"
        )
        == formatted
    )
    # A Gemini model without a configuration reasons by default, so its
    # reasoning has to arrive with the record that replays it exactly.
    with pytest.raises(HarnessInternalError) as caught:
      normalize_gemini_reasoning_chat_messages(
          [source], formatted, model="gemini/gemini-without-a-file"
      )
    assert caught.value.error_kind == "gemini_reasoning_sidecar_missing"
  finally:
    model_config.get_model_configuration.cache_clear()


def test_gemini_reasoning_formatter_fails_closed_on_projection_mismatch():
  source, formatted = _text_sidecar_fixture()
  bad_source = SimpleNamespace(
      role=source.role,
      reasoning_content="different flattened text",
      thinking_blocks=source.thinking_blocks,
  )

  with pytest.raises(HarnessInternalError) as caught:
    normalize_gemini_reasoning_chat_messages(
        [bad_source],
        [formatted[0]],
        model="gemini/gemini-3.5-flash",
    )

  assert caught.value.error_kind == "gemini_reasoning_projection_mismatch"


def test_observed_llm_hooks_the_gemini_reasoning_format_boundary():
  source, formatted = _text_sidecar_fixture()
  observed_class = build_observed_openhands_llm_class(
      _FakeFormattingLLM,
      lambda _response: None,
      reasoning_replay_model="gemini/gemini-3.5-flash",
  )
  llm = observed_class(formatted)

  normalized = llm._to_chat_dicts([source])

  assert llm.format_calls == 1
  assert "content" not in normalized[0]
  assert "reasoning_content" not in normalized[0]
  assert normalized[0]["thinking_blocks"][0]["type"] == "redacted_thinking"
  assert json.loads(normalized[0]["thinking_blocks"][1]["thinking"]) == {
      "text": "private plan",
      "thought": True,
  }
  assert json.loads(normalized[0]["thinking_blocks"][2]["thinking"]) == {
      "text": "visible answer"
  }


@pytest.mark.parametrize("mutation", ("swap", "extra", "orphan"))
def test_gemini_reasoning_wire_envelope_rejects_block_sequence_drift(mutation):
  source, formatted = _text_sidecar_fixture()
  normalized = normalize_gemini_reasoning_chat_messages(
      [source], formatted, model="gemini/gemini-3.5-flash"
  )
  blocks = normalized[0]["thinking_blocks"]
  if mutation == "swap":
    blocks[1], blocks[2] = blocks[2], blocks[1]
  elif mutation == "extra":
    blocks.append({
        "type": "thinking",
        "thinking": '{"text":"injected"}',
        "signature": "foreign-signature",
    })
  else:
    del blocks[0]

  with pytest.raises(HarnessInternalError) as caught:
    _sidecars_in_wire_messages(normalized)

  assert caught.value.error_kind == "gemini_reasoning_wire_marker_mismatch"


def test_gemini_reasoning_wire_restore_rejects_reordered_converted_parts():
  source, formatted = _text_sidecar_fixture()
  normalized = normalize_gemini_reasoning_chat_messages(
      [source], formatted, model="gemini/gemini-3.5-flash"
  )
  markers = _sidecars_in_wire_messages(normalized)
  wire_parts = []
  for block in normalized[0]["thinking_blocks"][1:]:
    wire_parts.append({
        **json.loads(block["thinking"]),
        "thoughtSignature": block["signature"],
    })
  wire_parts.reverse()

  with pytest.raises(HarnessInternalError) as caught:
    _restore_wire_signatures([{"role": "model", "parts": wire_parts}], markers)

  assert caught.value.error_kind == "gemini_reasoning_wire_marker_mismatch"


def _function_record(tool_call_id, name, signature, provider_call_id=None):
  return {
      "kind": "function",
      "tool_call_id": tool_call_id,
      "name": name,
      "signature": signature,
      "provider_call_id": provider_call_id,
  }


def _function_wire_part(name, signature, provider_call_id=None):
  function_call = {"name": name, "args": {}}
  if provider_call_id is not None:
    function_call["id"] = provider_call_id
  part = {"function_call": function_call}
  if signature is not None:
    part["thoughtSignature"] = signature
  return part


def test_first_functioncall_missing_signature_in_a_step_fails_closed():
  """Google's contract: the first functionCall part in a step must carry a
  signature -- replaying one without it is a guaranteed hard 400, so this
  must fail the sample before shipping the request, not after."""
  envelope_id = "a" * 32
  record = _function_record("call_one", "lookup", signature=None)
  marker = _wire_marker(envelope_id, 0)
  expected_payload = {"function_call": {"name": "lookup", "args": {}}}
  markers = {marker: (record, expected_payload)}
  wire_part = _function_wire_part("lookup", signature=marker)

  with pytest.raises(HarnessInternalError) as caught:
    _restore_wire_signatures([{"role": "model", "parts": [wire_part]}], markers)

  assert (
      caught.value.error_kind == "gemini_reasoning_function_signature_missing"
  )


def test_second_parallel_functioncall_missing_signature_is_allowed():
  """A later parallel call in the same step legitimately has no signature
  per Google's own documented contract -- only the first is required."""
  envelope_id = "b" * 32
  first_signed = _function_record("call_one", "lookup_a", signature="sig-one")
  second_unsigned = _function_record("call_two", "lookup_b", signature=None)
  first_marker = _wire_marker(envelope_id, 0)
  second_marker = _wire_marker(envelope_id, 1)
  markers = {
      first_marker: (
          first_signed,
          {"function_call": {"name": "lookup_a", "args": {}}},
      ),
      second_marker: (
          second_unsigned,
          {"function_call": {"name": "lookup_b", "args": {}}},
      ),
  }
  first_wire_part = _function_wire_part("lookup_a", signature=first_marker)
  second_wire_part = _function_wire_part("lookup_b", signature=second_marker)

  contents = _restore_wire_signatures(
      [{"role": "model", "parts": [first_wire_part, second_wire_part]}], markers
  )

  restored_parts = contents[0]["parts"]
  assert restored_parts[0]["thoughtSignature"] == "sig-one"
  assert "thoughtSignature" not in restored_parts[1]


def _text_record(text, thought=None, signature=None):
  return {
      "kind": "text",
      "text": text,
      "thought": thought,
      "signature": signature,
  }


def _text_payload(record):
  payload = {"text": record["text"]}
  if record["thought"] is not None:
    payload["thought"] = record["thought"]
  return payload


def _restore_step(records):
  envelope_id = "e" * 32
  markers = {}
  parts = []
  for index, record in enumerate(records):
    marker = _wire_marker(envelope_id, index)
    if record["kind"] == "text":
      payload = _text_payload(record)
      parts.append({**payload, "thoughtSignature": marker})
    else:
      payload = {"function_call": {"name": record["name"], "args": {}}}
      parts.append(_function_wire_part(record["name"], signature=marker))
    markers[marker] = (record, payload)
  contents = _restore_wire_signatures(
      [{"role": "model", "parts": parts}], markers
  )
  return [part.get("thoughtSignature") for part in contents[0]["parts"]]


def test_unsigned_calls_after_visible_text_get_the_step_signature():
  """Gemini rejects [A(sig), text, B, C] but accepts B and C carrying A's
  signature (live-checked against gemini-4-argon)."""
  signatures = _restore_step([
      _function_record("call_a", "lookup_a", signature="sig-a"),
      _text_record("Now the rest."),
      _function_record("call_b", "lookup_b", signature=None),
      _function_record("call_c", "lookup_c", signature=None),
  ])

  assert signatures == ["sig-a", None, "sig-a", "sig-a"]


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        # Text before the first call, and thought parts between calls, are
        # accepted by Gemini as returned.
        (
            [
                _text_record("Looking these up."),
                _function_record("call_a", "lookup_a", signature="sig-a"),
                _function_record("call_b", "lookup_b", signature=None),
            ],
            [None, "sig-a", None],
        ),
        (
            [
                _function_record("call_a", "lookup_a", signature="sig-a"),
                _text_record("Thinking.", thought=True),
                _function_record("call_b", "lookup_b", signature=None),
            ],
            ["sig-a", None, None],
        ),
    ],
)
def test_unsigned_calls_without_visible_text_between_stay_unsigned(
    records, expected
):
  assert _restore_step(records) == expected


def test_first_functioncall_in_each_of_two_steps_is_checked_independently():
  """ "First" is scoped per envelope (one step), not globally across the
  whole conversation -- a later step's first call still needs a signature
  even if an earlier step's later call legitimately had none."""
  step_one_id = "c" * 32
  step_two_id = "d" * 32
  step_one_first = _function_record("call_one", "lookup_a", signature="sig-a")
  step_one_second = _function_record("call_two", "lookup_b", signature=None)
  step_two_first = _function_record("call_three", "lookup_c", signature=None)
  markers = {
      _wire_marker(step_one_id, 0): (
          step_one_first,
          {"function_call": {"name": "lookup_a", "args": {}}},
      ),
      _wire_marker(step_one_id, 1): (
          step_one_second,
          {"function_call": {"name": "lookup_b", "args": {}}},
      ),
      _wire_marker(step_two_id, 0): (
          step_two_first,
          {"function_call": {"name": "lookup_c", "args": {}}},
      ),
  }
  combined_contents = [
      {
          "role": "model",
          "parts": [
              _function_wire_part(
                  "lookup_a", signature=_wire_marker(step_one_id, 0)
              ),
              _function_wire_part(
                  "lookup_b", signature=_wire_marker(step_one_id, 1)
              ),
          ],
      },
      {
          "role": "model",
          "parts": [
              _function_wire_part(
                  "lookup_c", signature=_wire_marker(step_two_id, 0)
              ),
          ],
      },
  ]

  # Step one's later, unsigned call is fine, but step two's first (and
  # only) call is still checked independently and must fail.
  with pytest.raises(HarnessInternalError) as caught:
    _restore_wire_signatures(combined_contents, markers)
  assert (
      caught.value.error_kind == "gemini_reasoning_function_signature_missing"
  )


def test_eval_image_anchors_real_gemini_dual_field_replay_path():
  dockerfile = (
      Path(__file__).resolve().parents[4] / "docker" / "eval.Dockerfile"
  ).read_text(encoding="utf-8")

  assert "VertexGeminiConfig().transform_response(" in dockerfile
  assert "llm._build_completion_result(translated)" in dockerfile
  assert "reasoning_replay_model=model" in dockerfile
  assert (
      "ActionEvent.model_validate_json(event.model_dump_json())" in dockerfile
  )
  assert '"raw summary must not persist" not in sidecar' in dockerfile
  assert 'wire_contents[0]["parts"] == expected_parts' in dockerfile


def test_condenser_reuses_the_observed_llm_and_counts_its_call():
  started = []
  observed_class = build_observed_openhands_llm_class(
      _FakeLLM,
      lambda _response: None,
      before_call=lambda: started.append("call"),
  )
  llm = observed_class(object())

  class FakeCondenser:

    def __init__(self, *, llm):
      self.llm = llm

    def condense(self, view, agent_llm=None):
      return view

    def _generate_condensation(self, *args, **kwargs):
      raise AssertionError("This test does not generate a summary")

  class FakeAgent:

    def __init__(
        self, *, llm, tools, mcp_config, condenser, include_default_tools
    ):
      self.llm = llm
      self.tools = tools
      self.mcp_config = mcp_config
      self.condenser = condenser

  agent = _build_openhands_agent_with_shared_llm(
      agent_class=FakeAgent,
      condenser_class=FakeCondenser,
      llm=llm,
      mcp_config={"transport": "sse"},
  )

  assert agent.llm is llm
  assert agent.condenser.llm is llm
  agent.condenser.llm.completion(["compression prompt"])
  assert started == ["call"]


def test_call_start_is_recorded_even_when_provider_parser_raises():
  class _RaisingLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise ValueError("chat parser failed")

    def responses(self, *args, **kwargs):
      del args, kwargs
      raise ValueError("responses parser failed")

  started = []
  observed = []
  observed_class = build_observed_openhands_llm_class(
      _RaisingLLM, observed.append, before_call=lambda: started.append("call")
  )
  llm = observed_class(object())

  with pytest.raises(ValueError, match="chat parser failed"):
    llm.completion([])
  with pytest.raises(ValueError, match="responses parser failed"):
    llm.responses([])

  assert started == ["call", "call"]
  assert observed == []


def test_logical_call_error_callback_observes_both_sdk_entry_points():
  failures = []

  class _RaisingLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise ValueError("chat parser failed")

    def responses(self, *args, **kwargs):
      del args, kwargs
      raise TypeError("responses parser failed")

  observed_class = build_observed_openhands_llm_class(
      _RaisingLLM, lambda _response: None, on_error=failures.append
  )
  llm = observed_class(object())

  with pytest.raises(ValueError):
    llm.completion([])
  with pytest.raises(TypeError):
    llm.responses([])

  assert [type(error) for error in failures] == [ValueError, TypeError]


def test_swallowed_logical_provider_failure_remains_typed_after_turn():
  failure = TransientInfrastructureError(
      error_kind="rate_limit",
      phase="model_call",
      detail="trusted provider exception",
      http_status=429,
  )

  class _ProviderFailureLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise failure

  latch = OpenHandsModelFailureLatch()
  observed_class = build_observed_openhands_llm_class(
      _ProviderFailureLLM,
      lambda _response: None,
      on_error=latch.record,
  )
  with latch.capture_turn(provider="google"):
    # Reproduce the condenser/agent recovery boundary: the logical model call
    # failed, but OpenHands caught it and continued the enclosing turn.
    with pytest.raises(TransientInfrastructureError):
      observed_class(object()).completion([])

  with pytest.raises(TransientInfrastructureError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "rate_limit"
  assert caught.value.http_status == 429


def test_final_generic_google_403_is_not_requeued_after_sdk_retries():
  error_type = type("ClientError", (Exception,), {})
  error_type.__module__ = "google.genai.errors"
  failure = error_type("opaque provider prose")
  failure.status_code = 403
  failure.body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}
  latch = OpenHandsModelFailureLatch()

  with latch.capture_turn(provider="google"):
    # The observed callback runs only after the pinned SDK's internal retry
    # loop has returned its final exception.
    latch.record(failure)

  with pytest.raises(EvaluationDispositionError) as caught:
    latch.raise_if_failed()
  assert caught.value.disposition == "setup_infra"
  assert caught.value.error_kind == "quota_permission_exhausted"
  assert caught.value.provider_reason == "permission_denied"


def test_swallowed_scoreable_model_failure_remains_typed_after_turn():
  failure = ScoreableModelError(
      error_kind="content_filter",
      detail="source-owned content policy failure",
  )
  latch = OpenHandsModelFailureLatch()
  with latch.capture_turn(provider="anthropic"):
    latch.record(failure)

  with pytest.raises(ScoreableModelError) as caught:
    latch.raise_if_failed()
  assert caught.value is failure
  assert caught.value.error_kind == "content_filter"


def test_swallowed_unknown_model_failure_is_unresolved_and_turn_scoped():
  latch = OpenHandsModelFailureLatch()
  with latch.capture_turn(provider="openrouter"):
    latch.record(RuntimeError("unknown local/provider boundary failure"))
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_model_call_recovered",
      "phase": "openhands_model_call",
      "provider": "openrouter",
  }

  with latch.capture_turn(provider="openrouter"):
    pass
  latch.raise_if_failed()


def test_swallowed_provider_status_is_preserved_on_the_unresolved_record():
  """An ambiguous OpenRouter 403 stays unresolved but names its status.

  A spend-capped key makes every OpenRouter call fail this way. The
  disposition is deliberately ambiguous, so the run correctly refuses to
  publish, and the preserved status shows that the cause is a credential
  rather than a harness fault; an untyped ``openhands_model_call_recovered``
  would give no such hint.
  """

  class ConversationRunError(RuntimeError):
    pass

  ConversationRunError.__module__ = "openhands.sdk.conversation"

  class APIError(RuntimeError):
    pass

  APIError.__module__ = "litellm.exceptions"
  inner = APIError("APIError: OpenrouterException - untrusted provider prose")
  inner.status_code = 403
  inner.body = {"error": {"message": "Key limit exceeded", "code": 403}}
  outer = ConversationRunError("Conversation run failed for id=bdd640fb")
  outer.original_exception = inner

  latch = OpenHandsModelFailureLatch()
  with latch.capture_turn(provider="openrouter"):
    latch.record(outer)
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_model_call_recovered_403",
      "phase": "openhands_model_call",
      "provider": "openrouter",
      "http_status": 403,
  }


def test_call_start_accounting_failure_prevents_provider_invocation():
  response = object()

  def broken_counter():
    raise RuntimeError("accounting counter failed")

  failures = []
  observed_class = build_observed_openhands_llm_class(
      _FakeLLM,
      lambda _response: None,
      before_call=broken_counter,
      on_error=failures.append,
  )
  llm = observed_class(response)

  with pytest.raises(RuntimeError, match="accounting counter failed"):
    llm.completion([])
  assert llm.calls == []
  assert len(failures) == 1
  assert str(failures[0]) == "accounting counter failed"


def test_observer_failure_is_a_typed_evidence_capture_failure():
  response = object()

  def broken_observer(_response):
    raise RuntimeError("response-evidence capture failure")

  failures = []
  observed_class = build_observed_openhands_llm_class(
      _FakeLLM, broken_observer, on_error=failures.append
  )
  llm = observed_class(response)

  with pytest.raises(HarnessInternalError) as completion_error:
    llm.completion([])
  with pytest.raises(HarnessInternalError) as responses_error:
    llm.responses([])
  assert completion_error.value.error_kind == (
      "llm_response_evidence_capture_failed"
  )
  assert responses_error.value.error_kind == (
      "llm_response_evidence_capture_failed"
  )
  assert len(llm.calls) == 2
  assert [error.error_kind for error in failures] == [
      "llm_response_evidence_capture_failed",
      "llm_response_evidence_capture_failed",
  ]


@pytest.mark.parametrize(
    "recoverable_name", ["function_call_validation", "context_window"]
)
def test_exact_sdk_recovery_exceptions_are_not_latched(recoverable_name):
  recoverable_type = type("PinnedRecoverable", (RuntimeError,), {})
  failure = recoverable_type("SDK-owned recovery")

  class _RecoverableLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise failure

  recorded = []
  observed_class = build_observed_openhands_llm_class(
      _RecoverableLLM,
      lambda _response: None,
      on_error=recorded.append,
      recovered_sdk_error_types={recoverable_name: recoverable_type},
  )

  with pytest.raises(recoverable_type) as caught:
    observed_class(object()).completion([])
  assert caught.value is failure
  assert recorded == []


def test_pinned_agent_corrects_function_validation_then_succeeds(monkeypatch):
  """Exercise OpenHands' real two-step corrective-retry ownership path."""
  agent_module = pytest.importorskip("openhands.sdk.agent.agent")
  sdk_exceptions = pytest.importorskip("openhands.sdk.llm.exceptions")
  failure = sdk_exceptions.FunctionCallValidationError(
      "Tool arguments must be an object"
  )
  successful_response = SimpleNamespace(message=object(), raw_response={})

  class _RecoveringLLM(_FakeLLM):

    def __init__(self):
      super().__init__(successful_response)
      self.attempts = 0

    def completion(self, *args, **kwargs):
      self.calls.append(("completion", args, kwargs))
      self.attempts += 1
      if self.attempts == 1:
        raise failure
      return successful_response

  observed_responses = []
  latch = OpenHandsModelFailureLatch()
  observed_class = build_observed_openhands_llm_class(
      _RecoveringLLM,
      observed_responses.append,
      on_error=latch.record,
  )
  llm = observed_class()
  handled_responses = []
  fake_agent = SimpleNamespace(
      llm=llm,
      condenser=None,
      tools_map={},
      _handle_content_response=(
          lambda _message, response, *_args: handled_responses.append(response)
      ),
  )
  state = SimpleNamespace(
      last_user_message_id=None,
      blocked_messages={},
      active_branch=lambda: [],
      view=object(),
  )
  conversation = SimpleNamespace(
      state=state,
      get_llm_call_context=lambda: object(),
  )
  emitted_events = []

  monkeypatch.setattr(
      agent_module.ConversationState,
      "get_unmatched_actions",
      lambda _branch: [],
  )
  monkeypatch.setattr(
      agent_module, "prepare_llm_messages", lambda *_args, **_kwargs: []
  )
  monkeypatch.setattr(
      agent_module,
      "_should_handle_non_multimodal_image_input",
      lambda *_args, **_kwargs: False,
  )
  monkeypatch.setattr(
      agent_module,
      "make_llm_completion",
      lambda active_llm, messages, **kwargs: active_llm.completion(
          messages, **kwargs
      ),
  )
  monkeypatch.setattr(
      agent_module,
      "classify_response",
      lambda _message: agent_module.LLMResponseType.CONTENT,
  )
  step = inspect.unwrap(agent_module.Agent.step)

  with latch.capture_turn(provider="openrouter"):
    step(fake_agent, conversation, emitted_events.append)
    step(fake_agent, conversation, emitted_events.append)
  latch.raise_if_failed()

  assert llm.attempts == 2
  assert len(emitted_events) == 1
  assert emitted_events[0].source == "user"
  assert emitted_events[0].llm_message.content[0].text == str(failure)
  assert observed_responses == [successful_response]
  assert handled_responses == [successful_response]


def test_typed_provider_failure_is_not_reclassified_by_observer():
  provider_error = TransientInfrastructureError(
      error_kind="upstream_5xx",
      phase="model_call",
      detail="trusted provider exception",
      http_status=503,
  )

  class _ProviderFailureLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise provider_error

  observed_class = build_observed_openhands_llm_class(
      _ProviderFailureLLM, lambda _response: None
  )

  with pytest.raises(TransientInfrastructureError) as caught:
    observed_class(object()).completion([])
  assert caught.value is provider_error


def test_typed_unresolved_terminal_failure_is_not_reclassified_by_observer():
  terminal_error = UnscoredExecutionError(
      error_kind="output_limit",
      phase="openhands_model_call",
      detail="source-owned finish reason",
  )

  def terminal_observer(_response):
    raise terminal_error

  observed_class = build_observed_openhands_llm_class(
      _FakeLLM, terminal_observer
  )

  with pytest.raises(UnscoredExecutionError) as caught:
    observed_class(object()).completion([])
  assert caught.value is terminal_error


def test_scoreable_model_failure_is_not_reclassified_by_observer():
  model_error = ScoreableModelError(
      error_kind="content_filter",
      detail="source-owned content policy failure",
  )
  recorded = []

  def model_failure_observer(_response):
    raise model_error

  observed_class = build_observed_openhands_llm_class(
      _FakeLLM,
      model_failure_observer,
      on_error=recorded.append,
  )

  with pytest.raises(ScoreableModelError) as caught:
    observed_class(object()).completion([])
  assert caught.value is model_error
  assert recorded == [model_error]


def test_sdk_content_policy_exception_cannot_be_hidden_by_agent_retry():
  sdk_error_type = type("LLMContentPolicyViolationError", (RuntimeError,), {})
  sdk_error_type.__module__ = "openhands.sdk.llm.exceptions.types"

  class _ContentPolicyLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise sdk_error_type("provider prose is not classification authority")

  observed_class = build_observed_openhands_llm_class(
      _ContentPolicyLLM,
      lambda _response: None,
      recovered_sdk_error_types={"content_policy": sdk_error_type},
  )

  with pytest.raises(ScoreableModelError) as caught:
    observed_class(object()).completion([])
  assert caught.value.error_kind == "content_filter"
  assert (
      provider_infra_disposition_from_exception(caught.value, provider="google")
      is None
  )


def test_sdk_malformed_history_cannot_be_hidden_by_condensation_retry():
  sdk_error_type = type(
      "LLMMalformedConversationHistoryError", (RuntimeError,), {}
  )
  sdk_error_type.__module__ = "openhands.sdk.llm.exceptions.types"
  failure = sdk_error_type("provider prose is not classification authority")

  class _MalformedHistoryLLM(_FakeLLM):

    def responses(self, *args, **kwargs):
      del args, kwargs
      raise failure

  observed_class = build_observed_openhands_llm_class(
      _MalformedHistoryLLM,
      lambda _response: None,
      recovered_sdk_error_types={"malformed_history": sdk_error_type},
  )

  with pytest.raises(UnscoredExecutionError) as caught:
    observed_class(object()).responses([])
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_malformed_conversation_history",
      "phase": "openhands_model_call",
  }


def test_sdk_error_name_and_module_without_class_identity_have_no_authority():
  admitted_type = type(
      "LLMMalformedConversationHistoryError", (RuntimeError,), {}
  )
  admitted_type.__module__ = "openhands.sdk.llm.exceptions.types"
  spoof_type = type("LLMMalformedConversationHistoryError", (RuntimeError,), {})
  spoof_type.__module__ = "openhands.sdk.llm.exceptions.types"
  failure = spoof_type("same name and module, different class identity")

  class _SpoofedHistoryLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise failure

  observed_class = build_observed_openhands_llm_class(
      _SpoofedHistoryLLM,
      lambda _response: None,
      recovered_sdk_error_types={"malformed_history": admitted_type},
  )

  with pytest.raises(spoof_type) as caught:
    observed_class(object()).completion([])
  assert caught.value is failure


def test_pinned_sdk_malformed_history_identity_is_mapped():
  sdk_exceptions = pytest.importorskip("openhands.sdk.llm.exceptions")
  failure = sdk_exceptions.LLMMalformedConversationHistoryError()

  class _PinnedMalformedHistoryLLM(_FakeLLM):

    def completion(self, *args, **kwargs):
      del args, kwargs
      raise failure

  observed_class = build_observed_openhands_llm_class(
      _PinnedMalformedHistoryLLM, lambda _response: None
  )

  with pytest.raises(UnscoredExecutionError) as caught:
    observed_class(object()).completion([])
  assert caught.value.error_kind == "openhands_malformed_conversation_history"


def test_parallel_calls_and_unknown_values_do_not_leak_content():
  secret_text = "OPENHANDS_MODEL_TEXT_MUST_NOT_ENTER_DIAGNOSTICS"
  secret_type = "unknown-type-containing-secret"
  secret_finish = "unknown-finish-containing-secret"
  secret_identifier = "provider-model-request-id-must-not-enter-diagnostics"
  response = _chat_response(
      finish_reason=secret_finish,
      content=[
          {"type": "text", "text": secret_text},
          {"type": "image", "image_urls": [secret_text]},
          {"type": secret_type, "payload": secret_text},
      ],
      tool_calls=[
          {"name": "first", "arguments": secret_text},
          {"name": "second", "arguments": secret_text},
      ],
  )
  response.raw_response.update({
      "id": secret_identifier,
      "model": secret_identifier,
      "request_id": secret_identifier,
  })

  diagnostics = summarize_openhands_llm_response(response)

  assert diagnostics["llm_response_api"] == "chat_completion"
  assert diagnostics["llm_response_shape"] == "tool_calls"
  assert diagnostics["llm_finish_reason"] == "other"
  assert diagnostics["llm_content_part_types"] == {
      "text": 1,
      "image": 1,
      "other": 1,
  }
  assert diagnostics["llm_tool_calls"] == 2
  serialized = json.dumps(diagnostics)
  assert secret_text not in serialized
  assert secret_type not in serialized
  assert secret_finish not in serialized
  assert secret_identifier not in serialized


def test_structural_counts_are_capped_and_fixed_schema():
  response = _chat_response(
      content=[{"type": "text", "text": "ignored"}]
      * (MAX_RESPONSE_DIAGNOSTIC_ITEMS + 10),
      tool_calls=[object()] * (MAX_RESPONSE_DIAGNOSTIC_ITEMS + 10),
  )

  diagnostics = summarize_openhands_llm_response(response)

  assert diagnostics["llm_content_parts"] == MAX_RESPONSE_DIAGNOSTIC_ITEMS
  assert diagnostics["llm_content_parts_truncated"] is True
  assert diagnostics["llm_tool_calls"] == MAX_RESPONSE_DIAGNOSTIC_ITEMS
  assert diagnostics["llm_tool_calls_truncated"] is True
  assert set(diagnostics["llm_content_part_types"]) == {
      "text",
      "image",
      "other",
  }


def test_empty_chat_completion_is_not_misidentified_as_an_unknown_api():
  response = _chat_response(content=[], tool_calls=[])
  response.raw_response = {"choices": []}

  diagnostics = summarize_openhands_llm_response(response)

  assert diagnostics["llm_response_api"] == "chat_completion"
  assert diagnostics["llm_response_shape"] == "empty"
  assert diagnostics["llm_finish_reason"] is None


def test_responses_api_status_and_output_types_are_structural_only():
  secret = "secret-output-payload"
  response = SimpleNamespace(
      message=SimpleNamespace(
          content=[],
          tool_calls=None,
          reasoning_content=None,
          thinking_blocks=[],
          responses_reasoning_item=object(),
      ),
      raw_response={
          "status": "incomplete",
          "incomplete_details": {"reason": "max_output_tokens"},
          "output": [
              {"type": "message", "content": secret},
              {"type": "reasoning", "summary": secret},
              {"type": "novel-secret-type", "payload": secret},
          ],
      },
  )

  diagnostics = summarize_openhands_llm_response(response)

  assert diagnostics["llm_response_api"] == "responses"
  assert diagnostics["llm_response_shape"] == "reasoning_only"
  assert diagnostics["llm_finish_reason"] == "max_output_tokens"
  assert diagnostics["llm_response_status"] == "incomplete"
  assert diagnostics["llm_output_part_types"] == {
      "message": 1,
      "function_call": 0,
      "reasoning": 1,
      "other": 1,
  }
  assert secret not in json.dumps(diagnostics)


def test_failed_responses_status_with_content_is_unscored():
  """A failed Responses object must not become a scored answer.
  The source failure status remains authoritative even when OpenHands
  normalization produces nonempty content."""
  response = SimpleNamespace(
      message=SimpleNamespace(
          content=[{"type": "text", "text": "}"}],
          tool_calls=None,
          reasoning_content=None,
          thinking_blocks=[],
          responses_reasoning_item=None,
      ),
      raw_response={
          "status": "failed",
          "output": [{"type": "message", "content": "}"}],
      },
  )

  diagnostics = summarize_openhands_llm_response(response)

  assert diagnostics["llm_response_api"] == "responses"
  assert diagnostics["llm_response_status"] == "failed"
  assert diagnostics["llm_response_shape"] == "content"
  with pytest.raises(UnscoredExecutionError) as caught:
    _enforce_openhands_llm_response_diagnostics(
        diagnostics, require_terminal_output=True
    )
  assert caught.value.error_kind == "openhands_model_failure"


def test_condensation_completion_uses_the_responses_protocol():
  """OpenAI condensation calls completion(); it must stay on Responses."""
  observed_class = build_observed_openhands_llm_class(_FakeLLM, lambda _r: None)
  llm = observed_class(object(), responses_mode=True)

  llm.completion(["summarize"])

  assert [call[0] for call in llm.calls] == ["responses"]
  chat_llm = observed_class(object())
  chat_llm.completion(["summarize"])
  assert [call[0] for call in chat_llm.calls] == ["completion"]
