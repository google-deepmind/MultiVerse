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

"""OpenCode container, tool-surface, and native-trace backend.
and dev/run_opencode.sh.

Provides `setup_opencode_container(...)` for lifecycle-managed use and a
CLI entry point (`python -m multiverse.harnesses.opencode`)
for shell-script callers.
"""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any
from typing import Dict
from typing import Optional
from typing import TYPE_CHECKING

import requests
from tqdm import tqdm

from multiverse.config import container_eval_env_args
from multiverse.config import TOOL_CALL_TIMEOUT_SECONDS
from multiverse.credentials.environment import EnvConfig
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VERTEX_SCRUB_ENV_ARGS
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.docker_build_lock import exclusive_docker_build_lock
from multiverse.harnesses.common.execution import MODEL_CALL_WATCHDOG_JOIN_TIMEOUT_SECONDS
from multiverse.harnesses.common.execution import ModelCallWatchdog
from multiverse.harnesses.common.response_diagnostics import bounded_type_counts
from multiverse.harnesses.common.response_diagnostics import MAX_RESPONSE_DIAGNOSTIC_ITEMS
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.common.vllm_route import VLLM_HARNESS_KEY_ENV
from multiverse.harnesses.common.vllm_route import VllmHarnessRoute
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.opencode.evidence import make_injected_sync_evidence_fetch
from multiverse.harnesses.opencode.evidence import OPENCODE_EVIDENCE_DEADLINE_SECONDS
from multiverse.harnesses.opencode.evidence import OPENCODE_RESPONSE_PART_TYPES as _OPENCODE_RESPONSE_PART_TYPES
from multiverse.harnesses.opencode.evidence import OpenCodeProtocolError
from multiverse.harnesses.opencode.evidence import optional_http_status
from multiverse.harnesses.opencode.evidence import run_opencode_terminal_evidence_poll
from multiverse.harnesses.opencode.evidence import validate_opencode_terminal_envelope
from multiverse.harnesses.opencode.trace import completed_overflow_assistant_positions
from multiverse.harnesses.opencode.trace import current_turn_mcp_transport_diagnostics
from multiverse.harnesses.opencode.trace import OpenCodeMCPTransportMarkerError
from multiverse.harnesses.opencode.trace import read_opencode_native_turns
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import resolved_without_description
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model
from multiverse.tool_server.simulation_time import extract_simulation_local_datetime
from multiverse.tool_server.simulation_time import normalize_simulation_local_datetime
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_opencode_retry_config
from multiverse.utils.model_utils import make_openrouter_provider_routing

if TYPE_CHECKING:
  from multiverse.credentials.views import CredentialSnapshot

logger = logging.getLogger(__name__)

# The repository-owned default is always rebuilt from docker/opencode.Dockerfile
# (normally a cache-only operation) and then launched by immutable local image
# ID. This keeps direct runner and dev/run_opencode.sh invocations on the same
# narrowly patched v1.14.48 runtime as `multiverse eval`. Operators may still provide a
# prebuilt reference through OPENCODE_IMAGE; explicit references are resolved
# and launched by immutable local image ID without rebuilding them.
DEFAULT_OPENCODE_IMAGE = "multiverse-opencode:dev"
_CONFIGURED_OPENCODE_IMAGE = os.environ.get("OPENCODE_IMAGE")
OPENCODE_IMAGE_CALLER_OWNED = bool(_CONFIGURED_OPENCODE_IMAGE)
OPENCODE_IMAGE = _CONFIGURED_OPENCODE_IMAGE or DEFAULT_OPENCODE_IMAGE
# Use the shared MCP tool-call timeout to allow expensive APIs, such as
# GridwellDrive's O(N^2) query-filter loop, to finish under concurrent load.
# Derived retry/watchdog deadlines do not scale with this value; the watchdog
# ends the attempt as soon as a call reaches the shared timeout.
DEFAULT_OPENCODE_MCP_TIMEOUT_MS = int(TOOL_CALL_TIMEOUT_SECONDS * 1000)
_DOCKER_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")


def _opencode_tool_timeout() -> TransientInfrastructureError:
  return TransientInfrastructureError(
      error_kind="opencode_mcp_timeout",
      phase="opencode_mcp_transport",
      detail=(
          "an OpenCode MCP tool call ran past the"
          f" {TOOL_CALL_TIMEOUT_SECONDS}s tool-call timeout"
      ),
  )


def _has_tool_timeout(diagnostics) -> bool:
  return any(
      isinstance(diagnostic, dict) and diagnostic.get("category") == "timeout"
      for diagnostic in diagnostics or ()
  )


_OPENCODE_UNKNOWN_ERROR_PREVIEW_CHARS = 512


# Written only by the opencode-raw-finish-evidence image patch: the exact
# terminal message the patched processor synthesizes for an abnormal mapped
# finish, plus the raw provider finishReason observed on the wire before the
# AI SDK collapsed it. A full match keeps arbitrary provider prose (which can
# also arrive as UnknownError.message) from spoofing the marker.
_RAW_FINISH_EVIDENCE_MESSAGE = re.compile(
    r"Provider stream ended with finish reason (?:error|unknown) without"
    r" error details \[multiverse_raw_finish"
    r" reason=(?P<reason>[A-Za-z_]{1,64})\]"
)


def _bounded_unknown_error_diagnostic(message: str) -> dict[str, Any]:
  """Return bounded local evidence without trusting provider prose."""

  encoded = message.encode("utf-8")
  return {
      "message_preview": message[:_OPENCODE_UNKNOWN_ERROR_PREVIEW_CHARS],
      "message_truncated": len(message) > _OPENCODE_UNKNOWN_ERROR_PREVIEW_CHARS,
      "message_bytes": len(encoded),
      "message_sha256": hashlib.sha256(encoded).hexdigest(),
  }


def _bounded_terminal_finish_diagnostic(value: Any) -> dict[str, Any]:
  """Retain a safe finish token, or only bounded facts about arbitrary text."""
  diagnostic: dict[str, Any] = {"value_type": type(value).__name__}
  if not isinstance(value, str):
    return diagnostic
  encoded = value.encode("utf-8")
  diagnostic.update({
      "value_bytes": len(encoded),
      "value_sha256": hashlib.sha256(encoded).hexdigest(),
  })
  if re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", value):
    diagnostic["value"] = value
  return diagnostic


# Abnormal-finish evidence (finish != "stop" or a structured info.error). It is
# the only record of what the provider returned when a turn ends after one call,
# because OpenCode's container log carries no per-request data. Everything here
# is a count, an allowlisted token, or a hash: never model text, which can
# echo request or tool content.
_ABNORMAL_FINISH_MAX_STEP_FINISHES = 4
_ABNORMAL_FINISH_MAX_PART_SEQUENCE = 16
_OPENCODE_TOOL_STATUSES = ("pending", "running", "completed", "error")


def _diagnostic_token(value: Any) -> Optional[str]:
  """Copy a short identifier-like string; collapse anything else."""
  if value is None:
    return None
  if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9._:/-]{1,64}", value):
    return value
  return "other"


def _diagnostic_number(value: Any) -> int | float | None:
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return None
  if value != value or value in (float("inf"), float("-inf")):
    return None
  return int(value) if float(value).is_integer() else round(float(value), 6)


def _bounded_token_diagnostic(tokens: Any) -> Optional[dict[str, Any]]:
  if not isinstance(tokens, dict):
    return None
  cache = tokens.get("cache")
  cache = cache if isinstance(cache, dict) else {}
  return {
      "input": _diagnostic_number(tokens.get("input")),
      "output": _diagnostic_number(tokens.get("output")),
      "reasoning": _diagnostic_number(tokens.get("reasoning")),
      "total": _diagnostic_number(tokens.get("total")),
      "cache_read": _diagnostic_number(cache.get("read")),
      "cache_write": _diagnostic_number(cache.get("write")),
  }


def _bounded_abnormal_finish_diagnostic(
    info: Any, parts: Any
) -> dict[str, Any]:
  """Bounded evidence for a non-``stop`` terminal assistant message.

  Records the finish, the message and per-step token usage, part shape, and
  the size and hash of the model's text. Never copies model text, tool
  inputs/outputs, tool names, reasoning text or metadata, or request content.
  """
  try:
    info = info if isinstance(info, dict) else {}
    scanned = (
        [
            p
            for p in parts[:MAX_RESPONSE_DIAGNOSTIC_ITEMS]
            if isinstance(p, dict)
        ]
        if isinstance(parts, list)
        else []
    )
    part_types = [
        p.get("type")
        if p.get("type") in _OPENCODE_RESPONSE_PART_TYPES
        else "other"
        for p in scanned
    ]
    times = info.get("time") if isinstance(info.get("time"), dict) else {}
    created = _diagnostic_number(times.get("created"))
    completed = _diagnostic_number(times.get("completed"))
    error = info.get("error")

    step_finishes = [p for p in scanned if p.get("type") == "step-finish"]
    texts = [
        p["text"]
        for p in scanned
        if p.get("type") == "text" and isinstance(p.get("text"), str)
    ]
    reasoning = [
        p.get("text")
        for p in scanned
        if p.get("type") == "reasoning" and isinstance(p.get("text"), str)
    ]
    tool_statuses = {status: 0 for status in _OPENCODE_TOOL_STATUSES}
    tool_statuses["other"] = 0
    for part in scanned:
      if part.get("type") != "tool":
        continue
      state = part.get("state")
      status = state.get("status") if isinstance(state, dict) else None
      known = isinstance(status, str) and status in tool_statuses
      tool_statuses[status if known else "other"] += 1

    text = "\n".join(texts)
    encoded = text.encode("utf-8", errors="replace")
    return {
        "finish": _diagnostic_token(info.get("finish")),
        "error_name": _diagnostic_token(
            error.get("name") if isinstance(error, dict) else None
        ),
        "provider_id": _diagnostic_token(info.get("providerID")),
        "model_id": _diagnostic_token(info.get("modelID")),
        "duration_ms": (
            completed - created
            if created is not None and completed is not None
            else None
        ),
        "tokens": _bounded_token_diagnostic(info.get("tokens")),
        "cost": _diagnostic_number(info.get("cost")),
        "parts": bounded_type_counts(
            parts, allowed_types=_OPENCODE_RESPONSE_PART_TYPES
        ),
        "part_sequence": part_types[:_ABNORMAL_FINISH_MAX_PART_SEQUENCE],
        "part_sequence_truncated": (
            len(part_types) > _ABNORMAL_FINISH_MAX_PART_SEQUENCE
        ),
        "step_finishes": [
            {
                "reason": _diagnostic_token(part.get("reason")),
                "tokens": _bounded_token_diagnostic(part.get("tokens")),
                "cost": _diagnostic_number(part.get("cost")),
            }
            for part in step_finishes[:_ABNORMAL_FINISH_MAX_STEP_FINISHES]
        ],
        "step_finishes_truncated": (
            len(step_finishes) > _ABNORMAL_FINISH_MAX_STEP_FINISHES
        ),
        "text": {
            "parts": len(texts),
            "chars": len(text),
            "bytes": len(encoded),
            "sha256": hashlib.sha256(encoded).hexdigest(),
        },
        "reasoning": {
            "parts": len(reasoning),
            "chars": sum(len(item) for item in reasoning),
        },
        "tool_statuses": tool_statuses,
    }
  except Exception as error:  # noqa: BLE001 - diagnostics never change outcome
    return {"diagnostic_error": type(error).__name__}


