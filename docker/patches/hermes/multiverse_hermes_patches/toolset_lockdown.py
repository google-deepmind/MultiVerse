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

"""Remove the local code-execution / filesystem / network toolset from the
Hermes ACP agent — enforce the MCP-only contract the harness intends.

The harness sets config `tools.enabled=["mcp"]` and the ACP bridge advertises
`ClientCapabilities(terminal=False)`, both meaning "MCP tools only". Neither
is honored on the agent side:

  * The session assembles its tools from `agent.enabled_toolsets`, which
    falls back to ["hermes-acp"] (acp_adapter/server.py:790) — a DIFFERENT
    field from config `tools.enabled`. So the whitelist we set is ignored.
  * The `hermes-acp` toolset bundles 14 tools, including `terminal`,
    `execute_code`, `process`, `read_file`, `write_file`, `patch`,
    `search_files` — a full local shell + filesystem surface.
  * `initialize()` receives `client_capabilities` but never reads it
    (server.py:824), so `terminal=False` is a no-op; and `terminal.backend:
    local` (set to avoid docker-in-docker) means the agent runs the terminal
    IN ITS OWN container, bypassing the bridge's client-side terminal stubs
    entirely.

These built-ins can perform filesystem and network actions outside the
simulated APIs. MCP-only logs do not capture those actions, so allowing them
would break the evaluation's tool boundary.

This patch has two matching enforcement points:

  * `get_tool_definitions` is wrapped to keep the denied tools out of the
    model-visible surface.
  * Hermes's pre-tool policy hook, which both sequential and concurrent
    executors consult immediately before dispatch, rejects the same names.
    This execution check is necessary because providers can emit an
    unadvertised tool name and Hermes otherwise dispatches built-ins by name
    without verifying that the call was admitted to the session. The policy
    hook returns a synthetic tool error without halting the agent turn, so the
    model can recover by choosing an admitted MCP tool.

Hermes also tries to repair unknown tool names before that validation. Its
fuzzy resolver can silently execute a different MultiVerse API, including one
from another application, when the names happen to be similar. MultiVerse
therefore replaces that resolver with exact membership only. Unknown names
continue through Hermes's existing invalid-tool response and three-attempt
self-correction loop; no substitute API is executed.

Toolset-level control can't do this: the three skills tools enabled only by
--hermes_self_improving live in the same `hermes-acp` toolset as `terminal`,
so the separation must be per-tool-name. MCP evaluation tools always pass
through untouched.

This patch supplements the harness configuration and ACP capabilities with
agent-side enforcement. It targets acp_adapter/server.py + model_tools at
hermes@023149f6. The provider surface is allowlisted, so a new or renamed
upstream built-in is automatically
hidden and blocked. The inventory below records the audited pinned baseline;
only deliberately admitting a new native operation requires a policy change.

Idempotent; installed at Python startup via multiverse_hermes_patches.pth.
"""

from __future__ import annotations

import json
import os
import sys

# Audited hermes-acp built-in inventory at the pinned upstream revision.
# Vanilla evaluation admits none of it. Self-improving evaluation admits only
# the three skill operations that define that experimental condition; todo and
# session_search are unrelated model-visible capabilities and stay disabled.
_BUILTIN_TOOLS = frozenset({
    "delegate_task",
    "terminal",
    "execute_code",
    "process",
    "read_file",
    "write_file",
    "patch",
    "search_files",
    "memory",
    "session_search",
    "skill_manage",
    "skill_view",
    "skills_list",
    "todo",
})
_SELF_IMPROVING_ALLOWED = frozenset({
    "skill_manage",
    "skill_view",
    "skills_list",
})
_SELF_IMPROVING = os.environ.get("HERMES_SELF_IMPROVING") == "1"
_DENIED_TOOLS = _BUILTIN_TOOLS - (
    _SELF_IMPROVING_ALLOWED if _SELF_IMPROVING else frozenset()
)
_NATIVE_DENIAL_PREFIX = "MULTIVERSE_NATIVE_TOOL_DENIED_V1:"


def _native_denial_result(tool_name: str) -> str:
  return (
      f"{_NATIVE_DENIAL_PREFIX}{tool_name}: Tool '{tool_name}' is disabled"
      " in this MCP-only evaluation."
  )


