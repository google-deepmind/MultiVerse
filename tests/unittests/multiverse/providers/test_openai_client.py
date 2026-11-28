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

"""Tests for multiverse.providers.openai_client."""

import json
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from openai.types.responses import Response

from multiverse.execution.multi_turn import rewrap_ai_message
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import messages_from_dict
from multiverse.providers.messages import ToolMessage
from multiverse.providers.openai_client import OpenAIClient
from multiverse.verification.execution_trace import serialize_execution_trace


class TestOpenAIClientToolFormat(unittest.TestCase):

  @patch("multiverse.providers.openai_client.OpenAI")
  def setUp(self, mock_openai_cls):
    # Default client: strict_enabled=False
    self.client = OpenAIClient(
        api_keys=["test-key"],
        model_name="gpt-5.2",
        temperature=1.0,
        supports_thinking=True,
        thinking_level="HIGH",
    )
    # Strict-enabled client for tests that need strict mode
    self.strict_client = OpenAIClient(
        api_keys=["test-key"],
        model_name="gpt-5.2",
        temperature=1.0,
        supports_thinking=True,
        thinking_level="HIGH",
        strict_enabled=True,
    )

  # --- strict_enabled=True tests ---

  def test_convert_tools_strict_enabled_includes_strict_true(self):
    """When strict_enabled=True, each tool definition includes strict: True."""
    tools = [
        {
            "name": "gridwell_mail_send_message",
            "description": "Send an email",
            "parameters": {
                "type": "object",
                "properties": {"to": {"type": "string"}},
                "required": ["to"],
                "additionalProperties": False,
            },
        },
        {
            "name": "calendar_create_event",
            "description": "Create a calendar event",
            "parameters": {
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
                "additionalProperties": False,
            },
        },
    ]
    result = self.strict_client._convert_tools_to_openai_format(tools)

    for tool in result:
      self.assertTrue(tool["strict"])

  def test_convert_tools_strict_enabled_extracts_correct_fields(self):
    """With strict_enabled=True: type, name, description, parameters, strict are in output."""
    tools = [{
        "name": "test_func",
        "description": "A test",
        "parameters": {"type": "object", "properties": {}},
        "response": {"type": "string"},  # should not appear in output
    }]
    result = self.strict_client._convert_tools_to_openai_format(tools)

    expected_keys = {"type", "name", "description", "parameters", "strict"}
    self.assertEqual(set(result[0].keys()), expected_keys)
    self.assertNotIn("response", result[0])

  def test_convert_tools_strict_enabled_deep_nesting_skips_strict(self):
    """With strict_enabled=True, tools with >10 levels of nesting do NOT get strict: True."""
    # Build a schema with 12 levels of nesting
    schema = {"type": "string"}
    for _ in range(12):
      schema = {
          "type": "object",
          "properties": {"child": schema},
          "required": ["child"],
          "additionalProperties": False,
      }

    tools = [{"name": "deep_tool", "description": "Deep", "parameters": schema}]
    result = self.strict_client._convert_tools_to_openai_format(tools)

    self.assertIs(result[0]["strict"], False)

  def test_convert_tools_dynamic_dictionary_skips_strict(self):
    """Strict mode must not turn a dynamic key/value map into an empty map."""
    parameters = {
        "type": "object",
        "properties": {
            "labels": {
                "type": "object",
                "additionalProperties": {"type": "string"},
            }
        },
    }
    result = self.strict_client._convert_tools_to_openai_format([{
        "name": "dynamic_map",
        "description": "Accept arbitrary labels",
        "parameters": parameters,
    }])

    self.assertIs(result[0]["strict"], False)
    self.assertEqual(result[0]["parameters"], parameters)

  def test_convert_tools_unstructured_nested_object_skips_strict(self):
    parameters = {
        "type": "object",
        "properties": {
            "payload": {"type": "object", "properties": {}},
        },
    }
    result = self.strict_client._convert_tools_to_openai_format([{
        "name": "free_form",
        "parameters": parameters,
    }])

    self.assertIs(result[0]["strict"], False)

  # --- strict_enabled=False (default) tests ---

  def test_convert_tools_strict_disabled_sends_explicit_false(self):
    """Responses tools must opt out of server schema normalization."""
    tools = [
        {
            "name": "gridwell_mail_send_message",
            "description": "Send an email",
            "parameters": {
                "type": "object",
                "properties": {"to": {"type": "string"}},
            },
        },
        {
            "name": "calendar_create_event",
            "description": "Create a calendar event",
            "parameters": {
                "type": "object",
                "properties": {"title": {"type": "string"}},
            },
        },
    ]
    result = self.client._convert_tools_to_openai_format(tools)

    for tool in result:
      self.assertIs(tool["strict"], False)

  def test_convert_tools_strict_disabled_output_keys(self):
    """With strict_enabled=False: only type, name, description, parameters in output."""
    tools = [{
        "name": "test_func",
        "description": "A test",
        "parameters": {"type": "object", "properties": {}},
        "response": {"type": "string"},
    }]
    result = self.client._convert_tools_to_openai_format(tools)

    expected_keys = {"type", "name", "description", "parameters", "strict"}
    self.assertEqual(set(result[0].keys()), expected_keys)

  def test_invoke_sends_authored_optional_schema_with_explicit_false(self):
    parameters = {
        "type": "object",
        "properties": {
            "userId": {"type": "string"},
            "ids": {"type": "array", "items": {"type": "string"}},
        },
        "required": [],
    }
    self.client.bind_tools([{
        "name": "batch_delete_messages",
        "description": "Delete selected messages",
        "parameters": parameters,
    }])
    self.client._parse_openai_response = MagicMock(
        return_value=AIMessage(content="ok")
    )

    self.client.invoke([HumanMessage(content="delete them")])

    wire_tool = self.client.client.responses.create.call_args.kwargs["tools"][0]
    self.assertIs(wire_tool["strict"], False)
    self.assertEqual(wire_tool["parameters"], parameters)
    self.assertEqual(wire_tool["parameters"]["required"], [])

  # --- Common tests (not affected by strict flag) ---

  def test_convert_tools_preserves_parameters(self):
    """Parameters dict is passed through as-is."""
    params = {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "Search query"}
        },
        "required": ["query"],
        "additionalProperties": False,
    }
    tools = [{"name": "search", "description": "Search", "parameters": params}]
    result = self.client._convert_tools_to_openai_format(tools)

    self.assertEqual(result[0]["parameters"], params)

  def test_get_schema_nesting_depth_shallow(self):
    """Shallow schema returns correct depth."""
    schema = {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "age": {"type": "integer"},
        },
    }
    depth = OpenAIClient._get_schema_nesting_depth(schema)
    self.assertEqual(depth, 1)

  def test_get_schema_nesting_depth_nested(self):
    """Nested schema returns correct depth."""
    schema = {
        "type": "object",
        "properties": {
            "level1": {
                "type": "object",
                "properties": {
                    "level2": {
                        "type": "object",
                        "properties": {"level3": {"type": "string"}},
                    }
                },
            }
        },
    }
    depth = OpenAIClient._get_schema_nesting_depth(schema)
    self.assertEqual(depth, 3)

  def test_get_schema_nesting_depth_with_array_items(self):
    """Array items contribute to nesting depth."""
    schema = {
        "type": "object",
        "properties": {
            "list": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                },
            }
        },
    }
    depth = OpenAIClient._get_schema_nesting_depth(schema)
    # properties -> list (1) -> items (2) -> properties -> value (3)
    self.assertEqual(depth, 3)

  def test_get_schema_nesting_depth_empty(self):
    """Empty schema returns depth 0."""
    self.assertEqual(OpenAIClient._get_schema_nesting_depth({}), 0)
    self.assertEqual(OpenAIClient._get_schema_nesting_depth("not a dict"), 0)


