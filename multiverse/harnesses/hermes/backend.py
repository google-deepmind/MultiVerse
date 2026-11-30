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

"""Hermes harness backend and container lifecycle.

Shared container setup is the single source of truth for the lifecycle
and run_hermes.sh.

Hermes runs as a sibling Docker container (same daemon as the eval and
harness containers, NOT docker-in-docker). The container runs a small HTTP
bridge (hermes_bridge.py) backed by one persistent ``hermes acp`` subprocess
and ACP session per benchmark task. Every user turn is sent to that same
session, so Hermes retains the task's accumulated conversation and can perform
multiple model/tool steps within a turn. The eval container's EndUserHarnessAgent
talks to this bridge over localhost — the same outer HTTP shape as
OpenCode/OpenClaw.

Tool calls are captured independently from the harness server's
``/_control/call_log`` (same as the OpenCode/OpenClaw paths).
"""

from __future__ import annotations

import argparse
from concurrent.futures import Future
import copy
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from typing import Any
from typing import Dict
from typing import Optional
from typing import TYPE_CHECKING
import uuid

import requests
from tqdm import tqdm
import yaml

from multiverse.config import container_eval_env_args
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import MAX_MODEL_CALLS_ALLOWED
from multiverse.config import TOOL_CALL_TIMEOUT_SECONDS
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VERTEX_SCRUB_ENV_ARGS
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.execution import ModelCallWatchdog
from multiverse.harnesses.common.ports import allocate_port_block
from multiverse.harnesses.common.ports import release_port_block
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.common.vllm_route import VLLM_HARNESS_KEY_ENV
from multiverse.harnesses.common.vllm_route import VllmHarnessRoute
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.common.workspace_ownership import set_cleanup_image_id
from multiverse.harnesses.hermes.trace import read_hermes_native_turns
from multiverse.model_registry.harness_options import merge_options
from multiverse.model_registry.harness_options import options_for
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import validate_model_thinking_effort
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model
from multiverse.utils.model_utils import make_hermes_agent_config
from multiverse.utils.model_utils import make_hermes_retry_config
from multiverse.utils.model_utils import make_openrouter_provider_routing

if TYPE_CHECKING:
  from multiverse.credentials.views import CredentialSnapshot

logger = logging.getLogger(__name__)

_BRIDGE_DISPOSITION_FIELDS = {
    "disposition",
    "error_kind",
    "http_status",
    "phase",
    "provider",
}


def _validate_bridge_failure_disposition(candidate: object) -> Optional[dict]:
  """Validate the bridge's fixed SDK-boundary failure envelope."""
  if not isinstance(candidate, dict) or set(candidate) != (
      _BRIDGE_DISPOSITION_FIELDS
  ):
    return None
  disposition = candidate.get("disposition")
  kind = candidate.get("error_kind")
  provider = candidate.get("provider")
  status = candidate.get("http_status")
  if (
      candidate.get("phase") != "model_call"
      or provider not in {"anthropic", "google", "openai"}
      or isinstance(status, bool)
      or not isinstance(status, int)
  ):
    return None
  allowed = (
      disposition == "transient_infra"
      and (
          (kind == "rate_limit" and status == 429)
          or (kind == "timeout" and status == 408)
          or (kind == "connection" and status == 503)
          or (kind == "upstream_5xx" and 500 <= status <= 599)
      )
  ) or (
      disposition == "setup_infra"
      and kind == "auth"
      and status in {400, 401, 403}
  )
  return dict(candidate) if allowed else None


# Built from `docker/hermes.Dockerfile` by `multiverse eval --harness hermes`.
# The image includes hermes-agent[mcp,acp] at revision 023149f6, the ACP bridge,
# and the compatibility patches under multiverse_hermes_patches/. ACP reserves
# stdout for JSON-RPC framing. The patches preserve provider tool-call
# semantics, enforce the model/tool policy, and apply the shared retry policy.
#
# Override with $HERMES_IMAGE for local experiments.
HERMES_IMAGE = os.environ.get("HERMES_IMAGE", "multiverse-hermes")
# Use the shared MCP tool-call timeout so active API calls have the same
# allowance across harnesses under host load. The turn stops at the first
# timeout; the turn watchdog remains the liveness authority.
DEFAULT_HERMES_MCP_TIMEOUT_MS = int(TOOL_CALL_TIMEOUT_SECONDS * 1000)

_DOCKER_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ATTESTED_HERMES_IMAGES: set[tuple[str, bool, str]] = set()
_HERMES_ATTESTATION_FUTURES: dict[tuple[str, bool, str], Future[str]] = {}
_HERMES_ATTESTATION_LOCK = threading.Lock()
_HERMES_IMAGE_INSPECT_TIMEOUT_SECONDS = 15
_HERMES_LOCKDOWN_PROBE_TIMEOUT_SECONDS = 60
_HERMES_REASONING_EFFORTS = {
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
    "passthrough",
    "disabled",
}


def normalize_hermes_reasoning_effort(
    value: object, model_info: ModelInfo | None = None
) -> str:
  """Normalize the Hermes run effort; refuse an unknown or unsupported one.

  ``passthrough`` and ``disabled`` are Hermes run modes. Every other value is
  checked by the registry's shared effort gate, so Hermes accepts exactly the
  efforts every other harness accepts for the selected model.
  """
  if (
      model_info is not None
      and model_info.provider != "unknown"
      and not model_info.supports_thinking
  ):
    if value is not None:
      requested = _require_hermes_mode_or_effort(value)
      if requested != "disabled":
        raise ValueError(
            f"{model_info.name!r}: Hermes effort {requested!r} cannot be"
            " honored by a non-thinking model; use 'disabled'"
        )
    # Omitting our injection still leaves Hermes Responses effort=medium.
    # An explicit disabled config also suppresses that upstream default.
    return "disabled"
  if model_info is None or model_info.provider == "unknown":
    # No registry facts (an external model): no default effort is injected;
    # Hermes keeps its own behavior unless the run selects an effort.
    return (
        "passthrough"
        if value is None
        else _require_hermes_mode_or_effort(value)
    )
  if value is None:
    if model_info.thinking_level is None:
      if model_info.thinking_contract == "manual_budget":
        # Thinking by thinking_budget_tokens: the run mode only enables
        # thinking; no effort reaches the request (reasoning_effort.py sends
        # the declared budget contract instead).
        return "high"
      raise ValueError(
          f"{model_info.name!r}: a thinking model must declare thinking_level;"
          " Hermes assumes no default effort"
      )
    return validate_model_thinking_effort(
        model_info, model_info.thinking_level, source="Hermes effort"
    )
  effort = _require_hermes_mode_or_effort(value)
  if effort in {"passthrough", "disabled"}:
    return effort
  # Idempotent: the launcher normalizes once and passes the result on. For a
  # manual-budget Claude this value only enables thinking; the runner
  # preflight refuses a run-level override that such a model would ignore.
  return validate_model_thinking_effort(
      model_info, effort, source="Hermes effort"
  )


def _require_hermes_mode_or_effort(value: object) -> str:
  effort = str(value).strip().lower()
  if effort not in _HERMES_REASONING_EFFORTS:
    raise ValueError(
        f"Hermes effort {value!r} is not an effort level or Hermes mode;"
        f" expected one of {sorted(_HERMES_REASONING_EFFORTS)}"
    )
  return effort


def declared_gemini_thinking_level(
    model_info: ModelInfo | None, effective_reasoning_effort: str
) -> str | None:
  """The Gemini thinkingLevel the registry declares for a Google model.

  Applies to every registered Google model that declares thinking, whatever
  its name. The level is the selected effort (the declared ``thinking_level``
  unless the run overrides it), mapped to the levels Gemini accepts.
  """
  if (
      model_info is None
      or model_info.provider != "google"
      or not model_info.supports_thinking
      or effective_reasoning_effort in {"passthrough", "disabled"}
  ):
    return None
  # normalize_hermes_reasoning_effort already refused any level outside the
  # model's ladder (Google's default ladder stops at high); never remap.
  return effective_reasoning_effort


