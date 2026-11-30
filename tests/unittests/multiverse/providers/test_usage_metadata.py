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

"""Every client's response parser attaches normalized usage_metadata to the
AIMessage so result and cost reporting is consistent across providers."""

from types import SimpleNamespace
import unittest
from unittest import mock
from unittest.mock import patch


def _ns(**kw):
  return SimpleNamespace(**kw)


def _usage(input_tokens, output_tokens, total_tokens, **details):
  """The usage_metadata of a call; counts a provider did not report are None."""
  cached = (details.get("cache_read_tokens") or 0) + (
      details.get("cache_write_tokens") or 0
  )
  return {
      "input_tokens": input_tokens,
      "uncached_input_tokens": (
          None if input_tokens is None else input_tokens - cached
      ),
      "cache_read_tokens": details.get("cache_read_tokens"),
      "cache_write_tokens": details.get("cache_write_tokens"),
      "output_tokens": output_tokens,
      "reasoning_tokens": details.get("reasoning_tokens"),
      "total_tokens": total_tokens,
  }


class TestUsageDict(unittest.TestCase):
  """One shape and one meaning for every provider."""

  def test_fields_and_their_order(self):
    from multiverse.providers.messages import usage_dict
    from multiverse.providers.messages import USAGE_TOKEN_FIELDS

    self.assertEqual(tuple(usage_dict(1, 2)), USAGE_TOKEN_FIELDS)
    self.assertEqual(usage_dict(1, 2), _usage(1, 2, 3))

  def test_no_usage_is_unknown_not_zero(self):
    from multiverse.providers.messages import usage_dict

    self.assertEqual(usage_dict(None, None), _usage(None, None, None))
    self.assertEqual(usage_dict(0, 0), _usage(0, 0, 0))

  def test_invalid_counters_are_not_trusted(self):
    from multiverse.providers.messages import usage_dict

    self.assertEqual(
        usage_dict(
            True, -4, "9", cache_read_tokens=2.5, reasoning_tokens=object()
        ),
        _usage(None, None, None),
    )

  def test_uncached_input_is_what_the_caches_did_not_cover(self):
    from multiverse.providers.messages import usage_dict

    usage = usage_dict(100, 10, cache_read_tokens=60, cache_write_tokens=30)
    self.assertEqual(usage["uncached_input_tokens"], 10)
    self.assertEqual(usage["total_tokens"], 110)

  def test_sum_keeps_unknown_counts_unknown(self):
    from multiverse.providers.messages import sum_usage
    from multiverse.providers.messages import usage_dict

    summed = sum_usage([
        usage_dict(100, 10, 110, cache_read_tokens=40, reasoning_tokens=6),
        usage_dict(50, 5, 55, cache_read_tokens=0, reasoning_tokens=1),
        usage_dict(None, None),
        None,
        "not a usage",
    ])
    self.assertEqual(
        summed,
        {
            "number_of_model_calls_with_token_usage": 2,
            **_usage(150, 15, 165, cache_read_tokens=40, reasoning_tokens=7),
        },
    )
    self.assertIsNone(summed["cache_write_tokens"])

  def test_sum_of_nothing_is_none(self):
    from multiverse.providers.messages import sum_usage
    from multiverse.providers.messages import usage_dict

    self.assertIsNone(sum_usage([]))
    self.assertIsNone(sum_usage([usage_dict(None, None), {}]))


