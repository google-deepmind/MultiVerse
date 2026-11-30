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

"""Provider-specific compilation of MultiVerse JSON tool schemas."""

import builtins
import copy
import os
from typing import Dict
from typing import List

# Keep SDK schema construction ahead of any test-time datetime monkeypatching.
os.environ.setdefault("DEFER_PYDANTIC_BUILD", "false")

from google.adk.tools._gemini_schema_util import _to_gemini_schema

from multiverse.config import CONTENT_DIR
from multiverse.exceptions import MaxToolLimitExceeded
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.utils.file_utils import read_json_file

ROOT_FOLDER = str(CONTENT_DIR)

_SCHEMA_MAP_KEYWORDS = frozenset({
    "$defs",
    "definitions",
    "dependentSchemas",
    "patternProperties",
    "properties",
})
_SCHEMA_LIST_KEYWORDS = frozenset({
    "allOf",
    "anyOf",
    "oneOf",
    "prefixItems",
})
_SCHEMA_SINGLE_KEYWORDS = frozenset({
    "additionalItems",
    "additionalProperties",
    "contains",
    "contentSchema",
    "else",
    "if",
    "items",
    "not",
    "propertyNames",
    "then",
    "unevaluatedItems",
    "unevaluatedProperties",
})


def _transform_schema_children(schema: dict, transform) -> dict:
  """Copy a schema node while transforming only child-schema positions.

  Property names and values under keywords such as ``default`` and ``example``
  are ordinary JSON data.  Walking every dictionary recursively would mistake
  a parameter literally named ``type`` or a default containing ``nullable``
  for JSON Schema syntax.
  """
  out = {}
  for key, value in schema.items():
    if key in _SCHEMA_MAP_KEYWORDS and isinstance(value, dict):
      out[key] = {name: transform(child) for name, child in value.items()}
    elif key == "dependencies" and isinstance(value, dict):
      out[key] = {
          name: (
              transform(child)
              if isinstance(child, dict)
              else copy.deepcopy(child)
          )
          for name, child in value.items()
      }
    elif key in _SCHEMA_LIST_KEYWORDS and isinstance(value, list):
      out[key] = [transform(child) for child in value]
    elif key in _SCHEMA_SINGLE_KEYWORDS and isinstance(value, dict):
      out[key] = transform(value)
    elif key == "items" and isinstance(value, list):
      out[key] = [transform(child) for child in value]
    else:
      out[key] = copy.deepcopy(value)
  return out


def _schema_admits_explicit_null(schema: dict) -> bool:
  """Evaluate the JSON Schema keywords that can reject a null instance."""
  schema_type = schema.get("type")
  if isinstance(schema_type, str) and schema_type != "null":
    return False
  if isinstance(schema_type, list) and "null" not in schema_type:
    return False

  enum = schema.get("enum")
  if isinstance(enum, list) and None not in enum:
    return False
  if "const" in schema and schema["const"] is not None:
    return False
  # A local reference cannot be evaluated without its containing document.
  # Be conservative; _allow_explicit_null will put null outside the reference.
  if "$ref" in schema:
    return False

  branches = schema.get("allOf")
  if isinstance(branches, list) and not all(
      isinstance(branch, dict) and _schema_admits_explicit_null(branch)
      for branch in branches
  ):
    return False
  branches = schema.get("anyOf")
  if isinstance(branches, list) and not any(
      isinstance(branch, dict) and _schema_admits_explicit_null(branch)
      for branch in branches
  ):
    return False
  branches = schema.get("oneOf")
  if isinstance(branches, list):
    matching = sum(
        isinstance(branch, dict) and _schema_admits_explicit_null(branch)
        for branch in branches
    )
    if matching != 1:
      return False
  negated = schema.get("not")
  if isinstance(negated, dict) and _schema_admits_explicit_null(negated):
    return False
  condition = schema.get("if")
  if isinstance(condition, dict):
    condition_matches = _schema_admits_explicit_null(condition)
    consequence = schema.get("then" if condition_matches else "else")
    if isinstance(consequence, dict) and not _schema_admits_explicit_null(
        consequence
    ):
      return False
  return True


