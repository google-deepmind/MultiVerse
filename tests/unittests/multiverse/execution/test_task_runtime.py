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

"""Tests for task runtime, conversation and schema preparation."""

import os
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.exceptions import MaxToolLimitExceeded
from multiverse.execution.conversation_preparation import ConversationPreparer
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.schema_processing import SchemaProcessor
from multiverse.execution.task_runtime import TaskRuntimePreparer
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import ModelInfo


class TestTaskRuntimePreparer(unittest.TestCase):

  def setUp(self):
    self.original_working_directory = os.getcwd()
    self.mock_dataset = {
        "user_simulation_metadata": {
            "query": "test query",
            "user_goals": [{"goal": "turn 1"}],
        },
        "environment_config": {
            "available_services": [{"connector": "test_tool"}],
            "initialization": {
                "install_dependencies_and_clone_repos_code": "",
                "setup_code": "",
            },
        },
        "verification": {
            "assertion_code": "",
            "gold_db_diff": "{}",
        },
        "task_id": "test_task_id",
    }
    self.model_name = Model.GEMINI_3_1_PRO_HIGH.value

  def tearDown(self):
    os.chdir(self.original_working_directory)
    evaluation_data["global_context_variables"] = None
    os.environ.pop("MULTIVERSE_SIMULATION_LOCAL_DATETIME", None)

  @patch("multiverse.execution.task_runtime.EnvironmentRuntime.import_modules")
  @patch("multiverse.execution.task_runtime.EnvConfig.load")
  @patch("multiverse.execution.environment_runtime.execute_db_init")
  @patch("multiverse.execution.task_runtime.ModelFactory.get_llm")
  @patch("multiverse.execution.task_runtime.get_model_configuration")
  @patch("multiverse.execution.schema_processing.read_json_file")
  def test_action_agent_is_none_for_non_bare_harness_agent(
      self,
      mock_read_json_file,
      mock_get_model_configuration,
      mock_get_llm,
      mock_execute_db_init,
      mock_env_load,
      mock_import_modules,
  ):
    """Test that action_agent is None when agent_type is not 'bare_harness_agent'."""
    mock_read_json_file.return_value = [
        {"name": "test_tool_function", "parameters": {"properties": {}}}
    ]
    mock_get_model_configuration.return_value = ModelInfo(
        name="gemini-test",
        provider="google",
        api_key_env="GEMINI_API_KEY",
        supports_thinking=True,
        thinking_level="HIGH",
    )
    mock_llm_instance = MagicMock()
    mock_get_llm.return_value = mock_llm_instance
    mock_llm_instance.bind_tools.return_value = "bound_llm_with_tools"

    preparer = TaskRuntimePreparer(self.model_name, self.mock_dataset)
    prepared = preparer.prepare(
        self.model_name, agent_type="end_user_harness_agent"
    )
    mt_config = prepared.multi_turn_configuration

    self.assertIn("action_agent", mt_config)
    self.assertIsNone(mt_config["action_agent"])
    mock_get_llm.assert_called_with(
        Model.GEMINI_3_1_PRO_HIGH.value
    )  # Called for simulated_user_agent
    mock_get_llm.assert_called_once()  # Only called once, not for action_agent

    # Gold playback needs neither an action LLM nor a simulated-user client.
    mock_get_llm.reset_mock()
    gold_runtime = preparer.prepare(self.model_name, agent_type="gold_replay")
    self.assertIsNone(gold_runtime.multi_turn_configuration["action_agent"])
    self.assertIsNone(
        gold_runtime.multi_turn_configuration["simulated_user_agent"]
    )
    mock_get_llm.assert_not_called()

  @patch("multiverse.execution.task_runtime.EnvironmentRuntime.import_modules")
  @patch("multiverse.execution.task_runtime.EnvConfig.load")
  @patch("multiverse.execution.environment_runtime.execute_db_init")
  @patch("multiverse.execution.task_runtime.ModelFactory.get_llm")
  @patch("multiverse.execution.task_runtime.get_model_configuration")
  @patch("multiverse.execution.schema_processing.read_json_file")
  def test_action_agent_is_llm_for_bare_harness_agent(
      self,
      mock_read_json_file,
      mock_get_model_configuration,
      mock_get_llm,
      mock_execute_db_init,
      mock_env_load,
      mock_import_modules,
  ):
    """Test that action_agent is an LLM when agent_type is 'bare_harness_agent'."""
    mock_read_json_file.return_value = [
        {"name": "test_tool_function", "parameters": {"properties": {}}}
    ]
    mock_get_model_configuration.return_value = ModelInfo(
        name="gemini-test",
        provider="google",
        api_key_env="GEMINI_API_KEY",
        supports_thinking=True,
        thinking_level="HIGH",
    )
    mock_llm_instance = MagicMock()
    mock_get_llm.return_value = mock_llm_instance
    mock_llm_instance.bind_tools.return_value = "bound_llm_with_tools"

    preparer = TaskRuntimePreparer(self.model_name, self.mock_dataset)
    prepared = preparer.prepare(
        self.model_name, agent_type="bare_harness_agent"
    )
    mt_config = prepared.multi_turn_configuration

    self.assertIn("action_agent", mt_config)
    self.assertEqual(mt_config["action_agent"], "bound_llm_with_tools")
    self.assertEqual(
        mock_get_llm.call_count, 2
    )  # Once for simulated_user_agent, once for action_agent
    mock_llm_instance.bind_tools.assert_called_once()

  @patch("multiverse.execution.task_runtime.EnvironmentRuntime.import_modules")
  @patch("multiverse.execution.task_runtime.EnvConfig.load")
  @patch("multiverse.execution.environment_runtime.execute_db_init")
  @patch("multiverse.execution.task_runtime.ModelFactory.get_llm")
  @patch("multiverse.execution.task_runtime.get_model_configuration")
  @patch("multiverse.execution.schema_processing.read_json_file")
  def test_prepare_populates_global_context_variables(
      self,
      mock_read_json_file,
      mock_get_model_configuration,
      mock_get_llm,
      mock_execute_db_init,
      mock_env_load,
      mock_import_modules,
  ):
    """Task preparation populates evaluation_data with global context."""
    self.mock_dataset["user_simulation_metadata"][
        "global_context_variables"
    ] = (
        "User prefers English.\n"
        "/// CURRENT DATETIME ///\n"
        "2026-02-22T05:46:00+13:00"
    )

    mock_read_json_file.return_value = [
        {"name": "test_tool_function", "parameters": {"properties": {}}}
    ]
    mock_get_model_configuration.return_value = ModelInfo(
        name="gemini-test",
        provider="google",
        api_key_env="GEMINI_API_KEY",
        supports_thinking=True,
        thinking_level="HIGH",
    )
    mock_llm_instance = MagicMock()
    mock_get_llm.return_value = mock_llm_instance
    mock_llm_instance.bind_tools.return_value = "bound_llm_with_tools"

    preparer = TaskRuntimePreparer(self.model_name, self.mock_dataset)
    preparer.prepare(self.model_name, agent_type="end_user_harness_agent")

    self.assertEqual(
        evaluation_data["global_context_variables"],
        "User prefers English.\n"
        "/// CURRENT DATETIME ///\n"
        "2026-02-22T05:46:00+13:00",
    )
    self.assertEqual(
        os.environ["MULTIVERSE_SIMULATION_LOCAL_DATETIME"],
        "2026-02-22T05:46:00+13:00",
    )

    # A later task in the same test process must not inherit the first task's
    # time metadata when its otherwise valid context has no datetime marker.
    self.mock_dataset["user_simulation_metadata"][
        "global_context_variables"
    ] = "User prefers English."
    preparer.prepare(self.model_name, agent_type="end_user_harness_agent")

    self.assertEqual(
        evaluation_data["global_context_variables"], "User prefers English."
    )
    self.assertNotIn("MULTIVERSE_SIMULATION_LOCAL_DATETIME", os.environ)


