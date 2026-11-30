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

"""Recover empty summaries while preserving the pinned condenser's policy."""

from __future__ import annotations

import inspect
import logging
from types import SimpleNamespace

import pytest

pytest.importorskip("openhands.sdk")

from litellm import ModelResponse
from litellm import ServiceUnavailableError
from openhands.sdk import Agent
from openhands.sdk import Conversation
from openhands.sdk import LLM
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.base import CondenserBase
from openhands.sdk.context.condenser.base import NoCondensationAvailableException
from openhands.sdk.context.view import View
from openhands.sdk.event.condenser import Condensation
from openhands.sdk.event.condenser import CondensationRequest
from openhands.sdk.event.llm_convertible.message import MessageEvent
from openhands.sdk.llm import Message
from openhands.sdk.llm import TextContent
from openhands.sdk.llm.exceptions import FunctionCallValidationError
from openhands.sdk.llm.exceptions import LLMContextWindowExceedError

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openhands.backend import _build_openhands_agent_with_shared_llm
from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime
from multiverse.harnesses.openhands.diagnostics import build_observed_openhands_llm_class
from multiverse.utils.model_utils import register_openrouter_reasoning_models

FACT = "Remember cobalt orchard and 731 units."
MODEL = "openrouter/moonshotai/kimi-k3"


def _events():
  return [
      MessageEvent(
          source="user" if i % 2 == 0 else "agent",
          llm_message=Message(
              role="user" if i % 2 == 0 else "assistant",
              content=[TextContent(text=FACT if i == 2 else "Checkpoint.")],
          ),
      )
      for i in range(24)
  ]