def _abnormal_finish_summary(diagnostic: Any) -> str:
  """Compact count-only suffix for the persisted termination error text.

  Contains no model text, so prose cannot reach the result's error string or
  the text-based termination-reason fallback.
  """
  if not isinstance(diagnostic, dict) or "tokens" not in diagnostic:
    return ""
  tokens = diagnostic.get("tokens") or {}
  counts = ",".join(
      f"{name}={tokens.get(name)}"
      for name in ("input", "output", "reasoning", "cache_read", "cache_write")
  )
  sequence = ",".join(diagnostic.get("part_sequence") or [])
  text = diagnostic.get("text") or {}
  return (
      f" [tokens {counts}; parts {sequence or 'none'};"
      f" text_chars={text.get('chars')};"
      f" duration_ms={diagnostic.get('duration_ms')}]"
  )


def _watchdog_teardown_bucket(elapsed: float) -> str:
  """Keep watchdog shutdown timing bounded and free of request data."""

  if elapsed < 0.01:
    return "lt_10ms"
  if elapsed < 0.1:
    return "lt_100ms"
  if elapsed < 0.5:
    return "lt_500ms"
  if elapsed < MODEL_CALL_WATCHDOG_JOIN_TIMEOUT_SECONDS:
    return "lt_join_bound"
  return "join_bound"


class ContextWindowExceededError(ScoreableModelError):
  """A source-owned, scoreable OpenCode model context failure."""

  def __init__(self, detail: str = "OpenCode model context window exceeded"):
    super().__init__(
        error_kind="context_window",
        detail=detail,
    )


def _decode_opencode_json(response: Any, *, phase: str) -> Dict[str, Any]:
  """Decode one OpenCode response without confusing bad JSON with transport."""

  try:
    payload = response.json()
  except (TypeError, ValueError) as exc:
    raise OpenCodeProtocolError(
        "response_json_invalid",
        f"OpenCode {phase} response was not valid JSON",
    ) from exc
  if not isinstance(payload, dict):
    raise OpenCodeProtocolError(
        "response_shape_invalid",
        f"OpenCode {phase} response must be a JSON object",
    )
  return payload


def _require_error_string(data: Dict[str, Any], field: str, name: str) -> str:
  value = data.get(field)
  if not isinstance(value, str):
    raise OpenCodeProtocolError(
        "terminal_error_shape_invalid",
        f"OpenCode {name}.{field} is not a string",
    )
  return value


# OpenCode spills MCP results larger than 50 KiB under its XDG data directory.
# Put that directory inside the otherwise-empty per-sample workspace and allow
# `read` only for those OpenCode-owned spill files. This lets models consume a
# MultiVerse response of any size without granting generic filesystem access or
# introducing a corpus-sized inline-output threshold.
_OPENCODE_DATA_HOME = "/workspace/.opencode-data"
_OPENCODE_TOOL_OUTPUT_PERMISSION_GLOB = (
    "workspace/.opencode-data/opencode/tool-output/*"
)

# Deny every OpenCode built-in tool so the model can only call the multiverse
# MCP tools. Also resolve OpenCode's two safety guards explicitly: both
# ``external_directory`` and ``doom_loop`` default to "ask", which deadlocks a
# headless server waiting for a user approval that can never arrive. External
# paths are denied; repeated MultiVerse calls are allowed because repetition is
# not a capability escape and rejecting them could change legitimate model
# behavior. Object form (not the string "allow") — a top-level wildcard would
# prepend an allow rule that shadows per-tool denies.
_PERMISSION_DENY_ALL_BUILTINS: Dict[str, Any] = {
    "bash": "deny",
    "edit": "deny",
    "write": "deny",
    "read": {
        "*": "deny",
        _OPENCODE_TOOL_OUTPUT_PERMISSION_GLOB: "allow",
    },
    "grep": "deny",
    "glob": "deny",
    "lsp": "deny",
    "apply_patch": "deny",
    "skill": "deny",
    "todowrite": "deny",
    "webfetch": "deny",
    "websearch": "deny",
    "task": "deny",
    "question": "deny",
    "external_directory": "deny",
    "doom_loop": "allow",
}


# OpenCode 1.14.48 picks request parameters by model-name substrings
# (provider/transform.ts: any "qwen" gets temperature 0.55 and top_p 1, any
# "gemini" gets top_p 0.95 and top_k 64, other OpenRouter models get no
# temperature, and "gpt-5." names get textVerbosity "low"). The registry owns
# these instead. This chat.params hook runs after OpenCode's internal plugins:
# for every provider it sends exactly the registry temperature (or none) and
# never top_p/top_k, as every other harness does; for OpenAI it also removes
# the name-based textVerbosity so every model gets the API default. It is loaded from the read-only run-owned directory through the
# config ``plugin`` entry, not from a ``.opencode`` directory, which would
# trigger an npm install. OpenCode only logs a plugin that fails to load, so
# the plugin writes an attestation that startup requires.
# Name-gated OpenCode provider options (transform.ts options()) that the
# registry does not declare for any model.
_OPENCODE_NAME_GATED_OPENAI_OPTIONS = ("textVerbosity",)
_OPENCODE_SAMPLING_PLUGIN_FILENAME = "multiverse-sampling.js"
_OPENCODE_SAMPLING_PLUGIN_URL = (
    "file:///workspace/.multiverse-runtime/"
    + _OPENCODE_SAMPLING_PLUGIN_FILENAME
)
_OPENCODE_SAMPLING_ATTESTATION = ".multiverse-sampling-plugin.json"
_OPENCODE_XDG_CONFIG_DIRNAME = "xdg-config"
_OPENCODE_SAMPLING_ATTESTATION_TIMEOUT_SECONDS = 10.0
_OPENCODE_SAMPLING_PLUGIN_SOURCE = """\
// MultiVerse: registry-owned request policy for the selected model (see backend.py).
import { writeFileSync } from "node:fs"

export const MultiverseSampling = async (_input, options) => {
  const hooks = {
    "chat.params": async (input, output) => {
      if (
        input.model?.providerID !== options.providerID ||
        input.model?.id !== options.modelID
      ) {
        return
      }
      if (options.sampling) {
        output.temperature = options.sampling.temperature ?? undefined
        output.topP = undefined
        output.topK = undefined
      }
      for (const key of options.dropOptions ?? []) delete output.options?.[key]
    },
  }
  // Startup refuses to run unless this exact configuration was loaded.
  writeFileSync(options.attestationPath, JSON.stringify({ options }))
  return hooks
}
"""


def _require_opencode_image_id(value: str, *, source: str) -> str:
  image_id = (value or "").strip()
  if not _DOCKER_IMAGE_ID.fullmatch(image_id):
    raise RuntimeError(
        f"Docker did not provide an immutable OpenCode image ID for {source}"
    )
  return image_id


def _resolve_opencode_image_id(
    image_ref: str, *, repository_owned_default: bool = False
) -> str:
  """Resolve one image reference to the exact local ID Docker will launch."""

  if repository_owned_default:
    if image_ref != DEFAULT_OPENCODE_IMAGE:
      raise RuntimeError(
          "repository-owned OpenCode build provenance requires the default"
          " image reference"
      )
    project_root = Path(__file__).resolve().parents[3]
    docker_root = project_root / "docker"
    dockerfile = docker_root / "opencode.Dockerfile"
    if not dockerfile.is_file():
      raise RuntimeError(
          "required repository-owned OpenCode build file is missing:"
          " docker/opencode.Dockerfile"
      )
    # Model configuration is delivered by the launcher, independently of builds.
    with exclusive_docker_build_lock():
      with tempfile.TemporaryDirectory(prefix="opencode-runtime-build-") as tmp:
        iidfile = Path(tmp) / "image.iid"
        subprocess.run(
            [
                "docker",
                "build",
                "--iidfile",
                str(iidfile),
                "-t",
                image_ref,
                "-f",
                str(dockerfile),
                str(docker_root),
            ],
            check=True,
        )
        try:
          built_id = iidfile.read_text(encoding="utf-8")
        except OSError as error:
          raise RuntimeError(
              "Docker did not record the repository-owned OpenCode image ID"
          ) from error
    return _require_opencode_image_id(
        built_id, source="build docker/opencode.Dockerfile"
    )

  inspect_command = [
      "docker",
      "image",
      "inspect",
      "--format",
      "{{.Id}}",
      image_ref,
  ]
  inspected = subprocess.run(
      inspect_command,
      capture_output=True,
      text=True,
  )
  if inspected.returncode != 0:
    subprocess.run(["docker", "pull", image_ref], check=True)
    inspected = subprocess.run(
        inspect_command,
        check=True,
        capture_output=True,
        text=True,
    )
  return _require_opencode_image_id(inspected.stdout, source=image_ref)


