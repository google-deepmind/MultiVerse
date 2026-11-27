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

"""MultiVerse capability policy for the OpenClaw REST boundary.

The OpenClaw sandbox can issue shell HTTP requests, so its REST gate admits
only the exact routes advertised by the trusted MultiVerse server for the
current sample. Discovery names, detail records, endpoints, counts, and
filesystem-capability declarations are validated before the sandbox starts.

The policy deliberately does not pin committed schema or archive digests.
MultiVerse is the trusted capability owner, and a legitimate API/schema update
must not require a second hard-coded hash manifest in the harness.
"""

from __future__ import annotations

import json
import re
from typing import Any
from typing import Mapping

from multiverse_cli.release import get_api_version

from multiverse.harnesses.openclaw.projection import GATE_POLICY_VERSION
from multiverse.harnesses.openclaw.projection import side_effect_policy_for_routes
from multiverse.tool_server.filesystem import APPROVED_FILESYSTEM_ARGUMENTS
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS

_SAFE_DISCOVERY_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
OPENCLAW_TOOL_RESULT_MAX_CHARS = 128_000


def openclaw_string_units(value: str) -> int:
  """Count the UTF-16 code units used by JavaScript String.length."""
  return len(value.encode("utf-16-le")) // 2


def reject_nonstandard_json_constant(value: str) -> None:
  """Reject JavaScript-only numeric tokens from a strict JSON document."""
  # JSONDecodeError preserves the retry boundary used by both discovery
  # fetchers; a bare ValueError would escape before the bounded retry loop can
  # convert repeated corrupt responses into typed manifest unavailability.
  raise json.JSONDecodeError(f"non-standard JSON constant: {value}", value, 0)


