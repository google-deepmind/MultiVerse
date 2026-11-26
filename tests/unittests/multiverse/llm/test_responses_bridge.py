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

"""The Responses bridge keeps every output item behind one chat choice."""

import asyncio
from unittest.mock import AsyncMock
from unittest.mock import patch

from google.adk.models.lite_llm import _model_response_to_generate_content_response
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.llm_request import LlmRequest
from google.genai import types as genai_types
from litellm.types.llms.openai import ResponsesAPIResponse
import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.llm.chat_completions import parse_chat_response
from multiverse.llm.litellm_client import LiteLLMClient
from multiverse.llm.messages import HumanMessage
from multiverse.llm.responses_bridge import ResponsesBridge

_REASONING = {
    "type": "reasoning",
    "id": "rs_1",
    "summary": [{"type": "summary_text", "text": "plan"}],
    "encrypted_content": "opaque-1",
}


def _text(*texts, item_id="msg_1"):
  return {
      "type": "message",
      "id": item_id,
      "role": "assistant",
      "status": "completed",
      "content": [
          {"type": "output_text", "text": text, "annotations": []}
          for text in texts
      ],
  }


def _call(call_id, name, arguments='{"key": 1}'):
  return {
      "type": "function_call",
      "id": f"fc_{call_id}",
      "call_id": call_id,
      "name": name,
      "arguments": arguments,
      "status": "completed",
  }


def _response(output, status="completed", incomplete=None, error=None):
  return ResponsesAPIResponse(**{
      "id": "resp_1",
      "created_at": 0,
      "model": "gpt-test",
      "object": "response",
      "status": status,
      "incomplete_details": incomplete,
      "error": error,
      "output": output,
      "parallel_tool_calls": True,
      "tool_choice": "auto",
      "tools": [],
      "usage": {
          "input_tokens": 10,
          "output_tokens": 5,
          "total_tokens": 15,
          "input_tokens_details": {"cached_tokens": 3},
          "output_tokens_details": {"reasoning_tokens": 2},
      },
  })


def _convert(output, bridge=None, **kwargs):
  return (bridge or ResponsesBridge()).to_chat_response(
      _response(output, **kwargs), "openai/gpt-test"
  )


def test_preamble_and_parallel_calls_reach_adk_and_llm_agent():
  converted = _convert([
      _REASONING,
      _text("Checking both."),
      _call("a", "get_a"),
      _call("b", "get_b"),
  ])

  assert len(converted.choices) == 1
  assert converted.choices[0].finish_reason == "tool_calls"
  assert converted.usage.prompt_tokens == 10
  assert converted.usage.completion_tokens == 5
  adk = _model_response_to_generate_content_response(converted)
  assert [
      (
          part.text,
          bool(part.thought),
          part.function_call and part.function_call.name,
      )
      for part in adk.content.parts
  ] == [
      ("plan", True, None),
      ("Checking both.", False, None),
      (None, False, "get_a"),
      (None, False, "get_b"),
  ]
  parsed = parse_chat_response(converted, provider="openai")
  assert parsed.content == "Checking both."
  assert [call["id"] for call in parsed.tool_calls] == ["a", "b"]


def test_multiple_text_parts_are_kept_in_order():
  converted = _convert([_text("first ", "second")])
  assert converted.choices[0].message.content == "first second"
  assert converted.choices[0].finish_reason == "stop"


@pytest.mark.parametrize(
    "kwargs,error_type,error_kind",
    [
        (
            {
                "status": "incomplete",
                "incomplete": {"reason": "max_output_tokens"},
            },
            ScoreableModelError,
            "output_limit",
        ),
        ({"status": None}, UnscoredExecutionError, "terminal_status_missing"),
        ({"status": "failed"}, UnscoredExecutionError, "model_call_failed"),
        (
            {"error": {"code": "server_error", "message": "x"}},
            UnscoredExecutionError,
            "terminal_metadata_conflict",
        ),
    ],
)
def test_non_normal_terminal_wins_over_truncated_call_json(
    kwargs, error_type, error_kind
):
  truncated = [_text("partial"), _call("a", "get_a", arguments='{"key": ')]
  with pytest.raises(error_type) as error:
    _convert(truncated, **kwargs)
  assert error.value.error_kind == error_kind


