#!/usr/bin/env python3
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

"""Check model declarations and adapter configuration without provider calls."""

from __future__ import annotations

import argparse
from dataclasses import asdict
from dataclasses import fields
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))
HARNESSES = (
    "llm_agent",
    "opencode",
    "openclaw",
    "hermes",
    "openhands",
)


def load_selection(args):
  # Import inside the error boundary: a malformed built-in must produce a
  # useful diagnostic, including in --json mode, rather than a traceback.
  from multiverse.model_registry.model_config import _load_model_registrations
  from multiverse.model_registry.model_config import Model
  from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
  from multiverse.model_registry.model_documents import model_document_paths

  paths = model_document_paths(MODEL_CONFIG_DIR)
  candidate = None
  selected_alias = None
  if args.model:
    selected_alias = Model(args.model).value
  if args.file:
    candidate = Path(args.file).resolve()
    if not candidate.is_file():
      raise ValueError(
          f"{candidate}: file: does not exist; provide a JSON file"
      )
    paths = [p for p in paths if p.resolve() != candidate] + [candidate]
  sources = {}
  registrations = _load_model_registrations(
      MODEL_CONFIG_DIR, paths=paths, sources=sources
  )
  records = {}
  for _, registration in registrations:
    path = sources[registration.alias]
    if candidate is not None and path.resolve() != candidate:
      continue
    if selected_alias is None or selected_alias == registration.alias:
      records[registration.alias] = (path, registration)
  return list(records.values())