def _allow_explicit_null(schema: dict) -> dict:
  """Return an equivalent schema which additionally admits JSON null."""
  if _schema_admits_explicit_null(schema):
    return schema

  out = copy.deepcopy(schema)
  schema_type = out.get("type")
  has_outer_constraints = bool(
      {"allOf", "const", "if", "not", "oneOf", "$ref"} & set(out)
  )
  if isinstance(schema_type, (str, list)) and not has_outer_constraints:
    types = [schema_type] if isinstance(schema_type, str) else list(schema_type)
    if "null" not in types:
      types = ["null", *types]
    out["type"] = types
    enum = out.get("enum")
    if isinstance(enum, list) and None not in enum:
      out["enum"] = [None, *enum]
    branches = out.get("anyOf")
    if isinstance(branches, list):
      out["anyOf"] = [*branches, {"type": "null"}]
    return out

  branches = out.get("anyOf")
  if isinstance(branches, list) and not has_outer_constraints:
    out["anyOf"] = [*branches, {"type": "null"}]
    enum = out.get("enum")
    if isinstance(enum, list) and None not in enum:
      out["enum"] = [None, *enum]
    return out

  return {"anyOf": [out, {"type": "null"}]}


def _adapt_schema_for_gemini(schema: dict) -> dict:
  """Preserve valid MultiVerse inputs that Gemini cannot express as enums.

  Gemini rejects a function declaration when any string enum member is the
  empty string.  Empty strings are nevertheless meaningful for some APIs
  (for example, clearing an optional Salespower field).  Removing only that
  member would silently narrow the API contract, so omit the provider-side
  enum constraint and leave the authoritative validation to MultiVerse.
  """
  out = _transform_schema_children(schema, _adapt_schema_for_gemini)
  enum = out.get("enum")
  if isinstance(enum, list) and "" in enum:
    out.pop("enum")
  return out


