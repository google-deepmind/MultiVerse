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

"""Native request accounting must preserve the payload used for invocation."""

import copy
import json
import threading

from google.genai import types
import pytest

from multiverse.providers import gemini_client
from multiverse.providers.gemini_client import GeminiClient
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import SystemMessage
from multiverse.providers.messages import ToolMessage


def _client():
  client = object.__new__(GeminiClient)
  client.model_name = "test-gemini"
  client.temperature = 1.0
  client.max_tokens = 65536
  client.supports_thinking = True
  client.thinking_level = "HIGH"
  client.tools = None
  client.system_instruction = "Previous system"
  client.timeout = 30
  client._current_key = "test-key"
  client._client_state_lock = threading.RLock()
  client._call_counter = 0
  return client


def _response(parts):
  return types.GenerateContentResponse(
      candidates=[
          types.Candidate(
              content=types.Content(role="model", parts=parts),
              finish_reason="STOP",
          )
      ]
  )


def _capture_invocation(monkeypatch, client, messages):
  requests = []

  def worker(request, *, deadline_seconds):
    requests.append(copy.deepcopy(request))
    return _response([types.Part(text="Done")]).model_dump(
        mode="json", exclude_none=True
    )

  monkeypatch.setattr(gemini_client, "_run_worker_process", worker)
  client.invoke(messages)
  assert len(requests) == 1
  return requests[0]


def _payload(request):
  return {
      key: value
      for key, value in request.items()
      if key not in {"protocol_version", "api_key", "timeout_ms"}
  }


def _size(payload):
  return len(
      json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode()
  )


@pytest.mark.parametrize("temperature", [None, 0.0, 1.0])
@pytest.mark.parametrize("thinking", [False, True])
def test_measured_payload_is_exact_invoked_sdk_payload(
    monkeypatch, temperature, thinking
):
  client = _client()
  client.temperature = temperature
  client.supports_thinking = thinking
  client.bind_tools([{
      "name": "lookup",
      "description": "Look up a record",
      "parameters": {"type": "object", "properties": {}},
  }])
  messages = [SystemMessage("New system"), HumanMessage("Full evidence")]
  measured = client.request_payload_bytes(messages)
  assert client.system_instruction == "Previous system"
  request = _capture_invocation(monkeypatch, client, messages)
  assert measured == _size(_payload(request))
  assert list(request) == [
      "protocol_version",
      "api_key",
      "timeout_ms",
      "model_name",
      "contents",
      "config",
  ]
  assert request["contents"] == [
      {"parts": [{"text": "Full evidence"}], "role": "user"}
  ]
  assert request["config"]["system_instruction"] == "New system"
  assert request["config"]["max_output_tokens"] == 65536
  assert ("temperature" in request["config"]) is (temperature is not None)
  if temperature is not None:
    assert request["config"]["temperature"] == temperature
  assert ("thinking_config" in request["config"]) is thinking
  if thinking:
    assert request["config"]["thinking_config"] == {
        "include_thoughts": True,
        "thinking_level": "HIGH",
    }
  assert request["config"]["tools"] == [
      tool.model_dump(mode="json", exclude_none=True) for tool in client.tools
  ]
  assert client.system_instruction == "New system"


def test_optional_configuration_remains_omitted(monkeypatch):
  client = _client()
  client.temperature = client.max_tokens = None
  client.supports_thinking = False
  client.system_instruction = None
  messages = [HumanMessage("Evidence")]
  measured = client.request_payload_bytes(messages)
  request = _capture_invocation(monkeypatch, client, messages)
  assert request["config"] == {}
  assert measured == _size(_payload(request))


def test_size_does_not_update_sticky_system_or_invoke_worker(monkeypatch):
  client = _client()
  monkeypatch.setattr(
      gemini_client,
      "_run_worker_process",
      lambda *args, **kwargs: pytest.fail("Sizing must not send a request"),
  )
  before = dict(client.__dict__)
  client.request_payload_bytes([SystemMessage("New system"), HumanMessage("A")])
  assert client.__dict__ == before
  first = client.request_payload_bytes([HumanMessage("A")])
  second = client.request_payload_bytes(
      [SystemMessage("Previous system"), HumanMessage("A")]
  )
  assert first == second


def test_invoke_retains_original_sticky_system_behavior(monkeypatch):
  client = _client()
  _capture_invocation(
      monkeypatch, client, [SystemMessage("New"), HumanMessage("A")]
  )
  assert client.system_instruction == "New"
  request = _capture_invocation(monkeypatch, client, [HumanMessage("B")])
  assert request["config"]["system_instruction"] == "New"
  request = _capture_invocation(
      monkeypatch, client, [SystemMessage(""), HumanMessage("C")]
  )
  assert "system_instruction" not in request["config"]
  assert client.system_instruction == ""


def _native_messages(client):
  parts = [
      types.Part(text="Reasoning", thought=True),
      types.Part(
          function_call=types.FunctionCall(
              id="first", name="lookup", args={"id": 1}
          ),
          thought_signature=b"signed-first-part",
      ),
      types.Part(text="Between calls"),
      types.Part(
          function_call=types.FunctionCall(
              id="second", name="lookup", args={"id": 2}
          )
      ),
      types.Part(thought_signature=b"signature-only-part"),
  ]
  message = client._parse_gemini_response(_response(parts))
  messages = [
      SystemMessage("Exact system"),
      HumanMessage("Exact evidence"),
      message,
      ToolMessage(content="One", name="lookup", tool_call_id="first"),
      ToolMessage(content="Two", name="lookup", tool_call_id="second"),
  ]
  return messages, parts


def test_all_native_parts_signatures_and_order_are_preserved(monkeypatch):
  client = _client()
  messages, parts = _native_messages(client)
  before = copy.deepcopy([message.to_dict() for message in messages])
  measured = client.request_payload_bytes(messages)
  request = _capture_invocation(monkeypatch, client, messages)
  assert measured == _size(_payload(request))
  assert request["contents"][1]["parts"] == [
      part.model_dump(mode="json", exclude_none=True) for part in parts
  ]
  assert [
      part["function_response"]["id"]
      for part in request["contents"][2]["parts"]
  ] == ["first", "second"]
  assert [message.to_dict() for message in messages] == before


@pytest.mark.parametrize("field", ["content", "tool_calls"])
def test_replay_edits_are_rejected_by_measurement_and_invoke(
    monkeypatch, field
):
  client = _client()
  messages, _ = _native_messages(client)
  if field == "content":
    messages[2].content[0]["thinking"] = "Changed"
  else:
    messages[2].tool_calls[0]["args"]["id"] = 99
  monkeypatch.setattr(
      gemini_client,
      "_run_worker_process",
      lambda *args, **kwargs: pytest.fail("Edited replay must not be sent"),
  )
  with pytest.raises(ValueError, match="edited"):
    client.request_payload_bytes(messages)
  with pytest.raises(ValueError, match="edited"):
    client.invoke(messages)


def test_audit_fields_and_credentials_do_not_inflate_native_size(monkeypatch):
  client = _client()
  messages, _ = _native_messages(client)
  measured = client.request_payload_bytes(messages)
  messages[2].usage_metadata = {"audit_only": "X" * 100000}
  client._current_key = "a-different-test-key" * 100
  client.timeout = 999
  assert client.request_payload_bytes(messages) == measured
  request = _capture_invocation(monkeypatch, client, messages)
  assert _size(_payload(request)) == measured
  assert "audit_only" not in json.dumps(_payload(request))