def _normalize_denial_messages(valid_names, messages):
  """Return (normalized_copy, changed) for one message list, never mutating.

  Only the byte-exact upstream invalid-name correction -- reconstructed from
  the CURRENT valid-name set -- is rewritten into the canonical typed denial.
  Reconstructing the complete sentence (including the full available-tools
  list) is the anti-forgery property: arbitrary or model-controlled tool
  output that merely imitates the sentence cannot become security evidence.
  """
  if not isinstance(valid_names, set):
    valid_names = set(valid_names or ())
  available = ", ".join(sorted(valid_names))
  normalized_messages = []
  changed = False
  for message in messages:
    normalized = message
    if isinstance(message, dict) and message.get("role") == "tool":
      tool_name = message.get("tool_name") or message.get("name")
      expected = (
          f"Tool '{tool_name}' does not exist. Available tools: {available}"
      )
      if (
          isinstance(tool_name, str)
          and tool_name
          and tool_name not in valid_names
          and message.get("content") == expected
      ):
        normalized = dict(message)
        normalized["content"] = json.dumps(
            {"error": _native_denial_result(tool_name)}
        )
        changed = True
    normalized_messages.append(normalized)
  return normalized_messages, changed


def _native_tool_is_admitted(tool_name: object) -> bool:
  if not isinstance(tool_name, str):
    return False
  if tool_name.startswith("mcp_multiverse_"):
    return True
  return _SELF_IMPROVING and tool_name in _SELF_IMPROVING_ALLOWED


def _tool_name(defn) -> str:
  if isinstance(defn, dict):
    fn = defn.get("function")
    if isinstance(fn, dict) and "name" in fn:
      return fn.get("name") or ""
    return defn.get("name") or ""
  return ""