def test_refusal_is_a_policy_outcome_even_with_a_malformed_call():
  refusal = {
      "type": "message",
      "id": "msg_1",
      "role": "assistant",
      "status": "completed",
      "content": [{"type": "refusal", "refusal": "no"}],
  }
  with pytest.raises(ScoreableModelError) as error:
    _convert([refusal, _call("a", "get_a", arguments="{")])
  assert error.value.error_kind == "policy_block"


@pytest.mark.parametrize("arguments", ["", "{", "not json"])
def test_invalid_arguments_are_malformed_not_an_empty_call(arguments):
  with pytest.raises(ScoreableModelError) as error:
    _convert([_call("a", "get_a", arguments=arguments)])
  assert error.value.error_kind == "json_decode"


def _assistant_turn(converted):
  message = converted.choices[0].message
  return {
      "role": "assistant",
      "content": message.content,
      "tool_calls": (
          [
              {
                  "id": call.id,
                  "type": "function",
                  "function": {
                      "name": call.function.name,
                      # ADK re-serializes parsed arguments.
                      "arguments": '{"key": 1.0}',
                  },
              }
              for call in message.tool_calls or []
          ]
          or None
      ),
  }


def test_replay_returns_the_exact_provider_output_in_order():
  bridge = ResponsesBridge()
  output = [
      _REASONING,
      _text("before", item_id="msg_a"),
      _call("a", "get_a", arguments='{"key": 1.00}'),
      {**_REASONING, "id": "rs_2", "encrypted_content": "opaque-2"},
      _call("b", "get_b"),
      _text("after", item_id="msg_b"),
  ]
  converted = _convert(output, bridge=bridge)
  request = bridge.build_request({
      "model": "openai/gpt-test",
      "messages": [
          {"role": "user", "content": "question"},
          {
              **_assistant_turn(converted),
              "responses_output": converted._hidden_params[
                  "multiverse_responses_output"
              ],
          },
          {"role": "tool", "tool_call_id": "a", "content": "A"},
          {"role": "tool", "tool_call_id": "b", "content": "B"},
      ],
  })
  replayed = request["input"][1:-2]
  assert [(item["type"], item["id"]) for item in replayed] == [
      ("reasoning", "rs_1"),
      ("message", "msg_a"),
      ("function_call", "fc_a"),
      ("reasoning", "rs_2"),
      ("function_call", "fc_b"),
      ("message", "msg_b"),
  ]
  assert replayed[2]["arguments"] == '{"key": 1.00}'
  assert replayed[3]["encrypted_content"] == "opaque-2"


def _client():
  return LiteLLMClient(
      api_keys=["key"],
      model_name="openai/gpt-test",
      logical_provider="openai",
      responses_api=True,
  )


def _turn(n, text):
  return _response([
      {**_REASONING, "id": f"rs_{n}", "encrypted_content": f"opaque-{n}"},
      _text(text, item_id=f"msg_{n}"),
  ])


_FOUR_TURNS = [(1, "Done."), (2, "Done."), (3, "Middle."), (4, "Done.")]


def test_litellm_client_turns_own_their_output_under_pruning():
  """Keep turns 1 and 4 (both "Done."): each replays its own reasoning."""
  client = _client()
  answers, users = [], []
  with patch(
      "multiverse.llm.responses_bridge.litellm.responses",
      side_effect=[_turn(n, text) for n, text in _FOUR_TURNS]
      + [_response([_text("ok")])],
  ) as sent:
    history = []
    for n, _ in _FOUR_TURNS:
      users.append(HumanMessage(content=f"q{n}"))
      history.append(users[-1])
      answers.append(client.invoke(history))
      history.append(answers[-1])
    client.invoke([users[0], answers[0], users[3], answers[3], users[0]])
  replayed = sent.call_args_list[-1].kwargs["input"]
  assert [item.get("id") for item in replayed] == [
      None,
      "rs_1",
      "msg_1",
      None,
      "rs_4",
      "msg_4",
      None,
  ]
  assert replayed[4]["encrypted_content"] == "opaque-4"