_HERMES_LOCKDOWN_ATTESTATION = r"""
import importlib.util
import json
import os
from pathlib import Path

from agent import anthropic_adapter
from agent import agent_init
from agent import auxiliary_client
from agent import agent_runtime_helpers
from agent import context_compressor
from agent import conversation_loop
from agent.transports import chat_completions
import model_tools
import run_agent
from hermes_cli import plugins
from hermes_cli import curator as curator_cli
from agent import curator as agent_curator
from tools import skill_manager_tool
from multiverse_hermes_patches import openrouter_transport as openrouter_transport_patch

assert getattr(model_tools, "_multiverse_toolset_lockdown_installed", False)
assert getattr(run_agent, "_multiverse_toolset_lockdown_installed", False)
assert getattr(plugins, "_multiverse_toolset_lockdown_installed", False)
assert getattr(
    skill_manager_tool,
    "_multiverse_skill_identity_and_provenance_installed",
    False,
)
assert getattr(
    curator_cli, "_multiverse_curator_exit_status_installed", False
)
assert getattr(
    agent_curator, "_multiverse_structured_curator_review_installed", False
)
assert getattr(
    run_agent.AIAgent, "_multiverse_native_denial_persistence_installed", False
)
from acp_adapter import session as acp_session
assert getattr(
    acp_session.SessionManager._persist,
    "_multiverse_native_denial_persistence_installed",
    False,
)
assert getattr(
    conversation_loop.run_conversation,
    "_multiverse_terminal_outcome_installed",
    False,
)
for method_name in (
    "_interruptible_streaming_api_call",
    "_interruptible_api_call",
):
    captured_method = getattr(run_agent.AIAgent, method_name)
    assert getattr(
        captured_method,
        "_multiverse_provider_capture_installed",
        False,
    )
    assert getattr(
        getattr(captured_method, "__wrapped__", None),
        "_multiverse_model_call_deadline_installed",
        False,
    )
assert getattr(
    context_compressor.call_llm,
    "_multiverse_provider_capture_installed",
    False,
)
assert getattr(conversation_loop, "_multiverse_execution_trace_recording", False)
assert getattr(
    getattr(context_compressor.call_llm, "__wrapped__", None),
    "_multiverse_compression_call_deadline_installed",
    False,
)
assert getattr(
    anthropic_adapter, "_multiverse_lazy_provider_hook_installed", False
)
assert getattr(
    chat_completions,
    "_multiverse_openrouter_provider_routing_installed",
    False,
)
assert getattr(
    auxiliary_client, "_multiverse_openrouter_base_url_installed", False
)
assert getattr(
    agent_runtime_helpers,
    "_multiverse_openrouter_recovery_guard_installed",
    False,
)
assert getattr(
    chat_completions, "_multiverse_gemini_thinking_level_installed", False
)
from agent import chat_completion_helpers
assert getattr(
    chat_completion_helpers, "_multiverse_sampling_policy_installed", False
)
assert getattr(auxiliary_client, "_multiverse_sampling_policy_installed", False)
from multiverse_hermes_patches import terminal_outcome as terminal_outcome_patch
assert getattr(
    terminal_outcome_patch, "_multiverse_gemini_direct_thinking_installed", False
)
assert getattr(
    terminal_outcome_patch,
    "_multiverse_openrouter_direct_routing_installed",
    False,
)
route_probe = {
    "extra_body": {"provider": {"ignore": ["HermesExisting"]}}
}
openrouter_transport_patch._merge_trusted_openrouter_routing(
    route_probe,
    '{"ignore":["DekaLLM"],"quantizations":["bf16","fp16"]}',
)
assert route_probe["extra_body"]["provider"] == {
    "ignore": ["HermesExisting", "DekaLLM"],
    "quantizations": ["bf16", "fp16"],
}
reasoning_mode = os.environ.get("MULTIVERSE_REASONING_EFFORT", "high")
assert getattr(
    agent_init, "_multiverse_reasoning_effort_mode", None
) == reasoning_mode
if reasoning_mode in {"passthrough", "disabled"}:
  assert not getattr(
      chat_completions, "_multiverse_effort_override_installed", False
  )
  assert not getattr(run_agent, "_multiverse_openrouter_gate_installed", False)
  assert not getattr(
      anthropic_adapter, "_multiverse_adaptive_guard_installed", False
  )
else:
  assert getattr(
      chat_completions, "_multiverse_effort_override_installed", False
  )
  assert getattr(run_agent, "_multiverse_openrouter_gate_installed", False)
  assert getattr(
      anthropic_adapter, "_multiverse_adaptive_guard_installed", False
  )
assert run_agent.get_tool_definitions is model_tools.get_tool_definitions
bridge_spec = importlib.util.spec_from_file_location(
    "multiverse_hermes_bridge_attestation", "/usr/local/bin/hermes_bridge.py"
)
bridge = importlib.util.module_from_spec(bridge_spec)
bridge_spec.loader.exec_module(bridge)
assert bridge._TURN_LOG_TRACE_VERSION == 2
assert bridge._TERMINAL_RECORD_VERSION == 3
assert bridge._MODEL_CALL_RECORD_VERSION == 1
assert bridge._configured_openrouter_route_diagnostics() == {}
expected = (
    ["skill_manage", "skill_view", "skills_list"]
    if __import__("os").environ.get("HERMES_SELF_IMPROVING") == "1"
    else []
)
def typed_denial(name):
  return (
      f"MULTIVERSE_NATIVE_TOOL_DENIED_V1:{name}: Tool '{name}' is disabled"
      " in this MCP-only evaluation."
  )

class CaptureSessionDB:
  def __init__(self):
    self.rows = []

  def append_message(self, **kwargs):
    self.rows.append(kwargs)

for schema_source in (
    model_tools.get_tool_definitions,
    run_agent.get_tool_definitions,
):
  survivors = sorted(
      item["function"]["name"]
      for item in schema_source(
          enabled_toolsets=["hermes-acp"], quiet_mode=True
      )
  )
  assert survivors == expected, (survivors, expected)

# Exercise the constructor that owns the final provider-facing tools, not just
# the helper it currently calls. The temporary profile also proves this image
# honors the benchmark's prompt setting that suppresses GPT/Gemini guidance
# for local tools which are absent from the MCP-only surface.
profile = Path("/tmp/hermes")
profile.mkdir(parents=True, exist_ok=True)
(profile / "config.yaml").write_text(
    "agent:\n  tool_use_enforcement: false\n",
    encoding="utf-8",
)

# Prove the pinned skill patch behavior, not just its marker. These operations
# use only the probe's private tmpfs-backed HERMES_HOME and are cleaned before
# the scored container starts.
def skill_document(name, body="attestation instructions"):
  return (
      "---\n"
      f"name: {name}\n"
      "description: MultiVerse image attestation skill.\n"
      "---\n\n"
      f"{body}\n"
  )

def manage_skill(**kwargs):
  payload = json.loads(skill_manager_tool.skill_manage(**kwargs))
  assert isinstance(payload, dict)
  return payload

from tools import skill_usage

def is_curator_managed(name):
  record = skill_usage.load_usage().get(name)
  return isinstance(record, dict) and (
      record.get("created_by") == "agent"
      or record.get("agent_created") is True
  )

def assert_curator_managed(name, patch_count):
  assert is_curator_managed(name), skill_usage.load_usage().get(name)
  found = skill_manager_tool._find_skill(name)
  assert found is not None
  assert (
      skill_usage._read_skill_name(
          found["path"] / "SKILL.md", fallback=found["path"].name
      )
      == name
  )
  assert name in skill_usage.list_agent_created_skill_names()
  assert (
      skill_usage.load_usage()[name].get("patch_count") == patch_count
  ), skill_usage.load_usage()[name]

original_si = os.environ.get("HERMES_SELF_IMPROVING")
manual_name = "multiverse-attestation-manual-skill"
agent_name = "multiverse-attestation-agent-skill"
failed_name = "multiverse-attestation-failed-provenance"
inline_comment_name = "multiverse-attestation-inline-comment"
si_mismatched_name = "multiverse-attestation-si-mismatched"
si_comment_name = "multiverse-attestation-si-comment"
try:
  os.environ["HERMES_SELF_IMPROVING"] = "0"
  created = manage_skill(
      action="create", name=manual_name, content=skill_document(manual_name)
  )
  assert created.get("success") is True, created
  assert not is_curator_managed(manual_name)
  assert manual_name not in skill_usage.list_agent_created_skill_names()

  edited = manage_skill(
      action="edit",
      name=manual_name,
      content=skill_document(manual_name, "edited instructions"),
  )
  assert edited.get("success") is True, edited
  written = manage_skill(
      action="write_file",
      name=manual_name,
      file_path="references/probe.txt",
      file_content="before",
  )
  assert written.get("success") is True, written
  support_patch = manage_skill(
      action="patch",
      name=manual_name,
      file_path="references/probe.txt",
      old_string="before",
      new_string="after",
  )
  assert support_patch.get("success") is True, support_patch
  assert not is_curator_managed(manual_name)
  assert manual_name not in skill_usage.list_agent_created_skill_names()

  mismatched_edit = manage_skill(
      action="edit",
      name=manual_name,
      content=skill_document("different-name"),
  )
  assert mismatched_edit.get("success") is True, mismatched_edit
  mismatched_patch = manage_skill(
      action="patch",
      name=manual_name,
      old_string="name: different-name",
      new_string="name: different-name # valid YAML comment",
  )
  assert mismatched_patch.get("success") is True, mismatched_patch
  assert not is_curator_managed(manual_name)
  assert manual_name not in skill_usage.list_agent_created_skill_names()

  inline_comment = manage_skill(
      action="create",
      name=inline_comment_name,
      content=skill_document(inline_comment_name).replace(
          f"name: {inline_comment_name}",
          f"name: {inline_comment_name} # parser drift",
      ),
  )
  assert inline_comment.get("success") is True, inline_comment
  assert not is_curator_managed(inline_comment_name)

  os.environ["HERMES_SELF_IMPROVING"] = "1"
  # Enabling SI does not transfer preseeded/manual skills to the curator.
  manual_si_edit = manage_skill(
      action="edit",
      name=manual_name,
      content=skill_document("another-manual-name", "SI manual edit"),
  )
  assert manual_si_edit.get("success") is True, manual_si_edit
  assert not is_curator_managed(manual_name)
  assert manual_name not in skill_usage.list_agent_created_skill_names()

  created = manage_skill(
      action="create", name=agent_name, content=skill_document(agent_name)
  )
  assert created.get("success") is True, created
  assert_curator_managed(agent_name, 0)
  si_mismatched = manage_skill(
      action="create",
      name=si_mismatched_name,
      content=skill_document("different-si-name"),
  )
  assert si_mismatched.get("success") is False, si_mismatched
  assert skill_manager_tool._find_skill(si_mismatched_name) is None
  si_comment = manage_skill(
      action="create",
      name=si_comment_name,
      content=skill_document(si_comment_name).replace(
          f"name: {si_comment_name}",
          f"name: {si_comment_name} # valid YAML, raw-parser drift",
      ),
  )
  assert si_comment.get("success") is False, si_comment
  assert skill_manager_tool._find_skill(si_comment_name) is None
  edited = manage_skill(
      action="edit",
      name=agent_name,
      content=skill_document(agent_name, "agent-edited instructions"),
  )
  assert edited.get("success") is True, edited
  assert_curator_managed(agent_name, 1)
  written = manage_skill(
      action="write_file",
      name=agent_name,
      file_path="references/probe.txt",
      file_content="before",
  )
  assert written.get("success") is True, written
  assert_curator_managed(agent_name, 2)
  support_patch = manage_skill(
      action="patch",
      name=agent_name,
      file_path="references/probe.txt",
      old_string="before",
      new_string="after",
  )
  assert support_patch.get("success") is True, support_patch
  assert_curator_managed(agent_name, 3)
  removed = manage_skill(
      action="remove_file",
      name=agent_name,
      file_path="references/probe.txt",
  )
  assert removed.get("success") is True, removed
  assert_curator_managed(agent_name, 4)
  rejected_comment = manage_skill(
      action="patch",
      name=agent_name,
      old_string=f"name: {agent_name}",
      new_string=f"name: {agent_name} # valid YAML, invisible to raw parser",
  )
  assert rejected_comment.get("success") is False, rejected_comment
  assert_curator_managed(agent_name, 4)

  deleted = manage_skill(action="delete", name=manual_name)
  assert deleted.get("success") is True, deleted
  assert manual_name not in skill_usage.load_usage()
  deleted = manage_skill(action="delete", name=inline_comment_name)
  assert deleted.get("success") is True, deleted
  deleted = manage_skill(action="delete", name=agent_name)
  assert deleted.get("success") is True, deleted
  assert agent_name not in skill_usage.load_usage()
  assert agent_name not in skill_usage.list_agent_created_skill_names()

  original_save_usage = skill_usage.save_usage
  skill_usage.save_usage = lambda _data: None
  try:
    failed = manage_skill(
        action="create", name=failed_name, content=skill_document(failed_name)
    )
  finally:
    skill_usage.save_usage = original_save_usage
  assert failed.get("success") is False, failed
  assert skill_manager_tool._find_skill(failed_name) is None
  assert failed_name not in skill_usage.list_agent_created_skill_names()
finally:
  for probe_name in (
      manual_name,
      agent_name,
      failed_name,
      inline_comment_name,
      si_mismatched_name,
      si_comment_name,
  ):
    found = skill_manager_tool._find_skill(probe_name)
    if found:
      import shutil
      shutil.rmtree(found["path"], ignore_errors=True)
    skill_usage.forget(probe_name)
  if original_si is None:
    os.environ.pop("HERMES_SELF_IMPROVING", None)
  else:
    os.environ["HERMES_SELF_IMPROVING"] = original_si

for model in (
    "gemini-multiverse-attestation",
    "gpt-multiverse-attestation",
    "claude-sonnet-multiverse-attestation",
    "kimi-k3-multiverse-attestation",
):
  agent = run_agent.AIAgent(
      base_url="http://127.0.0.1:9/v1",
      api_key="attestation-only",
      model=model,
      enabled_toolsets=["hermes-acp"],
      quiet_mode=True,
      skip_context_files=True,
      skip_memory=True,
  )
  actual_names = sorted(
      item["function"]["name"] for item in (agent.tools or [])
  )
  assert actual_names == expected, (actual_names, expected)
  assert sorted(agent.valid_tool_names) == expected
  assert agent._tool_use_enforcement is False
  # Pinned Hermes rejects an unadvertised tool name before the policy hook.
  # Prove the exact upstream error is converted to typed audit evidence at
  # the state.db boundary, while the in-memory message stays untouched.
  capture = CaptureSessionDB()
  agent._session_db = capture
  agent._session_db_created = True
  agent._last_flushed_db_idx = 0
  unknown_name = "future_shell"
  available = ", ".join(sorted(agent.valid_tool_names))
  raw_content = (
      f"Tool '{unknown_name}' does not exist. Available tools: {available}"
  )
  raw_message = {
      "role": "tool",
      "name": unknown_name,
      "tool_call_id": "attestation-invalid-name",
      "content": raw_content,
  }
  agent._flush_messages_to_session_db([raw_message])
  assert raw_message["content"] == raw_content
  assert len(capture.rows) == 1
  assert capture.rows[0]["content"] == json.dumps(
      {"error": typed_denial(unknown_name)}
  )
  agent._session_db = None
  probe_tool = {
      "type": "function",
      "function": {
          "name": "mcp_multiverse_attestation_probe",
          "description": "attestation-only MCP tool",
          "parameters": {"type": "object", "properties": {}},
      },
  }
  agent.tools.append(probe_tool)
  agent.valid_tool_names.add("mcp_multiverse_attestation_probe")
  agent._invalidate_system_prompt()
  prompt = agent._build_system_prompt()
  assert "# Google model operational directives" not in prompt
  assert "# Execution discipline" not in prompt

# ACP evaluations persist the root transcript through
# SessionManager._persist -> db.replace_messages, never through
# AIAgent._flush_messages_to_session_db. Functionally prove that boundary
# types the exact upstream invalid-name correction too: the stored row must
# carry the canonical denial while the live in-memory history stays plain,
# and near-miss text must pass through untouched.
import threading


class CaptureAcpDB:
  def __init__(self):
    self.replaced = None
    self._lock = threading.Lock()
    self._conn = type(
        "Conn",
        (),
        {"execute": lambda *a, **k: None, "commit": lambda *a, **k: None},
    )()

  def get_session(self, session_id):
    return {"id": session_id}

  def replace_messages(self, session_id, messages):
    self.replaced = (session_id, messages)


acp_available = ", ".join(sorted(agent.valid_tool_names))
acp_raw = (
    f"Tool 'future_shell' does not exist. Available tools: {acp_available}"
)
acp_history = [
    {"role": "assistant", "content": "attestation"},
    {
        "role": "tool",
        "name": "future_shell",
        "tool_call_id": "acp-invalid-name",
        "content": acp_raw,
    },
    {
        "role": "tool",
        "name": "future_shell",
        "tool_call_id": "acp-near-miss",
        "content": acp_raw + ", terminal",
    },
]
acp_state = acp_session.SessionState(
    session_id="attestation-acp",
    agent=agent,
    history=acp_history,
)
acp_db = CaptureAcpDB()


class AcpManagerProbe:
  def _get_db(self):
    return acp_db


acp_session.SessionManager._persist(AcpManagerProbe(), acp_state)
assert acp_state.history is acp_history
assert acp_history[1]["content"] == acp_raw
assert acp_db.replaced is not None
acp_sid, acp_stored = acp_db.replaced
assert acp_sid == "attestation-acp"
assert acp_stored[1]["content"] == json.dumps(
    {"error": typed_denial("future_shell")}
)
assert acp_stored[0] is acp_history[0]
assert acp_stored[2] is acp_history[2]

actual_from_agent = sorted(
    item["function"]["name"]
    for item in run_agent.get_tool_definitions(
        enabled_toolsets=["hermes-acp"], quiet_mode=True
    )
)
assert actual_from_agent == expected, (actual_from_agent, expected)
all_builtins = {
    "delegate_task", "terminal", "execute_code", "process", "read_file",
    "write_file", "patch", "search_files", "memory", "session_search",
    "skill_manage", "skill_view", "skills_list", "todo",
}
def denial(name):
  return typed_denial(name)
for name in sorted(all_builtins - set(expected)):
  assert plugins.get_pre_tool_call_block_message(
      name, {}, task_id=""
  ) == denial(name)
assert plugins.get_pre_tool_call_block_message(
    "future_shell", {}, task_id=""
) == denial("future_shell")
for name in expected:
  assert plugins.get_pre_tool_call_block_message(name, {}, task_id="") is None
"""


