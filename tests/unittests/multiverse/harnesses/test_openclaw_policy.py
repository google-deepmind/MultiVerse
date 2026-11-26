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

"""Tests for OpenClaw's explicit MultiVerse route capability manifest."""

from __future__ import annotations

import json
from pathlib import Path
import unittest

from multiverse_cli.release import APPROVED_TOOL_VERSION
from multiverse_cli.runtime import resolve_api_runtime_root

from multiverse.harnesses.openclaw.policy import _exact_discovery_manifest
from multiverse.harnesses.openclaw.policy import APPROVED_FILESYSTEM_ARGUMENTS
from multiverse.harnesses.openclaw.policy import build_gate_policy
from multiverse.harnesses.openclaw.policy import openclaw_string_units
from multiverse.harnesses.openclaw.policy import validate_live_tool_surface


def _detail(toolset, tools):
  return {
      "toolset": toolset,
      "count": len(tools),
      "tools": [
          {
              "name": name,
              "full_name": f"{toolset}_{name}",
              "description": description,
              "endpoint": f"POST /{toolset}/{name}",
              "parameters": parameters,
          }
          for name, description, parameters in tools
      ],
  }


def _discovery(toolset, detail):
  names = [tool["name"] for tool in detail["tools"]]
  return {
      "apis": [{
          "name": toolset,
          "tools_count": len(names),
          "tools": names,
      }],
      "total_toolsets": 1,
      "total_tools": len(names),
  }


def _discovery_with_exact_manifest(toolset, detail):
  discovery = _discovery(toolset, detail)
  exact_payloads = {
      f"/discover/{toolset}/{tool['name']}": {
          "toolset": toolset,
          "tool": tool,
      }
      for tool in detail["tools"]
  }
  discovery["exact_tool_discovery"] = _exact_discovery_manifest(exact_payloads)
  return discovery


def _committed_surface(schemas_dir):
  discovery = {"apis": []}
  details = {}
  expected_tool_count = 0
  for schema_path in sorted(schemas_dir.glob("*.json")):
    toolset = schema_path.stem
    tools = json.loads(schema_path.read_text(encoding="utf-8"))
    detail = _detail(
        toolset,
        [
            (
                tool["name"],
                tool.get("description", ""),
                tool.get("parameters", {}),
            )
            for tool in tools
        ],
    )
    discovery["apis"].append({
        "name": toolset,
        "tools_count": len(tools),
        "tools": [tool["name"] for tool in tools],
    })
    details[toolset] = detail
    expected_tool_count += len(tools)
  return discovery, details, expected_tool_count