def _install() -> None:
  try:
    import model_tools
  except ImportError as error:
    # This module is installed from a .pth file in the dedicated Hermes
    # image.  Continuing without the schema filter would restore Hermes's
    # local shell/filesystem/network surface, so this dependency is not
    # optional.  The evaluator also performs an out-of-image functional
    # attestation before the first provider call; raising here makes the
    # image itself fail loudly as well.
    raise RuntimeError(
        "Hermes MCP-only lockdown requires importable model_tools"
    ) from error

  if not getattr(model_tools, "_multiverse_toolset_lockdown_installed", False):
    original = model_tools.get_tool_definitions

    def _locked_get_tool_definitions(*args, **kwargs):
      defs = original(*args, **kwargs)
      if not isinstance(defs, list):
        return defs
      kept, dropped = [], []
      for d in defs:
        # The evaluation contract is an allowlist, not a snapshot of names we
        # happened to know when this patch was written.  This also hides a new
        # upstream built-in immediately. The image/runtime surface assertions
        # independently prove that nothing injects it again later.
        (kept if _native_tool_is_admitted(_tool_name(d)) else dropped).append(d)
      if dropped:
        sys.stderr.write(
            "[hermes-patch] toolset_lockdown: stripped"
            f" {sorted(_tool_name(d) for d in dropped)} — MCP-only eval\n"
        )
      return kept

    model_tools.get_tool_definitions = _locked_get_tool_definitions
    model_tools._multiverse_toolset_lockdown_installed = True
    sys.stderr.write(
        "[hermes-patch] toolset_lockdown: get_tool_definitions wrapped"
        f" (self_improving={_SELF_IMPROVING}, deny {sorted(_DENIED_TOOLS)})\n"
    )

  # model_tools imports run_agent at module initialization at the pinned
  # Hermes revision. run_agent consequently holds a pre-wrap function alias,
  # and AIAgent construction resolves its provider-facing surface through
  # that stale alias. Filtering model_tools alone therefore checked the wrong
  # door while all 14 built-ins were still advertised to the model. Patch the
  # already-imported alias explicitly. If upstream stops importing run_agent
  # this early, its later import will naturally copy the wrapped function.
  try:
    import run_agent
  except ImportError as error:
    raise RuntimeError(
        "Hermes MCP-only lockdown requires importable run_agent"
    ) from error
  run_agent.get_tool_definitions = model_tools.get_tool_definitions
  run_agent._multiverse_toolset_lockdown_installed = True
  sys.stderr.write(
      "[hermes-patch] toolset_lockdown: run_agent tool surface wrapped\n"
  )

  # Hidden tools are rejected by Hermes's invalid-name check before the
  # supported pre-tool hook runs.  Upstream gives the model a useful plain
  # text error in memory, but that text is not stable typed audit evidence.
  # Normalize only the exact upstream-generated message while writing it to
  # state.db.  The model still sees the original correction, and a real tool
  # result that merely contains similar words is left untouched and therefore
  # remains security-invalid in the outer trace decoder.
  ai_agent = getattr(run_agent, "AIAgent", None)
  if ai_agent is None or not hasattr(ai_agent, "_repair_tool_call"):
    raise RuntimeError(
        "Hermes MCP-only lockdown requires AIAgent tool-name validation"
    )
  if not getattr(ai_agent, "_multiverse_exact_tool_names_installed", False):

    def _exact_tool_name(agent, tool_name):
      if not isinstance(tool_name, str):
        return None
      return tool_name if tool_name in agent.valid_tool_names else None

    ai_agent._repair_tool_call = _exact_tool_name
    ai_agent._multiverse_exact_tool_names_installed = True
    sys.stderr.write(
        "[hermes-patch] toolset_lockdown: exact tool names enforced\n"
    )

  if not hasattr(ai_agent, "_flush_messages_to_session_db"):
    raise RuntimeError(
        "Hermes MCP-only lockdown requires AIAgent session persistence"
    )
  if not getattr(
      ai_agent, "_multiverse_native_denial_persistence_installed", False
  ):
    original_flush = ai_agent._flush_messages_to_session_db

    def _locked_flush_messages_to_session_db(
        agent, messages, conversation_history=None
    ):
      normalized_messages, _ = _normalize_denial_messages(
          getattr(agent, "valid_tool_names", set()), messages
      )
      return original_flush(agent, normalized_messages, conversation_history)

    ai_agent._flush_messages_to_session_db = (
        _locked_flush_messages_to_session_db
    )
    ai_agent._multiverse_native_denial_persistence_installed = True
    sys.stderr.write(
        "[hermes-patch] toolset_lockdown: invalid-name audit evidence typed\n"
    )

  # ACP evaluations persist the authoritative root transcript through
  # acp_adapter.session.SessionManager._persist -> db.replace_messages, which
  # never calls AIAgent._flush_messages_to_session_db. Without this second
  # wrap the invalid-name normalization above is dead code in ACP mode: the
  # plain upstream correction reaches state.db and the outer trace decoder
  # (which accepts only the typed denial) reports a pre-dispatch rejection as
  # unexpected_native_tool_result.
  try:
    from acp_adapter import session as acp_session
  except ImportError as error:
    raise RuntimeError(
        "Hermes MCP-only lockdown requires the ACP session adapter"
    ) from error
  session_manager = getattr(acp_session, "SessionManager", None)
  if session_manager is None or not hasattr(session_manager, "_persist"):
    raise RuntimeError(
        "Hermes MCP-only lockdown requires SessionManager._persist"
    )
  if not getattr(
      session_manager._persist,
      "_multiverse_native_denial_persistence_installed",
      False,
  ):
    import copy as _copy
    import inspect as _inspect

    persist_source = _inspect.getsource(session_manager._persist)
    if "db.replace_messages(state.session_id, state.history)" not in (
        persist_source
    ):
      # The wrap swaps a shallow state copy whose history is normalized. That
      # is only sound while _persist writes exactly state.history for
      # state.session_id; any upstream reshape must be re-audited, not
      # silently wrapped.
      raise RuntimeError(
          "SessionManager._persist does not match the audited persistence seam"
      )
    original_persist = session_manager._persist

    def _locked_persist(self, state):
      agent = getattr(state, "agent", None)
      if agent is None or not hasattr(agent, "valid_tool_names"):
        raise RuntimeError(
            "ACP session state lost its agent tool inventory; refusing to"
            " persist unnormalized denial evidence"
        )
      original_history = state.history
      normalized_history, changed = _normalize_denial_messages(
          agent.valid_tool_names, original_history
      )
      if not changed:
        return original_persist(self, state)
      persisted_state = _copy.copy(state)
      persisted_state.history = normalized_history
      result = original_persist(self, persisted_state)
      if state.history is not original_history:
        raise RuntimeError(
            "ACP denial normalization must never mutate live session history"
        )
      return result

    _locked_persist._multiverse_native_denial_persistence_installed = True
    session_manager._persist = _locked_persist
    sys.stderr.write(
        "[hermes-patch] toolset_lockdown: ACP persistence denial evidence"
        " typed\n"
    )

  try:
    from hermes_cli import plugins
  except ImportError as error:
    raise RuntimeError(
        "Hermes MCP-only lockdown requires the pre-tool policy hook"
    ) from error

  if getattr(plugins, "_multiverse_toolset_lockdown_installed", False):
    return

  original_block_message = plugins.get_pre_tool_call_block_message

  def _locked_block_message(tool_name, args, *args_, **kwargs):
    if not _native_tool_is_admitted(tool_name):
      # Hermes's supported pre-tool policy hook creates a synthetic error
      # result without dispatching the tool and, unlike its loop-circuit
      # ``block`` decision, does not terminate the entire agent turn.  This
      # lets the model recover by choosing an admitted MCP tool. Deny unknown
      # names too: providers can emit unadvertised names, and an upstream
      # built-in addition must be blocked even before the build/runtime
      # surface attestation is updated to name it explicitly.
      return _native_denial_result(str(tool_name))
    return original_block_message(tool_name, args, *args_, **kwargs)

  plugins.get_pre_tool_call_block_message = _locked_block_message
  plugins._multiverse_toolset_lockdown_installed = True
  sys.stderr.write(
      "[hermes-patch] toolset_lockdown: pre-tool policy hook wrapped"
      f" (self_improving={_SELF_IMPROVING}, deny {sorted(_DENIED_TOOLS)})\n"
  )


_install()