def _hermes_lockdown_attestation_error(
    detail: str,
) -> EvaluationDispositionError:
  return EvaluationDispositionError(
      "Hermes image failed MCP-only enforcement attestation: " + detail,
      disposition="security_failure",
      error_kind="hermes_lockdown_attestation_failed",
      phase="harness_boundary",
  )


def _hermes_attestation_setup_error(detail: str) -> SetupInfrastructureError:
  return SetupInfrastructureError(
      error_kind="hermes_image_unavailable",
      phase="harness_setup",
      detail=detail,
  )


def _hermes_attestation_runtime_error(
    *, error_kind: str, detail: str
) -> TransientInfrastructureError:
  return TransientInfrastructureError(
      error_kind=error_kind,
      phase="harness_setup",
      detail=detail,
  )


def attest_hermes_image_lockdown(
    *,
    image_ref: str = HERMES_IMAGE,
    self_improving: bool = False,
    reasoning_effort: object = None,
    model_info: ModelInfo | None = None,
) -> str:
  """Fail closed unless the exact Hermes image enforces its tool contract.

  The tag is first resolved to an immutable image ID. The probe then runs that
  ID without network, credentials, writable root filesystem, or capabilities.
  Its returned ID is also the image used for the scored container, preventing
  a tag change between attestation and launch.
  """
  try:
    inspected = subprocess.run(
        ["docker", "image", "inspect", "--format", "{{.Id}}", image_ref],
        check=False,
        capture_output=True,
        text=True,
        timeout=_HERMES_IMAGE_INSPECT_TIMEOUT_SECONDS,
    )
  except (OSError, subprocess.TimeoutExpired) as error:
    raise _hermes_attestation_runtime_error(
        error_kind="hermes_image_inspect_unavailable",
        detail=(
            f"could not resolve {image_ref!r} to an immutable image ID: {error}"
        ),
    ) from error
  image_id = inspected.stdout.strip()
  if inspected.returncode != 0 or not _DOCKER_IMAGE_ID_RE.fullmatch(image_id):
    detail = (inspected.stderr or inspected.stdout).strip()[-2000:]
    raise _hermes_attestation_setup_error(
        f"image {image_ref!r} could not be resolved to an immutable image"
        f" ID: {detail or 'no diagnostic'}"
    )

  selected = (
      os.environ.get("MULTIVERSE_REASONING_EFFORT")
      if reasoning_effort is None
      else reasoning_effort
  )
  effective_reasoning_effort = (
      # The run-level image probe has no model: it attests the image with the
      # effort override installed (a probe mode, never a request effort).
      "high"
      if selected is None and model_info is None
      else normalize_hermes_reasoning_effort(selected, model_info)
  )
  cache_key = (image_id, self_improving, effective_reasoning_effort)
  with _HERMES_ATTESTATION_LOCK:
    if cache_key in _ATTESTED_HERMES_IMAGES:
      return image_id
    attestation = _HERMES_ATTESTATION_FUTURES.get(cache_key)
    owns_attestation = attestation is None
    if owns_attestation:
      attestation = Future()
      _HERMES_ATTESTATION_FUTURES[cache_key] = attestation

  if not owns_attestation:
    return attestation.result()

  from multiverse.model_registry.harness_artifacts import build_hermes_policy

  # The generic image requires a runtime policy even for its offline probe.
  # Use the same registry builder as scored launches, without credentials.
  hermes_policy = json.dumps(build_hermes_policy(), separators=(",", ":"))
  try:
    probe = subprocess.run(
        [
            "docker",
            "run",
            "--rm",
            "--network",
            "none",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,noexec,nosuid,nodev,size=16m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges",
            "-e",
            f"HERMES_SELF_IMPROVING={1 if self_improving else 0}",
            "-e",
            "HERMES_HOME=/tmp/hermes",
            "-e",
            f"MULTIVERSE_REASONING_EFFORT={effective_reasoning_effort}",
            "-e",
            f"MULTIVERSE_HERMES_MODEL_POLICY={hermes_policy}",
            "--entrypoint",
            "python",
            image_id,
            "-c",
            _HERMES_LOCKDOWN_ATTESTATION,
        ],
        check=False,
        capture_output=True,
        text=True,
        timeout=_HERMES_LOCKDOWN_PROBE_TIMEOUT_SECONDS,
    )
  except (OSError, subprocess.TimeoutExpired) as error:
    failure = _hermes_attestation_runtime_error(
        error_kind="hermes_lockdown_probe_unavailable",
        detail=f"functional probe did not complete: {error}",
    )
    attestation.set_exception(failure)
    raise failure from error
  if probe.returncode == 125:
    detail = (probe.stderr or probe.stdout).strip()[-2000:]
    failure = _hermes_attestation_runtime_error(
        error_kind="hermes_lockdown_probe_runtime",
        detail=detail or "Docker could not start the functional probe",
    )
    attestation.set_exception(failure)
    raise failure
  if probe.returncode != 0:
    detail = (probe.stderr or probe.stdout).strip()[-2000:]
    failure = _hermes_lockdown_attestation_error(
        detail or "functional probe returned no diagnostic"
    )
    attestation.set_exception(failure)
    raise failure
  with _HERMES_ATTESTATION_LOCK:
    _ATTESTED_HERMES_IMAGES.add(cache_key)
  attestation.set_result(image_id)
  return image_id


def _provider_from_model(model: str) -> str:
  """`provider/model-id` → Hermes provider id. Falls back to `google` for
  bare names so the provider block always covers the active model.

  models.json uses `openai/...` for direct-OpenAI models, but Hermes'
  provider registry (hermes_cli/providers.py) has NO plain `openai` entry —
  its direct-OpenAI provider is `openai-api` (api.openai.com/v1, honors
  $OPENAI_BASE_URL). An unknown `provider: openai` in config.yaml sends
  Hermes into its auxiliary auto-detect chain, which first tries OpenRouter
  (whose key env list includes OPENAI_API_KEY → payment/credit error) and
  ends up building the MAIN client against the Gemini endpoint with the
  OpenAI model name → every call 404s.
  """
  if "/" in model:
    provider = model.split("/", 1)[0]
    return "openai-api" if provider == "openai" else provider
  return "google"


def _openrouter_routing_json(model: str, *, model_info=None) -> str:
  """Compact-JSON OpenRouter provider routing for `model`, or "".

  Injected into the container as MULTIVERSE_OPENROUTER_PROVIDER_ROUTING; the
  multiverse_hermes_patches build_kwargs wrapper merges it into
  extra_body.provider (hermes' own config only knows only/ignore/order,
  not quantization pins).

  ``make_openrouter_provider_routing`` intentionally accepts bare OpenRouter
  model ids, but it also applies the global broken-host exclusion to every
  input.  The Hermes launch boundary has stronger information: its model ref
  includes the selected provider.  Check that provider here so a direct
  Google/OpenAI/Anthropic run never receives OpenRouter-only request fields.
  """
  if _provider_from_model(model) != "openrouter":
    return ""
  routing = make_openrouter_provider_routing(model, model_info=model_info)
  return json.dumps(routing, separators=(",", ":")) if routing else ""


def _hermes_model_name(model: str) -> str:
  """Strip the provider prefix for Hermes' `model` config key.

  Hermes 0.14.x routes by bare model name (e.g. `gemini-3.1-pro-preview`)
  and treats `google/...` as a literal model id (which Gemini's v1beta
  endpoint rejects with HTTP 404). Empirically verified: same model with
  no prefix works; with prefix returns
    "models/google/gemini-... not found".
  """
  if "/" in model:
    return model.split("/", 1)[1]
  return model


# SOUL.md is Hermes' primary identity, loaded into the persistent ACP session's
# system prompt (the agent runs with skip_context_files=False). Hermes' default
# SOUL.md advertises
# "writing and editing code … executing actions via your tools", which nudges
# the model to reach for `bash`/code-execution. But this harness runs MCP-only
# (tools.enabled=["mcp"], no terminal toolset), so a `bash` call is an UNKNOWN
# tool → invalid → fatal after 3 retries → empty response → gated `malformed`.
#
# Describe the admitted tools positively instead of listing unavailable
# capabilities, which can be misread as a blanket refusal to use tools.
_HERMES_SOUL_MD = (
    "You are an autonomous agent that completes user tasks by calling the"
    " application tools provided in your tool list. The tools listed are your"
    " full capability surface — they include everything you need for the"
    " task (search, read, write, send messages, modify state, etc.) across"
    " the user's connected applications.\n\n"
    "Use the listed tools to gather information and take actions. Do not"
    " invent tool names that are not in your tool list; only call tools that"
    " appear in your provided list. Do not refuse a task on the grounds of"
    " missing capability without first attempting to satisfy it with the"
    " tools you have.\n\n"
    "When the task is complete, give the user a direct final answer.\n"
)