class TestOpenClawCapabilityPolicy(unittest.TestCase):

  def test_builds_exact_paths_and_explicit_empty_filesystem_policy(self):
    detail = _detail(
        "contacts",
        [
            ("list_contacts", "List contacts", {"type": "object"}),
            (
                "create_contact",
                "Create a contact",
                {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                },
            ),
        ],
    )
    policy = build_gate_policy(
        _discovery("contacts", detail),
        {"contacts": detail},
        approved_filesystem_arguments={},
    )

    self.assertEqual(
        policy["get"],
        [
            "/discover",
            "/discover/contacts",
            "/discover/contacts/create_contact",
            "/discover/contacts/list_contacts",
        ],
    )
    self.assertEqual(
        policy["post"],
        ["/contacts/create_contact", "/contacts/list_contacts"],
    )
    self.assertEqual(
        policy["filesystem_arguments"],
        {
            "/contacts/create_contact": [],
            "/contacts/list_contacts": [],
        },
    )

  def test_exact_mode_omits_only_whole_toolset_routes(self):
    detail = _detail(
        "contacts",
        [("list_contacts", "List contacts", {"type": "object"})],
    )
    policy = build_gate_policy(
        _discovery("contacts", detail),
        {"contacts": detail},
        include_whole_toolset=False,
        approved_filesystem_arguments={},
    )

    self.assertEqual(
        policy["get"],
        ["/discover", "/discover/contacts/list_contacts"],
    )
    self.assertEqual(policy["post"], ["/contacts/list_contacts"])

  def test_rejects_path_injection_and_control_toolsets(self):
    bad_discoveries = [
        {"apis": [{"name": "contacts", "tools": ["../_control"]}]},
        {"apis": [{"name": "_control", "tools": ["health"]}]},
    ]
    for discovery in bad_discoveries:
      with self.subTest(discovery=discovery):
        with self.assertRaisesRegex(ValueError, "unsafe toolset"):
          build_gate_policy(discovery, {})

  def test_rejects_empty_surface(self):
    with self.assertRaisesRegex(ValueError, "no callable tools"):
      build_gate_policy({"apis": []}, {})

  def test_openclaw_cap_requires_an_exact_consistent_size_manifest(self):
    detail = _detail("demo", [("search", "Search", {"type": "object"})])
    with self.assertRaisesRegex(ValueError, "manifest is missing"):
      build_gate_policy(
          _discovery("demo", detail),
          {"demo": detail},
          max_exact_discovery_chars=32_000,
          approved_filesystem_arguments={},
      )

    discovery = _discovery_with_exact_manifest("demo", detail)
    discovery["exact_tool_discovery"]["max_response_chars"] += 1
    with self.assertRaisesRegex(ValueError, "manifest is inconsistent"):
      build_gate_policy(
          discovery,
          {"demo": detail},
          max_exact_discovery_chars=32_000,
          approved_filesystem_arguments={},
      )

  def test_exact_size_manifest_requires_canonical_types_and_path(self):
    detail = _detail("demo", [("search", "Search", {"type": "object"})])
    canonical = _discovery_with_exact_manifest("demo", detail)
    malformed_values = (
        ("version", True),
        (
            "max_response_chars",
            float(canonical["exact_tool_discovery"]["max_response_chars"]),
        ),
        ("max_response_path", "/discover/demo/missing"),
    )

    for field, value in malformed_values:
      with self.subTest(field=field, value=value):
        discovery = _discovery_with_exact_manifest("demo", detail)
        discovery["exact_tool_discovery"][field] = value
        with self.assertRaisesRegex(ValueError, "manifest is inconsistent"):
          build_gate_policy(
              discovery,
              {"demo": detail},
              max_exact_discovery_chars=32_000,
              approved_filesystem_arguments={},
          )

  def test_exact_32158_unit_response_is_rejected_by_openclaw_cap(self):
    detail = _detail("demo", [("search", "", {"type": "object"})])
    initial = _discovery_with_exact_manifest("demo", detail)
    base_size = initial["exact_tool_discovery"]["max_response_chars"]
    detail["tools"][0]["description"] = "x" * (32_158 - base_size)
    discovery = _discovery_with_exact_manifest("demo", detail)
    self.assertEqual(
        discovery["exact_tool_discovery"]["max_response_chars"], 32_158
    )

    with self.assertRaisesRegex(ValueError, "exceeds.*character cap"):
      build_gate_policy(
          discovery,
          {"demo": detail},
          max_exact_discovery_chars=32_000,
          approved_filesystem_arguments={},
      )

  def test_openclaw_size_uses_javascript_utf16_units(self):
    self.assertEqual(openclaw_string_units("A"), 1)
    self.assertEqual(openclaw_string_units("\U0001f600"), 2)

  def test_discovery_and_detail_route_sets_must_match(self):
    base = _detail("files", [("list", "List files", {"type": "object"})])
    changed = _detail(
        "files",
        [
            ("list", "List files", {"type": "object"}),
            (
                "upload",
                "Upload a file",
                {
                    "type": "object",
                    "properties": {"file": {"type": "string"}},
                },
            ),
        ],
    )

    with self.assertRaisesRegex(ValueError, "does not match /discover"):
      build_gate_policy(
          _discovery("files", base),
          {"files": changed},
          approved_filesystem_arguments={},
      )

  def test_live_schema_updates_do_not_require_a_hash_manifest(self):
    variants = [
        {
            "type": "object",
            "$defs": {
                "Payload": {
                    "type": "object",
                    "properties": {"file": {"type": "string"}},
                }
            },
            "properties": {"payload": {"$ref": "#/$defs/Payload"}},
        },
        {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {"file": {"type": "string"}},
            },
        },
    ]
    for parameters in variants:
      with self.subTest(parameters=parameters):
        changed = _detail("files", [("upload", "Upload", parameters)])
        policy = build_gate_policy(
            _discovery("files", changed),
            {"files": changed},
            approved_filesystem_arguments={},
        )
        self.assertEqual(policy["post"], ["/files/upload"])

  def test_explicit_filesystem_pointer_can_traverse_local_ref(self):
    parameters = {
        "type": "object",
        "$defs": {
            "Payload": {
                "type": "object",
                "properties": {"file": {"type": "string"}},
            }
        },
        "properties": {"payload": {"$ref": "#/$defs/Payload"}},
    }
    detail = _detail("files", [("upload", "Upload", parameters)])
    policy = build_gate_policy(
        _discovery("files", detail),
        {"files": detail},
        approved_filesystem_arguments={"/files/upload": ("/payload/file",)},
    )

    self.assertEqual(
        policy["filesystem_arguments"],
        {"/files/upload": ["/payload/file"]},
    )

  def test_rejects_filesystem_pointer_absent_from_approved_schema(self):
    detail = _detail("files", [("upload", "Upload", {"type": "object"})])
    with self.assertRaisesRegex(ValueError, "pointer.*absent"):
      build_gate_policy(
          _discovery("files", detail),
          {"files": detail},
          approved_filesystem_arguments={"/files/upload": ("/file",)},
      )

  def test_committed_debranded_surface_builds_an_exact_live_policy(self):
    schemas_dir = Path(resolve_api_runtime_root()) / "Schemas"
    discovery, details, expected_tool_count = _committed_surface(schemas_dir)

    policy = build_gate_policy(discovery, details)

    self.assertEqual(len(policy["post"]), expected_tool_count)
    self.assertEqual(
        len(policy["get"]),
        1 + len(details) + expected_tool_count,
    )
    self.assertTrue(
        all(f"/discover{route}" in policy["get"] for route in policy["post"])
    )
    self.assertEqual(len(policy["filesystem_arguments"]), expected_tool_count)
    self.assertEqual(
        {
            route: pointers
            for route, pointers in policy["filesystem_arguments"].items()
            if pointers
        },
        {
            route: list(pointers)
            for route, pointers in APPROVED_FILESYSTEM_ARGUMENTS.items()
            if route in policy["post"]
        },
    )

  def test_live_registry_validation_covers_rest_and_mcp_source(self):
    schemas_dir = Path(resolve_api_runtime_root()) / "Schemas"
    registry = {}
    for schema_path in sorted(schemas_dir.glob("*.json")):
      registry[schema_path.stem] = {
          tool["name"]: {
              "spec": {
                  "description": tool.get("description", ""),
                  "parameters": tool.get("parameters", {}),
              }
          }
          for tool in json.loads(schema_path.read_text(encoding="utf-8"))
      }

    policy = validate_live_tool_surface(registry)

    self.assertEqual(len(policy["post"]), sum(map(len, registry.values())))
    self.assertTrue(
        all(f"/discover{route}" in policy["get"] for route in policy["post"])
    )


if __name__ == "__main__":
  unittest.main()
