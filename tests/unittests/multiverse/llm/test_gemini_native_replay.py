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

"""Native Gemini parts must survive the benchmark's message round trip."""

import base64
import json

from google.genai import types
import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.execution.multi_turn import rewrap_ai_message
from multiverse.llm.gemini_client import GeminiClient
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import messages_from_dict
from multiverse.llm.messages import messages_to_dict
from multiverse.llm.messages import ToolMessage
from multiverse.llm.terminal_outcome import enforce_message_terminal_outcome
from multiverse.verification.execution_trace import build_execution_trace
from multiverse.verification.log_formatter import LogFormatter


def _client():
  return object.__new__(GeminiClient)


def _response(parts, finish_reason="STOP"):
  return types.GenerateContentResponse(
      candidates=[
          types.Candidate(
              content=types.Content(role="model", parts=parts),
              finish_reason=finish_reason,
          )
      ]
  )


def _restore(message):
  return messages_from_dict(
      json.loads(json.dumps(messages_to_dict([message])))
  )[0]


def _mixed_parts():
  return [
      types.Part(text="First I will check both records."),
      types.Part(
          function_call=types.FunctionCall(
              id="provider-a", name="lookup", args={"record": "A"}
          ),
          thought_signature=b"\xfb\xff\x00first-call",
      ),
      types.Part(text="The second lookup belongs to the same turn."),
      types.Part(
          function_call=types.FunctionCall(
              id="provider-b", name="lookup", args={"record": "B"}
          )
      ),
      types.Part(text="Now I will wait for the results."),
      types.Part(text="", thought_signature=b"\xfb\xff\x00empty-text"),
      types.Part(thought_signature=b"\xfb\xff\x00signature-only"),
  ]


@pytest.mark.parametrize("rewrap", [False, True])
def test_mixed_parts_survive_json_and_multi_turn_rewrap(rewrap):
  client = _client()
  original = _mixed_parts()
  message = client._parse_gemini_response(_response(original))
  assert [call["id"] for call in message.tool_calls] == [
      "provider-a",
      "provider-b",
  ]
  assert [call["args"] for call in message.tool_calls] == [
      {"record": "A"},
      {"record": "B"},
  ]
  if rewrap:
    message = rewrap_ai_message(message)
  message = _restore(message)
  _, contents = client._messages_to_gemini_format([
      message,
      ToolMessage(content="B result", name="lookup", tool_call_id="provider-b"),
      ToolMessage(content="A result", name="lookup", tool_call_id="provider-a"),
  ])

  assert contents[0].parts == original
  assert len(contents) == 2
  assert [part.function_response.id for part in contents[1].parts] == [
      "provider-b",
      "provider-a",
  ]
  # This is also the JSON boundary used to send a request to the SDK worker.
  wire = json.loads(
      json.dumps(
          [c.model_dump(mode="json", exclude_none=True) for c in contents]
      )
  )
  assert types.Content.model_validate(wire[0]).parts == original


@pytest.mark.parametrize(
    "part",
    [
        types.Part(text="", thought_signature=b"\xfb\xff"),
        types.Part(thought_signature=b"\xfb\xff"),
        types.Part(thought=True, thought_signature=b"\xfb\xff"),
        types.Part(text="", thought=True, thought_signature=b"\xfb\xff"),
        types.Part(text="", thought=False),
    ],
)
def test_empty_or_signature_only_part_is_not_dropped(part):
  client = _client()
  message = _restore(client._parse_gemini_response(_response([part])))
  _, contents = client._messages_to_gemini_format([message])
  assert len(contents) == 1
  assert contents[0].parts == [part]


@pytest.mark.parametrize(
    "parts",
    [
        [types.Part(text="Ordinary answer", thought=False)],
        [
            types.Part(text="Reasoning summary", thought=True),
            types.Part(text="Answer", thought_signature=b"final-text"),
        ],
        [
            types.Part(
                function_call=types.FunctionCall(
                    id="a", name="lookup", args={}
                ),
                thought_signature=b"first-parallel-call",
            ),
            types.Part(
                function_call=types.FunctionCall(id="b", name="lookup", args={})
            ),
        ],
    ],
)
def test_ordinary_native_responses_replay_without_duplicate_parts(parts):
  client = _client()
  message = _restore(client._parse_gemini_response(_response(parts)))
  _, contents = client._messages_to_gemini_format([message])
  assert contents[0].parts == parts


@pytest.mark.parametrize("provider_id", [None, ""])
def test_missing_provider_id_gets_synthetic_id(provider_id):
  client = _client()
  original = types.Part(
      function_call=types.FunctionCall(
          id=provider_id, name="lookup", args={"record": "A"}
      ),
      thought_signature=b"signed-call",
  )
  message = _restore(client._parse_gemini_response(_response([original])))
  call_id = message.tool_calls[0]["id"]
  assert call_id.startswith("call_lookup_")
  _, contents = client._messages_to_gemini_format([
      message,
      ToolMessage(content="A result", name="lookup", tool_call_id=call_id),
  ])
  assert contents[0].parts[0].function_call.id == call_id
  assert contents[1].parts[0].function_response.id == call_id
  assert contents[0].parts[0].thought_signature == b"signed-call"
  assert original.function_call.id == provider_id