# Tools required for the agent to operate on the multiverse surface. We
# enable only `mcp` (the multiverse MCP server) — everything else is a
# learning / mutation surface that must stay off in the vanilla baseline so
# Hermes is apples-to-apples with the other three harnesses.
_VANILLA_TOOLS = ["mcp"]

# Self-improving adds `skill_manage` (the agent-side mutator: create / patch /
# edit / delete skills) and `skills` (read access: skills_list / skill_view).
# We deliberately DO NOT add `memory` — that's a separate axis (writes to
# MEMORY.md / USER.md) and it's not what this experiment measures.
_SELF_IMPROVING_TOOLS = _VANILLA_TOOLS + ["skill_manage", "skills"]


# Experimental nudge — prepended to every prompt in self-improving mode.
# Gemini 3.1-pro-preview on the multiverse MCP did not proactively call
# `skill_manage` without it (saved zero skills). It names the concrete skill
# tools and how to use them, and warns against overfitting a single task's
# instructions into a "global" skill (~240 tokens).
#
# VANILLA MUST NEVER see this — it would invalidate the apples-to-apples
# comparison vs opencode/openclaw/openhands.
SELF_IMPROVING_NUDGE = (
    "[SELF-IMPROVEMENT MODE]\n"
    "You can reuse procedural knowledge across tasks via two skill toolsets:\n"
    "  - `skills_list()` shows saved skills with name + description."
    " Call this FIRST. If a saved skill matches the task,"
    " call `skill_view(name)` to load its procedure and follow it.\n"
    '  - `skill_manage(action="create", name, content)` saves a new skill.'
    " AFTER you complete the task, if it used a non-trivial pattern"
    " (multi-module flow, search/filter/paginate idiom, or a pitfall you"
    " had to work around) save the procedure so future tasks can reuse it."
    " Skill content should be a short markdown SKILL.md: When to Use,"
    " Procedure (numbered steps with the tool calls), Pitfalls.\n"
    "CRITICAL — keep skills GENERAL, not task-specific. A task's output"
    " formats, required headings, field values, or one-off demands are"
    " specific to that task and won't transfer — do NOT hard-code them as"
    " global rules. Capture only transferable knowledge: multi-app workflows,"
    " search/recovery idioms, general failure patterns. The reusable lesson"
    " from unusual instructions is 'read each task's own instructions"
    " carefully' — never the literal rule.\n"
    "Save skills sparingly — only when the same pattern would help on a"
    " similar future task."
)


def build_soul_md(self_improving: bool) -> str:
  """Hermes' SOUL.md (system-prompt identity) for this run.

  Vanilla → the base identity only. Self-improving → the base identity with
  SELF_IMPROVING_NUDGE appended, so the skill-reuse directive lives in the
  standing system prompt rather than being re-prepended to every user turn.
  Each `hermes acp` session reloads SOUL.md, so the nudge still reaches every
  turn — but as system context (cacheable, role-appropriate) instead of inside
  the user's task message.

  Benchmark instructions use agent.environment_hint instead: Hermes scans
  and truncates SOUL.md, which could silently remove benchmark context.
  """
  soul = _HERMES_SOUL_MD
  if self_improving:
    soul = f"{soul}\n{SELF_IMPROVING_NUDGE}\n"
  return soul


def run_persistent_curator_pass(
    *,
    model: str,
    model_info: ModelInfo | None = None,
    persistent_skills_dir: str,
    container_name: str | None = None,
    port: int | None = None,
    mcp_url: str = "http://localhost:0/sse",
    env_file: str = ".env",
    reasoning_effort: object = None,
    curator_timeout_s: int = 600,
    ready_attempts: int = 20,
    ready_delay_s: float = 1.0,
) -> dict:
  """End-of-eval curator: spin up a one-shot Hermes container against the
  persistent skills dir, call `/curator`, tear down.

  Used by the per-eval cadence — by the time the eval finishes, the
  per-sample containers are gone but the skills accumulated in
  `persistent_skills_dir` are still on disk. This function gives them one
  consolidation pass before the next eval begins.

  `mcp_url` defaults to a no-op SSE endpoint because the curator pass
  doesn't actually call MCP tools — it only reads / patches skill files.
  Returns the bridge-attested provider-usage delta for this curator pass.
  """
  # Vertex AI routing is not supported: reject it before creating the durable
  # curator workspace.
  require_vertex_disabled_in_env_file(env_file)
  validate_vertex_disabled_for_model(model)
  model_info = model_info or get_model_configuration(model)
  effective_reasoning_effort = normalize_hermes_reasoning_effort(
      os.environ.get("MULTIVERSE_REASONING_EFFORT")
      if reasoning_effort is None
      else reasoning_effort,
      model_info,
  )
  os.makedirs(persistent_skills_dir, exist_ok=True)
  profile_dir = create_managed_workspace("hermes_curator_profile")
  effective_container_name = container_name or (
      f"hermes-curator-p{os.getpid()}-{uuid.uuid4().hex[:12]}"
  )
  effective_port = port
  allocated_port_block = None
  container_started = False
  container_removed = False
  image_id = ""
  curator_error: BaseException | None = None
  curator_usage: dict | None = None
  cleanup_errors: list[BaseException] = []
  try:
    try:
      if effective_port is None:
        allocated_port_block = allocate_port_block(27000)
        effective_port = allocated_port_block
      image_id = attest_hermes_image_lockdown(
          image_ref=HERMES_IMAGE,
          self_improving=True,
          reasoning_effort=effective_reasoning_effort,
      )
      set_cleanup_image_id(profile_dir, image_id=image_id)
      setup_hermes_container(
          container_name=effective_container_name,
          profile_dir=profile_dir,
          mcp_url=mcp_url,
          model=model,
          model_info=model_info,
          port=effective_port,
          env_file=env_file,
          self_improving=True,
          persistent_skills_dir=persistent_skills_dir,
          log_progress=False,
          image_ref=image_id,
          reasoning_effort=effective_reasoning_effort,
      )
      # Do not issue `docker rm` unless setup returned successfully and
      # thereby established ownership of this exact container name.
      container_started = True

      # Brief readiness wait — bridge takes a moment to bind the port.
      for _ in range(ready_attempts):
        try:
          if (
              requests.get(
                  f"http://localhost:{effective_port}/healthz", timeout=2
              ).status_code
              == 200
          ):
            break
        except requests.RequestException:
          pass
        time.sleep(ready_delay_s)
      curator_usage = trigger_curator(
          harness_url=f"http://localhost:{effective_port}",
          timeout_s=curator_timeout_s,
      )
    except BaseException as error:  # cleanup must also run on interruption
      curator_error = error
  finally:
    if container_started:
      try:
        removed = subprocess.run(
            ["docker", "rm", "-f", effective_container_name],
            check=False,
            capture_output=True,
            text=True,
            timeout=120,
        )
        if removed.returncode != 0:
          detail = (removed.stderr or removed.stdout or "no diagnostic").strip()
          cleanup_errors.append(
              RuntimeError(
                  "Hermes final curator container cleanup failed with exit"
                  f" {removed.returncode}: {detail[-1000:]}"
              )
          )
        else:
          container_removed = True
      except (OSError, subprocess.TimeoutExpired) as error:
        cleanup_errors.append(
            RuntimeError(
                "Hermes final curator container cleanup did not complete:"
                f" {error}"
            )
        )
    if not container_started or container_removed:
      try:
        if not remove_managed_workspace(
            profile_dir, expected_kind="hermes_curator_profile"
        ):
          shutil.rmtree(profile_dir)
      except OSError as first_error:
        # A successful Hermes container runs as root and may leave 0700
        # subdirectories. Reuse its immutable image under the same bounded,
        # networkless ownership normalizer as ordinary Hermes teardown, then
        # retry removal. This fallback is never attempted while container
        # removal is unconfirmed.
        if container_removed and image_id:
          try:
            from multiverse.harnesses.common.lifecycle import _normalize_hermes_profile_ownership

            _normalize_hermes_profile_ownership(profile_dir, image_id=image_id)
            if not remove_managed_workspace(
                profile_dir, expected_kind="hermes_curator_profile"
            ):
              shutil.rmtree(profile_dir)
          except Exception as error:  # noqa: BLE001
            logger.warning(
                "Hermes final curator temporary-profile cleanup remained"
                " incomplete after ownership normalization (%s); this is a"
                " host hygiene warning and does not attest curator failure",
                type(error).__name__,
            )
        else:
          logger.warning(
              "Hermes final curator temporary-profile cleanup was incomplete"
              " (%s); this is a host hygiene warning and does not attest"
              " curator failure",
              type(first_error).__name__,
          )
    else:
      # Retention is intentional while ownership of a possibly-live mount is
      # uncertain. The independently-recorded container removal error is the
      # fatal finalization blocker; do not manufacture a second one here.
      logger.warning(
          "Hermes final curator temporary profile retained because container"
          " removal was not confirmed"
      )
    if allocated_port_block is not None:
      try:
        release_port_block(allocated_port_block)
      except Exception as error:  # noqa: BLE001
        cleanup_errors.append(
            RuntimeError(f"Hermes final curator port release failed: {error}")
        )

  if curator_error is not None:
    if cleanup_errors:
      cleanup_detail = "; ".join(
          f"{type(error).__name__}: {error}" for error in cleanup_errors
      )
      combined_cleanup_error = RuntimeError(
          "Hermes final curator failed and cleanup also failed;"
          f" curator={type(curator_error).__name__}: {curator_error};"
          f" cleanup={cleanup_detail}"
      )
      observed_usage = curator_usage or getattr(
          curator_error, "curator_usage", None
      )
      if isinstance(observed_usage, dict):
        combined_cleanup_error.curator_usage = observed_usage
      if isinstance(curator_error, Exception):
        raise combined_cleanup_error from curator_error
      # KeyboardInterrupt/SystemExit are deliberately re-raised so the runner
      # retains the operator's termination semantics. Attach the independently
      # observed cleanup uncertainty for its bounded/redacted interruption
      # gate instead of silently claiming the curator resources were removed.
      curator_error.shutdown_cleanup_failure = (
          "hermes_final_curator_cleanup",
          combined_cleanup_error,
      )
    raise curator_error
  if cleanup_errors:
    cleanup_error = RuntimeError(
        "Hermes final curator cleanup failed: "
        + "; ".join(
            f"{type(error).__name__}: {error}" for error in cleanup_errors
        )
    )
    if isinstance(curator_usage, dict):
      cleanup_error.curator_usage = curator_usage
    raise cleanup_error
  if curator_usage is None:
    missing_usage = RuntimeError(
        "Hermes final curator usage evidence is missing"
    )
    missing_usage.curator_usage = _unavailable_curator_usage(
        "curator_success_usage_unavailable"
    )
    raise missing_usage
  return curator_usage


_CURATOR_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "uncached_input_tokens",
    "api_call_count",
    "tool_call_count",
    "message_count",
    "total_tokens",
    "model_calls",
)


class CuratorExecutionError(RuntimeError):
  """Curator failure that retains separately observed provider usage."""

  def __init__(self, message: str, usage: dict):
    super().__init__(message)
    self.curator_usage = usage


def _unavailable_curator_usage(reason: str) -> dict:
  return {
      "schema_version": 1,
      "status": "unavailable",
      "source": "hermes_state_db_profile_delta",
      "reason": reason,
  }


