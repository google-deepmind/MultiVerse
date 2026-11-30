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

"""Exercise the patched OpenHands SDK from provider output to the next request."""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("openhands.sdk")

from openai.types.responses import ResponseFunctionToolCall  # noqa: E402
from openai.types.responses import ResponseOutputMessage  # noqa: E402
from openai.types.responses import ResponseReasoningItem  # noqa: E402
from openhands.sdk import LLM  # noqa: E402
from openhands.sdk.agent.agent import Agent  # noqa: E402
from openhands.sdk.agent.response_dispatch import ResponseDispatchMixin  # noqa: E402
from openhands.sdk.context.view import View  # noqa: E402
from openhands.sdk.event import ActionEvent  # noqa: E402
from openhands.sdk.event import AgentErrorEvent  # noqa: E402
from openhands.sdk.event import Condensation  # noqa: E402
from openhands.sdk.event import Event  # noqa: E402
from openhands.sdk.event import LLMConvertibleEvent  # noqa: E402
from openhands.sdk.event import MessageEvent  # noqa: E402
from openhands.sdk.event import ObservationEvent  # noqa: E402
from openhands.sdk.llm import Message  # noqa: E402
from openhands.sdk.llm import TextContent  # noqa: E402
from openhands.sdk.llm.options.responses_options import select_responses_options  # noqa: E402
from openhands.sdk.mcp.definition import MCPToolObservation  # noqa: E402
from openhands.sdk.security.risk import SecurityRisk  # noqa: E402
from openhands.sdk.tool.schema import Action  # noqa: E402


def provider_output():
  return [
      {
          "type": "reasoning",
          "id": "rs_a",
          "summary": [],
          "encrypted_content": "opaque-a",
      },
      {
          "type": "message",
          "id": "msg_a",
          "role": "assistant",
          "status": "completed",
          "phase": "commentary",
          "content": [
              {"type": "output_text", "text": "Checking.", "annotations": []}
          ],
      },
      {
          "type": "function_call",
          "id": "fc_a",
          "call_id": "call_a",
          "name": "lookup",
          "arguments": '{"query":"A"}',
          "status": "completed",
      },
      {
          "type": "reasoning",
          "id": "rs_b",
          "summary": [],
          "encrypted_content": "opaque-b",
      },
      {
          "type": "function_call",
          "id": "fc_b",
          "call_id": "call_b",
          "name": "lookup",
          "arguments": '{"query":"B"}',
          "status": "completed",
      },
  ]


class LookupAction(Action):
  query: str


class DispatchAgent(ResponseDispatchMixin):
  """Use real SDK dispatch/validation; replace only external tool execution."""

  _get_action_event = Agent._get_action_event
  _emit_tool_error = Agent._emit_tool_error
  tools_map = {
      "lookup": SimpleNamespace(
          name="lookup",
          annotations=None,
          action_type=LookupAction,
          action_from_arguments=LookupAction.model_validate,
      )
  }

  @staticmethod
  def _extract_security_risk(*_args):
    return SecurityRisk.UNKNOWN

  @staticmethod
  def _extract_summary(*_args, **_kwargs):
    return None

  @staticmethod
  def _should_evaluate_with_critic(_action):
    return False

  @staticmethod
  def _requires_user_confirmation(_state, _actions):
    return False

  @staticmethod
  def _maybe_emit_vllm_tokens(*_args):
    pass

  def _execute_actions(self, _conversation, actions, on_event):
    for action in reversed(actions):
      on_event(
          ObservationEvent(
              action_id=action.id,
              tool_name=action.tool_name,
              tool_call_id=action.tool_call_id,
              observation=MCPToolObservation(
                  tool_name=action.tool_name,
                  content=[TextContent(text="found")],
              ),
          )
      )

  async def _aexecute_actions(self, conversation, actions, on_event):
    self._execute_actions(conversation, actions, on_event)


def dispatch(output, *, asynchronous=False, response_id="resp_a"):
  message = Message.from_llm_responses_output(output)
  events = []
  args = (
      message,
      SimpleNamespace(id=response_id),
      None,
      SimpleNamespace(security_analyzer=None),
      events.append,
  )
  agent = DispatchAgent()
  if asynchronous:
    asyncio.run(agent._ahandle_tool_calls(*args))
  else:
    agent._handle_tool_calls(*args)
  return [Event.model_validate_json(e.model_dump_json()) for e in events]