class SchemaProcessor:
  """Class to handle schema processing and transformation."""

  def __init__(self):
    self.transformed_schema = []

  def check_data_type(self, data):
    """
    Checks if the given data is a list of objects or a dict of dicts.

    Args:
        data: The data to check.

    Returns:
        "list_of_objects" if the data is a list of objects,
        "dict_of_dicts" if the data is a dict of dicts,
        "other" otherwise.
    """
    if isinstance(data, list):
      if builtins.all(isinstance(item, dict) for item in data):
        return "list_of_objects"
    elif isinstance(data, dict):
      if builtins.all(isinstance(value, dict) for value in data.values()):
        return "dict_of_dicts"
    return "other"

  def convert_schema_for_provider(self, schema: dict) -> dict:
    """
    Convert JSON Schema into provider-specific schema.

    - GPT/Claude -> JSON Schema draft 2020-12 (lowercase types)
    - Gemini -> Google function-calling schema (uppercase types, no anyOf/union)

    Also converts non-standard 'nullable' keyword to proper JSON Schema
    type unions (e.g. "type": ["null", "string"]) and auto-nullifies
    non-required fields so models can send null instead of empty values.
    """

    def _convert_node(obj):
      if not isinstance(obj, dict):
        return copy.deepcopy(obj)

      is_nullable = obj.get("nullable") is True
      new_obj = _transform_schema_children(obj, _convert_node)
      new_obj.pop("nullable", None)

      value = new_obj.get("type")
      if isinstance(value, list):
        new_obj["type"] = [
            item.lower() if isinstance(item, str) else item for item in value
        ]
      elif isinstance(value, str):
        new_obj["type"] = value.lower()

      if is_nullable:
        new_obj = _allow_explicit_null(new_obj)
      return new_obj

    def _convert_document(obj):
      if isinstance(obj, list):
        return [_convert_document(item) for item in obj]
      if not isinstance(obj, dict):
        return copy.deepcopy(obj)
      # Tool documents wrap the actual JSON Schema under ``parameters``.
      # The remaining tool metadata is data, not schema syntax.
      if "name" in obj and isinstance(obj.get("parameters"), dict):
        out = copy.deepcopy(obj)
        out["parameters"] = _convert_node(obj["parameters"])
        return out
      return _convert_node(obj)

    return _convert_document(schema)

  def prepare_schema_for_openai_strict(self, schema: list) -> list:
    """
    Apply OpenAI strict mode constraints to tool schemas.

    Strict mode requires:
    - 'additionalProperties': false on all object types
    - 'required' must list all property names
    - No non-standard keywords (nullable already stripped by convert_schema_for_provider)

    Should be called AFTER convert_schema_for_provider (which handles nullable).
    """
    _STRICT_DISALLOWED = {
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

    def _apply_strict_node(obj):
      if not isinstance(obj, dict):
        return copy.deepcopy(obj)

      original_required = set(obj.get("required") or [])
      new_obj = _transform_schema_children(obj, _apply_strict_node)
      for keyword in _STRICT_DISALLOWED:
        new_obj.pop(keyword, None)

      obj_type = new_obj.get("type")
      is_object = obj_type == "object" or (
          isinstance(obj_type, list) and "object" in obj_type
      )
      if not is_object:
        return new_obj

      new_obj["additionalProperties"] = False
      properties = new_obj.get("properties")
      if isinstance(properties, dict) and properties:
        for name in properties:
          if name not in original_required:
            properties[name] = _allow_explicit_null(properties[name])
        new_obj["required"] = list(properties)
      return new_obj

    def _apply_strict_document(obj):
      if isinstance(obj, list):
        return [_apply_strict_document(item) for item in obj]
      if not isinstance(obj, dict):
        return copy.deepcopy(obj)
      if "name" in obj and isinstance(obj.get("parameters"), dict):
        from multiverse.providers.openai_client import OpenAIClient

        if not OpenAIClient._schema_supports_strict(obj["parameters"]):
          return copy.deepcopy(obj)
        out = copy.deepcopy(obj)
        out["parameters"] = _apply_strict_node(obj["parameters"])
        return out
      from multiverse.providers.openai_client import OpenAIClient

      if not OpenAIClient._schema_supports_strict(obj):
        return copy.deepcopy(obj)
      return _apply_strict_node(obj)

    return _apply_strict_document(schema)

  def convert_schema_for_gemini(self, schema: list) -> list:
    """Sanitize tool schemas for Gemini using Google ADK's sanitizer.

    Dereferences $ref, strips unsupported fields (nullable,
    additionalProperties, etc.), and converts to Gemini Schema objects.
    """
    sanitized = copy.deepcopy(schema)
    for tool in sanitized:
      if "parameters" in tool:
        gemini_parameters = _adapt_schema_for_gemini(tool["parameters"])
        tool["_gemini_parameters"] = _to_gemini_schema(gemini_parameters)
    return sanitized

  def transform_schema(self, data, module_name, model_name):
    """
    Transforms the schema, filtering out objects with 'parameters.required': [] and
    properties of type 'array'.
    """
    if self.check_data_type(data) == "dict_of_dicts":
      data = list(data.values())

    model_name = model_name.lower()
    model_info = get_model_configuration(model_name)
    provider = model_info.provider

    if provider == "google":
      data = self.convert_schema_for_gemini(data)
    else:
      openai_strict = (
          provider == "openai"
          and os.getenv("OPENAI_STRICT_SCHEMA", "false").lower() == "true"
      )
      data = self.convert_schema_for_provider(data)
      if openai_strict:
        data = self.prepare_schema_for_openai_strict(data)
    if data is None:
      raise FileNotFoundError(
          f"Schema file not found for module: {module_name}"
      )
    for item in data:
      # Adding '_' as separator to separate module from function name
      item["name"] = module_name + "_" + item["name"]

    return data

  def transform_schemas(
      self, modules: List[str], model_name: str
  ) -> List[Dict]:
    """Transform schemas for all modules."""
    try:
      self.transformed_schema = []
      for module_name in modules:
        data = read_json_file(
            str(os.path.join(ROOT_FOLDER, "Schemas", f"{module_name}.json"))
        )
        self.transformed_schema.extend(
            self.transform_schema(data, module_name, model_name)
        )
      return self.transformed_schema
    except Exception as e:
      raise Exception(f"Error when transforming schema: {e}")

  def validate_schema_limits(self, model: str):
    """Validate schema limits for specific models."""
    model_info = get_model_configuration(model)

    if model_info.provider == "openai" and len(self.transformed_schema) > 128:
      raise MaxToolLimitExceeded(length=len(self.transformed_schema))