class TestConversationPreparer(unittest.TestCase):

  def test_prepare_query_with_query_only(self):
    """Test prepare_query with only a query, no additional data."""
    result = ConversationPreparer.prepare_query("Book a flight to NYC")
    self.assertEqual(result, "USER_QUERY:\nBook a flight to NYC")
    self.assertNotIn("ADDITIONAL_DATA", result)
    self.assertNotIn("GLOBAL_CONTEXT", result)

  def test_prepare_query_with_additional_data(self):
    """Test prepare_query with query and additional data."""
    result = ConversationPreparer.prepare_query(
        "Book a flight", additional_data="Premium economy"
    )
    self.assertIn("USER_QUERY:\nBook a flight", result)
    self.assertIn("ADDITIONAL_DATA:\nPremium economy", result)
    self.assertNotIn("GLOBAL_CONTEXT", result)

  def test_prepare_query_raises_on_empty_query(self):
    """Test prepare_query raises exception on empty query."""
    with self.assertRaises(Exception) as context:
      ConversationPreparer.prepare_query("")
    self.assertIn("No query text found", str(context.exception))


class TestSchemaProcessor(unittest.TestCase):

  def setUp(self):
    self.processor = SchemaProcessor()

  # --- convert_schema_for_provider: nullable handling ---

  def test_convert_schema_nullable_true_to_type_union(self):
    """nullable: true with string type becomes type union ["null", "string"]."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": True}},
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    field = result[0]["parameters"]["properties"]["field"]
    self.assertEqual(field["type"], ["null", "string"])
    self.assertNotIn("nullable", field)

  def test_convert_schema_nullable_false_strips_keyword(self):
    """nullable: false on a required field keeps original type and strips nullable keyword."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": False}},
            "required": ["field"],
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    field = result[0]["parameters"]["properties"]["field"]
    self.assertEqual(field["type"], "string")
    self.assertNotIn("nullable", field)

  def test_convert_schema_nullable_true_list_type(self):
    """nullable: true with list type prepends 'null' to the list."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "field": {"type": ["string", "integer"], "nullable": True}
            },
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    field = result[0]["parameters"]["properties"]["field"]
    self.assertEqual(field["type"], ["null", "string", "integer"])
    self.assertNotIn("nullable", field)

  def test_convert_schema_nullable_true_already_has_null(self):
    """nullable: true with type list already containing 'null' does not duplicate."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "field": {"type": ["string", "null"], "nullable": True}
            },
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    field = result[0]["parameters"]["properties"]["field"]
    self.assertEqual(field["type"], ["string", "null"])

  def test_convert_schema_nested_nullable(self):
    """nullable inside nested objects is handled recursively."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "outer": {
                    "type": "object",
                    "properties": {
                        "inner": {"type": "integer", "nullable": True}
                    },
                }
            },
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    inner = result[0]["parameters"]["properties"]["outer"]["properties"][
        "inner"
    ]
    self.assertEqual(inner["type"], ["null", "integer"])
    self.assertNotIn("nullable", inner)

  def test_convert_schema_preserves_other_fields(self):
    """description, default, enum etc. pass through unchanged."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "field": {
                    "type": "string",
                    "description": "A field",
                    "default": "me",
                    "enum": ["a", "b"],
                }
            },
        },
    }]
    result = self.processor.convert_schema_for_provider(schema)
    field = result[0]["parameters"]["properties"]["field"]
    self.assertEqual(field["description"], "A field")
    self.assertEqual(field["default"], "me")
    self.assertEqual(field["enum"], ["a", "b"])

  def test_convert_schema_nullable_enum_and_anyof_admit_null(self):
    """Nullable applies to the complete schema, not only its type keyword."""
    import jsonschema

    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "choice": {
                    "type": "string",
                    "enum": ["a", "b"],
                    "nullable": True,
                },
                "value": {
                    "anyOf": [{"type": "string"}, {"type": "number"}],
                    "nullable": True,
                },
            },
        },
    }]
    params = self.processor.convert_schema_for_provider(schema)[0]["parameters"]
    jsonschema.validate({"choice": None, "value": None}, params)
    self.assertEqual(params["properties"]["choice"]["enum"], [None, "a", "b"])
    self.assertEqual(
        params["properties"]["value"]["anyOf"][-1], {"type": "null"}
    )

  def test_convert_schema_nullable_bypasses_sibling_type_and_anyof(self):
    """Null must satisfy the complete node, including sibling constraints."""
    import jsonschema

    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "value": {
                    "type": "string",
                    "anyOf": [
                        {"type": "string", "minLength": 2},
                        {"type": "string", "pattern": "^x"},
                    ],
                    "nullable": True,
                }
            },
        },
    }]
    params = self.processor.convert_schema_for_provider(schema)[0]["parameters"]
    jsonschema.validate({"value": None}, params)

  def test_convert_schema_does_not_rewrite_property_names_or_literal_defaults(
      self,
  ):
    """Schema-looking JSON data and parameter names remain ordinary data."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "nullable": True},
                "nullable": {"type": "integer", "nullable": True},
                "anyOf": {"type": "boolean", "nullable": True},
                "payload": {
                    "type": "object",
                    "default": {"type": "literal", "nullable": True},
                },
            },
        },
    }]
    params = self.processor.convert_schema_for_provider(schema)[0]["parameters"]
    self.assertEqual(
        set(params["properties"]), {"type", "nullable", "anyOf", "payload"}
    )
    self.assertEqual(params["properties"]["type"]["type"], ["null", "string"])
    self.assertEqual(
        params["properties"]["nullable"]["type"], ["null", "integer"]
    )
    self.assertEqual(
        params["properties"]["payload"]["default"],
        {"type": "literal", "nullable": True},
    )

  # --- prepare_schema_for_openai_strict ---

  def test_prepare_openai_strict_adds_additional_properties_false(self):
    """All object nodes get additionalProperties: false."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {"a": {"type": "string"}},
        },
    }]
    result = self.processor.prepare_schema_for_openai_strict(schema)
    self.assertFalse(result[0]["parameters"]["additionalProperties"])

  def test_prepare_openai_strict_populates_required(self):
    """required is set to all property names."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "x": {"type": "string"},
                "y": {"type": "integer"},
            },
            "required": [],
        },
    }]
    result = self.processor.prepare_schema_for_openai_strict(schema)
    self.assertCountEqual(result[0]["parameters"]["required"], ["x", "y"])

  def test_prepare_openai_strict_preserves_dynamic_map_as_non_strict(self):
    """A dynamic-key contract must not be rewritten into an empty object."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "data": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "properties": {},
                }
            },
        },
    }]
    result = self.processor.prepare_schema_for_openai_strict(schema)
    data_prop = result[0]["parameters"]["properties"]["data"]
    self.assertEqual(data_prop["additionalProperties"], {"type": "string"})
    self.assertNotIn("additionalProperties", result[0]["parameters"])
    self.assertNotIn("required", result[0]["parameters"])

  def test_prepare_openai_strict_nested_objects(self):
    """Strict mode applied recursively to nested objects and array items."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "nested": {
                    "type": "object",
                    "properties": {"deep": {"type": "string"}},
                },
                "arr": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {"item_field": {"type": "number"}},
                    },
                },
            },
        },
    }]
    result = self.processor.prepare_schema_for_openai_strict(schema)
    nested = result[0]["parameters"]["properties"]["nested"]
    self.assertFalse(nested["additionalProperties"])
    self.assertEqual(nested["required"], ["deep"])

    arr_items = result[0]["parameters"]["properties"]["arr"]["items"]
    self.assertFalse(arr_items["additionalProperties"])
    self.assertEqual(arr_items["required"], ["item_field"])

  def test_prepare_openai_strict_strips_disallowed_keywords(self):
    """Validation-only keywords unsupported by strict mode are removed."""
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "minLength": 1,
                    "maxLength": 100,
                    "pattern": "^[a-z]+$",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 10,
                    "uniqueItems": True,
                },
                "score": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": 100,
                    "exclusiveMinimum": 0,
                    "exclusiveMaximum": 100,
                    "multipleOf": 0.5,
                },
                "meta": {
                    "type": "object",
                    "properties": {"k": {"type": "string", "format": "uri"}},
                    "minProperties": 1,
                    "maxProperties": 5,
                },
            },
            "required": ["name", "tags", "score", "meta"],
        },
    }]
    result = self.processor.prepare_schema_for_openai_strict(schema)
    params = result[0]["parameters"]

    # Structural keywords preserved
    self.assertEqual(params["properties"]["name"]["type"], "string")
    self.assertEqual(params["properties"]["tags"]["type"], "array")
    self.assertEqual(params["properties"]["tags"]["items"], {"type": "string"})

    # All disallowed keywords stripped
    disallowed = {
        "minProperties",
        "maxProperties",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "minimum",
        "maximum",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "pattern",
        "uniqueItems",
        "multipleOf",
        "format",
    }

    def _collect_keys(obj):
      keys = set()
      if isinstance(obj, dict):
        keys.update(obj.keys())
        for v in obj.values():
          keys.update(_collect_keys(v))
      elif isinstance(obj, list):
        for item in obj:
          keys.update(_collect_keys(item))
      return keys

    all_keys = _collect_keys(result)
    self.assertFalse(
        disallowed & all_keys,
        f"Disallowed keywords still present: {disallowed & all_keys}",
    )

  def test_prepare_openai_strict_nullifies_fields_before_requiring_them(self):
    """Strict mode preserves ordinary JSON-Schema optionality via null."""
    import jsonschema

    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "required_name": {"type": "string"},
                "optional_count": {"type": "integer"},
                "optional_choice": {
                    "type": "string",
                    "enum": ["a", "b"],
                },
            },
            "required": ["required_name"],
        },
    }]
    params = self.processor.prepare_schema_for_openai_strict(schema)[0][
        "parameters"
    ]

    self.assertEqual(params["properties"]["required_name"]["type"], "string")
    self.assertEqual(
        params["properties"]["optional_count"]["type"], ["null", "integer"]
    )
    self.assertEqual(
        params["properties"]["optional_choice"]["enum"], [None, "a", "b"]
    )
    self.assertCountEqual(
        params["required"],
        ["required_name", "optional_count", "optional_choice"],
    )
    jsonschema.validate(
        {
            "required_name": "present",
            "optional_count": None,
            "optional_choice": None,
        },
        params,
    )

  def test_prepare_openai_strict_preserves_schema_like_literal_data(self):
    schema = [{
        "name": "t",
        "parameters": {
            "type": "object",
            "properties": {
                "payload": {
                    "type": "object",
                    "default": {
                        "type": "literal",
                        "nullable": True,
                        "minLength": 4,
                    },
                }
            },
        },
    }]
    payload = self.processor.prepare_schema_for_openai_strict(schema)[0][
        "parameters"
    ]["properties"]["payload"]
    self.assertEqual(
        payload["default"],
        {"type": "literal", "nullable": True, "minLength": 4},
    )

  # --- transform_schema: provider-specific behavior ---

  @patch.dict(os.environ, {"OPENAI_STRICT_SCHEMA": "true"})
  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_transform_schema_openai_strict_on_applies_both_conversions(
      self, mock_get_config
  ):
    """OpenAI provider with OPENAI_STRICT_SCHEMA=true gets nullable conversion AND strict mode."""
    mock_get_config.return_value = ModelInfo(
        name="gpt-5.2", provider="openai", api_key_env="OPENAI_API_KEY"
    )
    data = [{
        "name": "func",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": True}},
            "required": [],
        },
    }]
    result = self.processor.transform_schema(data, "mod", "gpt_5_2")
    field = result[0]["parameters"]["properties"]["field"]
    # nullable converted (null first)
    self.assertEqual(field["type"], ["null", "string"])
    self.assertNotIn("nullable", field)
    # strict mode applied
    self.assertFalse(result[0]["parameters"]["additionalProperties"])
    self.assertEqual(result[0]["parameters"]["required"], ["field"])

  @patch.dict(os.environ, {}, clear=False)
  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_transform_schema_openai_strict_off_no_conversion(
      self, mock_get_config
  ):
    """OpenAI provider with strict OFF gets nullable conversion but no strict pre-processing."""
    # Ensure env var is not set
    os.environ.pop("OPENAI_STRICT_SCHEMA", None)
    mock_get_config.return_value = ModelInfo(
        name="gpt-5.2", provider="openai", api_key_env="OPENAI_API_KEY"
    )
    data = [{
        "name": "func",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": True}},
            "required": [],
        },
    }]
    result = self.processor.transform_schema(data, "mod", "gpt_5_2")
    field = result[0]["parameters"]["properties"]["field"]
    # nullable converted to type union (null first)
    self.assertEqual(field["type"], ["null", "string"])
    self.assertNotIn("nullable", field)
    # strict mode NOT applied
    self.assertNotIn("additionalProperties", result[0]["parameters"])
    self.assertEqual(result[0]["parameters"]["required"], [])

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_transform_schema_claude_applies_nullable_only(self, mock_get_config):
    """Anthropic provider gets nullable conversion but NO strict mode."""
    mock_get_config.return_value = ModelInfo(
        name="claude-sonnet",
        provider="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
    )
    data = [{
        "name": "func",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": True}},
            "required": [],
        },
    }]
    result = self.processor.transform_schema(data, "mod", "claude")
    field = result[0]["parameters"]["properties"]["field"]
    # nullable converted (null first)
    self.assertEqual(field["type"], ["null", "string"])
    self.assertNotIn("nullable", field)
    # strict mode NOT applied
    self.assertNotIn("additionalProperties", result[0]["parameters"])
    self.assertEqual(result[0]["parameters"]["required"], [])

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_transform_schema_gemini_no_conversion(self, mock_get_config):
    """Google provider gets NO conversion at all."""
    mock_get_config.return_value = ModelInfo(
        name="gemini-2.5-pro", provider="google", api_key_env="GEMINI_API_KEY"
    )
    data = [{
        "name": "func",
        "parameters": {
            "type": "object",
            "properties": {"field": {"type": "string", "nullable": True}},
            "required": [],
        },
    }]
    result = self.processor.transform_schema(data, "mod", "gemini_3_1_pro_high")
    field = result[0]["parameters"]["properties"]["field"]
    # No conversion at all
    self.assertEqual(field["type"], "string")
    self.assertTrue(field["nullable"])
    self.assertNotIn("additionalProperties", result[0]["parameters"])
    self.assertEqual(result[0]["parameters"]["required"], [])

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_transform_schema_gemini_omits_enum_with_empty_string(
      self, mock_get_config
  ):
    """Gemini must not receive an enum it rejects at request validation."""
    mock_get_config.return_value = ModelInfo(
        name="gemini-3.5-flash",
        provider="google",
        api_key_env="GEMINI_API_KEY",
    )
    data = [{
        "name": "update_task",
        "parameters": {
            "type": "object",
            "properties": {
                "CallType": {
                    "type": "string",
                    "enum": ["Inbound", "Outbound", ""],
                    "description": "Empty string clears the field.",
                },
                "Status": {
                    "type": "string",
                    "enum": ["Open", "Closed"],
                },
            },
        },
    }]

    result = self.processor.transform_schema(data, "salespower", "gemini")

    # Keep the canonical schema intact for logging and non-provider consumers.
    self.assertEqual(
        result[0]["parameters"]["properties"]["CallType"]["enum"],
        ["Inbound", "Outbound", ""],
    )
    gemini_parameters = result[0]["_gemini_parameters"].to_json_dict()
    call_type = gemini_parameters["properties"]["CallType"]
    status = gemini_parameters["properties"]["Status"]
    self.assertNotIn("enum", call_type)
    self.assertEqual(call_type["description"], "Empty string clears the field.")
    self.assertEqual(status["enum"], ["Open", "Closed"])

  # --- validate_schema_limits ---

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_validate_schema_limits_all_openai_models(self, mock_get_config):
    """Limit is checked for all OpenAI models, not just gpt-4.1 and o3."""
    mock_get_config.return_value = ModelInfo(
        name="gpt-5.2", provider="openai", api_key_env="OPENAI_API_KEY"
    )
    self.processor.transformed_schema = [{}] * 129
    with self.assertRaises(MaxToolLimitExceeded):
      self.processor.validate_schema_limits("gpt_5_2")

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_validate_schema_limits_passes_under_limit(self, mock_get_config):
    """No error when tool count is within limit."""
    mock_get_config.return_value = ModelInfo(
        name="gpt-5.2", provider="openai", api_key_env="OPENAI_API_KEY"
    )
    self.processor.transformed_schema = [{}] * 128
    self.processor.validate_schema_limits("gpt_5_2")  # Should not raise

  @patch("multiverse.execution.schema_processing.get_model_configuration")
  def test_validate_schema_limits_skips_non_openai(self, mock_get_config):
    """Non-OpenAI providers skip the limit check."""
    mock_get_config.return_value = ModelInfo(
        name="claude-sonnet",
        provider="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
    )
    self.processor.transformed_schema = [{}] * 200
    self.processor.validate_schema_limits("claude")  # Should not raise


if __name__ == "__main__":
  unittest.main()