class TestAgentTokenUsageFromHistory(unittest.TestCase):

  def test_sums_the_ai_messages_of_the_history(self):
    from multiverse.execution.record import agent_token_usage_from_history
    from multiverse.providers.messages import usage_dict

    history = [
        {"type": "system", "data": {"content": "s"}},
        {"type": "human", "data": {"content": "q"}},
        {
            "type": "ai",
            "data": {"usage_metadata": usage_dict(10, 2, reasoning_tokens=1)},
        },
        {"type": "tool", "data": {"usage_metadata": usage_dict(999, 999)}},
        {"type": "ai", "data": {"usage_metadata": usage_dict(20, 3)}},
        {"type": "ai", "data": "not a mapping"},
    ]
    self.assertEqual(
        agent_token_usage_from_history(history),
        {
            "number_of_model_calls_with_token_usage": 2,
            **_usage(30, 5, 35, reasoning_tokens=1),
        },
    )

  def test_history_without_usage_gives_none(self):
    from multiverse.execution.record import agent_token_usage_from_history

    # The messages an end-user harness returns carry no usage.
    history = [{"type": "ai", "data": {"content": "done", "tool_calls": []}}]
    self.assertIsNone(agent_token_usage_from_history(history))
    self.assertIsNone(agent_token_usage_from_history(None))

  def test_usage_of_real_messages_survives_serialization(self):
    from multiverse.execution.multi_turn import rewrap_ai_message
    from multiverse.execution.record import agent_token_usage_from_history
    from multiverse.providers.messages import AIMessage
    from multiverse.providers.messages import HumanMessage
    from multiverse.providers.messages import messages_to_dict
    from multiverse.providers.messages import usage_dict

    first = AIMessage(content="a", usage_metadata=usage_dict(10, 2))
    second = AIMessage(
        content="b",
        usage_metadata=usage_dict(
            5, 3, cache_read_tokens=4, reasoning_tokens=2
        ),
    )
    # A multi-turn task stores each reply through rewrap_ai_message.
    history = [HumanMessage(content="q"), first, rewrap_ai_message(second)]

    self.assertEqual(
        agent_token_usage_from_history(messages_to_dict(history)),
        {
            "number_of_model_calls_with_token_usage": 2,
            "input_tokens": 15,
            "uncached_input_tokens": 11,
            "cache_read_tokens": 4,
            "cache_write_tokens": None,
            "output_tokens": 5,
            "reasoning_tokens": 2,
            "total_tokens": 20,
        },
    )


class TestTokenUsageOfCalls(unittest.TestCase):

  def test_no_call_is_zero_and_calls_without_usage_are_unknown(self):
    from multiverse.execution.record import token_usage_of_calls

    zero = token_usage_of_calls([])
    self.assertEqual(zero["number_of_model_calls_with_token_usage"], 0)
    self.assertEqual(zero["input_tokens"], 0)
    self.assertEqual(zero["output_tokens"], 0)
    self.assertIsNone(token_usage_of_calls([None, None]))

  def test_calls_are_summed(self):
    from multiverse.execution.record import token_usage_of_calls
    from multiverse.providers.messages import usage_dict

    usage = token_usage_of_calls(
        [usage_dict(10, 3), None, usage_dict(5, 2, cache_read_tokens=4)]
    )
    self.assertEqual(usage["number_of_model_calls_with_token_usage"], 2)
    self.assertEqual(usage["input_tokens"], 15)
    self.assertEqual(usage["uncached_input_tokens"], 11)
    self.assertEqual(usage["output_tokens"], 5)
    self.assertEqual(usage["total_tokens"], 20)


class TestGeminiUsage(unittest.TestCase):

  def _parse(self, usage_metadata):
    from multiverse.providers.gemini_client import GeminiClient

    client = GeminiClient.__new__(GeminiClient)
    client.model_name = "gemini-3.1-pro-preview"
    finish_reason = mock.Mock()
    finish_reason.name = "STOP"
    candidate = mock.Mock()
    candidate.finish_reason = finish_reason
    candidate.content = mock.Mock(parts=[])
    response = mock.Mock(spec=["candidates", "usage_metadata"])
    response.candidates = [candidate]
    response.usage_metadata = usage_metadata
    return client._parse_gemini_response(response).usage_metadata

  def test_thoughts_are_output_and_named_as_reasoning(self):
    usage = self._parse(
        _ns(
            prompt_token_count=1000,
            candidates_token_count=40,
            thoughts_token_count=300,
            cached_content_token_count=600,
            total_token_count=1340,
        )
    )
    self.assertEqual(
        usage,
        _usage(1000, 340, 1340, cache_read_tokens=600, reasoning_tokens=300),
    )
    self.assertEqual(
        usage["input_tokens"] + usage["output_tokens"], usage["total_tokens"]
    )

  def test_fed_back_tool_results_are_input(self):
    usage = self._parse(
        _ns(
            prompt_token_count=100,
            tool_use_prompt_token_count=25,
            candidates_token_count=10,
            total_token_count=135,
        )
    )
    self.assertEqual(usage, _usage(125, 10, 135))

  def test_real_sdk_usage_object(self):
    from google.genai import types

    usage = self._parse(
        types.GenerateContentResponseUsageMetadata(
            prompt_token_count=3,
            candidates_token_count=4,
            thoughts_token_count=5,
            total_token_count=12,
        )
    )
    self.assertEqual(usage, _usage(3, 9, 12, reasoning_tokens=5))

  def test_missing_usage_is_unknown(self):
    self.assertEqual(self._parse(None), _usage(None, None, None))