def _opencode_model_policy_env(model_info: Optional[ModelInfo] = None) -> str:
  """The selected run's request policy for the patched ``transform.ts``."""
  from multiverse.model_registry.harness_artifacts import setup_model_policy_env

  return setup_model_policy_env(
      model_info,
      error_kind="opencode_model_policy_invalid",
      phase="harness_startup",
  )


DEVELOPER_INSTRUCTION_HEADER = "ADDITIONAL MANDATORY INSTRUCTIONS:"

# OpenCode discovers this project context file from the worktree and folds it
# into its system prompt. We own the per-sample workspace, so it is ours alone.
OPENCODE_INSTRUCTIONS_FILENAME = "AGENTS.md"

# A stable fragment of OpenCode's own system prompt, captured from the pinned
# image against a recording upstream. The capture test asserts it is still
# present alongside the developer instruction, so a build that replaced its
# prompt with AGENTS.md would fail loudly.
OPENCODE_SYSTEM_PROMPT_ANCHOR = "You are opencode"


def write_opencode_agents_md(workspace: str, system_prompt_suffix: str) -> dict:
  """Write the full benchmark system suffix and verify its exact read-back.

  The suffix includes benchmark instructions and context even when DI is
  absent or placed in the user turn. An empty suffix removes a stale file.
  """
  agents_path = os.path.join(workspace, OPENCODE_INSTRUCTIONS_FILENAME)
  if not system_prompt_suffix:
    if os.path.exists(agents_path):
      os.remove(agents_path)
    return {"channel": "setup_file", "needle_present": False}

  with open(agents_path, "w") as agents_file:
    agents_file.write(system_prompt_suffix)
  with open(agents_path) as agents_file:
    written = agents_file.read()
  if written != system_prompt_suffix:
    raise SetupInfrastructureError(
        error_kind="opencode_instructions_write_unverified",
        phase="harness_setup",
        detail=(
            f"{OPENCODE_INSTRUCTIONS_FILENAME} does not match the expected"
            " benchmark system suffix"
        ),
    )
  return {
      "channel": "setup_file",
      "needle_present": DEVELOPER_INSTRUCTION_HEADER in system_prompt_suffix,
  }


def build_opencode_config(
    *,
    model: str,
    mcp_url: str,
    mcp_timeout_ms: int = DEFAULT_OPENCODE_MCP_TIMEOUT_MS,
    openai_base_url: Optional[str] = None,
    openrouter_base_url: Optional[str] = None,
    model_info: Optional[ModelInfo] = None,
    vllm_route: VllmHarnessRoute | None = None,
) -> Dict[str, Any]:
  """Generate the opencode.json contents used by both the lifecycle and the
  manual shell wrapper.
  """
  validate_vertex_disabled_for_model(model)
  provider_block = make_opencode_retry_config()
  selected_info = model_info or get_model_configuration(model)
  from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row

  if selected_info.transport != "vllm" and selected_info.api_key_env not in (
      "",
      "not_needed",
      None,
  ):
    provider_block.setdefault(selected_info.provider, {}).setdefault(
        "options", {}
    )["apiKey"] = ("{env:" + selected_info.api_key_env + "}")
  # A model that no configuration describes has no declared limits to write a
  # catalog row from; OpenCode then takes the model from its own catalog. Its
  # reasoning options below come from the default settings all the same.
  selected_row = (
      selected_opencode_catalog_row(selected_info)
      if "/" in model
      and (
          model_info is not None
          or selected_info.context_window is not None
          or (
              selected_info.opencode_catalog is not None
              and not resolved_without_description(model)
          )
      )
      else None
  )
  if selected_row is not None and "/" in model:
    provider_id, bare_model = model.split("/", 1)
    provider_block.setdefault(provider_id, {}).setdefault("models", {})[
        bare_model
    ] = selected_row
  # Pin the selected model's reasoning effort instead of relying on
  # OpenCode's per-provider defaults (OpenAI ran at the server default
  # "medium"; see make_opencode_reasoning_options). Models without a declared
  # thinking level retain the established HIGH default.
  reasoning_options = make_opencode_reasoning_options(
      model, model_info=selected_info
  )
  if reasoning_options and "/" in model:
    provider_id, bare_model = model.split("/", 1)
    provider_block.setdefault(provider_id, {}).setdefault(
        "models", {}
    ).setdefault(bare_model, {}).setdefault("options", {}).update(
        reasoning_options
    )
  # Tool strictness belongs to the patched OpenCode MCP tool construction;
  # strictJsonSchema here controls only text.format, not function tools.
  if model.split("/", 1)[0] == "openai" and openai_base_url:
    provider_block.setdefault("openai", {}).setdefault("options", {})[
        "baseURL"
    ] = openai_base_url.rstrip("/")
  # OpenRouter quantization pins: provider-level options feed
  # createOpenRouter(...) verbatim (provider.ts getSDK: fn({name,
  # ...options})), and the SDK's extraBody merges into every request
  # body — per-call providerOptions do NOT accept extraBody (verified
  # against @openrouter/ai-sdk-provider 2.8.1 types).
  routing = make_openrouter_provider_routing(model, model_info=selected_info)
  if routing:
    provider_block.setdefault("openrouter", {}).setdefault(
        "options", {}
    ).setdefault("extraBody", {})["provider"] = routing
  if openrouter_base_url and model.startswith("openrouter/"):
    provider_block.setdefault("openrouter", {}).setdefault("options", {})[
        "baseURL"
    ] = openrouter_base_url.rstrip("/")
  config = {
      "$schema": "https://opencode.ai/config.json",
      "model": model,
      "permission": dict(_PERMISSION_DENY_ALL_BUILTINS),
      # Per-request timeout settings. The repository-owned OpenCode image
      # enforces the attempt and retry-backoff bounds in SessionRetry itself.
      "provider": provider_block,
      "mcp": {
          "multiverse": {
              "type": "remote",
              "url": mcp_url,
              "enabled": True,
              "timeout": mcp_timeout_ms,
          }
      },
  }
  if selected_info.transport == "vllm":
    if vllm_route is None:
      raise ValueError("OpenCode requires the selected vLLM endpoint")
    provider_block.setdefault("vllm", {}).update({
        "npm": "@ai-sdk/openai-compatible",
        "name": "Selected vLLM server",
        "options": {
            "baseURL": vllm_route.api_base,
            "apiKey": "{env:" + VLLM_HARNESS_KEY_ENV + "}",
        },
    })
    config["small_model"] = model
    config["enabled_providers"] = ["vllm"]
  provider_id, _, bare_model = model.partition("/")
  # Every provider gets exactly the registry temperature; None means "send no
  # sampling". OpenCode's name-based defaults (and its OpenAI/Anthropic
  # omission) never decide it.
  policy: Dict[str, Any] = {
      "sampling": {"temperature": selected_info.request_temperature()}
  }
  if provider_id == "openai":
    declared = (
        provider_block.get("openai", {})
        .get("models", {})
        .get(bare_model, {})
        .get("options", {})
    )
    # A registry-declared value reaches OpenCode as a model option and wins;
    # only OpenCode's own name-based default is removed.
    drop = [
        key
        for key in _OPENCODE_NAME_GATED_OPENAI_OPTIONS
        if key not in declared
    ]
    if drop:
      policy["dropOptions"] = drop
  config["plugin"] = [[
      _OPENCODE_SAMPLING_PLUGIN_URL,
      {
          "providerID": provider_id,
          "modelID": bare_model,
          "attestationPath": "/workspace/" + _OPENCODE_SAMPLING_ATTESTATION,
          **policy,
      },
  ]]
  return config


def _verify_sampling_plugin_loaded(
    workspace: str,
    config: Optional[Dict[str, Any]] = None,
    *,
    timeout_s: float = _OPENCODE_SAMPLING_ATTESTATION_TIMEOUT_SECONDS,
) -> None:
  """Fail setup unless OpenCode loaded the configured sampling plugin.

  Without it OpenCode silently falls back to name-based sampling.
  """
  if config is None:
    try:
      config = json.loads(
          (Path(workspace) / "opencode.json").read_text(encoding="utf-8")
      )
    except (OSError, ValueError) as error:
      raise SetupInfrastructureError(
          error_kind="opencode_sampling_plugin_unverifiable",
          phase="harness_startup",
          detail=f"could not read the run-owned opencode.json: {error}",
      ) from error
  entries = [
      entry
      for entry in config.get("plugin") or []
      if isinstance(entry, list) and entry[0] == _OPENCODE_SAMPLING_PLUGIN_URL
  ]
  if not entries:
    return
  expected = entries[0][1]
  attestation = Path(workspace) / _OPENCODE_SAMPLING_ATTESTATION
  deadline = time.monotonic() + timeout_s
  while True:
    try:
      loaded = json.loads(attestation.read_text(encoding="utf-8"))
    except (OSError, ValueError):
      loaded = None
    if isinstance(loaded, dict) and loaded.get("options") == expected:
      return
    if time.monotonic() >= deadline:
      break
    time.sleep(0.2)
  raise SetupInfrastructureError(
      error_kind="opencode_sampling_plugin_not_loaded",
      phase="harness_startup",
      detail=(
          "OpenCode did not load the registry sampling plugin"
          if loaded is None
          else "OpenCode loaded the sampling plugin with unexpected options"
      ),
  )