def _exact_discovery_manifest(
    payloads: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
  sizes = {
      path: openclaw_string_units(
          json.dumps(
              payload,
              ensure_ascii=False,
              allow_nan=False,
              separators=(",", ":"),
          )
      )
      for path, payload in payloads.items()
  }
  if not sizes:
    return {"version": 1, "max_response_path": None, "max_response_chars": 0}
  max_path = max(sizes, key=lambda path: (sizes[path], path))
  return {
      "version": 1,
      "max_response_path": max_path,
      "max_response_chars": sizes[max_path],
  }


def _validate_exact_discovery_manifest(
    reported: object,
    expected: Mapping[str, Any],
    exact_paths: set[str],
) -> None:
  """Require canonical, type-exact evidence for bounded exact discovery."""
  if not isinstance(reported, dict) or set(reported) != {
      "version",
      "max_response_path",
      "max_response_chars",
  }:
    raise ValueError("MultiVerse exact discovery size manifest is inconsistent")
  version = reported["version"]
  max_path = reported["max_response_path"]
  max_chars = reported["max_response_chars"]
  if (
      type(version) is not int
      or version != 1
      or type(max_path) is not str
      or max_path not in exact_paths
      or type(max_chars) is not int
      or max_chars < 0
      or reported != expected
  ):
    raise ValueError("MultiVerse exact discovery size manifest is inconsistent")


def _safe_name(value: object) -> bool:
  return (
      isinstance(value, str)
      and bool(_SAFE_DISCOVERY_NAME.fullmatch(value))
      and value not in {".", "..", "_control"}
  )


def _normalize_tools(toolset: str, tools: object) -> list[dict[str, Any]]:
  if not isinstance(tools, list) or not tools:
    raise ValueError(f"MultiVerse detail for {toolset!r} has no tools")
  normalized = []
  names = set()
  for tool in tools:
    if not isinstance(tool, dict):
      raise ValueError("MultiVerse detailed tool entry must be an object")
    name = tool.get("name")
    description = tool.get("description", "")
    parameters = tool.get("parameters")
    if (
        not _safe_name(name)
        or name in names
        or not isinstance(description, str)
        or not isinstance(parameters, dict)
        or tool.get("endpoint") != f"POST /{toolset}/{name}"
    ):
      raise ValueError("MultiVerse detailed discovery is malformed")
    if "full_name" in tool and tool["full_name"] != f"{toolset}_{name}":
      raise ValueError("MultiVerse detailed discovery has a wrong full name")
    names.add(name)
    normalized.append({
        "name": name,
        "description": description,
        "parameters": parameters,
    })
  return sorted(normalized, key=lambda item: item["name"])


def _resolve_local_ref(root: Mapping[str, Any], reference: str) -> object:
  if not reference.startswith("#/"):
    return None
  value: object = root
  for raw_segment in reference[2:].split("/"):
    segment = raw_segment.replace("~1", "/").replace("~0", "~")
    if not isinstance(value, Mapping) or segment not in value:
      return None
    value = value[segment]
  return value


def _schema_variants(
    schema: object,
    root: Mapping[str, Any],
    seen_refs: frozenset[str] = frozenset(),
):
  if not isinstance(schema, Mapping):
    return
  yield schema
  reference = schema.get("$ref")
  if isinstance(reference, str) and reference not in seen_refs:
    target = _resolve_local_ref(root, reference)
    if target is not None:
      yield from _schema_variants(
          target, root, seen_refs | frozenset({reference})
      )
  for key in ("allOf", "anyOf", "oneOf"):
    alternatives = schema.get(key)
    if isinstance(alternatives, list):
      for alternative in alternatives:
        yield from _schema_variants(alternative, root, seen_refs)


def _schema_has_property_pointer(
    schema: Mapping[str, Any], pointer: str
) -> bool:
  if not pointer.startswith("/") or pointer == "/":
    return False
  segments = [
      part.replace("~1", "/").replace("~0", "~")
      for part in pointer[1:].split("/")
  ]
  candidates: list[object] = [schema]
  for segment in segments:
    following = []
    for candidate in candidates:
      for variant in _schema_variants(candidate, schema):
        properties = variant.get("properties")
        if isinstance(properties, Mapping) and segment in properties:
          following.append(properties[segment])
    candidates = following
    if not candidates:
      return False
  return True


def build_gate_policy(
    discovery: object,
    toolset_details: Mapping[str, object],
    *,
    include_whole_toolset: bool = True,
    max_exact_discovery_chars: int | None = None,
    approved_filesystem_arguments: Mapping[
        str, tuple[str, ...]
    ] = APPROVED_FILESYSTEM_ARGUMENTS,
) -> dict[str, Any]:
  """Validate one trusted live snapshot and return an exact REST policy."""
  if not isinstance(include_whole_toolset, bool):
    raise ValueError("OpenClaw discovery mode must be a boolean")
  if not isinstance(discovery, dict) or not isinstance(
      discovery.get("apis"), list
  ):
    raise ValueError("MultiVerse discovery response has no apis array")

  discovered: dict[str, set[str]] = {}
  get_paths = {"/discover"}
  for api in discovery["apis"]:
    if not isinstance(api, dict):
      raise ValueError("MultiVerse discovery api entry must be an object")
    toolset = api.get("name")
    tools = api.get("tools")
    if (
        not _safe_name(toolset)
        or toolset in discovered
        or not isinstance(tools, list)
        or not tools
        or any(not _safe_name(tool) for tool in tools)
        or len(set(tools)) != len(tools)
    ):
      raise ValueError("MultiVerse discovery contains an unsafe toolset")
    if "tools_count" in api and api["tools_count"] != len(tools):
      raise ValueError("MultiVerse discovery tool count is inconsistent")
    discovered[toolset] = set(tools)
    if include_whole_toolset:
      get_paths.add(f"/discover/{toolset}")

  if not discovered:
    raise ValueError("MultiVerse discovery returned no callable tools")
  if set(toolset_details) != set(discovered):
    raise ValueError("MultiVerse detailed discovery does not match /discover")

  post_paths = set()
  route_parameters: dict[str, Mapping[str, Any]] = {}
  exact_payloads: dict[str, Mapping[str, Any]] = {}
  for toolset, discovery_names in discovered.items():
    detail = toolset_details[toolset]
    if (
        not isinstance(detail, dict)
        or detail.get("toolset") != toolset
        or not isinstance(detail.get("tools"), list)
    ):
      raise ValueError("MultiVerse detailed discovery is malformed")
    normalized = _normalize_tools(toolset, detail["tools"])
    detail_names = {tool["name"] for tool in normalized}
    if detail_names != discovery_names:
      raise ValueError("MultiVerse detailed discovery does not match /discover")
    if "count" in detail and detail["count"] != len(normalized):
      raise ValueError("MultiVerse detailed discovery count is inconsistent")
    for tool in normalized:
      exact_path = f"/discover/{toolset}/{tool['name']}"
      get_paths.add(exact_path)
      exact_payloads[exact_path] = {
          "toolset": toolset,
          "tool": {
              "name": tool["name"],
              "full_name": f"{toolset}_{tool['name']}",
              "description": tool["description"],
              "endpoint": f"POST /{toolset}/{tool['name']}",
              "parameters": tool["parameters"],
          },
      }
      route = f"/{toolset}/{tool['name']}"
      post_paths.add(route)
      route_parameters[route] = tool["parameters"]

  expected_exact_manifest = _exact_discovery_manifest(exact_payloads)
  reported_exact_manifest = discovery.get("exact_tool_discovery")
  if reported_exact_manifest is not None:
    _validate_exact_discovery_manifest(
        reported_exact_manifest,
        expected_exact_manifest,
        set(exact_payloads),
    )
  if max_exact_discovery_chars is not None:
    if (
        not isinstance(max_exact_discovery_chars, int)
        or isinstance(max_exact_discovery_chars, bool)
        or max_exact_discovery_chars <= 0
    ):
      raise ValueError("OpenClaw discovery character cap is invalid")
    if reported_exact_manifest is None:
      raise ValueError("MultiVerse exact discovery size manifest is missing")
    if (
        expected_exact_manifest["max_response_chars"]
        > max_exact_discovery_chars
    ):
      raise ValueError(
          "MultiVerse exact discovery response exceeds the OpenClaw character"
          " cap"
      )

  unknown_filesystem_routes = set(approved_filesystem_arguments) - set(
      route_parameters
  )
  # Entries for unselected toolsets are expected. If a selected toolset drops
  # a filesystem-consuming route, fail closed until its explicit policy is
  # deliberately updated instead of silently applying it to another route.
  for route in unknown_filesystem_routes:
    toolset = route.split("/", 2)[1] if route.startswith("/") else ""
    if toolset in discovered:
      raise ValueError(f"filesystem policy route is absent: {route}")

  filesystem_arguments: dict[str, list[str]] = {}
  for route, parameters in route_parameters.items():
    pointers = tuple(approved_filesystem_arguments.get(route, ()))
    for pointer in pointers:
      if not _schema_has_property_pointer(parameters, pointer):
        raise ValueError(
            f"filesystem pointer {pointer!r} is absent from schema for {route}"
        )
    filesystem_arguments[route] = list(pointers)

  return {
      "version": GATE_POLICY_VERSION,
      "tool_version": get_api_version(),
      "get": sorted(get_paths),
      "post": sorted(post_paths),
      "filesystem_arguments": filesystem_arguments,
      "side_effect_policy": side_effect_policy_for_routes(
          post_paths,
          filesystem_producer_routes=FILESYSTEM_PRODUCERS,
      ),
  }


def validate_live_tool_surface(
    all_tools: Mapping[str, Mapping[str, Mapping[str, Any]]],
) -> dict[str, Any]:
  """Validate the in-memory registry used by both REST and MCP transports."""
  discovery_apis = []
  details = {}
  for toolset, tools in all_tools.items():
    names = list(tools)
    discovery_apis.append({
        "name": toolset,
        "tools": names,
        "tools_count": len(names),
    })
    detail_tools = []
    for name, info in tools.items():
      spec = info.get("spec") if isinstance(info, Mapping) else None
      if not isinstance(spec, Mapping):
        raise ValueError("MultiVerse registry entry has no schema")
      detail_tools.append({
          "name": name,
          "full_name": f"{toolset}_{name}",
          "description": spec.get("description", ""),
          "endpoint": f"POST /{toolset}/{name}",
          "parameters": spec.get("parameters", {}),
      })
    details[toolset] = {
        "toolset": toolset,
        "tools": detail_tools,
        "count": len(detail_tools),
    }
  exact_payloads = {
      f"/discover/{toolset}/{tool['name']}": {
          "toolset": toolset,
          "tool": tool,
      }
      for toolset, detail in details.items()
      for tool in detail["tools"]
  }
  return build_gate_policy(
      {
          "apis": discovery_apis,
          "exact_tool_discovery": _exact_discovery_manifest(exact_payloads),
      },
      details,
  )