class TestAnthropicUsage(unittest.TestCase):

  def test_usage_attached(self):
    from multiverse.providers.anthropic_client import AnthropicClient

    client = AnthropicClient.__new__(AnthropicClient)
    client.supports_thinking = False
    response = _ns(
        content=[_ns(type="text", text="hi")],
        usage=_ns(input_tokens=11, output_tokens=4),
    )
    msg = client._parse_anthropic_response(response)
    self.assertEqual(msg.usage_metadata, _usage(11, 4, 15))

  def test_missing_usage_is_unknown(self):
    from multiverse.providers.anthropic_client import AnthropicClient

    client = AnthropicClient.__new__(AnthropicClient)
    client.supports_thinking = False
    response = _ns(content=[_ns(type="text", text="hi")], usage=None)
    msg = client._parse_anthropic_response(response)
    self.assertEqual(msg.usage_metadata, _usage(None, None, None))

  def test_cached_tokens_are_additive_and_preserve_breakdown(self):
    from multiverse.providers.anthropic_client import AnthropicClient

    client = AnthropicClient.__new__(AnthropicClient)
    client.supports_thinking = False
    response = _ns(
        content=[_ns(type="text", text="hi")],
        usage=_ns(
            input_tokens=11,
            output_tokens=4,
            cache_creation_input_tokens=100,
            cache_read_input_tokens=200,
        ),
    )

    msg = client._parse_anthropic_response(response)

    self.assertEqual(
        msg.usage_metadata,
        _usage(311, 4, 315, cache_read_tokens=200, cache_write_tokens=100),
    )
    self.assertEqual(msg.usage_metadata["uncached_input_tokens"], 11)