def test_plain_assistant_message_cannot_borrow_provider_state():
  from multiverse.llm.messages import AIMessage

  client = _client()
  with patch(
      "multiverse.llm.responses_bridge.litellm.responses",
      side_effect=[_turn(1, "Done."), _response([_text("ok")])],
  ) as sent:
    client.invoke([HumanMessage(content="q")])
    client.invoke([
        HumanMessage(content="q"),
        AIMessage(content="Done."),
        HumanMessage(content="again"),
    ])
  replayed = sent.call_args_list[-1].kwargs["input"]
  assert replayed[1] == {
      "type": "message",
      "role": "assistant",
      "content": [{"type": "output_text", "text": "Done."}],
  }


def _adk_model():
  from multiverse.agents.adk_agent import _ResponsesAdkLiteLLMClient
  from multiverse.agents.adk_agent import _ResponsesLiteLlm

  model = _ResponsesLiteLlm(model="openai/gpt-test")
  model.llm_client = _ResponsesAdkLiteLLMClient()
  return model


async def _adk_generate(model, contents):
  request = LlmRequest(model="openai/gpt-test", contents=contents)
  return [r async for r in model.generate_content_async(request, stream=False)]


def _user(text):
  return genai_types.Content(role="user", parts=[genai_types.Part(text=text)])


def test_adk_turns_own_their_output_under_pruning():
  model = _adk_model()
  users = [_user(f"q{n}") for n, _ in _FOUR_TURNS]
  replies = []
  with patch(
      "multiverse.llm.responses_bridge.litellm.aresponses",
      AsyncMock(
          side_effect=[_turn(n, text) for n, text in _FOUR_TURNS]
          + [_response([_text("ok")])]
      ),
  ) as sent:
    history = []
    for user in users:
      history.append(user)
      [reply] = asyncio.run(_adk_generate(model, history))
      replies.append(reply.content)
      history.append(reply.content)
    asyncio.run(
        _adk_generate(
            model, [users[0], replies[0], users[3], replies[3], users[0]]
        )
    )
  replayed = sent.call_args_list[-1].kwargs["input"]
  assert [item.get("id") for item in replayed] == [
      None,
      "rs_1",
      "msg_1",
      None,
      "rs_4",
      "msg_4",
      None,
  ]


def test_adk_tool_turn_round_trip_replays_the_produced_turn():
  model = _adk_model()
  first = _response([_REASONING, _text("Checking."), _call("a", "get_a")])
  with patch(
      "multiverse.llm.responses_bridge.litellm.aresponses",
      AsyncMock(side_effect=[first, _response([_text("done")])]),
  ) as sent:
    [reply] = asyncio.run(_adk_generate(model, [_user("q")]))
    tool_result = genai_types.Content(
        role="user",
        parts=[
            genai_types.Part(
                function_response=genai_types.FunctionResponse(
                    id="a", name="get_a", response={"result": "A"}
                )
            )
        ],
    )
    asyncio.run(_adk_generate(model, [_user("q"), reply.content, tool_result]))
  replayed = sent.call_args_list[-1].kwargs["input"]
  assert [item.get("id") for item in replayed[1:4]] == ["rs_1", "msg_1", "fc_a"]
  assert replayed[1]["encrypted_content"] == "opaque-1"


def test_saved_turn_token_cannot_resolve_to_a_replacement_bridge():
  # Simulate the allocator reusing the old bridge's address after disposal.
  # A persisted turn must not acquire the replacement's text or reasoning.
  with patch(
      "multiverse.llm.responses_bridge.id", return_value=1234, create=True
  ):
    original = ResponsesBridge()
    original_response = original.to_chat_response(
        _turn(1, "Original answer."), "openai/gpt-test"
    )
    saved_token = original_response._hidden_params[
        "multiverse_responses_turn_token"
    ]
    del original

    replacement = ResponsesBridge()
    replacement.to_chat_response(
        _turn(2, "Unrelated answer."), "openai/gpt-test"
    )
    request = replacement.build_request(
        {
            "model": "openai/gpt-test",
            "messages": [
                {"role": "user", "content": "original question"},
                {"role": "assistant", "content": "Original answer."},
                {"role": "user", "content": "continue"},
            ],
        },
        turn_tokens=[saved_token],
    )
  assert request["input"][1] == {
      "type": "message",
      "role": "assistant",
      "content": [{"type": "output_text", "text": "Original answer."}],
  }