def llm():
  return LLM(
      model="openai/gpt-5.4",
      api_key="test-only",
      reasoning_effort="high",
      caching_prompt=False,
      max_input_tokens=128000,
      max_output_tokens=4096,
  )


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    "failure",
    [
        None,
        "unknown_first",
        "unknown_second",
        "malformed_first",
        "invalid_second",
    ],
)
def test_full_dispatch_persistence_and_next_request(asynchronous, failure):
  output = provider_output()
  if failure == "unknown_first":
    output[2]["name"] = "missing"
  elif failure == "unknown_second":
    output[4]["name"] = "missing"
  elif failure == "malformed_first":
    output[2]["arguments"] = "{"
  elif failure == "invalid_second":
    output[4]["arguments"] = '{"other":1}'
  events = dispatch(output, asynchronous=asynchronous)
  actions = [e for e in events if isinstance(e, ActionEvent)]
  assert len(actions) == 2
  assert sum(isinstance(e, AgentErrorEvent) for e in events) == bool(failure)
  assert actions[0].responses_output_items is not None
  assert actions[1].responses_output_items is None
  slots = [
      i
      for i in actions[0].responses_output_items
      if i["type"] == "function_call"
  ]
  assert slots == [
      {
          "type": "function_call",
          "id": "fc_a",
          "call_id": "call_a",
          "status": "completed",
      },
      {
          "type": "function_call",
          "id": "fc_b",
          "call_id": "call_b",
          "status": "completed",
      },
  ]

  # Canonical records, including repaired malformed arguments, own replay.
  expected = copy.deepcopy(output)
  expected[2].update(actions[0].tool_call.to_responses_dict())
  expected[4].update(actions[1].tool_call.to_responses_dict())
  messages = LLMConvertibleEvent.events_to_messages(events)
  assert [m.role for m in messages] == ["assistant", "tool", "tool"]
  assert [m.tool_call_id for m in messages[1:]] == ["call_a", "call_b"]
  model = llm()
  if asynchronous:
    prepared = asyncio.run(
        model._aprepare_responses_params(messages, None, None, None, False, {})
    )
  else:
    prepared = model._prepare_responses_params(
        messages, None, None, None, False, {}
    )
  instructions, wire, tools, options, _ = prepared
  request = model._build_responses_call_kwargs(
      wire, instructions, tools, options
  )
  assert request["input"] == wire
  assert request["store"] is False
  assert "reasoning.encrypted_content" in request["include"]
  assert wire[:5] == expected
  assert [i["call_id"] for i in wire[5:]] == ["call_a", "call_b"]
  assert all(i["type"] == "function_call_output" for i in wire[5:])


@pytest.mark.parametrize("typed", [False, True])
def test_parser_retains_all_items_without_duplicate_arguments(typed):
  output = provider_output()
  classes = {
      "reasoning": ResponseReasoningItem,
      "message": ResponseOutputMessage,
      "function_call": ResponseFunctionToolCall,
  }
  items = (
      [classes[i["type"]].model_validate(i) for i in output]
      if typed
      else output
  )
  message = Message.from_llm_responses_output(items)
  message.tool_calls[0].arguments = '{"query":"canonical"}'
  message = Message.model_validate_json(message.model_dump_json())
  expected = copy.deepcopy(output)
  expected[2]["arguments"] = '{"query":"canonical"}'
  assert message.to_responses_value(vision_enabled=False) == expected
  assert '"arguments"' not in json.dumps(message.responses_output_items)
  assert output[2]["arguments"] == '{"query":"A"}'


@pytest.mark.parametrize("kind", ["text", "reasoning_only", "refusal"])
def test_message_event_preserves_responses_without_tools(kind):
  output = [provider_output()[0], provider_output()[1], provider_output()[3]]
  if kind == "reasoning_only":
    output.pop(1)
  elif kind == "refusal":
    output[1]["content"] = [{"type": "refusal", "refusal": "Cannot do that."}]
  message = Message.from_llm_responses_output(output)
  event = MessageEvent(
      source="agent", llm_message=message, llm_response_id="resp"
  )
  restored = Event.model_validate_json(event.model_dump_json())
  messages = LLMConvertibleEvent.events_to_messages([restored])
  assert messages[0].to_responses_value(vision_enabled=False) == output
  if kind == "refusal":
    assert messages[0].content[0].text == "Cannot do that."


def test_compaction_cannot_split_an_interleaved_error_batch():
  output = provider_output()
  output[2]["name"] = "missing"
  first = dispatch(output)
  assert isinstance(first[1], AgentErrorEvent)
  second_output = provider_output()
  for item in second_output:
    if item["type"] == "function_call":
      item["id"] += "_next"
      item["call_id"] += "_next"
  second = dispatch(second_output, response_id="resp_b")
  view = View.from_events(first + second)
  assert view.manipulation_indices == {0, len(first), len(first + second)}
  cut = view.manipulation_indices.find_next(2)
  assert cut == len(first)
  condensation = Condensation(
      forgotten_event_ids={e.id for e in view.events[:cut]},
      summary="First pair inspected.",
      summary_offset=0,
      llm_response_id="summary",
  )
  remaining = View.from_events(first + second + [condensation])
  assert [e.id for e in remaining.events[1:]] == [e.id for e in second]
  assert len(LLMConvertibleEvent.events_to_messages(remaining.events)) == 4