class TestOpenAIUsage(unittest.TestCase):

  def test_usage_attached(self):
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[],
        output_text="hi",
        usage=_ns(input_tokens=7, output_tokens=2, total_tokens=9),
        status="completed",
        error=None,
        incomplete_details=None,
    )
    msg = client._parse_openai_response(response)
    self.assertEqual(msg.usage_metadata, _usage(7, 2, 9))

  def test_reasoning_and_cached_tokens_are_named(self):
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[],
        output_text="hi",
        usage=_ns(
            input_tokens=700,
            output_tokens=90,
            total_tokens=790,
            input_tokens_details=_ns(cached_tokens=512, cache_write_tokens=0),
            output_tokens_details=_ns(reasoning_tokens=64),
        ),
        status="completed",
        error=None,
        incomplete_details=None,
    )
    msg = client._parse_openai_response(response)
    self.assertEqual(
        msg.usage_metadata,
        _usage(
            700,
            90,
            790,
            cache_read_tokens=512,
            cache_write_tokens=0,
            reasoning_tokens=64,
        ),
    )
    self.assertEqual(msg.usage_metadata["uncached_input_tokens"], 188)

  def test_structured_refusal_is_rejected_from_terminal_metadata(self):
    """A structured refusal must surface as a typed, scoreable policy block
    rather than being silently returned as an ordinary (empty) message."""
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[
            _ns(
                type="message",
                content=[_ns(type="refusal", refusal="not retained")],
            )
        ],
        output_text="",
        usage=None,
        status="completed",
        error=None,
        incomplete_details=None,
    )

    with self.assertRaises(ScoreableModelError) as raised:
      client._parse_openai_response(response)

    self.assertEqual(raised.exception.error_kind, "policy_block")

  def test_completed_response_with_incomplete_output_item_fails_closed(self):
    from multiverse.exceptions import UnscoredExecutionError
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[_ns(type="message", status="incomplete", content=[])],
        output_text="partial",
        usage=None,
        status="completed",
        error=None,
        incomplete_details=None,
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      client._parse_openai_response(response)
    self.assertEqual(raised.exception.error_kind, "terminal_metadata_conflict")

  def test_incomplete_terminal_precedes_truncated_tool_json(self):
    """Ordering contract: an authoritative incomplete/max-tokens terminal
    outranks the incidental truncated tool JSON it produced. The failure must
    be typed output_limit (a scoreable model outcome), never json_decode.
    """
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[
            _ns(
                type="function_call",
                status="incomplete",
                call_id="call-1",
                name="search",
                arguments='{"query":',
            )
        ],
        output_text="",
        usage=None,
        status="incomplete",
        error=None,
        incomplete_details=_ns(reason="max_output_tokens"),
    )

    with self.assertRaises(ScoreableModelError) as raised:
      client._parse_openai_response(response)

    self.assertEqual(raised.exception.error_kind, "output_limit")

  def test_completed_malformed_tool_json_is_explicitly_scoreable(self):
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient.__new__(OpenAIClient)
    response = _ns(
        output=[
            _ns(
                type="function_call",
                status="completed",
                call_id="call-1",
                name="search",
                arguments='{"query":',
            )
        ],
        output_text="",
        usage=None,
        status="completed",
        error=None,
        incomplete_details=None,
    )

    with self.assertRaises(ScoreableModelError) as raised:
      client._parse_openai_response(response)

    self.assertEqual(raised.exception.error_kind, "json_decode")