def prepare_opencode_runtime_dir(runtime_dir: str | Path) -> None:
  """Write the run-owned files mounted read-only at .multiverse-runtime.

  Besides the sampling plugin this creates OpenCode's global config directory
  (XDG_CONFIG_HOME). OpenCode runs a background ``npm install
  @opencode-ai/plugin`` in every writable config directory on startup, and
  plugin loading waits for it whenever any plugin is configured: offline that
  stalled startup for 80 s, online it fetched from the npm registry for every
  sample. ``Npm.install`` skips a directory it cannot write, so this one lives
  on the read-only mount, pre-seeded with the ``.gitignore`` OpenCode would
  otherwise try to write there.
  """
  runtime_dir = Path(runtime_dir)
  (runtime_dir / _OPENCODE_SAMPLING_PLUGIN_FILENAME).write_text(
      _OPENCODE_SAMPLING_PLUGIN_SOURCE, encoding="utf-8"
  )
  config_dir = runtime_dir / _OPENCODE_XDG_CONFIG_DIRNAME / "opencode"
  config_dir.mkdir(parents=True, exist_ok=True)
  (config_dir / ".gitignore").write_text(
      "node_modules\npackage.json\npackage-lock.json\nbun.lock\n.gitignore",
      encoding="utf-8",
  )


def _step(msg: str):
  """Progress log to stderr so stdout stays clean for machine-readable output."""
  print(f"[opencode] {msg}", file=sys.stderr, flush=True)


def _wait_for_server(
    port: int,
    attempts: int = 30,
    delay_s: float = 2.0,
    log_progress: bool = False,
) -> bool:
  if log_progress:
    _step(f"waiting for server on :{port}/global/health")
  for _ in range(attempts):
    try:
      r = subprocess.run(
          ["curl", "-sf", f"http://localhost:{port}/global/health"],
          capture_output=True,
          timeout=3,
      )
      if r.returncode == 0:
        return True
    except Exception:
      pass
    time.sleep(delay_s)
  return False


def _verify_runtime_catalog_loaded(
    port: int, workspace: str, selected_model: str | None = None
) -> None:
  """Fail setup unless OpenCode loaded the run-owned catalog and plugin.

  OpenCode swallows read errors on OPENCODE_MODELS_PATH. The selected model
  still resolves from opencode.json, so the run would proceed with the rest of
  the catalog missing, which silently changes the auxiliary (small) model
  choice. /config/providers lists only providers with credentials, and adds
  synthetic variants (e.g. "-fast") to some, so the check is that each listed
  catalog provider exposes every catalog row.
  """
  catalog_path = Path(workspace) / ".multiverse-runtime" / "models.json"
  try:
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    response = subprocess.run(
        ["curl", "-sf", f"http://localhost:{port}/config/providers"],
        capture_output=True,
        timeout=10,
        check=True,
    )
    providers = json.loads(response.stdout)["providers"]
    if not isinstance(providers, list):
      raise ValueError("OpenCode returned an invalid provider list")
    loaded = {
        provider.get("id"): set(provider.get("models") or {})
        for provider in providers
    }
  except (
      AttributeError,
      KeyError,
      OSError,
      TypeError,
      ValueError,
      subprocess.SubprocessError,
  ) as error:
    raise SetupInfrastructureError(
        error_kind="opencode_catalog_unverifiable",
        phase="harness_startup",
        detail=f"could not read OpenCode's provider list: {error}",
    ) from error
  missing = {
      provider_id: set(catalog[provider_id].get("models") or {}) - models
      for provider_id, models in loaded.items()
      if provider_id in catalog
  }
  if selected_model is not None:
    selected_provider, separator, selected_name = selected_model.partition("/")
    if not separator or selected_name not in loaded.get(
        selected_provider, set()
    ):
      missing.setdefault(selected_provider, set()).add(selected_name)
  missing = {key: value for key, value in missing.items() if value}
  if missing or not loaded:
    detail = (
        "OpenCode returned no loaded providers"
        if not loaded
        else "OpenCode did not load the run-owned model catalog; rows missing: "
        + "; ".join(
            f"{provider_id} ({', '.join(sorted(models))})"
            for provider_id, models in sorted(missing.items())
        )
    )
    raise SetupInfrastructureError(
        error_kind="opencode_catalog_not_loaded",
        phase="harness_startup",
        detail=detail,
    )
  # /config/providers has initialized the instance, which loads plugins.
  _verify_sampling_plugin_loaded(workspace)


def _wait_for_mcp(
    port: int,
    attempts: int = 30,
    delay_s: float = 2.0,
    log_progress: bool = False,
    timeout_s: float = 120.0,
) -> bool:
  if log_progress:
    _step("waiting for MCP connection")
  deadline = time.monotonic() + timeout_s
  for _ in range(attempts):
    remaining_s = deadline - time.monotonic()
    if remaining_s <= 0:
      return False
    try:
      r = subprocess.run(
          ["curl", "-sf", f"http://localhost:{port}/mcp"],
          capture_output=True,
          # OpenCode holds this status request open while a large MCP surface
          # is initializing.  Give that first request the remaining startup
          # budget, but never let every retry consume a fresh 120 seconds.
          timeout=max(0.1, remaining_s),
      )
      if r.returncode == 0 and b"connected" in r.stdout:
        return True
    except Exception:
      pass
    remaining_s = deadline - time.monotonic()
    if remaining_s <= 0:
      return False
    time.sleep(min(delay_s, remaining_s))
  return False


def _opencode_task_date(simulation_local_datetime: str | None) -> str:
  """Format the task's local day without changing any operational clock."""
  if simulation_local_datetime is None:
    return ""
  normalized = normalize_simulation_local_datetime(simulation_local_datetime)
  if normalized is None:
    raise SetupInfrastructureError(
        error_kind="opencode_task_clock_invalid",
        phase="harness_startup",
        detail="OpenCode's supplied simulation datetime is invalid",
    )
  local_time = datetime.fromisoformat(normalized)
  # Match JavaScript's toDateString() independently of the host locale or TZ.
  weekday = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")[
      local_time.weekday()
  ]
  month = (
      "Jan",
      "Feb",
      "Mar",
      "Apr",
      "May",
      "Jun",
      "Jul",
      "Aug",
      "Sep",
      "Oct",
      "Nov",
      "Dec",
  )[local_time.month - 1]
  return f"{weekday} {month} {local_time.day:02d} {local_time.year:04d}"