def test_chat_and_single_reasoning_replay_work_without_output_items():
  message = Message.from_llm_responses_output(provider_output())
  data = message.model_dump()
  data.pop("responses_output_items")
  without_items = Message.model_validate(data)
  wire = without_items.to_responses_value(vision_enabled=False)
  assert [i["type"] for i in wire] == [
      "reasoning",
      "message",
      "function_call",
      "function_call",
  ]
  assert wire[0]["id"] == "rs_b"
  assert (
      Message(
          role="assistant", content=[TextContent(text="Hello")]
      ).to_chat_dict(
          cache_enabled=False,
          vision_enabled=False,
          function_calling_enabled=True,
          force_string_serializer=True,
          send_reasoning_content=False,
      )[
          "content"
      ]
      == "Hello"
  )


def test_subscription_filter_does_not_mutate_persisted_history():
  message = Message.from_llm_responses_output(provider_output())
  original = message.model_dump_json()
  prepared = LLM._prepare_responses_messages(
      SimpleNamespace(is_subscription=True), [message]
  )
  assert prepared[0].responses_reasoning_item is None
  assert all(
      item["type"] != "reasoning" for item in prepared[0].responses_output_items
  )
  assert message.model_dump_json() == original


def test_stateless_reasoning_options_and_semantic_trace():
  options = select_responses_options(llm(), {}, include=None, store=None)
  assert options["store"] is False
  assert "reasoning.encrypted_content" in options["include"]
  from multiverse.harnesses.openhands.trace import _decode_openhands_native_messages

  messages = LLMConvertibleEvent.events_to_messages(dispatch(provider_output()))
  trace = _decode_openhands_native_messages(messages)
  assert trace[0]["narration"] == "Checking."
  assert len(trace[0]["calls"]) == 2
  assert "opaque-a" not in json.dumps(trace)
  assert "opaque-b" not in json.dumps(trace)


def test_responses_output_survives_message_and_parallel_event_persistence():
  responses_output = [
      {
          "type": "reasoning",
          "id": "rs_replay_1",
          "summary": [{"type": "summary_text", "text": "first"}],
          "encrypted_content": "opaque-replay-1",
          "status": "completed",
      },
      {
          "type": "message",
          "id": "msg_replay_1",
          "role": "assistant",
          "status": "completed",
          "phase": "commentary",
          "content": [
              {
                  "type": "output_text",
                  "text": "checking",
                  "annotations": [],
                  "logprobs": [],
              },
              {"type": "refusal", "refusal": "not this part"},
          ],
      },
      {
          "type": "custom_tool_call",
          "id": "ct_replay_1",
          "call_id": "custom_replay_1",
          "name": "shell",
          "input": "pwd",
      },
      {
          "type": "function_call",
          "id": "fc_replay_1",
          "call_id": "call_replay_1",
          "name": "lookup",
          "arguments": '{"source":"provider"}',
          "status": "completed",
      },
      {
          "type": "reasoning",
          "id": "rs_replay_2",
          "summary": [{"type": "summary_text", "text": "second"}],
          "encrypted_content": "opaque-replay-2",
          "status": "completed",
      },
      {
          "type": "function_call",
          "id": "fc_replay_2",
          "call_id": "call_replay_2",
          "name": "lookup",
          "arguments": '{"key":"B"}',
          "status": "completed",
      },
  ]
  message = Message.from_llm_responses_output(responses_output)
  canonical_calls = list(message.tool_calls or [])
  canonical_calls[0] = canonical_calls[0].model_copy(
      update={"arguments": '{"canonical":true}'}
  )
  message = message.model_copy(update={"tool_calls": canonical_calls})
  message = Message.model_validate_json(message.model_dump_json())

  expected_output = copy.deepcopy(responses_output)
  expected_output[3]["arguments"] = '{"canonical":true}'
  replayed_output = message.to_responses_value(vision_enabled=False)
  assert replayed_output == expected_output

  response_events = [
      ActionEvent(
          thought=[],
          responses_reasoning_item=(
              message.responses_reasoning_item if index == 0 else None
          ),
          responses_output_items=(
              message.responses_output_items if index == 0 else None
          ),
          tool_name=tool_call.name,
          tool_call_id=tool_call.id,
          tool_call=tool_call,
          llm_response_id="response-replay-order",
      )
      for index, tool_call in enumerate(canonical_calls)
  ]
  response_events = [
      ActionEvent.model_validate_json(event.model_dump_json())
      for event in response_events
  ]
  reconstructed = LLMConvertibleEvent.events_to_messages(response_events)

  assert len(reconstructed) == 1
  assert (
      reconstructed[0].to_responses_value(vision_enabled=False)
      == expected_output
  )


def test_orphan_function_slots_do_not_replay_stale_calls():
  message = Message.from_llm_responses_output(provider_output())
  message.tool_calls = message.tool_calls[:1]
  wire = message.to_responses_value(vision_enabled=False)
  calls = [item for item in wire if item["type"] == "function_call"]
  assert [item["call_id"] for item in calls] == ["call_a"]
  assert calls[0]["status"] == "completed"