class TestChatCompletionsUsage(unittest.TestCase):
  """OpenRouter and LiteLLM share the chat-completions parser
  (chat_completions.parse_chat_response)."""

  def _response(self):
    return _ns(
        choices=[
            _ns(
                message=_ns(
                    content="hi", tool_calls=None, reasoning_content=None
                ),
                finish_reason="stop",
            )
        ],
        usage=_ns(prompt_tokens=5, completion_tokens=3, total_tokens=8),
    )

  def test_usage_attached(self):
    from multiverse.providers.chat_completions import parse_chat_response

    msg = parse_chat_response(self._response())
    self.assertEqual(msg.usage_metadata, _usage(5, 3, 8))

  def test_dict_shaped_usage(self):
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.usage = {"prompt_tokens": 5, "completion_tokens": 3}
    msg = parse_chat_response(response)
    self.assertEqual(msg.usage_metadata, _usage(5, 3, 8))

  def test_reasoning_and_cached_tokens_are_named(self):
    from multiverse.providers.chat_completions import parse_chat_response

    expected = _usage(
        900,
        120,
        1020,
        cache_read_tokens=640,
        cache_write_tokens=128,
        reasoning_tokens=80,
    )
    as_object = self._response()
    as_object.usage = _ns(
        prompt_tokens=900,
        completion_tokens=120,
        total_tokens=1020,
        prompt_tokens_details=_ns(cached_tokens=640, cache_write_tokens=128),
        completion_tokens_details=_ns(reasoning_tokens=80),
    )
    self.assertEqual(parse_chat_response(as_object).usage_metadata, expected)
    as_dict = self._response()
    as_dict.usage = {
        "prompt_tokens": 900,
        "completion_tokens": 120,
        "total_tokens": 1020,
        "prompt_tokens_details": {
            "cached_tokens": 640,
            "cache_write_tokens": 128,
        },
        "completion_tokens_details": {"reasoning_tokens": 80},
    }
    self.assertEqual(parse_chat_response(as_dict).usage_metadata, expected)

  def test_details_a_server_leaves_empty_are_unknown(self):
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.usage = {
        "prompt_tokens": 5,
        "completion_tokens": 3,
        "total_tokens": 8,
        "prompt_tokens_details": None,
        "completion_tokens_details": {"reasoning_tokens": None},
    }
    self.assertEqual(
        parse_chat_response(response).usage_metadata, _usage(5, 3, 8)
    )

  def test_missing_usage_is_unknown(self):
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.usage = None
    msg = parse_chat_response(response)
    self.assertEqual(msg.usage_metadata, _usage(None, None, None))

  def test_single_function_call_field_is_not_dropped(self):
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.choices[0].finish_reason = "function_call"
    response.choices[0].message.function_call = _ns(
        name="search", arguments='{"query":"x"}'
    )

    msg = parse_chat_response(response)

    self.assertEqual(msg.tool_calls[0]["name"], "search")
    self.assertEqual(msg.tool_calls[0]["args"], {"query": "x"})

  def test_structured_refusal_is_retained(self):
    """A refusal on an otherwise-normal stop must be detected and typed as a
    policy block (a scoreable model outcome) instead of being swallowed
    into an ordinary empty message."""
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.choices[0].finish_reason = "stop"
    response.choices[0].message.refusal = "provider refusal prose"

    with self.assertRaises(ScoreableModelError) as raised:
      parse_chat_response(response, provider="openrouter")

    self.assertEqual(raised.exception.error_kind, "policy_block")

  def test_top_level_error_is_retained_even_when_choices_exist(self):
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.choices[0].finish_reason = "stop"
    response.error = {"code": "upstream_failed", "message": "not retained"}

    from multiverse.exceptions import UnscoredExecutionError

    with self.assertRaises(UnscoredExecutionError) as raised:
      parse_chat_response(response)

    self.assertEqual(raised.exception.error_kind, "terminal_metadata_conflict")

  def test_openrouter_top_level_error_without_choices_is_unscored(self):
    """An OpenRouter error-only response carries provider-owned terminal metadata.
    It must not become an empty model answer or a scored malformed response."""
    from multiverse.exceptions import UnscoredExecutionError
    from multiverse.providers.chat_completions import parse_chat_response

    for choices in (None, []):
      with self.subTest(choices=choices):
        response = _ns(
            choices=choices,
            error={
                "code": 502,
                "message": "Provider returned an error without choices",
            },
            usage=None,
        )

        with self.assertRaises(UnscoredExecutionError) as raised:
          parse_chat_response(response, provider="openrouter")

        self.assertEqual(raised.exception.error_kind, "model_call_failed")
        self.assertEqual(raised.exception.phase, "model_call")
        self.assertEqual(raised.exception.provider, "openrouter")
        self.assertEqual(raised.exception.http_status, 502)

  def test_openrouter_degraded_504_body_is_retryable(self):
    """An HTTP 200 body can carry an OpenRouter transient 504 error."""
    from multiverse.exceptions import UnscoredExecutionError
    from multiverse.providers.chat_completions import parse_chat_response
    from multiverse.utils.model_utils import is_retryable_transient

    response = _ns(
        choices=None,
        error={
            "code": "504",
            "message": "Provider timed out after 356478ms",
        },
        usage=None,
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      parse_chat_response(response, provider="openrouter")

    self.assertEqual(raised.exception.http_status, 504)
    self.assertTrue(is_retryable_transient(raised.exception))

  def test_length_terminal_precedes_truncated_tool_json(self):
    """Ordering contract: a length terminal outranks the truncated tool JSON
    it caused. The failure must be typed output_limit (a scoreable model
    outcome), never json_decode."""
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.choices[0].finish_reason = "length"
    response.choices[0].message.tool_calls = [
        _ns(
            id="call-1",
            function=_ns(name="search", arguments='{"query":'),
        )
    ]

    with self.assertRaises(ScoreableModelError) as raised:
      parse_chat_response(response)

    self.assertEqual(raised.exception.error_kind, "output_limit")

  def test_normal_terminal_malformed_tool_json_is_explicitly_scoreable(self):
    from multiverse.exceptions import ScoreableModelError
    from multiverse.providers.chat_completions import parse_chat_response

    response = self._response()
    response.choices[0].finish_reason = "tool_calls"
    response.choices[0].message.tool_calls = [
        _ns(
            id="call-1",
            function=_ns(name="search", arguments='{"query":'),
        )
    ]

    with self.assertRaises(ScoreableModelError) as raised:
      parse_chat_response(response)

    self.assertEqual(raised.exception.error_kind, "json_decode")


if __name__ == "__main__":
  unittest.main()


class TestOpenRouterReasoningCapture(unittest.TestCase):
  """Capture reasoning under both reasoning_content and reasoning fields.
  Reasoning-only responses must retain their text in trajectory even when
  the ordinary content field is empty."""

  def _resp(self, **message_fields):
    return _ns(
        choices=[
            _ns(
                message=_ns(content="", tool_calls=None, **message_fields),
                finish_reason="stop",
            )
        ],
        usage=_ns(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )

  def test_openrouter_reasoning_field_captured(self):
    from multiverse.providers.chat_completions import parse_chat_response

    msg = parse_chat_response(self._resp(reasoning="the analysis text"))
    self.assertEqual(
        msg.summary, [{"text": "the analysis text", "type": "summary_text"}]
    )
    # content stays authoritative: an empty final is still empty.
    self.assertEqual(msg.content, "")

  def test_deepseek_reasoning_content_field_still_captured(self):
    from multiverse.providers.chat_completions import parse_chat_response

    msg = parse_chat_response(
        self._resp(reasoning_content="deepseek reasoning", reasoning=None)
    )
    self.assertEqual(
        msg.summary, [{"text": "deepseek reasoning", "type": "summary_text"}]
    )


class TestOpenRouterReasoningReplay(unittest.TestCase):
  """Capture reasoning_details verbatim and replay them on assistant messages
  only when replay_reasoning is enabled."""

  _RD = [{
      "type": "reasoning.text",
      "text": "plan: call glob",
      "format": "unknown",
      "index": 0,
  }]

  def test_parse_captures_reasoning_details_verbatim(self):
    from multiverse.providers.chat_completions import parse_chat_response

    resp = _ns(
        choices=[
            _ns(
                message=_ns(
                    content="",
                    tool_calls=None,
                    reasoning="plan: call glob",
                    reasoning_details=list(self._RD),
                ),
                finish_reason="stop",
            )
        ],
        usage=_ns(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )
    msg = parse_chat_response(resp)
    self.assertEqual(msg.reasoning_details, self._RD)

  def _ai_msg(self):
    from multiverse.providers.messages import AIMessage

    return AIMessage(
        content="",
        tool_calls=[{"id": "c1", "name": "t", "args": {}}],
        summary=[{"text": "plan: call glob", "type": "summary_text"}],
        reasoning_details=list(self._RD),
    )

  def test_replay_on_attaches_reasoning_fields(self):
    from multiverse.providers.chat_completions import messages_to_chat_format

    out = messages_to_chat_format([self._ai_msg()], replay_reasoning=True)
    a = out[0]
    self.assertEqual(a["reasoning_details"], self._RD)
    self.assertEqual(a["reasoning"], "plan: call glob")

  def test_replay_off_keeps_wire_format_unchanged(self):
    """Default off: LiteLLM path and non-reasoning models must send the
    byte-identical previous format."""
    from multiverse.providers.chat_completions import messages_to_chat_format

    out = messages_to_chat_format([self._ai_msg()])
    self.assertNotIn("reasoning_details", out[0])
    self.assertNotIn("reasoning", out[0])

  def test_mt_rebuild_preserves_reasoning_details(self):
    """The MT loop rebuilds history messages; dropping reasoning_details
    there would silently reduce replay to first-turn-only on MT tasks."""
    from multiverse.execution.multi_turn import rewrap_ai_message

    rebuilt = rewrap_ai_message(self._ai_msg())
    self.assertEqual(rebuilt.reasoning_details, self._RD)


class TestServedByProvenance(unittest.TestCase):
  """Preserve OpenRouter's serving-provider field as message provenance.
  It must not enter verifier input: the trace the verifiers read is built
  from content and tool calls only."""

  def _openrouter_msg(self):
    from unittest.mock import MagicMock

    from multiverse.providers.messages import HumanMessage
    from multiverse.providers.openrouter_client import OpenRouterClient

    client = OpenRouterClient.__new__(OpenRouterClient)
    client.model_name = "openrouter/openai/gpt-oss-120b"
    client.temperature = 1.0
    client.supports_thinking = False
    client.tools = None
    client._timeout = 240.0
    response = _ns(
        choices=[
            _ns(
                message=_ns(content="hello", tool_calls=None),
                finish_reason="stop",
            )
        ],
        usage=_ns(prompt_tokens=5, completion_tokens=2, total_tokens=7),
        provider="DeepInfra",
    )
    client.client = MagicMock()
    client.client.chat.completions.create.return_value = response
    return client.invoke([HumanMessage(content="hi")])

  def test_served_by_persisted_on_message(self):
    msg = self._openrouter_msg()
    self.assertEqual(getattr(msg, "served_by", None), "DeepInfra")
    # And it survives serialization into trajectory.
    self.assertEqual(msg.to_dict()["data"].get("served_by"), "DeepInfra")

  def test_served_by_never_reaches_the_verifier_trace(self):
    from multiverse.verification.execution_trace import serialize_execution_trace

    msg = self._openrouter_msg()
    logs = [
        {"type": "human", "data": {"content": "do the task"}},
        msg.to_dict(),
        {
            "type": "ai",
            "data": {"content": "final answer", "served_by": "DekaLLM"},
        },
    ]
    text = serialize_execution_trace(logs)
    self.assertIn("final answer", text)  # sanity: the trace has the content
    self.assertNotIn("served_by", text)
    self.assertNotIn("DeepInfra", text)
    self.assertNotIn("DekaLLM", text)
    # Token counts are bookkeeping as well, not something a verifier reads.
    self.assertIn("usage_metadata", msg.to_dict()["data"])
    self.assertNotIn("usage_metadata", text)
    self.assertNotIn("input_tokens", text)


class TestTextOnlyAdditionalData(unittest.TestCase):
  """Image input is not supported; text additional_data passes verbatim.

  A URL found after an ADDITIONAL_DATA marker is never probed or downloaded:
  fetching it would be an SSRF and unbounded-download surface, and no
  canonical dataset needs it. Ordinary text, including text that merely
  CONTAINS a URL, passes through untouched and triggers no network request.
  """

  def test_text_with_url_passes_through_verbatim_and_makes_no_request(self):
    import multiverse.providers.chat_completions as cc
    from multiverse.providers.messages import HumanMessage

    text = (
        "Summarize this. ADDITIONAL_DATA: see https://example.com/a.png"
        " for context"
    )
    with mock.patch("requests.head") as head, mock.patch("requests.get") as get:
      out = cc.messages_to_chat_format([HumanMessage(content=text)])
    head.assert_not_called()
    get.assert_not_called()
    sent = out[0]["content"]
    # the ADDITIONAL_DATA section is preserved, not stripped
    self.assertIn("ADDITIONAL_DATA", sent[0]["text"])
    self.assertIn("https://example.com/a.png", sent[0]["text"])
    self.assertEqual(sent[0]["type"], "text")

  def test_childless_attachment_marker_is_rejected(self):
    from multiverse.exceptions import UnsupportedSampleCapabilityError
    from multiverse.utils.misc_utils import reject_unsupported_attachment

    with self.assertRaises(UnsupportedSampleCapabilityError):
      reject_unsupported_attachment("<current_uploaded_file/>")

  def test_attachment_marker_is_found_inside_briefing_text(self):
    from multiverse.exceptions import UnsupportedSampleCapabilityError
    from multiverse.utils.misc_utils import reject_unsupported_attachment

    with self.assertRaises(UnsupportedSampleCapabilityError):
      reject_unsupported_attachment(
          "briefing text <current_uploaded_file/> more text"
      )

  def test_ordinary_angle_bracket_text_is_not_parsed_as_xml(self):
    from multiverse.utils.misc_utils import reject_unsupported_attachment

    reject_unsupported_attachment("Use x < y for the threshold")