def check_registration(path, registration, harnesses, vllm_profile=None):
  from multiverse.model_registry import harness_artifacts as artifacts
  from multiverse.model_registry.harness_options import OPTION_DESTINATIONS
  from multiverse.model_registry.model_config import _merge_variant_settings
  from multiverse.model_registry.provider_contracts import api_contract
  from multiverse.model_registry.provider_contracts import litellm_capability_metadata
  from multiverse.model_registry.shared_settings import ModelCapabilities
  from multiverse.model_registry.shared_settings import ModelGeneration
  from multiverse.utils.model_utils import make_opencode_reasoning_options
  from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
  from multiverse.utils.model_utils import make_openhands_reasoning_config

  info = registration.to_model_info()
  if info.transport == "vllm" and vllm_profile is not None:
    from multiverse.model_registry.model_config import _bind_vllm_route

    info = _bind_vllm_route(info, vllm_profile)
  wire = f"{info.provider}/{info.name}"
  capabilities = asdict(registration.capabilities or ModelCapabilities())
  generation = (
      asdict(registration.generation)
      if registration.generation is not None
      else {
          field.name: getattr(info, field.name)
          for field in fields(ModelGeneration)
      }
  )
  authored = json.loads(path.read_text(encoding="utf-8"))
  variant = authored.get("variants", {}).get(registration.alias, {})
  declared = _merge_variant_settings(authored, variant)
  sources = {}
  for section, values in (
      ("capabilities", capabilities),
      ("generation", generation),
  ):
    for field in values:
      if field in variant.get(section, {}):
        source = "variant override"
      elif field in declared.get(section, {}):
        source = "declaration"
      else:
        source = "shared schema default (may be omitted from requests)"
      sources[f"{section}.{field}"] = source
  result = {
      "file": str(path),
      "alias": registration.alias,
      "model": wire,
      "credential_variable": info.api_key_env,
      "advertised_limits": {
          key: capabilities[key]
          for key in ("context_window", "max_input_tokens", "max_output_tokens")
      },
      "thinking_capabilities": {
          key: capabilities[key]
          for key in (
              "supports_thinking",
              "thinking_efforts",
              "thinking_contract",
              "thinking_effort_with_manual_budget",
          )
      },
      "generation": generation,
      "setting_sources": sources,
      "information": [],
      "harnesses": [],
  }
  if registration.pricing is None:
    result["information"].append(
        "Pricing is undeclared; cost accuracy is not verified."
    )
  for harness in harnesses:
    row = {
        "harness": harness,
        "status": "valid_local_configuration",
        "api_contract": api_contract(info),
        "reasoning": {
            "enabled": info.supports_thinking,
            "contract": info.thinking_contract,
            "effort": (
                info.thinking_level.lower() if info.thinking_level else None
            ),
        },
        "request_limits": {
            "output": info.max_tokens,
            "input": info.effective_max_input_tokens(),
        },
        "sources": {
            "generation": "declaration and existing adapter defaults",
            "capabilities": "declaration",
        },
        "notes": [],
    }
    try:
      if info.transport == "vllm":
        row["status"] = "external_verification_required"
        # The local profile is the default and needs no option.
        row["selection"] = (
            f"{registration.alias} --vllm_profile hosted"
            if vllm_profile == "hosted"
            else registration.alias
        )
        row["notes"].append(
            "Static configuration only; endpoint readiness and tool calling"
            " require a live request."
        )
        if harness == "opencode":
          row["catalog_limits"] = artifacts.selected_opencode_catalog_row(info)[
              "limit"
          ]
          row["provider_options"] = make_opencode_reasoning_options(
              wire, model_info=info
          )
        if harness in ("opencode", "openclaw"):
          artifacts.build_model_policy(selected_model=info)
        if harness == "hermes" and (info.context_window or 0) < 64000:
          raise ValueError(
              "capabilities.context_window: pinned Hermes requires at least"
              " 64000"
              " tokens"
          )
        if registration.deployment is not None:
          row["deployment"] = registration.deployment.get("profile_id")
          if row["deployment"] is None:
            row["notes"].append(
                "The deployment section has no profile_id: a self-hosted"
                " recipe, not a managed profile of the secured controller."
                f" `uv run multiverse vllm_commands {registration.alias}`"
                " prints its server and evaluation commands."
            )
      elif harness == "opencode":
        artifacts.build_model_policy(selected_model=info)
        effective = artifacts.selected_opencode_catalog_row(info)
        row["catalog_limits"] = effective.get("limit", {})
        row["sources"]["catalog"] = "declaration and provider defaults"
        row["provider_options"] = make_opencode_reasoning_options(
            wire, model_info=info
        )
        row["request_limits"]["output"] = None
        row["sources"]["output_limit"] = (
            "OpenCode runtime budget/plugins; catalog limits are advertised"
            " capacity"
        )
      elif harness == "openclaw":
        policy = artifacts.build_model_policy(selected_model=info)
        row["provider_policy"] = policy["models"].get(
            info.name.rsplit("/", 1)[-1].lower(), {}
        )
        # Routing URLs can contain credentials; diagnostics need the source,
        # never the literal endpoint or authentication query parameters.
        if "baseUrl" in row["provider_policy"]:
          row["provider_policy"]["baseUrl"] = "<configured endpoint>"
        if info.openclaw_gateway_template:
          row["sources"]["gateway"] = "derived provider contract"
        else:
          row["status"] = "external_verification_required"
          row["sources"]["gateway"] = "bundled metadata or provider discovery"
          row["notes"].append(
              "Verify the pinned gateway catalog and its effective limits."
          )
        row["notes"].append(
            "Gateway advertised output limits are not promises of per-call"
            " output budgets."
        )
        row["request_limits"]["output"] = None
        row["sources"]["output_limit"] = "gateway runtime budget"
        if info.thinking_contract == "manual_budget":
          row["status"] = "external_verification_required"
          row["notes"].append(
              "OpenClaw retains its SDK effort-to-budget mapping; the shared"
              " manual budget is not forwarded on this path."
          )
      elif harness == "hermes":
        policy = artifacts.build_hermes_policy(selected_model=info)
        row["provider_policy"] = {
            "adaptive_guard": info.hermes_adaptive_guard_prefix,
            "declared_contract": (
                policy.get("model_contracts", {}).get(info.name)
            ),
        }
        if info.provider == "openrouter" or info.context_window is None:
          row["status"] = "external_verification_required"
          row["sources"]["context"] = "provider discovery or bundled metadata"
          row["notes"].append(
              "Hermes context/compaction metadata requires runtime"
              " verification."
          )
        if info.thinking_contract != "manual_budget":
          row["request_limits"]["output"] = None
          row["sources"]["output_limit"] = "Hermes runtime budget"
      elif harness == "openhands":
        row["sdk_capability_fallback"] = litellm_capability_metadata(info)
        row["constructor_options"] = make_openhands_reasoning_config(
            wire, model_info=info
        )
        row["completion_options"] = make_openhands_chat_reasoning_overrides(
            wire, model_info=info
        )
        row["request_limits"] = {
            "output": (
                row["completion_options"].get(
                    "max_tokens",
                    row["constructor_options"].get("max_output_tokens"),
                )
            ),
            "input": row["constructor_options"].get("max_input_tokens"),
        }
        row["sources"]["output_limit"] = (
            "declared generation setting"
            if row["request_limits"]["output"] is not None
            else "OpenHands SDK runtime default"
        )
        if info.provider == "google" and info.supports_thinking:
          row["status"] = "external_verification_required"
          row["sources"]["reasoning"] = "pinned SDK transformation"
          row["notes"].append(
              "Capture the selected SDK request: an unfamiliar Google ID"
              " can use the SDK's thinking-budget mapping rather"
              " than a thinking-level field."
          )
      elif harness == "llm_agent":
        if info.provider == "openai" and info.max_tokens is None:
          row["request_limits"]["output"] = None
          row["sources"][
              "output_limit"
          ] = "provider default; no explicit native cap"
        elif info.provider == "anthropic" and info.max_tokens is None:
          row["request_limits"]["output"] = 64000
          row["sources"]["output_limit"] = "native adapter fallback"
        elif info.provider == "openrouter":
          row["request_limits"]["output"] = None
          row["notes"].append(
              "The native OpenRouter client does not forward"
              " capabilities.max_output_tokens."
          )
    except (ValueError, TypeError) as error:
      row["status"] = "configuration_error"
      row["error"] = str(error)
    declared_options = declared.get("advanced", {}).get(harness) or {}
    if declared_options.get("options") or declared_options.get(
        "auxiliary_options"
    ):
      if row["status"] != "configuration_error":
        row["status"] = "external_verification_required"
      row["options_destination"] = OPTION_DESTINATIONS[harness]
      row["notes"].append(
          "Harness-owned options are forwarded without an upstream field"
          " allowlist. The installed harness/SDK/provider validates support;"
          " deprecated or unknown options may be rejected or ignored."
          " Values are omitted from this report."
      )
      # Arbitrary provider options may contain sensitive strings even when
      # they are not under a recognizable credential key.
      row.pop("provider_options", None)
    # This qualifier is deliberately separate from static validity: no offline
    # checker can establish model availability or provider parameter support.
    row["notes"].append(
        "Provider availability and actual requests have not been live-tested."
    )
    result["harnesses"].append(row)
  return result