def _response(text, finish="stop", reasoning=None):
  return ModelResponse(
      model=MODEL,
      choices=[{
          "index": 0,
          "finish_reason": finish,
          "message": {
              "role": "assistant",
              "content": text,
              "reasoning_content": reasoning,
          },
      }],
      usage={"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
  )


def _llm(observed=True, before_call=None):
  register_openrouter_reasoning_models()
  runtime = OpenHandsTurnRuntime(turn_deadline=60, max_model_calls=10)
  runtime._action_provider = "openrouter"
  llm_class = (
      build_observed_openhands_llm_class(
          LLM,
          runtime._record_llm_response_diagnostics,
          before_call=before_call or runtime._record_model_call_start,
          on_error=runtime._model_failures.record,
          chat_request_overrides={"reasoning_effort": "high"},
      )
      if observed
      else LLM
  )
  return runtime, llm_class(
      model=MODEL, api_key="offline-placeholder", num_retries=1
  )


def _agent(llm, agent_class=SimpleNamespace):
  agent = _build_openhands_agent_with_shared_llm(
      agent_class=agent_class,
      condenser_class=LLMSummarizingCondenser,
      llm=llm,
      mcp_config={},
  )
  agent.condenser.max_size = 12
  return agent


@pytest.mark.parametrize(
    "text,finish,reasoning",
    [
        (FACT, "stop", None),
        (f" \n{FACT}\n ", "stop", None),
        ("Partial summary", "length", None),
        (
            [
                {"type": "text", "text": "First block"},
                {"type": "text", "text": "Second block"},
            ],
            "stop",
            None,
        ),
    ],
)
def test_summary_acceptance_and_extraction_match_stock(
    monkeypatch, text, finish, reasoning
):
  native_generate = inspect.unwrap(
      LLMSummarizingCondenser._generate_condensation
  )
  source = inspect.getsource(native_generate)
  assert "first_content = llm_response.message.content[0]" in source
  assert "validated_summary" not in source
  calls = []

  def transport(self, **kwargs):
    calls.append(kwargs)
    return _response("" if isinstance(text, list) else text, finish, reasoning)

  if isinstance(text, list):
    # Exercise the SDK content blocks consumed by the condenser, without
    # pretending the LiteLLM chat transport accepts list-valued output text.
    original_build = LLM._build_completion_result

    def build_result(self, response):
      result = original_build(self, response)
      result.message.content = [TextContent(text=part["text"]) for part in text]
      return result

    monkeypatch.setattr(LLM, "_build_completion_result", build_result)

  monkeypatch.setattr(LLM, "_transport_call", transport)
  view = View.from_events(_events())
  _, stock_llm = _llm(observed=False)
  stock_condenser = LLMSummarizingCondenser(llm=stock_llm, max_size=12)
  # Earlier cases may have installed both wrappers. Restore the generator
  # during the baseline so it really executes the original SDK behavior.
  native_condense = inspect.unwrap(LLMSummarizingCondenser.condense)
  with monkeypatch.context() as stock_patch:
    stock_patch.setattr(
        LLMSummarizingCondenser, "_generate_condensation", native_generate
    )
    stock = native_condense(stock_condenser, view, stock_llm)
  runtime, llm = _llm()
  with runtime._model_failures.capture_turn(provider="openrouter"):
    actual = _agent(llm).condenser.condense(view, llm)
  runtime._model_failures.raise_if_failed()
  assert isinstance(actual, Condensation) and isinstance(stock, Condensation)
  assert actual.summary == stock.summary
  if isinstance(text, list):
    assert actual.summary == text[0]["text"]
  assert actual.forgotten_event_ids == stock.forgotten_event_ids
  assert actual.summary_offset == stock.summary_offset
  assert runtime._model_call_count() == 1
  assert len(calls) == 2
  assert calls[1]["reasoning_effort"] == "high"


@pytest.mark.parametrize(
    "text,finish,reasoning",
    [
        (None, "stop", None),
        ("", "stop", None),
        (" \n\t", "stop", None),
        (None, "stop", "private reasoning"),
        ("", "length", None),
    ],
)
def test_empty_summary_keeps_original_view(
    monkeypatch, text, finish, reasoning
):
  monkeypatch.setattr(
      LLM,
      "_transport_call",
      lambda self, **kwargs: _response(text, finish, reasoning),
  )
  events = _events()
  before = [event.model_dump() for event in events]
  view = View.from_events(events)
  native_generate = inspect.unwrap(
      LLMSummarizingCondenser._generate_condensation
  )
  _, stock_llm = _llm(observed=False)
  native_condense = inspect.unwrap(LLMSummarizingCondenser.condense)
  with monkeypatch.context() as stock_patch:
    stock_patch.setattr(
        LLMSummarizingCondenser, "_generate_condensation", native_generate
    )
    stock = native_condense(
        LLMSummarizingCondenser(llm=stock_llm, max_size=12), view, stock_llm
    )
  assert isinstance(stock, Condensation)
  assert len(stock.forgotten_event_ids) == 19

  runtime, llm = _llm()
  with runtime._model_failures.capture_turn(provider="openrouter"):
    actual = _agent(llm).condenser.condense(view, llm)
  runtime._model_failures.raise_if_failed()
  assert actual is view
  assert len(actual) == 24
  assert [event.model_dump() for event in actual.events] == before
  assert runtime._model_call_count() == 1


@pytest.mark.parametrize("recover", [True, False])
def test_empty_summary_uses_native_hard_reset(monkeypatch, recover):
  runtime, llm = _llm()
  condenser = _agent(llm).condenser
  view = View.from_events([*_events(), CondensationRequest()])
  before = [event.model_dump() for event in view.events]
  calls = []

  def transport(self, **kwargs):
    calls.append(kwargs)
    return _response(FACT if recover and len(calls) > 1 else " \n")

  monkeypatch.setattr(LLM, "_transport_call", transport)
  with runtime._model_failures.capture_turn(provider="openrouter"):
    if recover:
      result = condenser.condense(view, llm)
      assert isinstance(result, Condensation)
      assert result.summary == FACT
    else:
      with pytest.raises(
          NoCondensationAvailableException, match="no visible text"
      ):
        condenser.condense(view, llm)
  # A missing summary is not a swallowed provider exception. Native recovery
  # succeeds or raises its own failure; neither may fabricate a provider error.
  runtime._model_failures.raise_if_failed()
  assert [event.model_dump() for event in view.events] == before
  assert len(calls) == (
      2 if recover else 1 + condenser.hard_context_reset_max_retries
  )
  assert runtime._model_call_count() == len(calls)


@pytest.mark.parametrize("recover", [True, False])
def test_hard_reset_follows_native_recovery_and_preserves_infra_failure(
    monkeypatch, recover
):
  runtime, llm = _llm()
  condenser = _agent(llm).condenser
  view = View.from_events([*_events(), CondensationRequest()])
  calls = []
  failure = ServiceUnavailableError(
      message="Provider unavailable", llm_provider="openrouter", model=MODEL
  )

  def transport(self, **kwargs):
    calls.append(kwargs)
    if recover and len(calls) > 1:
      return _response(FACT)
    raise failure

  monkeypatch.setattr(LLM, "_transport_call", transport)
  with runtime._model_failures.capture_turn(provider="openrouter"):
    if recover:
      result = condenser.condense(view, llm)
      assert isinstance(result, Condensation)
      assert result.summary == FACT
    else:
      with pytest.raises(NoCondensationAvailableException):
        condenser.condense(view, llm)
  if recover:
    runtime._model_failures.raise_if_failed()
    assert len(calls) == 2
  else:
    with pytest.raises(EvaluationDispositionError) as caught:
      runtime._model_failures.raise_if_failed()
    assert caught.value.disposition == "transient_infra"
    assert caught.value.http_status == 503
    assert len(calls) == 1 + condenser.hard_context_reset_max_retries
  assert runtime._model_call_count() == len(calls)


@pytest.mark.parametrize(
    "error_type", [FunctionCallValidationError, LLMContextWindowExceedError]
)
def test_exhausted_condensation_latches_exact_sdk_recovery_error(
    monkeypatch, error_type
):
  runtime, llm = _llm()
  condenser = _agent(llm).condenser
  view = View.from_events([*_events(), CondensationRequest()])
  failure = error_type("Provider failure survived native recovery")

  def transport(self, **kwargs):
    raise failure

  monkeypatch.setattr(LLM, "_transport_call", transport)
  with runtime._model_failures.capture_turn(provider="openrouter"):
    with pytest.raises(NoCondensationAvailableException):
      condenser.condense(view, llm)

  with pytest.raises(UnscoredExecutionError) as caught:
    runtime._model_failures.raise_if_failed()
  assert type(caught.value.__cause__) is error_type
  assert str(caught.value.__cause__) == str(failure)


@pytest.mark.parametrize(
    "summary_mode", ["length", "empty", "whitespace", "missing", "exception"]
)
@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_full_runtime_preserves_native_summary_acceptance_or_recovery(
    monkeypatch, tmp_path, summary_mode, log_level, caplog, capsys
):
  caplog.set_level(log_level, logger="multiverse.harnesses.openhands.backend")
  monkeypatch.setenv("OPENHANDS_MODEL", MODEL)
  monkeypatch.setenv("OPENHANDS_API_KEY", "offline-placeholder")
  runtime, llm = _llm()
  agent = _agent(llm, Agent)
  conversation = Conversation(
      agent=agent, workspace=tmp_path, visualizer=None, max_iteration_per_run=3
  )
  calls = []

  def transport(self, **kwargs):
    calls.append(kwargs)
    assert len(calls) <= 2
    if len(calls) == 1:
      if summary_mode == "exception":
        raise RuntimeError("Native condenser can recover this SDK failure")
      return _response(
          {
              "length": "Partial summary",
              "empty": "",
              "whitespace": " \n\t",
              "missing": None,
          }[summary_mode],
          "length" if summary_mode == "length" else "stop",
      )
    messages = str(kwargs["messages"])
    if summary_mode == "length":
      assert "Partial summary" in messages
      assert FACT not in messages
    else:
      assert FACT in messages
    return _response("Completed the report.")

  try:
    runtime.llm, runtime.agent, runtime.conversation = llm, agent, conversation
    conversation.send_message("Initialize.")
    for event in _events():
      conversation._on_event(event)
    monkeypatch.setattr(LLM, "_transport_call", transport)
    assert runtime.execute("Finish the report.") == "Completed the report."
    stdout = capsys.readouterr().out
    assert "Finish the report." not in stdout
    assert "Completed the report." not in stdout
    diagnostics = "\n".join(
        record.getMessage()
        for record in caplog.records
        if record.name == "multiverse.harnesses.openhands.backend"
    )
    assert ("Finish the report." in diagnostics) == (log_level == logging.DEBUG)
    assert ("Completed the report." in diagnostics) == (
        log_level == logging.DEBUG
    )
    assert len(calls) == runtime._model_call_count() == 2
    condensations = [
        event
        for event in conversation.state.events
        if isinstance(event, Condensation)
    ]
    assert len(condensations) == int(summary_mode == "length")
  finally:
    conversation.close()


def test_main_agent_truncation_still_fails(monkeypatch):
  runtime, llm = _llm()
  monkeypatch.setattr(
      LLM,
      "_transport_call",
      lambda self, **kwargs: _response("Partial", "length"),
  )
  with runtime._model_failures.capture_turn(provider="openrouter"):
    with pytest.raises(ScoreableModelError, match="output limit"):
      llm.completion([Message(role="user", content=[TextContent(text="Act.")])])
  with pytest.raises(ScoreableModelError) as caught:
    runtime._model_failures.raise_if_failed()
  assert caught.value.error_kind == "output_limit"
  assert runtime._model_call_count() == 1


def test_native_soft_recovery_does_not_erase_typed_multiverse_failure(
    monkeypatch,
):
  runtime, llm = _llm()
  failure = UnscoredExecutionError(
      error_kind="model_call_budget",
      phase="openhands_model_call",
      detail="Budget accounting refused this call",
  )

  def refuse_call(self, **kwargs):
    raise failure

  monkeypatch.setattr(LLM, "_transport_call", refuse_call)
  view = View.from_events(_events())
  with runtime._model_failures.capture_turn(provider="openrouter"):
    assert _agent(llm).condenser.condense(view, llm) is view
  with pytest.raises(UnscoredExecutionError) as caught:
    runtime._model_failures.raise_if_failed()
  assert caught.value is failure
  assert runtime._model_call_count() == 1


def test_native_soft_recovery_cannot_hide_call_accounting_failure(monkeypatch):
  failure = RuntimeError("Call accounting failed before provider invocation")

  def broken_counter():
    raise failure

  runtime, llm = _llm(before_call=broken_counter)

  def unexpected_transport(self, **kwargs):
    pytest.fail("An uncounted provider call must not start")

  monkeypatch.setattr(LLM, "_transport_call", unexpected_transport)
  view = View.from_events(_events())
  with runtime._model_failures.capture_turn(provider="openrouter"):
    assert _agent(llm).condenser.condense(view, llm) is view
  with pytest.raises(UnscoredExecutionError) as caught:
    runtime._model_failures.raise_if_failed()
  assert caught.value.__cause__ is failure
  assert runtime._model_call_count() == 0


def test_repeated_factory_keeps_native_condenser_kind_and_round_trip():
  _, llm = _llm(observed=False)
  native = LLMSummarizingCondenser(llm=llm, max_size=12)
  expected = native.model_dump()
  first = _agent(llm).condenser
  wrapper = type(first).condense
  generate_wrapper = type(first)._generate_condensation
  second = _agent(llm).condenser
  assert type(first) is type(second) is LLMSummarizingCondenser
  assert type(second).condense is wrapper
  assert type(second)._generate_condensation is generate_wrapper
  assert first.model_dump() == second.model_dump() == expected
  restored = CondenserBase.model_validate(first.model_dump())
  assert type(restored) is LLMSummarizingCondenser
  assert restored.model_dump() == expected


@pytest.mark.parametrize("alias", ["gpt_oss_120b", "kimi_k3"])
def test_declared_sampling_reaches_action_and_native_condenser(
    monkeypatch, alias
):
  from dataclasses import replace
  import json

  import httpx

  from multiverse.harnesses.openhands.backend import build_openhands_llm_options
  from multiverse.model_registry.model_config import get_model_configuration

  info = replace(get_model_configuration(alias), default_temperature=0.0)
  wire = f"{info.provider}/{info.name}"
  register_openrouter_reasoning_models()
  captured = []

  def send(self, request, **kwargs):
    assert request.url.host == "openrouter.offline.invalid"
    body = json.loads(request.content)
    captured.append(body)
    return httpx.Response(
        200,
        request=request,
        json={
            "id": "offline",
            "object": "chat.completion",
            "created": 0,
            "model": info.name,
            "choices": [{
                "index": 0,
                "finish_reason": "stop",
                "message": {"role": "assistant", "content": FACT},
            }],
            "usage": {
                "prompt_tokens": 10,
                "completion_tokens": 2,
                "total_tokens": 12,
            },
        },
    )

  monkeypatch.setattr(httpx.Client, "send", send)
  llm = LLM(
      model=wire,
      api_key="offline-only",
      base_url="https://openrouter.offline.invalid/api/v1",
      **build_openhands_llm_options(wire, info),
  )
  llm.completion(
      messages=[
          Message(role="user", content=[TextContent(text="Check item A.")])
      ]
  )
  _agent(llm).condenser.condense(View.from_events(_events()), llm)
  assert len(captured) == 2
  assert all(body["temperature"] == 0.0 for body in captured)