def setup_opencode_container(
    *,
    container_name: str,
    port: int,
    mcp_url: str,
    model: str,
    workspace: Optional[str] = None,
    env_file: str = ".env",
    provider_environment: Optional[Dict[str, str]] = None,
    mcp_timeout_ms: int = DEFAULT_OPENCODE_MCP_TIMEOUT_MS,
    log_progress: bool = True,
    image_ref: Optional[str] = None,
    resolved_image_id: Optional[str] = None,
    openrouter_base_url: Optional[str] = None,
    simulation_local_datetime: str | None = None,
    model_info: Optional[ModelInfo] = None,
    system_prompt_suffix: str = "",
) -> dict:
  """Start an OpenCode container with multiverse MCP wired in and all
  built-in tools denied.

  Returns a dict with keys: container_name, workspace, port.
  Caller is responsible for stopping the container.
  """
  task_date = _opencode_task_date(simulation_local_datetime)
  require_vertex_disabled_in_env_file(env_file)
  validate_vertex_disabled_for_model(model)
  if workspace is None:
    raise ValueError(
        "workspace is required; use start_opencode_backend for a durable "
        "runner-owned workspace"
    )
  os.makedirs(workspace, exist_ok=True)

  from multiverse.model_registry.harness_artifacts import build_opencode_catalog
  from multiverse.model_registry.harness_artifacts import ModelArtifactError

  selected_info = model_info or get_model_configuration(model)
  # Fail incomplete selections before building an image or starting a server.
  try:
    runtime_catalog = build_opencode_catalog(selected_model=selected_info)
  except ModelArtifactError as error:
    raise SetupInfrastructureError(
        error_kind="opencode_model_catalog_invalid",
        phase="harness_setup",
        detail=str(error),
    ) from error
  log = _step if log_progress else (lambda _msg: None)
  if resolved_image_id is not None:
    image_id = _require_opencode_image_id(
        resolved_image_id, source="pre-resolved OpenCode image"
    )
  else:
    if image_ref is None:
      image_ref = OPENCODE_IMAGE
      repository_owned_default = not OPENCODE_IMAGE_CALLER_OWNED
    else:
      # A function argument is caller-owned even when its spelling happens to
      # equal the repository's conventional local tag.
      repository_owned_default = False
    image_id = _resolve_opencode_image_id(
        image_ref, repository_owned_default=repository_owned_default
    )

  if provider_environment is None:
    gemini_alias = EnvConfig.GEMINI_API_KEY or ""
    configured_openai_base_url = os.environ.get("OPENAI_BASE_URL")
  else:
    gemini_alias = provider_environment.get("GOOGLE_GENERATIVE_AI_API_KEY", "")
    configured_openai_base_url = provider_environment.get("OPENAI_BASE_URL")
  openai_base_url = (
      configured_openai_base_url if model.split("/", 1)[0] == "openai" else None
  )
  vllm_route = resolve_vllm_harness_route(
      model, model_info=selected_info, provider_environment=provider_environment
  )
  docker_cli_environment = os.environ.copy()
  if vllm_route is not None:
    docker_cli_environment[VLLM_HARNESS_KEY_ENV] = vllm_route.api_key
  docker_cli_environment["GOOGLE_GENERATIVE_AI_API_KEY"] = gemini_alias
  if openai_base_url:
    docker_cli_environment["OPENAI_BASE_URL"] = openai_base_url

  log("writing opencode.json (lockdown + MCP + retry)")
  # A nested read-only mount hides the writable workspace view of this file.
  # Each launch owns its directory; adding a model never edits image inputs.
  catalog_dir = Path(workspace) / ".multiverse-runtime"
  catalog_dir.mkdir(exist_ok=True)
  catalog_path = catalog_dir / "models.json"
  catalog_path.write_text(
      json.dumps(runtime_catalog, sort_keys=True),
      encoding="utf-8",
  )
  prepare_opencode_runtime_dir(catalog_dir)
  (Path(workspace) / _OPENCODE_SAMPLING_ATTESTATION).unlink(missing_ok=True)
  config = build_opencode_config(
      model=model,
      mcp_url=mcp_url,
      mcp_timeout_ms=mcp_timeout_ms,
      openai_base_url=openai_base_url,
      openrouter_base_url=openrouter_base_url,
      model_info=model_info,
      vllm_route=vllm_route,
  )
  with open(os.path.join(workspace, "opencode.json"), "w") as f:
    json.dump(config, f)

  # AGENTS.md is auto-discovered from the worktree and appended to OpenCode's
  # own system prompt, without replacing the custom agent's native prompt.
  write_opencode_agents_md(workspace, system_prompt_suffix)

  log(f"starting server container on :{port}")
  from multiverse.harnesses import get_multiverse_label_args

  subprocess.run(
      [
          "docker",
          "run",
          "-d",
          "--rm",
          "--name",
          container_name,
          *get_multiverse_label_args(),
          "--network",
          "host",
          # OpenCode writes its XDG state into the per-sample bind mount.
          # Run it as the host owner so the exact captured workspace remains
          # removable during fail-closed teardown.
          "--user",
          f"{os.getuid()}:{os.getgid()}",
          "-v",
          f"{workspace}:/workspace",
          "-v",
          f"{catalog_dir}:/workspace/.multiverse-runtime:ro",
          "-w",
          "/workspace",
          *container_eval_env_args(),
          "--env-file",
          env_file,
          # A raw/manual env file must not replace the run-owned catalog with
          # OpenCode's mutable models.dev catalog. Explicit Docker arguments
          # win over env-file entries because they occur later on the command
          # line.
          "-e",
          "OPENCODE_DISABLE_MODELS_FETCH=true",
          "-e",
          "OPENCODE_MODELS_PATH=/workspace/.multiverse-runtime/models.json",
          # Override env-file values even for direct launches without a task.
          # Only the native prompt date reads this; timers retain real time.
          "-e",
          f"MULTIVERSE_OPENCODE_TASK_DATE={task_date}",
          *VERTEX_SCRUB_ENV_ARGS,
          "-e",
          "HOME=/workspace",
          # Read-only global config directory; see prepare_opencode_runtime_dir.
          "-e",
          "XDG_CONFIG_HOME=/workspace/.multiverse-runtime/"
          + _OPENCODE_XDG_CONFIG_DIRNAME,
          "-e",
          f"XDG_DATA_HOME={_OPENCODE_DATA_HOME}",
          # GEMINI_API_KEY is the canonical name in our .env but OpenCode's
          # SDK expects GOOGLE_GENERATIVE_AI_API_KEY for Gemini models.
          "-e",
          "GOOGLE_GENERATIVE_AI_API_KEY",
          # Derive request shaping from the selected registration. The image
          # requires this runtime policy; new models need no image rebuild.
          # Explicit -e overrides stale policy supplied through the env file.
          "-e",
          f"MULTIVERSE_MODEL_POLICY={_opencode_model_policy_env(selected_info)}",
          # Keep the selected OpenAI runtime setting available to auxiliary
          # SDK paths. The action-model client itself reads the same frozen
          # value from provider.openai.options.baseURL in opencode.json;
          # OpenCode 1.14.48 does not apply this environment variable there.
          *(["-e", "OPENAI_BASE_URL"] if openai_base_url else []),
          *(["-e", VLLM_HARNESS_KEY_ENV] if vllm_route is not None else []),
          image_id,
          "serve",
          "--port",
          str(port),
          "--hostname",
          # The container uses host networking so the evaluator and runner can
          # share the per-sample loopback port. Binding all interfaces would
          # expose OpenCode's unauthenticated control API (and its
          # credential-bearing model process) on the host's public network.
          "127.0.0.1",
      ],
      check=True,
      capture_output=True,
      env=docker_cli_environment,
  )

  return {
      "container_name": container_name,
      "workspace": workspace,
      "port": port,
      "image_id": image_id,
  }


def start_opencode_backend(
    *,
    container_name: str,
    port: int,
    mcp_port: int,
    action_model: str,
    credential_snapshot: "CredentialSnapshot | None" = None,
    openrouter_base_url: str | None = None,
    resolved_image_id: str | None = None,
    sample_file_path: str | None = None,
    system_prompt_suffix: str = "",
) -> str:
  """Start one runner-owned OpenCode backend and return its exact workspace."""
  simulation_local_datetime = None
  if sample_file_path is not None:
    try:
      with open(sample_file_path, encoding="utf-8") as sample_file:
        sample = json.load(sample_file)
      simulation_local_datetime = extract_simulation_local_datetime(
          sample["user_simulation_metadata"]["global_context_variables"]
      )
      if simulation_local_datetime is None:
        raise ValueError("missing, invalid, or ambiguous CURRENT DATETIME")
    except (OSError, ValueError, KeyError, TypeError) as exc:
      raise SetupInfrastructureError(
          error_kind="opencode_task_clock_invalid",
          phase="harness_startup",
          detail=(
              "OpenCode requires exactly one valid CURRENT DATETIME block"
              " in a supplied task sample"
          ),
      ) from exc
  validate_vertex_disabled_for_model(action_model)
  credential_view = (
      credential_snapshot.view_for_model(action_model)
      if credential_snapshot is not None
      else None
  )
  model_info = None
  try:
    model_info = get_model_configuration(action_model)
    model = f"{model_info.provider}/{model_info.name}"
  except VertexRoutingUnsupportedError:
    raise
  except Exception:  # Already provider/name notation or an external model.
    model = action_model

  tqdm.write(f"[Harness] Starting OpenCode on :{port} with model {model}")
  workspace = create_managed_workspace(
      "opencode_workspace",
      cleanup_image_id=(
          resolved_image_id
          if resolved_image_id and _DOCKER_IMAGE_ID.fullmatch(resolved_image_id)
          else None
      ),
  )
  try:
    setup_opencode_container(
        container_name=container_name,
        port=port,
        # OpenCode supports MCP Streamable HTTP. Its SSE EventSource client
        # transparently reconnects a dropped stream without re-initializing the
        # new MCP session, after which every tool call fails with -32602.
        mcp_url=f"http://localhost:{mcp_port}/mcp",
        model=model,
        model_info=model_info,
        workspace=workspace,
        env_file=credential_view.env_file if credential_view else ".env",
        provider_environment=(
            dict(credential_view.environment) if credential_view else None
        ),
        openrouter_base_url=openrouter_base_url,
        resolved_image_id=resolved_image_id,
        simulation_local_datetime=simulation_local_datetime,
        system_prompt_suffix=system_prompt_suffix,
    )
    if not _wait_for_server(port):
      raise RuntimeError(f"OpenCode failed to start on :{port}")
    _verify_runtime_catalog_loaded(port, workspace, model)
    tqdm.write("[Harness] OpenCode server up, waiting for MCP connection...")
    if _wait_for_mcp(port):
      tqdm.write(f"[Harness] OpenCode ready on :{port} (MCP connected)")
    else:
      raise SetupInfrastructureError(
          error_kind="opencode_mcp_unavailable",
          phase="harness_startup",
          detail=(
              "OpenCode server started but its MultiVerse MCP transport did"
              " not reach connected state before the startup deadline"
          ),
      )
  except BaseException:
    try:
      if not remove_managed_workspace(
          workspace, expected_kind="opencode_workspace"
      ):
        shutil.rmtree(workspace)
    except BaseException:
      # Preserve the startup cause.  The durable owner record remains for the
      # next startup reconciler if exact cleanup cannot be proven here.
      pass
    raise
  return workspace


