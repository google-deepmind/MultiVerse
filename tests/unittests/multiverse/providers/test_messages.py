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

"""Tests for messages_from_dict deserialization."""

from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import BaseMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import messages_from_dict
from multiverse.providers.messages import messages_to_dict
from multiverse.providers.messages import SystemMessage
from multiverse.providers.messages import ToolMessage


def test_round_trip_fidelity():
  """Serialize with messages_to_dict then deserialize with messages_from_dict."""
  original = [
      SystemMessage(content="You are helpful."),
      HumanMessage(content="Hello"),
      AIMessage(
          content="Hi!", tool_calls=[{"name": "greet", "args": {}, "id": "tc1"}]
      ),
      ToolMessage(
          content="done", tool_call_id="tc1", name="greet", status="success"
      ),
  ]
  serialized = messages_to_dict(original)
  restored = messages_from_dict(serialized)

  assert len(restored) == len(original)
  for orig, rest in zip(original, restored):
    assert type(rest) is type(orig)
    assert rest.content == orig.content


def test_system_message():
  """Deserialize a SystemMessage from wrapped format."""
  msgs = messages_from_dict(
      [{"type": "system", "data": {"content": "Be concise."}}]
  )
  assert len(msgs) == 1
  assert isinstance(msgs[0], SystemMessage)
  assert msgs[0].content == "Be concise."


def test_human_message():
  """Deserialize a HumanMessage from wrapped format."""
  msgs = messages_from_dict(
      [{"type": "human", "data": {"content": "What time is it?"}}]
  )
  assert len(msgs) == 1
  assert isinstance(msgs[0], HumanMessage)
  assert msgs[0].content == "What time is it?"


def test_ai_message_no_tool_calls():
  """Deserialize an AIMessage without tool calls."""
  msgs = messages_from_dict([{"type": "ai", "data": {"content": "It's noon."}}])
  assert len(msgs) == 1
  assert isinstance(msgs[0], AIMessage)
  assert msgs[0].content == "It's noon."
  assert msgs[0].tool_calls == []


def test_ai_message_with_tool_calls():
  """Deserialize an AIMessage preserving tool_calls with name, args, and id."""
  tool_calls = [
      {"name": "get_weather", "args": {"city": "NYC"}, "id": "call_1"},
      {"name": "get_time", "args": {"tz": "UTC"}, "id": "call_2"},
  ]
  msgs = messages_from_dict([
      {"type": "ai", "data": {"content": "", "tool_calls": tool_calls}},
  ])
  assert len(msgs) == 1
  ai_msg = msgs[0]
  assert isinstance(ai_msg, AIMessage)
  assert len(ai_msg.tool_calls) == 2
  assert ai_msg.tool_calls[0]["name"] == "get_weather"
  assert ai_msg.tool_calls[0]["args"] == {"city": "NYC"}
  assert ai_msg.tool_calls[1]["id"] == "call_2"


def test_tool_message():
  """Deserialize a ToolMessage with tool_call_id, name, and status."""
  msgs = messages_from_dict([{
      "type": "tool",
      "data": {
          "content": '{"temp": 72}',
          "tool_call_id": "call_1",
          "name": "get_weather",
          "status": "success",
      },
  }])
  assert len(msgs) == 1
  tool_msg = msgs[0]
  assert isinstance(tool_msg, ToolMessage)
  assert tool_msg.content == '{"temp": 72}'
  assert tool_msg.tool_call_id == "call_1"
  assert tool_msg.name == "get_weather"
  assert tool_msg.status == "success"


def test_langchain_wrapped_format():
  """All message types deserialize correctly from LangChain's data-wrapped format."""
  dicts = [
      {"type": "system", "data": {"content": "sys"}},
      {"type": "human", "data": {"content": "hi"}},
      {"type": "ai", "data": {"content": "hey"}},
      {"type": "tool", "data": {"content": "ok", "tool_call_id": "t1"}},
  ]
  msgs = messages_from_dict(dicts)
  assert isinstance(msgs[0], SystemMessage)
  assert isinstance(msgs[1], HumanMessage)
  assert isinstance(msgs[2], AIMessage)
  assert isinstance(msgs[3], ToolMessage)
  assert msgs[3].tool_call_id == "t1"


def test_flat_format_without_data_wrapper():
  """Deserialize messages in flat format (no 'data' key wrapper)."""
  dicts = [
      {"type": "system", "content": "sys prompt"},
      {"type": "human", "content": "user input"},
      {"type": "ai", "content": "response", "tool_calls": []},
  ]
  msgs = messages_from_dict(dicts)
  assert len(msgs) == 3
  assert isinstance(msgs[0], SystemMessage)
  assert msgs[0].content == "sys prompt"
  assert isinstance(msgs[1], HumanMessage)
  assert msgs[1].content == "user input"
  assert isinstance(msgs[2], AIMessage)
  assert msgs[2].content == "response"


def test_extra_kwargs_gemini_signature():
  """Extra fields like Gemini thought_signature are preserved on tool_calls."""
  tool_calls = [
      {
          "name": "search",
          "args": {"q": "test"},
          "id": "c1",
          "signature": "abc123",
      },
  ]
  msgs = messages_from_dict([
      {"type": "ai", "data": {"content": "", "tool_calls": tool_calls}},
  ])
  ai_msg = msgs[0]
  assert ai_msg.tool_calls[0]["signature"] == "abc123"


def test_unknown_type_falls_back_to_base_message():
  """Unknown message types produce a BaseMessage with the original type string."""
  msgs = messages_from_dict(
      [{"type": "custom_type", "data": {"content": "hello"}}]
  )
  assert len(msgs) == 1
  msg = msgs[0]
  assert isinstance(msg, BaseMessage)
  assert not isinstance(
      msg, (SystemMessage, HumanMessage, AIMessage, ToolMessage)
  )
  assert msg.type == "custom_type"
  assert msg.content == "hello"


def test_edge_cases():
  """Empty list, missing content, and missing type are handled gracefully."""
  # Empty list
  assert messages_from_dict([]) == []

  # Missing content defaults to ""
  msgs = messages_from_dict([{"type": "human", "data": {}}])
  assert msgs[0].content == ""

  # Missing type defaults to "" and falls back to BaseMessage
  msgs = messages_from_dict([{"data": {"content": "orphan"}}])
  assert isinstance(msgs[0], BaseMessage)
  assert msgs[0].content == "orphan"