def _validate_curator_usage(value: object) -> dict:
  if not isinstance(value, dict):
    raise RuntimeError("Hermes curator success omitted usage evidence")
  if value.get("schema_version") != 1:
    raise RuntimeError("Hermes curator returned an unknown usage schema")
  if value.get("source") != "hermes_state_db_profile_delta":
    raise RuntimeError("Hermes curator returned an invalid usage source")
  status = value.get("status")
  if status == "unavailable":
    reason = value.get("reason")
    if not isinstance(reason, str) or not reason or len(reason) > 200:
      raise RuntimeError(
          "Hermes curator returned invalid unavailable-usage evidence"
      )
    return {
        "schema_version": 1,
        "status": "unavailable",
        "source": "hermes_state_db_profile_delta",
        "reason": reason,
    }
  if status != "reported":
    raise RuntimeError("Hermes curator returned an invalid usage status")
  normalized = {
      "schema_version": 1,
      "status": "reported",
      "source": "hermes_state_db_profile_delta",
  }
  for field in _CURATOR_USAGE_FIELDS:
    number = value.get(field)
    if isinstance(number, bool) or not isinstance(number, int) or number < 0:
      raise RuntimeError(
          f"Hermes curator returned invalid usage field: {field}"
      )
    normalized[field] = number
  if normalized["model_calls"] != normalized["api_call_count"]:
    raise RuntimeError("Hermes curator returned inconsistent model-call usage")
  if normalized["total_tokens"] != (
      normalized["input_tokens"] + normalized["output_tokens"]
  ):
    raise RuntimeError("Hermes curator returned inconsistent token usage")
  return normalized


def _usage_from_curator_response(resp, fallback_reason: str) -> dict:
  try:
    payload = resp.json()
  except ValueError:
    return _unavailable_curator_usage(fallback_reason)
  if not isinstance(payload, dict):
    return _unavailable_curator_usage(fallback_reason)
  try:
    return _validate_curator_usage(payload.get("usage"))
  except RuntimeError:
    return _unavailable_curator_usage(fallback_reason)


def trigger_curator(
    *,
    harness_url: str,
    timeout_s: int = 600,
) -> dict:
  """Tell the bridge to run `hermes curator run` against its profile.

  Raises RuntimeError on:
    - HTTP timeout (`requests.post` itself or bridge 504)
    - Any non-200 response (including an unattested concurrent 409)

  Returns the validated profile-delta usage envelope on success. Failures
  that may already have consumed model calls retain usage on
  ``CuratorExecutionError.curator_usage``.
  """
  url = harness_url.rstrip("/") + "/curator"
  try:
    resp = requests.post(
        url,
        json={"timeout_s": timeout_s},
        timeout=timeout_s + 30,
    )
  except requests.Timeout:
    raise CuratorExecutionError(
        f"Hermes curator HTTP timed out after {timeout_s + 30}s",
        _unavailable_curator_usage("curator_http_timeout"),
    )
  except requests.RequestException as e:
    raise CuratorExecutionError(
        f"Hermes curator request failed: {e}",
        _unavailable_curator_usage("curator_http_unavailable"),
    )
  if resp.status_code == 504:
    raise CuratorExecutionError(
        f"Hermes curator execution timed out after {timeout_s}s",
        _usage_from_curator_response(resp, "curator_timeout_usage_unavailable"),
    )
  if resp.status_code == 200:
    try:
      payload = resp.json()
    except ValueError as error:
      raise CuratorExecutionError(
          "Hermes curator returned a malformed success envelope",
          _unavailable_curator_usage("curator_success_usage_unavailable"),
      ) from error
    if not isinstance(payload, dict) or payload.get("status") != "ok":
      raise CuratorExecutionError(
          "Hermes curator returned an invalid success envelope",
          _unavailable_curator_usage("curator_success_usage_unavailable"),
      )
    try:
      usage = _validate_curator_usage(payload.get("usage"))
    except RuntimeError as error:
      raise CuratorExecutionError(
          str(error),
          _unavailable_curator_usage("curator_success_usage_unavailable"),
      ) from error
    stdout = payload.get("stdout", "")
    if not isinstance(stdout, str):
      raise CuratorExecutionError(
          "Hermes curator returned invalid stdout metadata", usage
      )
    print(f"[hermes] curator pass output: {stdout.strip()[:300] or '(empty)'}")
    return usage
  if resp.status_code == 409:
    raise RuntimeError(
        "Hermes curator completion is unattested: another curator already"
        " holds this container's mutation lock"
    )
  raise CuratorExecutionError(
      f"Hermes curator returned {resp.status_code}: {resp.text[:500]}",
      _usage_from_curator_response(resp, "curator_failure_usage_unavailable"),
  )


def get_hermes_usage(harness_url: str) -> dict:
  """GET the bridge's live cumulative usage (`state.db` of the in-flight run).

  Returns the usage dict (`total_tokens` / `model_calls` / …) or `{}` on any
  error — the budget watchdog must never crash the run just because a single
  poll failed (e.g. state.db briefly locked).
  """
  try:
    resp = requests.get(harness_url.rstrip("/") + "/usage", timeout=5)
    if resp.status_code != 200:
      return {}
    return resp.json().get("usage") or {}
  except (requests.RequestException, ValueError):
    return {}


def abort_hermes(harness_url: str) -> None:
  """POST /abort to kill the in-flight Hermes ACP process.

  Best-effort: swallows transport errors. The harness watchdog has already
  recorded which budget was exceeded, so the abort failing just means the run
  finishes naturally and the budget is enforced post-hoc instead.
  """
  try:
    requests.post(harness_url.rstrip("/") + "/abort", timeout=5)
  except requests.RequestException:
    pass


def parse_curator_cadence(value):
  """Parse a `--hermes_curator_cadence` value to `(kind, interval)`.

  Accepted forms:
    - None / ""             → ("off",            None)
    - "off"                 → ("off",            None)
    - "per_eval"            → ("per_eval",       None)
    - "per_n_samples=20"    → ("per_n_samples", 20)
    - "per_n=20"            → ("per_n_samples", 20)   (shorthand)

  Anything else (typo, zero/negative N) raises ValueError so a bad flag
  fails loudly at CLI time, not silently after a 100-sample run.
  """
  if value is None or value == "":
    return ("off", None)
  if value == "off":
    return ("off", None)
  if value == "per_eval":
    return ("per_eval", None)
  for prefix in ("per_n_samples=", "per_n="):
    if value.startswith(prefix):
      try:
        n = int(value[len(prefix) :])
      except ValueError:
        break
      if n <= 0:
        raise ValueError(f"curator cadence per_n requires N > 0, got {n}")
      return ("per_n_samples", n)
  raise ValueError(
      f"Invalid --hermes_curator_cadence: {value!r}. "
      "Expected one of: off | per_eval | per_n_samples=N (N > 0)"
  )


def should_curate_after_sample(
    declared_task_ordinal: int, kind: str, interval
) -> bool:
  """Fire at deterministic declared-selection boundaries.

  The curator is the only legitimate mutation surface for skills outside of
  in-conversation `skill_manage` calls. This function and
  `should_curate_at_eval_end` are the *only* two places that should
  return True; everything else MUST treat the catalog as read-only. The
  ordinal belongs to the complete declared selection, so skipped/resumed
  cases cannot shift a per-N boundary.
  """
  if kind != "per_n_samples":
    return False
  if interval is None or interval <= 0:
    return False
  if declared_task_ordinal <= 0:
    return False
  return declared_task_ordinal % interval == 0


def should_curate_at_eval_end(kind: str) -> bool:
  """Schedule gate — fires once when the whole eval finishes."""
  return kind == "per_eval"


def build_hermes_config(
    *,
    model: str,
    mcp_url: str,
    mcp_timeout_ms: int = DEFAULT_HERMES_MCP_TIMEOUT_MS,
    self_improving: bool = False,
    model_info: ModelInfo | None = None,
    reasoning_effort: object = None,
    vllm_route: VllmHarnessRoute | None = None,
) -> Dict[str, Any]:
  """Build the MCP-only runtime profile for interactive and batch launches.

  Direct providers use declared context limits; OpenRouter discovers its own.
  The selected reasoning policy applies to action and compression calls.
  Self-improving runs expose skill tools but keep background curation disabled;
  the runner owns that schedule and the task-cumulative model-call budget.
  """
  validate_vertex_disabled_for_model(model)
  provider_block = make_hermes_retry_config()
  primary_provider = (
      "custom" if vllm_route is not None else _provider_from_model(model)
  )
  if primary_provider not in provider_block:
    provider_block = copy.deepcopy(provider_block)
    provider_block[primary_provider] = {
        "request_timeout_seconds": next(iter(provider_block.values()))[
            "request_timeout_seconds"
        ]
    }
  tools_enabled = _SELF_IMPROVING_TOOLS if self_improving else _VANILLA_TOOLS
  agent_config = make_hermes_agent_config()
  # Hermes applies this per conversation turn. MultiVerse's watchdog reads
  # task-cumulative usage and aborts once the same cap is exceeded, so a
  # multi-turn task cannot multiply the budget. Setting both to the shared cap
  # prevents Hermes's lower upstream default (90) from ending a healthy turn
  # before the benchmark's agent-neutral limit (320).
  agent_config["max_turns"] = MAX_MODEL_CALLS_ALLOWED
  model_config: Dict[str, Any] = {
      "default": _hermes_model_name(model),
  }
  if model_info is None:
    try:
      model_info = get_model_configuration(model)
    except VertexRoutingUnsupportedError:
      raise
    except Exception:
      model_info = None
  if model_info is None:
    # External models without MultiVerse metadata keep Hermes's native model
    # discovery. Do not guess a context window from a model-name pattern.
    trusted_context_window = None
  else:
    trusted_context_window = model_info.context_window

  # OpenRouter owns the live context metadata consumed by Hermes. Its fixed-
  # origin proxy admits the exact model-catalog GET, so writing a second
  # context_length override here would prevent discovery and create two active
  # sources of truth. Keep MultiVerse's ModelInfo for capability policy (for
  # example compression reasoning), but let Hermes resolve the live window.
  if primary_provider == "openrouter":
    trusted_context_window = None

  effective_reasoning_effort = normalize_hermes_reasoning_effort(
      reasoning_effort, model_info
  )
  auxiliary_config = {"compression": {"provider": "auto"}}
  # Hermes names OpenAI's Responses transport `codex_responses`. Every OpenAI
  # model uses it, as in the other harnesses.
  if primary_provider == "openai-api":
    model_config["api_mode"] = "codex_responses"
    if effective_reasoning_effort not in {"passthrough", "disabled"}:
      auxiliary_config["compression"]["extra_body"] = {
          "reasoning": {"effort": effective_reasoning_effort}
      }
  gemini_thinking_level = declared_gemini_thinking_level(
      model_info, effective_reasoning_effort
  )
  if primary_provider in {"google", "gemini"} and gemini_thinking_level:
    # Compression uses Hermes' auxiliary client, which bypasses agent_init and
    # the action-path thinkingConfig. Send it the same registry-declared level
    # as action requests (gemini_thinking_level.py) for every Google thinking
    # model. That client sends no sampling parameters of its own.
    auxiliary_config["compression"]["extra_body"] = {
        "thinking_config": {
            "includeThoughts": True,
            "thinkingLevel": gemini_thinking_level,
        }
    }
  openrouter_routing_json = _openrouter_routing_json(
      model, model_info=model_info
  )
  if openrouter_routing_json:
    # Context compression uses Hermes' separate auxiliary client rather than
    # ChatCompletionsTransport. Carry the same mandatory OpenRouter route into
    # that request body so a compaction call cannot silently re-enable a host
    # excluded for dropping GPT-OSS's Harmony final channel.
    auxiliary_extra_body: Dict[str, Any] = {
        "provider": json.loads(openrouter_routing_json)
    }
    # The auxiliary client also bypasses agent_init, where the normal action
    # path receives its reasoning policy. Apply the exact same selected mode
    # to compression. ``passthrough`` deliberately omits the override so the
    # upstream/provider default survives unchanged; routing policy remains.
    if (
        model_info is not None
        and model_info.supports_thinking
        and effective_reasoning_effort not in {"passthrough", "disabled"}
    ):
      auxiliary_extra_body["reasoning"] = {
          "enabled": True,
          "effort": effective_reasoning_effort,
      }
    auxiliary_config["compression"]["extra_body"] = auxiliary_extra_body

  if trusted_context_window is not None:
    if (
        isinstance(trusted_context_window, bool)
        or not isinstance(trusted_context_window, int)
        or trusted_context_window <= 0
    ):
      raise SetupInfrastructureError(
          error_kind="model_context_window_invalid",
          phase="harness_setup",
          detail="model context_window must be a positive integer",
      )
    # Direct providers do not use OpenRouter's catalog endpoint. Preserve the
    # trusted MultiVerse override for those transports.
    model_config["context_length"] = trusted_context_window

  modalities = (
      None if model_info is None else model_info.capabilities.input_modalities
  )
  if modalities is not None:
    # Hermes otherwise asks models.dev, which knows none of our models, and
    # then strips image parts as if the model were text-only.
    model_config["supports_vision"] = "image" in modalities

  config = {
      # API output budgets remain runtime-owned; vLLM overrides below.
      "model": model_config,
      # Bare model names otherwise default to OpenRouter in Hermes.
      "provider": primary_provider,
      "agent": agent_config,
      "terminal": {"backend": "local"},
      # Disable automatic tool-search substitution so every model sees the same
      # direct MCP tool surface, regardless of its context window.
      "tools": {
          "enabled": list(tools_enabled),
          "tool_search": {"enabled": "off"},
      },
      "memory": {"enabled": False},
      "curator": {"enabled": False},
      # Background skill review adds hidden model calls and blocks ACP replies;
      # disable it so only the runner schedules out-of-turn curation.
      "skills": {"creation_nudge_interval": 0},
      # Upstream compacts at 0.5, discarding history with half the window free.
      # Keep the reviewed 0.85 threshold and the main route for compression.
      "compression": {"threshold": 0.85},
      "auxiliary": auxiliary_config,
      "mcp_servers": {
          "multiverse": {
              "url": mcp_url,
              "transport": "sse",
              "enabled": True,
              "timeout": mcp_timeout_ms / 1000.0,
          }
      },
      "providers": copy.deepcopy(provider_block),
  }
  config = merge_options(config, options_for(model_info, "hermes"))
  if model_info is not None and model_info.transport == "vllm":
    if vllm_route is None:
      raise ValueError("Hermes requires the selected vLLM endpoint")
    key_reference = "${" + VLLM_HARNESS_KEY_ENV + "}"
    config["provider"] = "custom"
    config["model"].update({
        "provider": "custom",
        "default": model_info.name,
        "base_url": vllm_route.api_base,
        "api_key": key_reference,
        "api_mode": "chat_completions",
        "max_tokens": model_info.max_tokens,
    })
    # ACP loads custom-provider extra_body into the action request overrides;
    # compression has its own client and reads auxiliary.extra_body instead.
    generation_body = (
        {"temperature": model_info.default_temperature}
        if model_info.supports_sampling
        and model_info.default_temperature is not None
        else {}
    )
    config["custom_providers"] = [{
        "name": "multiverse-vllm",
        "model": model_info.name,
        "base_url": vllm_route.api_base,
        "extra_body": generation_body,
    }]
    config["auxiliary"]["compression"] = {
        "provider": "custom",
        "model": model_info.name,
        "base_url": vllm_route.api_base,
        "api_key": key_reference,
        "api_mode": "chat_completions",
        "timeout": LLM_CALL_TIMEOUT_SECONDS,
        "extra_body": {"max_tokens": model_info.max_tokens, **generation_body},
    }
  return config