def test_unknown_assistant_turn_is_rebuilt_with_text_and_calls():
  request = ResponsesBridge().build_request({
      "model": "openai/gpt-test",
      "messages": [
          {"role": "system", "content": "rules"},
          {
              "role": "assistant",
              "content": "Checking.",
              "tool_calls": [{
                  "id": "a",
                  "type": "function",
                  "function": {"name": "get_a", "arguments": "{}"},
              }],
          },
          {"role": "tool", "tool_call_id": "a", "content": "A"},
      ],
      "tools": [{
          "type": "function",
          "function": {"name": "get_a", "parameters": {"type": "object"}},
      }],
      "reasoning_effort": "high",
      "max_tokens": 128000,
      "allowed_openai_params": ["reasoning_effort"],
  })
  assert [item.get("type", item.get("role")) for item in request["input"]] == [
      "system",
      "message",
      "function_call",
      "function_call_output",
  ]
  assert request["reasoning"] == {"effort": "high"}
  assert request["include"] == ["reasoning.encrypted_content"]
  assert request["max_output_tokens"] == 128000
  assert request["store"] is False
  assert request["tools"][0]["strict"] is False


@pytest.mark.parametrize(
    "params,message",
    [
        ({"stream": True}, "streaming"),
        ({"logprobs": True}, "unsupported chat parameters logprobs"),
    ],
)
def test_unsupported_requests_fail_instead_of_dropping_settings(
    params, message
):
  with pytest.raises(ValueError, match=message):
    ResponsesBridge().build_request({
        "model": "openai/gpt-test",
        "messages": [{"role": "user", "content": "q"}],
        **params,
    })


def test_adk_caller_receives_the_typed_terminal_outcome():
  from multiverse.agents.adk_agent import _ResponsesAdkLiteLLMClient

  model = LiteLlm(model="openai/gpt-test")
  model.llm_client = _ResponsesAdkLiteLLMClient()
  truncated = _response(
      [_call("a", "get_a", arguments='{"key": ')],
      status="incomplete",
      incomplete={"reason": "max_output_tokens"},
  )
  request = LlmRequest(
      model="openai/gpt-test",
      contents=[
          genai_types.Content(role="user", parts=[genai_types.Part(text="q")])
      ],
  )

  async def run():
    async for _ in model.generate_content_async(request, stream=False):
      pass

  with patch(
      "multiverse.llm.responses_bridge.litellm.aresponses",
      AsyncMock(return_value=truncated),
  ):
    with pytest.raises(ScoreableModelError) as error:
      asyncio.run(run())
  assert error.value.error_kind == "output_limit"


def test_litellm_client_terminal_outcome_is_not_a_key_failure():
  client = LiteLLMClient(
      api_keys=["key-one", "key-two"],
      model_name="openai/gpt-test",
      logical_provider="openai",
      responses_api=True,
  )
  refused = _response([{
      "type": "message",
      "id": "msg_1",
      "role": "assistant",
      "status": "completed",
      "content": [{"type": "refusal", "refusal": "no"}],
  }])
  with (
      patch(
          "multiverse.llm.responses_bridge.litellm.responses",
          return_value=refused,
      ),
      patch.object(client, "_handle_key_failure") as key_failure,
  ):
    with pytest.raises(ScoreableModelError) as error:
      client.invoke([HumanMessage(content="q")])
  assert error.value.error_kind == "policy_block"
  key_failure.assert_not_called()


