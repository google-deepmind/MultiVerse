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

"""MultiVerse discovery and schema surfaces shared by REST and MCP serving."""

# Python package owner: multiverse.tool_server.

from __future__ import annotations

import copy
import json
from typing import Any
from typing import Dict

from fastapi import FastAPI
from fastapi import HTTPException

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


def _openclaw_string_units(value: str) -> int:
  return len(value.encode("utf-16-le")) // 2


def _transform_schema_children(schema: dict[str, Any], transform) -> dict:
  """Copy one schema node and transform only child-schema positions.

  JSON Schema permits ordinary parameters named ``type``, ``nullable``, or
  ``anyOf`` inside a ``properties`` map, and defaults/examples may themselves
  be JSON objects containing those strings.  A blind recursive dictionary
  walk confuses those data keys with schema keywords.  Keeping the traversal
  schema-aware prevents a field name or literal default from being silently
  rewritten or dropped.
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


def dedupe_nullable_anyof(schema: Any) -> Any:
  """Remove redundant branch-level nullable markers from nullable anyOf."""
  if isinstance(schema, list):
    return [dedupe_nullable_anyof(item) for item in schema]
  if not isinstance(schema, dict):
    return schema
  out = _transform_schema_children(schema, dedupe_nullable_anyof)
  parent_nullable_anyof = schema.get("nullable") is True and isinstance(
      schema.get("anyOf"), list
  )
  if parent_nullable_anyof:
    out["anyOf"] = [
        {key: value for key, value in branch.items() if key != "nullable"}
        if isinstance(branch, dict)
        else branch
        for branch in out["anyOf"]
    ]
  return out


def mcp_input_schema(
    schema: Any,
    *,
    gemini_safe: bool,
) -> Any:
  """Render the MCP schema dialect for the selected action-model provider."""
  if isinstance(schema, list):
    return [mcp_input_schema(item, gemini_safe=gemini_safe) for item in schema]
  if not isinstance(schema, dict):
    return schema
  nullable = schema.get("nullable") is True
  out = _transform_schema_children(
      schema,
      lambda child: mcp_input_schema(child, gemini_safe=gemini_safe),
  )
  if not gemini_safe:
    out.pop("nullable", None)
  if out.get("default") is None:
    out.pop("default", None)
  enum = out.get("enum")
  if gemini_safe and isinstance(enum, list) and "" in enum:
    # Gemini rejects an empty string in function-declaration enums. Omitting
    # the whole provider-facing constraint preserves valid clear operations;
    # the separate execution schema still enforces the canonical enum.
    out.pop("enum")
  if nullable and not gemini_safe:
    value = out.get("type")
    if isinstance(value, (str, list)):
      types = [value] if isinstance(value, str) else list(value)
      if "null" not in types:
        types = ["null"] + types
      out["type"] = types
    value = out.get("enum")
    if isinstance(value, list):
      # A sibling enum still constrains ``null`` even after type is widened.
      # MultiVerse's nullable fields mean null is admitted in addition to the
      # listed non-null values, so make that explicit JSON Schema too.
      out["enum"] = value if None in value else [None, *value]
    branches = out.get("anyOf")
    if isinstance(branches, list):
      admits_null = any(
          isinstance(branch, dict)
          and (
              branch.get("type") == "null"
              or (
                  isinstance(branch.get("type"), list)
                  and "null" in branch["type"]
              )
              or (
                  isinstance(branch.get("enum"), list)
                  and None in branch["enum"]
              )
          )
          for branch in branches
      )
      if not admits_null:
        out["anyOf"] = [*branches, {"type": "null"}]
  needs_outer_null_union = (
      "oneOf" in schema
      or bool(
          {"allOf", "const", "not", "if", "then", "else", "$ref"} & set(schema)
      )
      or ("type" not in schema and "anyOf" not in schema)
  )
  if nullable and not gemini_safe and needs_outer_null_union:
    # These constraints can still reject null after a local type is widened.
    # Use an outer anyOf so null bypasses the complete non-null constraint set.
    return {"anyOf": [out, {"type": "null"}]}
  return out


def jsonschema_execution_schema(schema: Any) -> Any:
  """Translate OpenAPI ``nullable`` into validation-only JSON Schema.

  Gemini needs the provider-facing schema to retain OpenAPI's
  ``nullable: true`` form, while the MCP SDK's ``jsonschema`` validator does
  not understand that keyword.  This separate schema is never advertised to
  the model.  Wrapping the complete non-null node is deliberate: merely
  changing ``type`` to ``["null", ...]`` is insufficient when sibling
  constraints such as ``enum`` are present, and it cannot represent nullable
  ``anyOf`` nodes which have no top-level ``type`` at all.
  """
  if isinstance(schema, list):
    return [jsonschema_execution_schema(item) for item in schema]
  if not isinstance(schema, dict):
    return schema

  nullable = schema.get("nullable") is True
  converted = _transform_schema_children(schema, jsonschema_execution_schema)
  converted.pop("nullable", None)
  if not nullable:
    return converted
  return {"anyOf": [converted, {"type": "null"}]}


def register_discovery_endpoints(
    app: FastAPI, all_tools: Dict[str, Dict[str, Any]]
) -> None:
  """Register the non-scoring agent-facing discovery API."""

  def tool_detail(toolset: str, name: str, info: Dict[str, Any]):
    spec = info["spec"]
    return {
        "name": name,
        "full_name": f"{toolset}_{name}",
        "description": spec.get("description", ""),
        "endpoint": f"POST /{toolset}/{name}",
        "parameters": copy.deepcopy(spec.get("parameters", {})),
    }

  # Freeze one immutable view before serving it. Besides making repeated
  # discovery byte-stable, this lets the trusted server identify the largest
  # exact response without asking the host to issue one request per tool.
  apis = []
  toolset_payloads = {}
  exact_payloads = {}
  for toolset, tools in all_tools.items():
    apis.append({
        "name": toolset,
        "tools_count": len(tools),
        "tools": list(tools.keys()),
    })
    detail_tools = [
        tool_detail(toolset, name, info) for name, info in tools.items()
    ]
    toolset_payloads[toolset] = {
        "toolset": toolset,
        "tools": detail_tools,
        "count": len(detail_tools),
    }
    for detail in detail_tools:
      path = f"/discover/{toolset}/{detail['name']}"
      exact_payloads[path] = {"toolset": toolset, "tool": detail}

  exact_sizes = {
      path: _openclaw_string_units(
          json.dumps(
              payload,
              ensure_ascii=False,
              allow_nan=False,
              separators=(",", ":"),
          )
      )
      for path, payload in exact_payloads.items()
  }
  max_exact_path = (
      max(exact_sizes, key=lambda path: (exact_sizes[path], path))
      if exact_sizes
      else None
  )
  discovery_payload = {
      "apis": apis,
      "total_toolsets": len(apis),
      "total_tools": sum(len(tools) for tools in all_tools.values()),
      "exact_tool_discovery": {
          "version": 1,
          "max_response_path": max_exact_path,
          "max_response_chars": (
              exact_sizes[max_exact_path] if max_exact_path is not None else 0
          ),
      },
  }

  @app.get("/discover", tags=["discovery"])
  async def discover_apis():
    return copy.deepcopy(discovery_payload)

  @app.get("/discover/{toolset}", tags=["discovery"])
  async def discover_toolset(toolset: str):
    if toolset not in toolset_payloads:
      raise HTTPException(
          404,
          f"Unknown toolset: {toolset}. Use GET /discover to list available"
          " toolsets.",
      )

    return copy.deepcopy(toolset_payloads[toolset])

  @app.get("/discover/{toolset}/{tool_name}", tags=["discovery"])
  async def discover_tool(toolset: str, tool_name: str):
    if toolset not in toolset_payloads:
      raise HTTPException(
          404,
          f"Unknown toolset: {toolset}. Use GET /discover to list available"
          " toolsets.",
      )
    path = f"/discover/{toolset}/{tool_name}"
    if path not in exact_payloads:
      raise HTTPException(
          404,
          f"Unknown tool: {toolset}/{tool_name}. Use GET /discover/{toolset}"
          " to list available tools.",
      )
    return copy.deepcopy(exact_payloads[path])


def register_schema_endpoints(
    app: FastAPI,
    all_tools: Dict[str, Dict[str, Any]],
    *,
    gemini_safe: bool,
) -> None:
  """Register evaluator schema snapshots for the live MultiVerse surface."""

  @app.get("/_control/tools", tags=["control"])
  async def get_tools():
    tool_list = []
    for toolset, tools in all_tools.items():
      for tool_name, tool_info in tools.items():
        spec = tool_info["spec"]
        tool_list.append({
            "type": "function",
            "function": {
                "name": f"{toolset}_{tool_name}",
                "description": spec.get("description", ""),
                "parameters": spec.get("parameters", {}),
            },
        })
    return {"tools": tool_list, "count": len(tool_list)}

  @app.get("/_control/tools/mcp", tags=["control"])
  async def get_tools_mcp():
    tool_list = []
    for toolset, tools in all_tools.items():
      for tool_name, tool_info in tools.items():
        spec = tool_info["spec"]
        advertised_schema = dedupe_nullable_anyof(spec.get("parameters", {}))
        tool_list.append({
            "name": f"{toolset}_{tool_name}",
            "description": spec.get("description", ""),
            "inputSchema": mcp_input_schema(
                advertised_schema,
                gemini_safe=gemini_safe,
            ),
        })
    return {"tools": tool_list}