class TestOpenAIResponsesReplay(unittest.TestCase):

  def test_continuation_preserves_all_output_items_for_every_model(self):
    response = Response.model_validate({
        "id": "resp_one",
        "created_at": 0,
        "object": "response",
        "model": "gpt-6-astra",
        "status": "completed",
        "parallel_tool_calls": True,
        "tool_choice": "auto",
        "tools": [],
        "output": [
            {
                "type": "reasoning",
                "id": "rs_one",
                "summary": [{"type": "summary_text", "text": "first"}],
                "encrypted_content": "opaque-state",
            },
            {
                "type": "function_call",
                "id": "fc_one",
                "call_id": "call_one",
                "name": "lookup",
                "arguments": '{"key":"A"}',
                "status": "completed",
            },
            {
                "type": "reasoning",
                "id": "rs_two",
                "summary": [{"type": "summary_text", "text": "second"}],
                "encrypted_content": "second-opaque-state",
            },
            {
                "type": "function_call",
                "id": "fc_two",
                "call_id": "call_two",
                "name": "lookup",
                "arguments": '{"key":"B"}',
                "status": "completed",
            },
        ],
    })
    model_cases = (
        ("gpt-6-astra", {"supports_thinking": True, "thinking_level": "HIGH"}),
        ("gpt-5.6-sol", {"supports_thinking": True, "thinking_level": "HIGH"}),
        ("gpt-future-reasoner", {}),
    )
    for model_name, model_options in model_cases:
      with (
          self.subTest(model_name=model_name),
          patch("multiverse.providers.openai_client.OpenAI") as openai_cls,
      ):
        client = OpenAIClient(
            api_keys="test-only",
            model_name=model_name,
            **model_options,
        )
        client.client.responses.create.return_value = response
        message = client.invoke([HumanMessage("Look up A and B")])
        request = openai_cls.return_value.responses.create.call_args.kwargs
        self.assertIs(request["store"], False)
        self.assertEqual(request["include"], ["reasoning.encrypted_content"])
        restored = messages_from_dict(
            json.loads(json.dumps([message.to_dict()]))
        )[0]
        message = rewrap_ai_message(restored)
        _, replay = client._messages_to_openai_format([
            HumanMessage("Look up A and B"),
            message,
            ToolMessage("A found", tool_call_id="call_one"),
            ToolMessage("B found", tool_call_id="call_two"),
        ])

      self.assertEqual(
          replay[1:5],
          [item.model_dump(exclude_none=True) for item in response.output],
      )
      self.assertEqual(
          message.summary,
          [
              {"text": "first", "type": "summary_text"},
              {"text": "second", "type": "summary_text"},
          ],
      )
      self.assertEqual(
          [item["call_id"] for item in replay[5:]], ["call_one", "call_two"]
      )
      serialized = serialize_execution_trace([message.to_dict()])
      self.assertNotIn("opaque-state", serialized)
      self.assertNotIn("responses_output", serialized)
      parts = json.loads(serialized)["messages"][0]["parts"]
      self.assertEqual(
          len([part for part in parts if part["type"] == "tool_call"]), 2
      )


