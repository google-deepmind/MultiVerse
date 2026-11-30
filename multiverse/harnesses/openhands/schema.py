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

"""OpenHands compatibility for standards-valid MCP input schemas."""

from __future__ import annotations

import copy
from typing import Any


def preserve_mcp_schema_node(
    node: dict[str, Any],
    defs: dict[str, Any],
    _visiting: frozenset[str] | None = None,
) -> dict[str, Any]:
  """Retain MCP structure that OpenHands 1.40.1 otherwise discards.

  OpenHands' private ``_process_schema_node`` keeps only the first non-null
  ``anyOf`` branch, descends into object/array children only for an exact
  scalar ``type``, and omits ``additionalProperties`` schemas.  MultiVerse's
  schemas legitimately use all three forms.  This compatible replacement
  retains the structural JSON Schema subset accepted by the providers used by
  this benchmark while continuing to resolve local references and omit
  validation-only constraints omitted by the upstream schema projection.
  Canonical validation still happens inside MultiVerse before execution.
  """
  if _visiting is None:
    _visiting = frozenset()
  if not isinstance(node, dict):
    return {}

  ref_path = node.get("$ref")
  if isinstance(ref_path, str) and ref_path.startswith("#/$defs/"):
    ref_name = ref_path.split("/")[-1]
    referenced = defs.get(ref_name)
    if isinstance(referenced, dict):
      if ref_name in _visiting:
        result = {"type": referenced.get("type", "object")}
        if isinstance(node.get("description"), str):
          result["description"] = node["description"]
        return result
      return preserve_mcp_schema_node(
          referenced,
          defs,
          _visiting | {ref_name},
      )

  result: dict[str, Any] = {}
  for keyword in ("type", "description", "enum", "nullable"):
    if keyword in node:
      result[keyword] = copy.deepcopy(node[keyword])

  properties = node.get("properties")
  if isinstance(properties, dict):
    result["properties"] = {
        name: preserve_mcp_schema_node(child, defs, _visiting)
        for name, child in properties.items()
    }
    required = node.get("required")
    if isinstance(required, list):
      result["required"] = copy.deepcopy(required)

  items = node.get("items")
  if isinstance(items, dict):
    result["items"] = preserve_mcp_schema_node(items, defs, _visiting)
  elif isinstance(items, list):
    result["items"] = [
        preserve_mcp_schema_node(child, defs, _visiting) for child in items
    ]

  additional = node.get("additionalProperties")
  if isinstance(additional, dict):
    result["additionalProperties"] = preserve_mcp_schema_node(
        additional,
        defs,
        _visiting,
    )
  elif isinstance(additional, bool):
    result["additionalProperties"] = additional

  for keyword in ("allOf", "anyOf", "oneOf"):
    branches = node.get(keyword)
    if isinstance(branches, list):
      result[keyword] = [
          preserve_mcp_schema_node(branch, defs, _visiting)
          for branch in branches
          if isinstance(branch, dict)
      ]

  return result


def install_openhands_mcp_schema_compatibility() -> None:
  """Install the pinned-SDK workaround before OpenHands discovers tools."""
  from openhands.sdk.mcp import tool as mcp_tool

  current = mcp_tool._process_schema_node
  if current is preserve_mcp_schema_node:
    return
  mcp_tool._process_schema_node = preserve_mcp_schema_node


__all__ = [
    "install_openhands_mcp_schema_compatibility",
    "preserve_mcp_schema_node",
]