def test_stateless_replay_omits_unencrypted_reasoning_and_nested_protocol_nulls():
  bridge = ResponsesBridge()
  output = [
      {"type": "reasoning", "id": "rs_unencrypted", "summary": []},
      {
          **_REASONING,
          "summary": [{"type": "summary_text", "text": "plan", "unused": None}],
      },
      _call("a", "get_a", '{"value": null}'),
  ]
  converted = bridge.to_chat_response(_response(output), "openai/o3")
  request = bridge.build_request({
      "model": "openai/o3",
      "messages": [{
          "role": "assistant",
          "responses_output": converted._hidden_params[
              "multiverse_responses_output"
          ],
      }],
  })
  assert request["include"] == ["reasoning.encrypted_content"]
  assert [item["id"] for item in request["input"]] == ["rs_1", "fc_a"]
  assert request["input"][0]["summary"] == [
      {"type": "summary_text", "text": "plan"}
  ]
  assert request["input"][1]["arguments"] == '{"value": null}'


def test_text_fragments_join_without_added_characters_and_no_redundant_state():
  bridge = ResponsesBridge(retain_outputs=False)
  result = _convert(
      [_text("Hello", item_id="a"), _text("world", item_id="b")], bridge
  )
  assert result.choices[0].message.content == "Helloworld"
  assert bridge._outputs == {}
  assert len(result._hidden_params["multiverse_responses_output"]) == 2


@pytest.mark.parametrize("item", [{"type": "new_protocol_item"}, None, "text"])
def test_unrecognized_output_is_an_unscored_protocol_failure(item):
  from multiverse.exceptions import HarnessInternalError

  with pytest.raises(HarnessInternalError) as error:
    ResponsesBridge().to_chat_response(
        {"status": "completed", "output": [item]},
        "openai/test",
    )
  assert error.value.error_kind == "unsupported_output_item"


def test_concurrent_adk_generations_stamp_their_own_response(monkeypatch):
  model = _adk_model()

  async def run():
    ready = asyncio.Event()
    count = 0

    async def reply(**kwargs):
      name = kwargs["input"][0]["content"][0]["text"]
      return _turn(name, name)

    monkeypatch.setattr(
        "multiverse.llm.responses_bridge.litellm.aresponses", reply
    )

    async def interleaved(self, request, stream=False):
      nonlocal count
      name = request.contents[0].parts[0].text
      converted = await self.llm_client.acompletion(
          model="openai/gpt-test",
          messages=[{"role": "user", "content": name}],
          tools=[],
      )
      count += 1
      if count == 2:
        ready.set()
      await ready.wait()
      yield _model_response_to_generate_content_response(converted)

    monkeypatch.setattr(LiteLlm, "generate_content_async", interleaved)
    return await asyncio.gather(
        *(_adk_generate(model, [_user(name)]) for name in ("first", "second"))
    )

  from multiverse.agents.adk_agent import _responses_turn_token

  first, second = asyncio.run(run())
  for responses, name in ((first, "first"), (second, "second")):
    token = _responses_turn_token(responses[0].content)
    request = model.llm_client.bridge.build_request(
        {
            "model": "openai/gpt-test",
            "messages": [{"role": "assistant", "content": name}],
        },
        [token],
    )
    assert request["input"][0]["id"] == f"rs_{name}"


def test_non_openai_wire_does_not_enable_responses_or_openai_endpoint(
    monkeypatch,
):
  monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.example/v1")
  client = LiteLLMClient(
      api_keys=["offline"],
      model_name="together_ai/meta/review",
      responses_api=True,
  )
  assert client._responses_bridge is None
  assert client.api_base is None


def test_adk_generator_restores_context_before_yield_and_cross_task_close(
    monkeypatch,
):
  from multiverse.agents.adk_agent import _RESPONSES_OUTPUT_TOKEN
  from multiverse.agents.adk_agent import _RESPONSES_TURN_TOKENS

  model = _adk_model()

  async def reply(self, request, stream=False):
    yield _model_response_to_generate_content_response(_convert([_text("ok")]))

  monkeypatch.setattr(LiteLlm, "generate_content_async", reply)

  async def run():
    request = LlmRequest(model="openai/gpt-test", contents=[_user("hi")])
    responses = model.generate_content_async(request)
    try:
      await anext(responses)
      assert _RESPONSES_TURN_TOKENS.get() is None
      assert _RESPONSES_OUTPUT_TOKEN.get() is None
    finally:
      await asyncio.create_task(responses.aclose())

  asyncio.run(run())