class TestOpenAIClientTemperatureOmission(unittest.TestCase):
  """Temperature omission is record-driven (`supports_sampling`), not a name."""

  def _request_kwargs(
      self,
      *,
      model_name,
      supports_sampling,
      supports_thinking=False,
      thinking_level=None,
  ):
    with patch("multiverse.providers.openai_client.OpenAI"):
      client = OpenAIClient(
          api_keys=["test-key"],
          model_name=model_name,
          temperature=1.0,
          supports_sampling=supports_sampling,
          supports_thinking=supports_thinking,
          thinking_level=thinking_level,
      )
    client._parse_openai_response = MagicMock(
        return_value=AIMessage(content="ok")
    )
    client.invoke([HumanMessage(content="hi")])
    return client.client.responses.create.call_args.kwargs

  def test_sampling_model_sends_temperature(self):
    kwargs = self._request_kwargs(
        model_name="gpt-7-chat", supports_sampling=True
    )
    self.assertEqual(kwargs["temperature"], 1.0)

  def test_no_sampling_model_omits_temperature_without_name_heuristic(self):
    # A reasoning model whose name does not start with "o" omits
    # temperature purely because its record declares supports_sampling=False.
    kwargs = self._request_kwargs(
        model_name="gpt-7-chat", supports_sampling=False
    )
    self.assertNotIn("temperature", kwargs)

  def test_model_name_never_decides_temperature(self):
    # There is no "o"-prefix name heuristic: a model whose record declares
    # sampling gets its temperature whatever its name.
    kwargs = self._request_kwargs(
        model_name="o5-preview", supports_sampling=True
    )
    self.assertEqual(kwargs["temperature"], 1.0)

  def test_unregistered_openai_model_keeps_the_native_none_effort(self):
    kwargs = self._request_kwargs(
        model_name="gpt-7-custom",
        supports_sampling=False,
        supports_thinking=True,
        thinking_level="none",
    )
    self.assertEqual(kwargs["reasoning"], {"effort": "none"})


if __name__ == "__main__":
  unittest.main()