# A stable fragment of the benchmark's existing Hermes identity. The SOUL.md
# guard verifies this identity independently of benchmark system context.
HERMES_SOUL_ANCHOR = "autonomous agent"

# A stable fragment of the runtime block Hermes appends after SOUL.md when it
# assembles the real system prompt. The provider-capture test requires both
# tiers -- ours and theirs -- in the same system message.
HERMES_SYSTEM_PROMPT_ANCHOR = "Conversation started:"

DEVELOPER_INSTRUCTION_HEADER = "ADDITIONAL MANDATORY INSTRUCTIONS:"


def verify_hermes_soul_md(
    soul_path: str, *, self_improving: bool = False
) -> dict:
  """Read SOUL.md back and prove what it contains. Raises on any violation."""
  with open(soul_path) as soul_file:
    soul = soul_file.read()

  if HERMES_SOUL_ANCHOR not in soul:
    raise SetupInfrastructureError(
        error_kind="hermes_soul_md_write_unverified",
        phase="harness_setup",
        detail=(
            f"Hermes base identity anchor {HERMES_SOUL_ANCHOR!r} missing from"
            " SOUL.md"
        ),
    )
  if soul != build_soul_md(self_improving):
    raise SetupInfrastructureError(
        error_kind="hermes_soul_md_write_unverified",
        phase="harness_setup",
        detail=(
            "SOUL.md does not match the expected identity and optional"
            " self-improvement nudge"
        ),
    )
  return {
      "channel": "setup_file",
      "needle_present": False,
      "vendor_anchor_present": True,
  }


def write_hermes_profile(
    profile_dir: str,
    config: Dict[str, Any],
    *,
    self_improving: bool = False,
    system_prompt_suffix: str = "",
) -> str:
  """Write config.yaml into `profile_dir`. Creates the dir if missing.
  Returns the absolute path of the written file.

  Also writes SOUL.md (Hermes' primary identity) to lock the agent to the
  provided app tools — written BEFORE hermes runs so `ensure_hermes_home()`
  (which only creates SOUL.md when absent) leaves ours in place instead of
  installing the default code-capable identity. When `self_improving`, the
  SOUL.md also carries SELF_IMPROVING_NUDGE (see `build_soul_md`). The benchmark
  system suffix uses config.yaml's agent.environment_hint. The native prompt
  builder appends this trusted embedder text without SOUL.md's scanner or
  20,000-character truncation. Its outer whitespace is stripped natively.

  Both files are read back and compared with their expected contents. An empty
  suffix preserves a manual caller's existing environment hint.
  """
  os.makedirs(profile_dir, exist_ok=True)
  soul_path = os.path.join(profile_dir, "SOUL.md")
  with open(soul_path, "w") as f:
    f.write(build_soul_md(self_improving))
  verify_hermes_soul_md(soul_path, self_improving=self_improving)
  profile_config = dict(config)
  if system_prompt_suffix:
    profile_config["agent"] = dict(config.get("agent") or {})
    profile_config["agent"]["environment_hint"] = system_prompt_suffix
  path = os.path.join(profile_dir, "config.yaml")
  with open(path, "w") as f:
    yaml.safe_dump(profile_config, f)
  with open(path) as config_file:
    written_config = yaml.safe_load(config_file)
  if written_config != profile_config:
    raise SetupInfrastructureError(
        error_kind="hermes_system_prompt_write_unverified",
        phase="harness_setup",
        detail="config.yaml does not match the expected benchmark profile",
    )
  return path


def _step(msg: str):
  """Progress log to stderr so stdout stays clean for machine-readable output."""
  print(f"[hermes] {msg}", file=sys.stderr, flush=True)


def extract_sample_frozen_time(sample_file_path: str) -> str:
  """Return the sample's frozen simulation datetime (ISO-8601) or "".

  The user-sim metadata carries it as a context block:
      /// CURRENT DATETIME ///\\n2026-04-14T13:00:00+00:00
  This is the same instant freezegun pins inside the harness API server
  and the date the orchestrator prompt presents to the agent. Used to
  set HERMES_FAKE_NOW so hermes' own system-prompt timestamp
  ("Conversation started: ...") agrees with the simulated world instead
  of leaking the real wall-clock date (see
  multiverse_hermes_patches/time_freeze.py).
  """
  try:
    with open(sample_file_path) as f:
      sample = json.load(f)
    gcv = (sample.get("user_simulation_metadata") or {}).get(
        "global_context_variables"
    ) or ""
    m = re.search(
        r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2})?(?:\.\d+)?"
        r"(?:Z|[+-]\d{2}:?\d{2})?",
        gcv,
    )
    return m.group(0).replace("Z", "+00:00") if m else ""
  except Exception:  # noqa: BLE001 - freeze is best-effort, never block setup
    return ""


def setup_hermes_container(
    *,
    container_name: str,
    profile_dir: str,
    mcp_url: str,
    model: str,
    port: int = 7102,
    env_file: str = ".env",
    mcp_timeout_ms: int = DEFAULT_HERMES_MCP_TIMEOUT_MS,
    self_improving: bool = False,
    persistent_skills_dir: str = None,
    fake_now: str = "",
    system_prompt_suffix: str = "",
    log_progress: bool = True,
    image_ref: str = HERMES_IMAGE,
    openrouter_base_url: str | None = None,
    model_info: ModelInfo | None = None,
    reasoning_effort: object = None,
    provider_environment: dict[str, str] | None = None,
) -> dict:
  """Start the Hermes container running the HTTP bridge on `port`.

  Returns a dict with keys: container_name, profile_dir, port.
  Caller is responsible for `docker rm -f` at teardown.
  """
  require_vertex_disabled_in_env_file(env_file)
  validate_vertex_disabled_for_model(model)
  os.makedirs(profile_dir, exist_ok=True)
  log = _step if log_progress else (lambda _msg: None)
  selected_info = model_info or get_model_configuration(model)
  vllm_route = resolve_vllm_harness_route(
      model, model_info=selected_info, provider_environment=provider_environment
  )
  docker_cli_environment = os.environ.copy()
  if vllm_route is not None:
    docker_cli_environment[VLLM_HARNESS_KEY_ENV] = vllm_route.api_key
  effective_reasoning_effort = normalize_hermes_reasoning_effort(
      os.environ.get("MULTIVERSE_REASONING_EFFORT")
      if reasoning_effort is None
      else reasoning_effort,
      selected_info,
  )

  log("writing config.yaml (MCP + provider timeout + terminal=local)")
  cfg = build_hermes_config(
      model=model,
      mcp_url=mcp_url,
      mcp_timeout_ms=mcp_timeout_ms,
      self_improving=self_improving,
      model_info=selected_info,
      reasoning_effort=effective_reasoning_effort,
      vllm_route=vllm_route,
  )
  write_hermes_profile(
      profile_dir,
      cfg,
      self_improving=self_improving,
      system_prompt_suffix=system_prompt_suffix,
  )

  from multiverse.model_registry.harness_artifacts import build_hermes_policy

  runtime_policy = build_hermes_policy(selected_model=selected_info)
  gemini_thinking_level = declared_gemini_thinking_level(
      selected_info, effective_reasoning_effort
  )
  if gemini_thinking_level:
    # multiverse_hermes_patches/gemini_thinking_level.py sends this level on
    # action requests; upstream Hermes picks a level from the model name.
    runtime_policy["google_thinking_levels"] = {
        selected_info.name: gemini_thinking_level
    }
  hermes_policy = json.dumps(runtime_policy, separators=(",", ":"))

  log(f"starting hermes container {container_name} on :{port}")
  from multiverse.harnesses import get_multiverse_label_args

  fake_now_env = []
  if fake_now:
    # multiverse_hermes_patches/time_freeze.py pins hermes_time.now() to this
    # instant so the system-prompt timestamp matches the simulated world.
    fake_now_env = ["-e", f"HERMES_FAKE_NOW={fake_now}"]
    log(f"pinning hermes clock to {fake_now} (HERMES_FAKE_NOW)")

  extra_mounts = []
  if persistent_skills_dir:
    # Nested bind-mount: profile_dir → /hermes_home AND
    # persistent_skills_dir → /hermes_home/skills. Docker handles overlap by
    # giving the deeper mount precedence for that subpath. This is the only
    # way to make hermes' agent-saved skills land in a host directory that
    # survives across the per-sample container teardown.
    os.makedirs(persistent_skills_dir, exist_ok=True)
    extra_mounts = ["-v", f"{persistent_skills_dir}:/hermes_home/skills"]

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
          "-v",
          f"{profile_dir}:/hermes_home",
          *extra_mounts,
          *container_eval_env_args(),
          "-e",
          "HERMES_HOME=/hermes_home",
          "-e",
          # The environment variable wins over config.yaml in native Hermes.
          # Clear it so the per-sample environment_hint remains authoritative.
          "HERMES_ENVIRONMENT_HINT=",
          "-e",
          f"HERMES_SELF_IMPROVING={1 if self_improving else 0}",
          "-e",
          (
              "MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS="
              f"{LLM_CALL_TIMEOUT_SECONDS}"
          ),
          # Shared thinking policy: multiverse_hermes_patches/
          # reasoning_effort.py injects reasoning_config={"effort": $MULTIVERSE_
          # REASONING_EFFORT} into init_agent (hermes 0.15.1 otherwise sends
          # no reasoning parameter when initializing the ACP agent).
          "-e",
          f"MULTIVERSE_REASONING_EFFORT={effective_reasoning_effort}",
          "-e",
          f"MULTIVERSE_HERMES_MODEL_POLICY={hermes_policy}",
          # OpenRouter quantization pins (multiverse_hermes_patches merges this into
          # extra_body.provider; empty for non-openrouter models).
          "-e",
          (
              f"MULTIVERSE_OPENROUTER_PROVIDER_ROUTING={_openrouter_routing_json(model, model_info=selected_info)}"
          ),
          *(
              ["-e", f"OPENROUTER_BASE_URL={openrouter_base_url.rstrip('/')}"]
              if openrouter_base_url
              and _provider_from_model(model) == "openrouter"
              else []
          ),
          *fake_now_env,
          "--env-file",
          env_file,
          *VERTEX_SCRUB_ENV_ARGS,
          *(["-e", VLLM_HARNESS_KEY_ENV] if vllm_route is not None else []),
          image_ref,
          "--port",
          str(port),
          # Hermes uses host networking to reach MultiVerse on localhost.
          # Its bridge defaults to 0.0.0.0, which would expose the model
          # endpoint on every host interface, so bind it explicitly to the
          # only caller: the local evaluator.
          "--host",
          "127.0.0.1",
      ],
      check=True,
      capture_output=True,
      env=docker_cli_environment,
  )

  return {
      "container_name": container_name,
      "profile_dir": profile_dir,
      "port": port,
  }