@pytest.mark.parametrize(
    "edit",
    [
        lambda msg: msg.content[0].update(text="Edited text"),
        lambda msg: setattr(msg, "content", "Replacement plain text"),
        lambda msg: msg.content.pop(),
        lambda msg: msg.content.append({"type": "text", "text": "Added text"}),
        lambda msg: msg.tool_calls[0]["args"].update(record="CHANGED"),
        lambda msg: msg.tool_calls[0].update(id="changed-id"),
        lambda msg: msg.tool_calls[0].update(name="different_tool"),
        lambda msg: msg.tool_calls[0].update(signature=None),
        lambda msg: msg.tool_calls.reverse(),
        lambda msg: msg.tool_calls.pop(),
    ],
)
def test_edited_normalized_message_cannot_silently_replay_old_parts(edit):
  client = _client()
  message = _restore(client._parse_gemini_response(_response(_mixed_parts())))
  edit(message)
  with pytest.raises(ValueError, match="Gemini.*edited"):
    client._messages_to_gemini_format([message])


def test_constructed_message_without_native_parts_is_converted():
  client = _client()
  message = AIMessage(
      content=[{"type": "text", "text": "Plain prefix"}],
      tool_calls=[{
          "id": "manual-call",
          "name": "lookup",
          "args": {"record": "A"},
          "signature": base64.b64encode(b"manual-signature").decode(),
      }],
  )
  _, contents = client._messages_to_gemini_format([_restore(message)])
  assert contents[0].parts == [
      types.Part(text="Plain prefix"),
      types.Part(
          function_call=types.FunctionCall(
              id="manual-call", name="lookup", args={"record": "A"}
          ),
          thought_signature=b"manual-signature",
      ),
  ]


def test_native_parts_do_not_change_output_limit_classification():
  message = _restore(
      _client()._parse_gemini_response(
          _response(_mixed_parts(), finish_reason="MAX_TOKENS")
      )
  )
  with pytest.raises(ScoreableModelError) as raised:
    enforce_message_terminal_outcome(message)
  assert raised.value.error_kind == "output_limit"


@pytest.mark.parametrize("rewrap", [False, True])
def test_both_verifier_renderers_preserve_order_without_duplicate_calls(rewrap):
  message = _client()._parse_gemini_response(_response(_mixed_parts()))
  if rewrap:
    message = rewrap_ai_message(message)
  message = _restore(message)
  saved = messages_to_dict([message])
  normalized_only = messages_to_dict(
      [AIMessage(content=message.content, tool_calls=message.tool_calls)]
  )

  trace = build_execution_trace(saved)
  assert trace == build_execution_trace(normalized_only)
  assert (
      len([
          part
          for part in trace["messages"][0]["parts"]
          if part["type"] == "tool_call"
      ])
      == 2
  )
  assert [part["type"] for part in trace["messages"][0]["parts"]] == [
      "text",
      "tool_call",
      "text",
      "tool_call",
      "text",
      "text",  # Empty signed text is harmless visible text, never a call.
  ]
  assert [
      part["tool_call_id"]
      for part in trace["messages"][0]["parts"]
      if part["type"] == "tool_call"
  ] == ["provider-a", "provider-b"]
  assert "gemini_replay" not in json.dumps(trace)
  assert "signature" not in json.dumps(trace)

  formatter = LogFormatter()
  formatted = formatter.format_logs(
      saved, "gemini-3.6-flash", provider="google"
  )
  assert formatted == formatter.format_logs(
      normalized_only, "gemini-3.6-flash", provider="google"
  )
  assert formatted["fnCount"] == 2
  assert "gemini_replay" not in formatted["logs"]
  assert "signature" not in formatted["logs"]
  for native_part in _mixed_parts():
    if native_part.thought_signature:
      for encode in (base64.b64encode, base64.urlsafe_b64encode):
        encoded = encode(native_part.thought_signature).decode()
        assert encoded not in json.dumps(trace)
        assert encoded not in formatted["logs"]
  ordered_text = [
      "First I will check both records.",
      "lookup(record='A')",
      "The second lookup belongs to the same turn.",
      "lookup(record='B')",
      "Now I will wait for the results.",
  ]
  offsets = [formatted["logs"].index(text) for text in ordered_text]
  assert offsets == sorted(offsets)
  assert formatted["logs"].count("Function call:") == 2


def test_inline_calls_without_raw_metadata_preserve_order_and_signatures():
  client = _client()
  # Signature-only Parts require the native record; this fixture tests the
  # normalized shape's text, inline calls, and empty signed text.
  original = _mixed_parts()[:-1]
  message = client._parse_gemini_response(_response(original))
  del message.gemini_replay
  _, contents = client._messages_to_gemini_format([_restore(message)])
  assert contents[0].parts == original


def test_standalone_inline_call_is_not_stringified_or_duplicated():
  message = AIMessage(
      content=[
          {"type": "text", "text": "Before"},
          {"type": "tool_use", "id": "a", "name": "lookup", "input": {"x": 1}},
          {"type": "text", "text": "After"},
      ]
  )
  _, contents = _client()._messages_to_gemini_format([_restore(message)])
  assert contents[0].parts == [
      types.Part(text="Before"),
      types.Part(
          function_call=types.FunctionCall(id="a", name="lookup", args={"x": 1})
      ),
      types.Part(text="After"),
  ]


def test_inline_and_normalized_calls_must_agree():
  client = _client()
  message = client._parse_gemini_response(_response(_mixed_parts()))
  del message.gemini_replay
  message.content[1]["input"]["record"] = "CHANGED"
  with pytest.raises(ValueError, match="inline tool call conflicts"):
    client._messages_to_gemini_format([message])


def test_inline_calls_do_not_enter_user_visible_text():
  from multiverse.utils.misc_utils import get_text_from_response

  message = _client()._parse_gemini_response(_response(_mixed_parts()))
  text = get_text_from_response(message)
  assert "First I will check both records." in text
  assert "lookup" not in text.replace(
      "The second lookup belongs to the same turn.", ""
  )
  assert "tool_use" not in text