class OpenCodeTurnRuntime:
  """Persistent evaluator-side OpenCode session for one benchmark task."""

  def __init__(
      self,
      *,
      url: str,
      model_ref: str,
      turn_deadline: int,
      max_model_calls: int | None,
  ):
    self.url = url
    self.model_ref = model_ref
    self.turn_deadline = turn_deadline
    self.max_model_calls = max_model_calls
    self.session_id: str | None = None
    self.assistant_base = 0
    self.last_provider_error: str | None = None
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Session setup and watchdog priming do not invoke the action model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}

  def execute(
      self,
      prompt: str,
      *,
      request_client=requests,
      evidence_fetch=None,
  ) -> str:
    """Send prompt to OpenCode via its HTTP server API."""
    logger.debug("Sending to OpenCode: %s...", prompt[:200])
    timeout_error_type = getattr(request_client, "Timeout", requests.Timeout)
    if not isinstance(timeout_error_type, type) or not issubclass(
        timeout_error_type, BaseException
    ):
      # Injectable clients are useful in contract tests, but an unconfigured
      # MagicMock attribute is not an exception class. Falling back to the
      # canonical requests type prevents exception handling itself from
      # masking the source failure with ``TypeError``.
      timeout_error_type = requests.Timeout
    # Provider-error evidence channel for this turn: the assistant message's
    # `info.error` (e.g. an APIError the provider returned instead of a
    # generation). Reset per turn; consumed by step()'s error gate.
    self.last_provider_error = None
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Exact until the blocking /message route may invoke the model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}
    try:
      if self.session_id is None:
        resp = request_client.post(
            f"{self.url}/session",
            json={"title": "harness-eval"},
            timeout=10,
        )
        resp.raise_for_status()
        session_payload = _decode_opencode_json(resp, phase="session creation")
        session_id = session_payload.get("id")
        if not isinstance(session_id, str) or not session_id:
          raise OpenCodeProtocolError(
              "session_id_invalid",
              "OpenCode session creation returned no string-valued id",
          )
        self.session_id = session_id
        logger.debug("Created OpenCode session: %s", self.session_id)

      # === Mid-loop model-call watchdog =====================================
      # OpenCode runs an internal agent loop inside a single blocking HTTP
      # call. We can't read the response mid-flight, but the server exposes
      # GET /session/{id}/message (assistant messages with per-message
      # info.tokens accumulated) and POST /session/{id}/abort. The watchdog
      # polls model-call usage and aborts the session when it exceeds the cap.
      max_model_calls = self.max_model_calls
      sess_id = self.session_id
      base = self.url
      # Set by the watchdog poll when this turn's MCP call hit the tool-call
      # timeout. The session is aborted at once instead of letting the model
      # continue on an attempt that can never be scored.
      tool_timeout = {"seen": False}

      def _poll_session(
          assistant_base: int = 0,
          stop_on_tool_timeout: bool = False,
      ) -> tuple[int, int] | None:
        """Return lightweight counters for the in-flight watchdog.

        Tokens: sum of per-message `info.tokens.total` for cost reporting.
        Model invocations:
        `step-start` markers delimit LLM generation steps (the model-call budget
        unit); a message with content but no marker counts as one. Counts
        ALL generations, including text-only ones, unlike `_get_turns_opencode`
        which drops call-free turns for the verifier trajectory.

        `assistant_base` scopes the STEP count to assistant messages at index
        >= base, so the per-turn model_calls reported to the loop excludes
        prior turns (the session persists across turns; the loop sums per
        step()). The watchdog passes 0 (cumulative) since its budget is
        per-task. Tokens are unaffected by `assistant_base`.

        This path is intentionally only a counter. Final persistence and MCP
        evidence use the normalized, exact-ID poll in ``opencode.evidence``.
        """
        try:
          r = request_client.get(f"{base}/session/{sess_id}/message", timeout=5)
          if not r.ok:
            return None
          msgs = r.json()
          if not isinstance(msgs, list):
            return None
          total = 0
          steps = 0
          assistant_idx = 0
          overflow_assistant_positions = completed_overflow_assistant_positions(
              msgs
          )
          for message_position, m in enumerate(msgs):
            if not isinstance(m, dict):
              continue
            # Two layouts seen — top-level message or wrapped under "info".
            info = m.get("info") if isinstance(m.get("info"), dict) else m
            tokens = (
                (info.get("tokens") or {}) if isinstance(info, dict) else {}
            )
            t = tokens.get("total")
            if t is None:
              # Fall back to sum of parts.
              t = (
                  int(tokens.get("input") or 0)
                  + int(tokens.get("output") or 0)
                  + int(tokens.get("reasoning") or 0)
              )
            total += int(t or 0)
            if isinstance(info, dict) and info.get("role") == "assistant":
              this_idx = assistant_idx
              assistant_idx += 1
              if this_idx < assistant_base:
                continue  # prior turn — excluded from this turn's step count
              parts = m.get("parts") or []
              if stop_on_tool_timeout and this_idx >= self.assistant_base:
                try:
                  if any(
                      d.get("category") == "timeout"
                      for d in current_turn_mcp_transport_diagnostics(parts)
                  ):
                    tool_timeout["seen"] = True
                except OpenCodeMCPTransportMarkerError:
                  pass  # the final evidence path validates and rejects it
              n_starts = sum(
                  1
                  for p in parts
                  if isinstance(p, dict) and p.get("type") == "step-start"
              )
              if n_starts:
                steps += n_starts
              elif any(
                  isinstance(p, dict)
                  and p.get("type") in ("text", "reasoning", "tool")
                  for p in parts
              ):
                steps += 1
              elif message_position in overflow_assistant_positions:
                steps += 1
          return total, steps
        except Exception:
          return None

      def _poll_and_stop_on_tool_timeout():
        already_seen = tool_timeout["seen"]
        reading = _poll_session(stop_on_tool_timeout=True)
        if tool_timeout["seen"] and not already_seen:
          try:
            request_client.post(f"{base}/session/{sess_id}/abort", timeout=5)
          except Exception as e:  # noqa: BLE001 - the turn still raises below
            print(f"OpenCode tool-timeout abort failed: {e}")
        return reading

      watchdog = ModelCallWatchdog(
          label="OpenCode",
          poll_usage=_poll_and_stop_on_tool_timeout,
          abort=lambda: request_client.post(
              f"{base}/session/{sess_id}/abort", timeout=5
          ),
          max_model_calls=max_model_calls,
          track_progress=True,
      )

      def _stash_opencode_usage_on_abort():
        """Best-effort usage for the budget-kill / timeout / HTTP-error
        paths. The precise per-turn stash below only runs on success.
        Tokens here are task-cumulative
        (the session poll has no per-turn token base), which over-reports
        the final turn of an MT sample slightly; model_calls is correctly
        turn-scoped. The success path overwrites with exact values.
        """
        fresh_usage = _poll_session(assistant_base=self.assistant_base)
        if fresh_usage is None:
          _tok, _steps = 0, 0
        else:
          _tok, _steps = fresh_usage
        # Robust fallback: the watchdog polled the same session every second
        # DURING the turn, so use its retained last poll when the post-abort
        # fresh read came back empty (the abort often tears the session down).
        # Monotonic max; base-adjust the watchdog's cumulative step count to
        # this turn.
        _tok = max(_tok, watchdog.last_tokens)
        _steps = max(
            _steps,
            max(0, watchdog.last_calls - self.assistant_base),
        )
        if _tok or _steps:
          self.last_usage = {
              "input_tokens": 0,
              "output_tokens": 0,
              "total_tokens": _tok,
              "model_calls": _steps,
              # Even a successful snapshot on the abort path can precede
              # OpenCode's final message flush. Native read will certify and
              # replace it after the session settles.
              "model_calls_complete": False,
          }

      def _stash_cached_watchdog_usage():
        """Keep counters already captured before watchdog teardown.

        A tripped watchdog must not issue another GET after aborting the
        session. The normal path also uses this cache temporarily, then the
        exact persisted-window poll replaces it.
        """

        _tok = max(0, int(watchdog.last_tokens or 0))
        _steps = max(
            0,
            int(watchdog.last_calls or 0) - self.assistant_base,
        )
        self.last_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": _tok,
            "model_calls": _steps,
            "model_calls_complete": False,
        }

      watchdog_teardown_started = None
      try:
        with watchdog:
          # The blocking message route may now invoke one or more model calls.
          # Until its terminal session window is enumerated, zero is no longer
          # authoritative.
          self.last_usage["model_calls_complete"] = False
          resp = request_client.post(
              f"{base}/session/{sess_id}/message",
              json={"parts": [{"type": "text", "text": prompt}]},
              timeout=self.turn_deadline,
          )
          watchdog_teardown_started = time.monotonic()
      except timeout_error_type:
        _stash_opencode_usage_on_abort()
        if tool_timeout["seen"]:
          raise _opencode_tool_timeout()
        raise
      except requests.RequestException:
        # Aborting the session can drop or truncate the in-flight message
        # request (a connection error or a chunked-encoding error).
        if tool_timeout["seen"]:
          _stash_opencode_usage_on_abort()
          raise _opencode_tool_timeout()
        raise

      watchdog_teardown_finished = time.monotonic()
      if watchdog_teardown_started is None:
        raise OpenCodeProtocolError(
            "watchdog_teardown_timing_unavailable",
            "OpenCode watchdog teardown timing was not captured",
        )
      watchdog_teardown = _watchdog_teardown_bucket(
          max(0.0, watchdog_teardown_finished - watchdog_teardown_started)
      )
      self.last_response_diagnostics = {
          "watchdog_teardown": watchdog_teardown,
      }

      # Preserve only counters captured before watchdog teardown. A tripped
      # watchdog has already aborted the session and must not start another
      # GET. On a normal completion this temporary cache is replaced by the
      # exact evidence window below.
      _stash_cached_watchdog_usage()
      if tool_timeout["seen"]:
        self.last_response_diagnostics["mcp_transport_failure"] = True
        raise _opencode_tool_timeout()
      watchdog.raise_if_tripped()

      # The watchdog join and persisted-evidence visibility are separate
      # phases. Anchor the hard evidence deadline to teardown completion; the
      # cached-counter and trip checks above do not move that boundary.
      evidence_deadline = (
          watchdog_teardown_finished + OPENCODE_EVIDENCE_DEADLINE_SECONDS
      )

      resp.raise_for_status()
      data = _decode_opencode_json(resp, phase="message")
      try:
        terminal = validate_opencode_terminal_envelope(data)
      except OpenCodeProtocolError as error:
        if error.code == "terminal_finish_unknown":
          finish_diagnostic = _bounded_terminal_finish_diagnostic(
              (data.get("info") or {}).get("finish")
          )
          self.last_response_diagnostics["rejected_finish"] = finish_diagnostic
          print(
              "OpenCode rejected terminal finish diagnostic: "
              + json.dumps(finish_diagnostic, sort_keys=True)
          )
          self._record_abnormal_finish(data.get("info"), data.get("parts"))
          if finish_diagnostic.get("value") == "other":
            # The AI SDK's ``other`` finish: the provider ended the stream for
            # an unspecified reason with no error payload. It is the finish
            # analogue of a stream ending with an error finish but no details.
            # Score it as model_malformed; any other unsupported finish token
            # still fails closed below.
            self.last_response_diagnostics["model_termination"] = "finish_other"
            raise ScoreableModelError(
                error_kind="malformed",
                detail=(
                    "[error_gate] malformed: OpenCode ended with the"
                    " unspecified finish reason 'other' and no error payload"
                ),
            ) from error
        raise
      info = terminal.info
      parts = terminal.parts
      terminal_error = terminal.terminal_error
      finish = terminal.finish

      text_parts = [
          part["text"] for part in parts if part.get("type") == "text"
      ]
      response_text = "\n".join(text_parts)
      part_summary = bounded_type_counts(
          parts, allowed_types=_OPENCODE_RESPONSE_PART_TYPES
      )
      self.last_response_diagnostics.update({
          "finish": finish,
          "error_name": (
              terminal_error.get("name") if terminal_error is not None else None
          ),
          "text_parts": min(len(text_parts), MAX_RESPONSE_DIAGNOSTIC_ITEMS),
          "text_parts_truncated": (
              len(text_parts) > MAX_RESPONSE_DIAGNOSTIC_ITEMS
          ),
          "response_parts": part_summary["observed"],
          "response_parts_truncated": part_summary["truncated"],
          "response_part_types": part_summary["types"],
      })
      if finish != "stop" or terminal_error is not None:
        self._record_abnormal_finish(info, parts)
      try:
        final_message_mcp_transport_diagnostics = (
            current_turn_mcp_transport_diagnostics(parts)
        )
      except OpenCodeMCPTransportMarkerError as error:
        raise OpenCodeProtocolError(
            "mcp_transport_marker_invalid",
            "OpenCode returned a malformed reserved MCP transport marker",
        ) from error

      # Positive failure evidence in the exact POST is already conclusive. It
      # outranks missing persistence and every terminal model/provider result,
      # and it must not perform a follow-up GET.
      if final_message_mcp_transport_diagnostics:
        self.last_response_diagnostics["mcp_transport_failure"] = True
        print(
            "OpenCode MCP transport diagnostic: "
            + json.dumps(
                final_message_mcp_transport_diagnostics,
                ensure_ascii=True,
                sort_keys=True,
            )
        )
        if _has_tool_timeout(final_message_mcp_transport_diagnostics):
          raise _opencode_tool_timeout()
        raise UnscoredExecutionError(
            error_kind="opencode_mcp_transport_failure",
            phase="opencode_mcp_transport",
            detail="OpenCode recorded a rejected MCP client.callTool promise",
            provider=get_provider_for_model_ref(self.model_ref),
        )

      # Capture token usage for result/cost reporting. OpenCode's
      # assistant message carries `info.tokens = {input, output, reasoning,
      # cache:{read,write}, total}`.
      _t = info.get("tokens") or {}
      if not isinstance(_t, dict):
        raise OpenCodeProtocolError(
            "terminal_tokens_invalid",
            "OpenCode terminal response tokens is not an object",
        )
      try:
        _in = int(_t.get("input") or 0)
        _out = int(_t.get("output") or 0)
        _reason = int(_t.get("reasoning") or 0)
        _total = int(_t.get("total") or (_in + _out + _reason))
      except (TypeError, ValueError) as exc:
        raise OpenCodeProtocolError(
            "terminal_tokens_invalid",
            "OpenCode terminal response contains non-numeric token usage",
        ) from exc

      evidence_url = f"{base}/session/{sess_id}/message"
      if evidence_fetch is None and request_client is not requests:
        evidence_fetch = make_injected_sync_evidence_fetch(
            request_client,
            evidence_url,
        )
      evidence = run_opencode_terminal_evidence_poll(
          url=evidence_url,
          assistant_base=self.assistant_base,
          terminal=terminal,
          deadline=evidence_deadline,
          fetch_window=evidence_fetch,
      )
      self.last_response_diagnostics.update({
          "evidence_attempts": evidence.attempts,
          "evidence_elapsed": evidence.elapsed_bucket,
          "evidence_last": evidence.last_category,
      })
      if evidence.complete:
        _steps = evidence.model_calls
        model_calls_complete = True
      else:
        # Retain the pre-teardown watchdog cache; an unavailable persisted
        # window cannot turn it into an exact zero.
        _steps = int(self.last_usage.get("model_calls") or 0)
        model_calls_complete = False
      self.last_usage = {
          "input_tokens": _in,
          "output_tokens": _out + _reason,
          "total_tokens": _total,
          "model_calls": _steps,
          "model_calls_complete": model_calls_complete,
      }

      # Missing persistence prevents proving that an earlier MCP failure is
      # absent. It therefore outranks terminal model/provider classification.
      if not evidence.complete:
        self.last_response_diagnostics["mcp_transport_evidence_complete"] = (
            False
        )
        raise UnscoredExecutionError(
            error_kind="opencode_mcp_transport_evidence_unavailable",
            phase="opencode_mcp_transport",
            detail="OpenCode's exact persisted terminal window was unavailable",
            provider=get_provider_for_model_ref(self.model_ref),
        )

      if evidence.mcp_transport_failure:
        self.last_response_diagnostics["mcp_transport_failure"] = True
        print(
            "OpenCode MCP transport diagnostic: "
            + json.dumps(
                evidence.mcp_transport_diagnostics,
                ensure_ascii=True,
                sort_keys=True,
            )
        )
        if _has_tool_timeout(evidence.mcp_transport_diagnostics):
          raise _opencode_tool_timeout()
        raise UnscoredExecutionError(
            error_kind="opencode_mcp_transport_failure",
            phase="opencode_mcp_transport",
            detail="OpenCode recorded a rejected MCP client.callTool promise",
            provider=get_provider_for_model_ref(self.model_ref),
        )

      if terminal_error is not None:
        error_name = terminal_error["name"]
        error_data = terminal_error["data"]
        response_text = self._handle_terminal_error(
            name=error_name,
            data=error_data,
            response_text=response_text,
        )

      if finish in {"length", "content-filter"}:
        self.last_response_diagnostics["model_termination"] = finish
        raise ScoreableModelError(
            error_kind=(
                "output_limit" if finish == "length" else "content_filter"
            ),
            detail=(
                f"OpenCode source reported terminal finish {finish!r}"
                + _abnormal_finish_summary(
                    self.last_response_diagnostics.get("abnormal_finish")
                )
            ),
        )

      logger.debug("OpenCode response: %s...", response_text[:300])
      return response_text

    except timeout_error_type as error:
      # Abort the OpenCode session so its in-flight LLM call stops and the
      # session messages get finalized. Without this, the OpenCode server
      # keeps running after we've given up on the POST, and step()'s
      # follow-up GET /session/{id}/message can return an in-progress (or
      # empty) trajectory — losing the audit trail of tool calls the model
      # made before the request deadline hit. Mirrors what the model-call
      # watchdog above does on its abort path.
      print("OpenCode timed out — aborting session to finalize trajectory")
      if self.session_id is not None:
        try:
          request_client.post(
              f"{self.url}/session/{self.session_id}/abort",
              timeout=5,
          )
        except Exception as e:  # noqa: BLE001
          print(f"OpenCode abort after timeout failed: {e}")
      watchdog.raise_for_turn_deadline(seconds=self.turn_deadline, cause=error)
    except requests.HTTPError as e:
      status = getattr(getattr(e, "response", None), "status_code", None)
      if status in {401, 402, 403}:
        if status in {401, 403}:
          # These are local OpenCode route authentication/authorization
          # rejections, before the action model is admitted.
          self.last_usage["model_calls"] = 0
          self.last_usage["model_calls_complete"] = True
        raise SetupInfrastructureError(
            error_kind="opencode_http_client_error",
            phase="opencode_transport",
            detail=f"OpenCode HTTP endpoint returned status {status}",
            http_status=status,
        ) from e
      if status in {408, 409, 425, 429} or (
          isinstance(status, int) and 500 <= status <= 599
      ):
        raise TransientInfrastructureError(
            error_kind="opencode_http_server_error",
            phase="opencode_transport",
            detail=f"OpenCode HTTP endpoint returned status {status}",
            http_status=status,
        ) from e
      # The v1.14.48 route can flatten an escaping model/session failure into
      # a generic HTTP response. Its structural status proves execution did
      # not complete, but cannot identify whether the model, provider, or
      # harness caused it. Keep the task retryable and outside scoring.
      raise UnscoredExecutionError(
          error_kind="opencode_http_failure_unclassified",
          phase="opencode_transport",
          detail="OpenCode HTTP endpoint failed without a terminal envelope",
          http_status=status,
      ) from e
    except requests.ConnectionError as e:
      raise TransientInfrastructureError(
          error_kind="opencode_connection",
          phase="opencode_transport",
          detail="OpenCode HTTP endpoint was unreachable",
      ) from e
    except requests.RequestException as e:
      raise TransientInfrastructureError(
          error_kind="opencode_transport",
          phase="opencode_transport",
          detail=f"OpenCode HTTP request failed with {type(e).__name__}",
      ) from e
    except RuntimeError:
      raise
    except Exception as e:
      print(f"OpenCode error: {e}")
      # Raise (don't return) so evaluate.py records this as
      # model_execution_error and routes through the skip-classifier in
      # error_gate.find_transient_infra_phrase.
      raise  # re-raise with type intact — classifiers dispatch on it

  def _record_abnormal_finish(self, info: Any, parts: Any) -> None:
    """Keep and log bounded evidence for a terminal finish other than stop."""
    diagnostic = _bounded_abnormal_finish_diagnostic(info, parts)
    self.last_response_diagnostics["abnormal_finish"] = diagnostic
    print(
        "OpenCode abnormal finish diagnostic: "
        + json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
    )

  def _handle_terminal_error(
      self,
      *,
      name: str,
      data: Dict[str, Any],
      response_text: str,
  ) -> str:
    """Map every OpenCode v1.14.48 AssistantError by its typed fields."""

    provider = get_provider_for_model_ref(self.model_ref)
    if name == "ProviderAuthError":
      provider_id = _require_error_string(data, "providerID", name)
      message = _require_error_string(data, "message", name)
      self.last_provider_error = f"{name}: {message}"
      raise ProviderInfrastructureError(
          provider=provider,
          error_kind="authentication",
          disposition="setup_infra",
          detail=f"OpenCode provider {provider_id!r} rejected authentication",
      )

    if name == "UnknownError":
      message = _require_error_string(data, "message", name)
      diagnostic = _bounded_unknown_error_diagnostic(message)
      print(
          "OpenCode UnknownError diagnostic: "
          + json.dumps(diagnostic, ensure_ascii=True, sort_keys=True)
      )
      raw_finish = _RAW_FINISH_EVIDENCE_MESSAGE.fullmatch(message.strip())
      if (
          raw_finish is not None
          and raw_finish.group("reason") == "MALFORMED_FUNCTION_CALL"
      ):
        # Same model failure hermes scores via its bridge terminal outcome:
        # the provider completed normally and reported that the model's own
        # function-call generation was malformed. Mirror hermes's scored
        # shape (error_kind + [error_gate] prefix) so accounting buckets
        # agree across harnesses.
        self.last_response_diagnostics["model_termination"] = (
            "malformed_function_call"
        )
        raise ScoreableModelError(
            error_kind="malformed",
            detail=(
                "[error_gate] malformed: OpenCode provider stream ended with"
                " raw finish reason MALFORMED_FUNCTION_CALL (the model"
                " emitted a malformed function call)"
            ),
        )
      if message.strip() == "The operation timed out.":
        raise ProviderInfrastructureError(
            provider=provider,
            error_kind="timeout",
            disposition="transient_infra",
            detail="OpenCode reported its exact provider-operation timeout",
        )
      # The only typed field is ``name=UnknownError``. Its message may contain
      # provider prose, model/tool diagnostics, or an internal exception, so
      # it cannot claim setup/transient infrastructure. The source-owned error
      # field still proves this was not a completed assistant response.
      raise UnscoredExecutionError(
          error_kind="opencode_unknown_error",
          phase="opencode_terminal",
          detail="OpenCode reported an unclassified terminal error",
          provider=provider,
      )

    if name == "MessageOutputLengthError":
      self.last_response_diagnostics["finish"] = "length"
      self.last_response_diagnostics["model_termination"] = "length"
      raise ScoreableModelError(
          error_kind="output_limit",
          detail=(
              "OpenCode source reported output-length exhaustion"
              + _abnormal_finish_summary(
                  self.last_response_diagnostics.get("abnormal_finish")
              )
          ),
      )

    if name == "MessageAbortedError":
      _require_error_string(data, "message", name)
      # "Aborted" proves the turn did not complete, but does not distinguish a
      # provider outage from a user/session/harness abort. Do not promote it to
      # transient infrastructure without an independent structured signal.
      raise UnscoredExecutionError(
          error_kind="opencode_message_aborted",
          phase="opencode_terminal",
          detail="OpenCode source reported an aborted terminal message",
          provider=provider,
      )

    if name == "StructuredOutputError":
      _require_error_string(data, "message", name)
      retries = data.get("retries")
      if (
          isinstance(retries, bool)
          or not isinstance(retries, int)
          or retries < 0
      ):
        raise OpenCodeProtocolError(
            "terminal_error_shape_invalid",
            "OpenCode StructuredOutputError.retries is not a non-negative"
            " integer",
        )
      # MultiVerse asks OpenCode for ordinary text, never structured output.
      # Seeing this variant means the running harness and adapter disagree
      # about the request contract; it is not evidence against the model.
      raise OpenCodeProtocolError(
          "unexpected_structured_output_error",
          "OpenCode entered structured-output mode unexpectedly",
      )

    if name == "ContextOverflowError":
      _require_error_string(data, "message", name)
      response_body = data.get("responseBody")
      if response_body is not None and not isinstance(response_body, str):
        raise OpenCodeProtocolError(
            "terminal_error_shape_invalid",
            "OpenCode ContextOverflowError.responseBody is not a string",
        )
      raise ContextWindowExceededError()

    if name == "APIError":
      _require_error_string(data, "message", name)
      is_retryable = data.get("isRetryable")
      if not isinstance(is_retryable, bool):
        raise OpenCodeProtocolError(
            "terminal_error_shape_invalid",
            "OpenCode APIError.isRetryable is not a boolean",
        )
      status = optional_http_status(data.get("statusCode"), name=name)
      self.last_response_diagnostics.update({
          "error_status": status,
          "error_is_retryable": is_retryable,
      })
      if status in {401, 402, 403}:
        raise ProviderInfrastructureError(
            provider=provider,
            error_kind={
                401: "authentication",
                402: "billing",
                403: "permission",
            }[status],
            http_status=status,
            disposition="setup_infra",
            detail=f"OpenCode provider returned HTTP {status}",
        )
      if (
          is_retryable
          or status in {408, 429, 529}
          or (status is not None and 500 <= status <= 599)
      ):
        raise ProviderInfrastructureError(
            provider=provider,
            error_kind=(
                "rate_limit" if status == 429 else "retryable_api_error"
            ),
            http_status=status,
            disposition="transient_infra",
            detail=(
                f"OpenCode provider returned HTTP {status}"
                if status is not None
                else "OpenCode marked its provider error retryable"
            ),
        )
      # A non-retryable provider rejection can be caused by model output or by
      # a provider request contract. The structured error proves the turn did
      # not complete, but not which party should own it, so leave it unscored.
      self.last_response_diagnostics["model_termination"] = "api_error"
      raise UnscoredExecutionError(
          error_kind="opencode_api_error_unclassified",
          phase="opencode_terminal",
          detail="OpenCode reported a non-retryable unclassified API error",
          provider=provider,
          http_status=status,
      )

    # Kept as a fail-closed guard even though envelope validation already
    # checks the exact v1.14.48 union.
    raise OpenCodeProtocolError(
        "terminal_error_name_unknown",
        f"OpenCode returned unsupported terminal error {name!r}",
    )

  def read_native_turns(self, *, has_trusted_calls: bool, request_get=None):
    """Read the next exact OpenCode session window."""
    if request_get is None:
      request_get = requests.get
    turns, assistant_base, model_calls = read_opencode_native_turns(
        harness_url=self.url,
        session_id=self.session_id,
        assistant_base=self.assistant_base,
        has_trusted_calls=has_trusted_calls,
        request_get=request_get,
    )
    self.assistant_base = assistant_base
    if model_calls is not None:
      self.last_usage["model_calls"] = model_calls
      self.last_usage["model_calls_complete"] = True
    else:
      # A completed POST followed by no newly consumed assistant window is a
      # stale/unflushed read, not proof that the turn used zero model calls.
      self.last_usage["model_calls_complete"] = False
    return turns