def _resolve_hermes_model(
    action_model: str,
) -> tuple[str, ModelInfo | None]:
  """Resolve one alias without discarding its trusted capability metadata."""
  validate_vertex_disabled_for_model(action_model)
  try:
    model_info = get_model_configuration(action_model)
    return f"{model_info.provider}/{model_info.name}", model_info
  except VertexRoutingUnsupportedError:
    raise
  except Exception:  # Already provider/name notation or an external model.
    return action_model, None


def resolve_hermes_model_ref(action_model: str) -> str:
  """Return Hermes's explicit ``provider/model`` reference for one alias."""
  return _resolve_hermes_model(action_model)[0]


def resolve_hermes_model_selection(
    action_model: str,
) -> tuple[str, ModelInfo | None]:
  """Return Hermes's wire reference and the record selected by its alias."""
  return _resolve_hermes_model(action_model)


def start_hermes_backend(
    *,
    container_name: str,
    port: int,
    mcp_port: int,
    action_model: str,
    self_improving: bool = False,
    persistent_skills_dir: str | None = None,
    sample_file_path: str | None = None,
    system_prompt_suffix: str = "",
    credential_snapshot: "CredentialSnapshot | None" = None,
    openrouter_base_url: str | None = None,
    resolved_image_id: str | None = None,
) -> str:
  """Start one runner-owned Hermes backend and return its exact profile."""
  if resolved_image_id is not None and not _DOCKER_IMAGE_ID_RE.fullmatch(
      resolved_image_id
  ):
    raise SetupInfrastructureError(
        error_kind="hermes_image_identity_invalid",
        phase="harness_setup",
        detail=(
            "runner-provided Hermes image identity is not an exact sha256 ID"
        ),
    )
  credential_view = (
      credential_snapshot.view_for_model(action_model)
      if credential_snapshot is not None
      else None
  )
  model, model_info = _resolve_hermes_model(action_model)
  effective_reasoning_effort = normalize_hermes_reasoning_effort(
      os.environ.get("MULTIVERSE_REASONING_EFFORT"), model_info
  )

  profile_dir = create_managed_workspace(
      "hermes_profile",
      cleanup_image_id=(
          resolved_image_id
          if resolved_image_id
          and _DOCKER_IMAGE_ID_RE.fullmatch(resolved_image_id)
          else None
      ),
  )
  effective_persistent = (
      persistent_skills_dir
      if self_improving and persistent_skills_dir
      else None
  )
  fake_now = (
      extract_sample_frozen_time(sample_file_path) if sample_file_path else ""
  )
  tqdm.write(
      f"[Harness] Starting Hermes container {container_name} on :{port}"
      f" with model {model} (self_improving={self_improving})"
  )
  try:
    image_ref = resolved_image_id or HERMES_IMAGE
    image_id = attest_hermes_image_lockdown(
        image_ref=image_ref,
        self_improving=self_improving,
        reasoning_effort=effective_reasoning_effort,
    )
    set_cleanup_image_id(profile_dir, image_id=image_id)
    setup_hermes_container(
        container_name=container_name,
        profile_dir=profile_dir,
        mcp_url=f"http://localhost:{mcp_port}/sse",
        model=model,
        port=port,
        self_improving=self_improving,
        persistent_skills_dir=effective_persistent,
        fake_now=fake_now,
        system_prompt_suffix=system_prompt_suffix,
        env_file=credential_view.env_file if credential_view else ".env",
        image_ref=image_id,
        model_info=model_info,
        reasoning_effort=effective_reasoning_effort,
        provider_environment=(
            dict(credential_view.environment) if credential_view else None
        ),
        **(
            {"openrouter_base_url": openrouter_base_url}
            if openrouter_base_url
            else {}
        ),
    )
  except BaseException:
    try:
      if not remove_managed_workspace(
          profile_dir, expected_kind="hermes_profile"
      ):
        shutil.rmtree(profile_dir)
    except BaseException:
      # Preserve the causal startup failure.  The durable claim lets the next
      # runner retry cleanup after any orphan container has been removed.
      pass
    raise
  tqdm.write(f"[Harness] Hermes ready on :{port} (profile_dir={profile_dir})")
  return profile_dir


def estimate_usage_tokens(
    *,
    prompt: str,
    response_text: str,
    tool_calls: list,
    tool_results: list,
) -> dict:
  """Estimate input/output token usage for one Hermes turn.

  The bridge returns final text separately from Hermes's native session DB.
  We estimate with cl100k_base for best-effort result/cost reporting when the
  native usage rows are unavailable.

  Counted:
    - input: the prompt sent to hermes
    - output: the final agent text + on-wire size of every tool call +
      every tool-result payload that fired inside hermes' agent loop. The
      tool data comes from the multiverse harness server's
      /_control/call_log (retrieved in EndUserHarnessAgent.step right after
      `_send_to_hermes`).
  """
  import json as _json

  import tiktoken

  enc = tiktoken.get_encoding("cl100k_base")

  def _count(text: str) -> int:
    if not text:
      return 0
    return len(enc.encode(text, disallowed_special=()))

  input_tokens = _count(prompt)
  output_tokens = _count(response_text)
  for call in tool_calls or []:
    name = call.get("name", "")
    args = call.get("args", {})
    output_tokens += _count(f"{name}({_json.dumps(args, default=str)})")
  for result in tool_results or []:
    resp = result.get("response", "")
    output_tokens += _count(
        resp if isinstance(resp, str) else _json.dumps(resp, default=str)
    )
  return {
      "input_tokens": input_tokens,
      "output_tokens": output_tokens,
      "total_tokens": input_tokens + output_tokens,
  }