def editor_schema():
  """Generate editor completion from the runtime dataclasses and server model.

  The checker remains authoritative for cross-field and transport constraints.
  No separately maintained schema or catalog artifact is required.
  """
  from copy import deepcopy
  from dataclasses import make_dataclass

  from pydantic import TypeAdapter

  from multiverse.model_registry.model_config import ModelRegistration
  from multiverse.model_registry.model_documents import SHARED_DOCUMENT_FIELDS
  from multiverse.vllm_deployment.config import ModelProfile

  document = make_dataclass(
      "ModelDocument",
      [
          (field.name, field.type, field)
          for field in fields(ModelRegistration)
          if field.init
      ],
  )
  schema = TypeAdapter(document).json_schema()
  schema["properties"] = {
      key: value
      for key, value in schema["properties"].items()
      if key in SHARED_DOCUMENT_FIELDS
  }
  schema["additionalProperties"] = False
  schema["properties"]["provider"] = {
      "enum": ["openai", "anthropic", "google", "openrouter", "vllm"]
  }
  deployment = ModelProfile.model_json_schema()
  deployment["properties"].pop("served_model_name")
  deployment["required"].remove("served_model_name")
  # Optional: a section without it is a self-hosted recipe.
  deployment["properties"]["profile_id"] = {
      "type": "string",
      "pattern": "^[a-z0-9][a-z0-9._-]{0,63}$",
  }
  schema["properties"]["deployment"] = deployment
  variant = {
      "type": "object",
      "additionalProperties": False,
      "properties": {
          key: deepcopy(value)
          for key, value in schema["properties"].items()
          if key not in {"alias", "name", "provider", "deployment"}
      },
  }
  schema["properties"]["variants"] = {
      "type": "object",
      "additionalProperties": variant,
  }
  schema["allOf"] = [{
      "if": {"properties": {"provider": {"const": "vllm"}}},
      "else": {"not": {"required": ["deployment"]}},
  }]
  schema["$schema"] = "https://json-schema.org/draft/2020-12/schema"
  return schema


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  selection = parser.add_mutually_exclusive_group(required=True)
  selection.add_argument(
      "--file", help="candidate JSON; also checks registry collisions"
  )
  selection.add_argument("--model", help="registered alias")
  selection.add_argument(
      "--all", action="store_true", help="check every built-in and variant"
  )
  selection.add_argument(
      "--schema", action="store_true", help="print generated editor JSON Schema"
  )
  parser.add_argument("--harness", choices=HARNESSES, action="append")
  parser.add_argument("--vllm_profile", choices=("local", "hosted"))
  parser.add_argument("--json", action="store_true", dest="json_output")
  args = parser.parse_args(argv)
  if args.schema:
    print(json.dumps(editor_schema(), indent=2))
    return 0
  report = {"models": [], "errors": []}
  try:
    for path, registration in load_selection(args):
      report["models"].append(
          check_registration(
              path,
              registration,
              tuple(dict.fromkeys(args.harness or HARNESSES)),
              args.vllm_profile,
          )
      )
  except (OSError, ValueError, TypeError) as error:
    report["errors"].append(str(error))
  # A file is checked against the built-in agent and every harness, but it
  # is wrong only for what it was checked for: the harnesses named with
  # --harness, every harness of the shipped files with --all, and otherwise
  # the built-in agent. A file that states too little for another harness,
  # as a self-hosted model's file does for OpenCode, is told what to add.
  if args.harness or args.all:
    deciding = set(args.harness or HARNESSES)
  else:
    deciding = {"llm_agent"}
  for model in report["models"]:
    for row in model["harnesses"]:
      if (
          row["status"] == "configuration_error"
          and row["harness"] not in deciding
      ):
        row["status"] = "not_configured"
  failed = bool(report["errors"]) or any(
      row["status"] == "configuration_error"
      for model in report["models"]
      for row in model["harnesses"]
  )
  if args.json_output:
    print(json.dumps(report, indent=2, sort_keys=True))
  else:
    for error in report["errors"]:
      print(f"Configuration error: {error}")
    for model in report["models"]:
      print(f"{model['alias']} -> {model['model']} ({model['file']})")
      print(f"  Credential variable: {model['credential_variable']}")
      print(
          "  Advertised limits:"
          f" {json.dumps(model['advertised_limits'], sort_keys=True)}"
      )
      for row in model["harnesses"]:
        print(f"  {row['harness']}: {row['status']} ({row['api_contract']})")
        print(
            "    Request limits:"
            f" {json.dumps(row['request_limits'], sort_keys=True)}"
        )
        print(f"    Reasoning: {json.dumps(row['reasoning'], sort_keys=True)}")
        print(f"    Sources: {json.dumps(row['sources'], sort_keys=True)}")
        if "selection" in row:
          print(f"    Select: {row['selection']}")
        if row["status"] == "not_configured":
          print(f"    To run under {row['harness']}: {row['error']}")
        elif "error" in row:
          print(f"    Fix: {row['error']}")
        for note in row["notes"]:
          print(f"    {note}")
      for note in model["information"]:
        print(f"  {note}")
  return 1 if failed else 0


if __name__ == "__main__":
  raise SystemExit(main())