def _main() -> int:
  p = argparse.ArgumentParser(
      description="Start an OpenCode container with multiverse MCP wired in."
  )
  p.add_argument("--container", default="opencode-harness")
  p.add_argument("--port", type=int, default=4096)
  p.add_argument(
      "--mcp-url",
      default="http://localhost:7019/mcp",
      help="URL of the multiverse MCP server",
  )
  p.add_argument("--model", required=True, help="e.g. google/gemini-2.5-pro")
  p.add_argument("--workspace", default="/tmp/opencode-harness-workspace")
  p.add_argument("--env-file", default=".env")
  p.add_argument("--simulation-local-datetime", default=None)
  p.add_argument(
      "--mcp-timeout-ms", type=int, default=DEFAULT_OPENCODE_MCP_TIMEOUT_MS
  )
  p.add_argument(
      "--wait",
      action="store_true",
      help="Block until /global/health responds and MCP is connected",
  )
  p.add_argument("--rm-existing", action="store_true")
  args = p.parse_args()

  # Vertex AI routing is not supported: reject it before removing a container
  # or mutating a workspace. setup_opencode_container repeats the check at its
  # boundary.
  require_vertex_disabled_in_env_file(args.env_file)
  validate_vertex_disabled_for_model(args.model)
  _opencode_task_date(args.simulation_local_datetime)

  if args.rm_existing:
    subprocess.run(["docker", "rm", "-f", args.container], capture_output=True)

  info = setup_opencode_container(
      container_name=args.container,
      port=args.port,
      mcp_url=args.mcp_url,
      model=args.model,
      workspace=args.workspace,
      env_file=args.env_file,
      mcp_timeout_ms=args.mcp_timeout_ms,
      simulation_local_datetime=args.simulation_local_datetime,
  )

  print(f"container={info['container_name']}")
  print(f"port={info['port']}")
  print(f"workspace={info['workspace']}")

  if args.wait:
    if not _wait_for_server(args.port, log_progress=True):
      print(
          f"ERROR: OpenCode server did not become ready on :{args.port}",
          file=sys.stderr,
      )
      _dump_logs_and_cleanup(args.container, tail=20)
      return 1
    if not _wait_for_mcp(args.port, log_progress=True):
      print(
          "WARNING: MCP not connected after timeout, proceeding anyway",
          file=sys.stderr,
      )
    _step("ready")
    print("ready=true")
  return 0


def _dump_logs_and_cleanup(container: str, tail: int = 20):
  """On startup failure, surface the last few log lines so the user can see
  *why* the server died, then remove the orphan container."""
  logs = subprocess.run(["docker", "logs", container], capture_output=True)
  combined = (logs.stdout + logs.stderr).decode("utf-8", errors="replace")
  for line in combined.splitlines()[-tail:]:
    print(line, file=sys.stderr)
  subprocess.run(["docker", "rm", "-f", container], capture_output=True)


if __name__ == "__main__":
  raise SystemExit(_main())