def run_hermes_one_shot(
    *,
    harness_url: str,
    prompt: str,
    timeout_s: int = 600,
    provider: str = "unknown",
) -> tuple:
  """Send `prompt` to the bridge at `harness_url` (`http://host:port`).

  Returns `(text, usage)` on success where `usage` is the bridge-reported
  native usage dict (input_tokens / output_tokens / total_tokens /
  model_calls — see `hermes_bridge._read_latest_usage`). A typed
  transient-infrastructure error is raised on the liveness deadline;
  typed provider failures preserve their setup/transient disposition, and
  every other non-2xx response is an unscored execution error.
  """
  url = harness_url.rstrip("/") + "/chat"
  try:
    resp = requests.post(
        url,
        json={"prompt": prompt, "timeout_s": timeout_s},
        # Outer HTTP timeout is bridge subprocess timeout + headroom.
        timeout=timeout_s + 30,
    )
  except requests.Timeout:
    raise TransientInfrastructureError(
        error_kind="turn_deadline",
        phase="hermes",
        detail=f"Hermes bridge HTTP deadline exceeded after {timeout_s + 30}s",
    )
  except requests.RequestException as e:
    raise TransientInfrastructureError(
        error_kind="hermes_bridge_transport",
        phase="hermes",
        detail=f"Hermes bridge request failed: {type(e).__name__}",
    ) from e
  if resp.status_code == 504:
    raise TransientInfrastructureError(
        error_kind="turn_deadline",
        phase="hermes",
        detail=f"Hermes turn exceeded {timeout_s}s",
    )
  if resp.status_code in {422, 503}:
    try:
      error_body = resp.json()
    except ValueError:
      error_body = {}
    if not isinstance(error_body, dict):
      error_body = {}
    mcp_kind = error_body.get("error_kind")
    if (
        error_body.get("error") == "mcp_transport_failure"
        and mcp_kind in {"timeout", "connection", "auth", "unknown"}
        and (
            (resp.status_code == 503 and mcp_kind in {"timeout", "connection"})
            or (resp.status_code == 422 and mcp_kind in {"auth", "unknown"})
        )
    ):
      if mcp_kind == "auth":
        raise SetupInfrastructureError(
            error_kind="mcp_auth",
            phase="hermes_mcp",
            http_status=401,
            detail="Hermes MCP authentication recovery was exhausted",
        )
      if mcp_kind == "unknown":
        raise UnscoredExecutionError(
            error_kind="mcp_transport_unknown",
            phase="hermes_mcp",
            detail="Hermes MCP transport ended with an unclassified failure",
        )
      raise TransientInfrastructureError(
          error_kind=f"mcp_{mcp_kind}",
          phase="hermes_mcp",
          http_status=408 if mcp_kind == "timeout" else 503,
          detail=f"Hermes MCP {mcp_kind} failure",
      )
  if resp.status_code == 422:
    try:
      error_body = resp.json()
    except ValueError:
      error_body = {}
    terminal_error = error_body.get("error")
    if terminal_error == "provider_policy_block":
      sdk_family = error_body.get("sdk_family")
      provider_reason = error_body.get("provider_terminal_reason")
      expected_reason = {
          "anthropic": "refusal",
          "google": "content_filter",
          "openai": "content_filter",
      }.get(sdk_family)
      if (
          set(error_body) != {"error", "provider_terminal_reason", "sdk_family"}
          or expected_reason is None
          or provider_reason != expected_reason
      ):
        raise HarnessInternalError(
            harness="hermes", error_kind="provider_policy_body_malformed"
        )
      raise ScoreableModelError(
          error_kind="content_filter",
          detail="Hermes provider blocked the terminal response by policy",
      )
    if terminal_error == "model_terminal_failure":
      reason = error_body.get("turn_exit_reason")
      reason = reason if isinstance(reason, str) else "unknown"
      if reason == "context_window":
        raise ScoreableModelError(
            error_kind="context_window",
            detail="Hermes source reported model context exhaustion",
        )
      if reason == "output_limit":
        raise ScoreableModelError(
            error_kind="output_limit",
            detail="Hermes source reported model output truncation",
        )
      raise ScoreableModelError(
          error_kind="malformed",
          detail=(
              "[error_gate] malformed: Hermes model turn ended without a"
              f" healthy terminal response (reason={reason[:160]})"
          ),
      )
    if terminal_error == "execution_terminal_failure":
      reason = error_body.get("turn_exit_reason")
      reason = reason if isinstance(reason, str) else "unknown"
      raise UnscoredExecutionError(
          error_kind="hermes_terminal_error",
          phase="hermes_model_call",
          detail=(
              "Hermes ended without a proven healthy terminal response"
              f" (reason={reason[:160]})"
          ),
      )
  if resp.status_code == 502:
    try:
      error_body = resp.json()
    except ValueError:
      error_body = {}
    terminal_error = error_body.get("error")
    if terminal_error in {
        "terminal_harness_failure",
        "terminal_protocol_failure",
    }:
      error_kind = error_body.get("error_kind")
      error_kind = (
          error_kind[:160]
          if isinstance(error_kind, str) and error_kind
          else "unknown"
      )
      # A missing/malformed source-side terminal record or an unclassified
      # Hermes exception is an unscored execution failure. It has no provider
      # setup/transient authority, but it must never become a model score.
      raise HarnessInternalError(
          harness="hermes",
          error_kind=f"{terminal_error}_{error_kind}",
      )
  if resp.status_code != 200:
    try:
      error_body = resp.json()
    except ValueError:
      error_body = {}
    disposition = _validate_bridge_failure_disposition(
        error_body.get("failure_disposition")
    )
    if disposition is not None:
      raise ProviderInfrastructureError(
          provider=(
              provider
              if provider != "unknown"
              else disposition.get("provider", "unknown")
          ),
          error_kind=disposition.get("error_kind", "provider_error"),
          http_status=disposition.get("http_status"),
          phase=disposition.get("phase", "model_call"),
          disposition=disposition.get("disposition"),
          failure_scope=disposition.get("failure_scope"),
          failure_subtype=disposition.get("failure_subtype"),
          provider_reason=disposition.get("provider_reason"),
          detail=str(error_body.get("stderr") or error_body.get("error"))[:500],
      )
    raise HarnessInternalError(
        harness="hermes",
        error_kind=f"bridge_http_{resp.status_code}_unclassified",
    )
  try:
    body = resp.json()
  except ValueError:
    raise HarnessInternalError(
        harness="hermes", error_kind="bridge_success_body_not_json"
    )
  if not isinstance(body, dict) or not isinstance(body.get("text"), str):
    raise HarnessInternalError(
        harness="hermes", error_kind="bridge_success_body_malformed"
    )
  raw_usage = body.get("usage")
  if raw_usage is not None and not isinstance(raw_usage, dict):
    raise HarnessInternalError(
        harness="hermes", error_kind="bridge_success_usage_malformed"
    )
  usage = dict(raw_usage or {})
  diagnostics = body.get("response_diagnostics")
  if isinstance(diagnostics, dict):
    usage["_response_diagnostics"] = diagnostics
  return body["text"], usage


class HermesTurnRuntime:
  """Persistent evaluator-side Hermes state for one benchmark task."""

  def __init__(
      self,
      *,
      url: str,
      model_ref: str,
      turn_deadline: int,
      max_model_calls: int | None,
      self_improving: bool,
  ):
    self.url = url
    self.model_ref = model_ref
    self.turn_deadline = turn_deadline
    self.max_model_calls = max_model_calls
    self.self_improving = self_improving
    # The bridge exposes the whole persistent session. A value of -1 marks an
    # initialized session whose first unread native turn is turn 0.
    self.turn_base: int | None = -1
    self.trace_session_id: str | None = None
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Usage polling and local bridge preparation do not invoke the model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}

  def execute(self, prompt: str) -> str:
    """Send one prompt through the Hermes bridge and retain exact usage."""
    print(
        f"Sending to Hermes (self_improving={self.self_improving}):"
        f" {prompt[:200]}..."
    )
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Exact until the bridge chat request may invoke the model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}

    # Hermes runs its internal agent loop inside one blocking bridge request.
    # Poll the native state database so model-call limits can abort mid-turn
    # and timeout/error paths still retain the usage observed before failure.
    latest_usage = {}

    def _poll_usage():
      usage = get_hermes_usage(self.url)
      if not usage:
        return None
      latest_usage.clear()
      latest_usage.update(usage)
      return (
          int(usage.get("total_tokens") or 0),
          int(usage.get("model_calls") or 0),
      )

    watchdog = ModelCallWatchdog(
        label="Hermes",
        poll_usage=_poll_usage,
        abort=lambda: abort_hermes(self.url),
        max_model_calls=self.max_model_calls,
        # The bridge needs a beat before /usage has anything meaningful.
        wait_first=True,
        track_progress=True,
    )
    watchdog.__enter__()
    usage_baseline = dict(latest_usage)

    try:
      try:
        provider = get_provider_for_model_ref(self.model_ref)
        # The bridge chat request may now enter Hermes's internal model loop.
        # Native state.db usage or the returned per-turn usage closes it later.
        self.last_usage["model_calls_complete"] = False
        response_text, usage = run_hermes_one_shot(
            harness_url=self.url,
            prompt=prompt,
            timeout_s=self.turn_deadline,
            provider=provider,
        )
      except Exception as send_error:
        # The bridge can finish its terminal sideband and trusted model-call
        # pipe just before Hermes flushes the last usage row to state.db. Take
        # one final synchronous sample before freezing the watchdog evidence;
        # otherwise a scoreable empty terminal turn can publish N-1 calls.
        # A local provider-resolution failure happens before the bridge call
        # can invoke a model and remains exact-zero; do not poll (or risk
        # obscuring that original typed setup error) on that path.
        if self.last_usage.get("model_calls_complete") is not True:
          watchdog.poll_once()
        watchdog.stop()
        # A tool-call timeout ends the attempt even if the model went on to
        # exhaust its budget because the turn could not be stopped in time.
        if (
            isinstance(send_error, TransientInfrastructureError)
            and send_error.error_kind == "mcp_timeout"
        ):
          raise
        # A budget abort commonly surfaces as a bridge request error. Preserve
        # the actual scored budget termination instead of that transport tail.
        watchdog.raise_if_tripped(cause=send_error)
        # Recent native counter progress distinguishes a model-call deadline
        # from a dead bridge. Both outcomes are unscored, but wall time alone
        # still cannot manufacture a transient-infrastructure disposition.
        if (
            isinstance(send_error, TransientInfrastructureError)
            and send_error.error_kind == "turn_deadline"
        ):
          watchdog.raise_for_turn_deadline(
              seconds=self.turn_deadline, cause=send_error
          )
        raise
      watchdog.raise_if_tripped()
      if usage and (usage.get("total_tokens") or usage.get("model_calls")):
        self.last_usage = {
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "total_tokens": int(usage.get("total_tokens", 0)),
            "model_calls": int(usage.get("model_calls", 0)),
            # A positive state.db api_call_count is itself evidence that the
            # usage read succeeded even when provider token fields are absent
            # or zero. It includes provider calls/retries and is therefore
            # stronger than assistant-turn count. A positive token total with
            # zero calls remains inconsistent and incomplete.
            "model_calls_complete": int(usage.get("model_calls", 0)) > 0,
        }
      if isinstance(usage, dict) and isinstance(
          usage.get("_response_diagnostics"), dict
      ):
        self.last_response_diagnostics = dict(usage["_response_diagnostics"])
      print(f"Hermes response: {response_text[:300]}...")
      return response_text
    except RuntimeError:
      raise
    except Exception as error:
      print(f"Hermes error: {error}")
      raise
    finally:
      watchdog.stop()
      if (
          self.last_usage.get("model_calls_complete") is not True
          and usage_baseline
          and latest_usage
      ):
        # GET /usage is task-cumulative. The timeout path must report only
        # this turn's delta, just like the successful /chat response; otherwise
        # a later MT turn re-counts every earlier generation.
        self.last_usage = {
            key: max(
                0,
                int(latest_usage.get(key, 0) or 0)
                - int(usage_baseline.get(key, 0) or 0),
            )
            for key in (
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "model_calls",
            )
        }
        self.last_usage["model_calls_complete"] = False

  def read_native_turns(
      self,
      *,
      tool_calls: list[dict],
      tool_results: list[dict],
      tool_call_request_args: dict,
      request_get=None,
  ):
    """Read and advance the exact Hermes bridge trace window."""
    if request_get is None:
      request_get = requests.get
    previous_turn_base = self.turn_base
    turns, turn_base, trace_session_id = read_hermes_native_turns(
        harness_url=self.url,
        turn_base=self.turn_base,
        tool_calls=tool_calls,
        tool_results=tool_results,
        tool_call_request_args=tool_call_request_args,
        request_get=request_get,
        trace_session_id=self.trace_session_id,
        self_improving=self.self_improving,
    )
    self.turn_base = turn_base
    self.trace_session_id = trace_session_id
    effective_base = -1 if previous_turn_base is None else previous_turn_base
    native_turn_lower_bound = max(0, turn_base - effective_base)
    if self.last_usage.get("model_calls_complete") is not True:
      self.last_usage["model_calls"] = max(
          int(self.last_usage.get("model_calls") or 0),
          native_turn_lower_bound,
      )
      # Assistant generations do not count provider retries, so this is only
      # a lower bound when the state.db api_call_count was unavailable.
      self.last_usage["model_calls_complete"] = False
    return turns


def _main() -> int:
  p = argparse.ArgumentParser(
      description=(
          "Start the Hermes container with multiverse MCP wired in and the"
          " HTTP bridge listening."
      )
  )
  p.add_argument("--container", default="hermes-harness")
  p.add_argument("--port", type=int, default=7102)
  p.add_argument(
      "--mcp-url",
      default="http://localhost:7019/sse",
      help="SSE URL of the multiverse MCP server",
  )
  p.add_argument(
      "--model", required=True, help="e.g. google/gemini-3.1-pro-preview"
  )
  p.add_argument("--profile-dir", default="/tmp/hermes-harness-profile")
  p.add_argument("--env-file", default=".env")
  p.add_argument(
      "--mcp-timeout-ms", type=int, default=DEFAULT_HERMES_MCP_TIMEOUT_MS
  )
  p.add_argument(
      "--rm-existing",
      action="store_true",
      help="docker rm -f any container with the same name first",
  )
  args = p.parse_args()

  # Vertex AI routing is not supported: reject it before removing a container
  # or mutating a profile.
  require_vertex_disabled_in_env_file(args.env_file)
  validate_vertex_disabled_for_model(args.model)

  if args.rm_existing:
    subprocess.run(["docker", "rm", "-f", args.container], capture_output=True)

  info = setup_hermes_container(
      container_name=args.container,
      profile_dir=args.profile_dir,
      mcp_url=args.mcp_url,
      model=args.model,
      port=args.port,
      env_file=args.env_file,
      mcp_timeout_ms=args.mcp_timeout_ms,
  )
  print(f"container={info['container_name']}")
  print(f"profile_dir={info['profile_dir']}")
  print(f"port={info['port']}")
  return 0


if __name__ == "__main__":
  raise SystemExit(_main())
