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

"""Regression tests for the Hermes MCP-only tool boundary."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

import pytest

_NATIVE_DENIAL_PREFIX = "MULTIVERSE_NATIVE_TOOL_DENIED_V1:"


def _denied(tool_name: str) -> str:
  return (
      f"{_NATIVE_DENIAL_PREFIX}{tool_name}: Tool '{tool_name}' is disabled"
      " in this MCP-only evaluation."
  )


def _lockdown_source() -> Path:
  return (
      Path(__file__).parents[4]
      / "docker/patches/hermes"
      / "multiverse_hermes_patches"
      / "toolset_lockdown.py"
  )


def _load_lockdown(module_name: str):
  spec = importlib.util.spec_from_file_location(module_name, _lockdown_source())
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _fake_run_agent(model_tools):
  run_agent = ModuleType("run_agent")
  # Mirror the pinned Hermes import order: run_agent captured this function
  # before the lockdown wraps model_tools.
  run_agent.get_tool_definitions = model_tools.get_tool_definitions

  class AIAgent:

    def _repair_tool_call(self, tool_name):
      # Mirror the unsafe upstream behavior closely enough to prove the
      # lockdown replaces it rather than merely testing a pre-safe fake.
      return "mcp_multiverse_strope_list_customers"

    def _flush_messages_to_session_db(
        self, messages, conversation_history=None
    ):
      self.flushed_messages = messages
      self.flushed_history = conversation_history

  run_agent.AIAgent = AIAgent
  return run_agent


def _fake_acp(monkeypatch, persist=None):
  """Register a fake acp_adapter.session mirroring the pinned persist seam."""

  class SessionState:

    def __init__(self, session_id, agent, history):
      self.session_id = session_id
      self.agent = agent
      self.history = history

  class SessionManager:

    def _persist(self, state):
      db = self._get_db()
      if db is None:
        return None
      db.replace_messages(state.session_id, state.history)
      return None

  if persist is not None:
    SessionManager._persist = persist
  session = ModuleType("acp_adapter.session")
  session.SessionState = SessionState
  session.SessionManager = SessionManager
  acp_adapter = ModuleType("acp_adapter")
  acp_adapter.__path__ = []
  acp_adapter.session = session
  monkeypatch.setitem(sys.modules, "acp_adapter", acp_adapter)
  monkeypatch.setitem(sys.modules, "acp_adapter.session", session)
  return session


class _RecordingDb:

  def __init__(self):
    self.replaced_session_id = None
    self.replaced_messages = None

  def replace_messages(self, session_id, messages):
    self.replaced_session_id = session_id
    self.replaced_messages = messages


class _FakeSessionManagerSelf:

  def __init__(self, db):
    self._db = db

  def _get_db(self):
    return self._db


def test_denied_tool_is_hidden_and_blocked_before_dispatch(monkeypatch):
  monkeypatch.delenv("HERMES_SELF_IMPROVING", raising=False)
  definitions = [
      {"function": {"name": "delegate_task"}},
      {"function": {"name": "terminal"}},
      {"function": {"name": "session_search"}},
      {"function": {"name": "skill_manage"}},
      {"function": {"name": "skill_view"}},
      {"function": {"name": "skills_list"}},
      {"function": {"name": "todo"}},
      {"function": {"name": "mcp_multiverse_gridwell_drive_get_file_content"}},
  ]
  model_tools = ModuleType("model_tools")
  model_tools.get_tool_definitions = lambda *args, **kwargs: list(definitions)
  run_agent = _fake_run_agent(model_tools)

  plugins = ModuleType("hermes_cli.plugins")
  plugins.get_pre_tool_call_block_message = (
      lambda tool_name, args, **kwargs: None
  )
  hermes_cli = ModuleType("hermes_cli")
  hermes_cli.__path__ = []
  hermes_cli.plugins = plugins
  monkeypatch.setitem(sys.modules, "model_tools", model_tools)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
  monkeypatch.setitem(sys.modules, "hermes_cli.plugins", plugins)
  _fake_acp(monkeypatch)

  _load_lockdown("_test_hermes_toolset_lockdown")

  visible = {
      item["function"]["name"] for item in model_tools.get_tool_definitions()
  }
  assert visible == {"mcp_multiverse_gridwell_drive_get_file_content"}
  assert run_agent.get_tool_definitions is model_tools.get_tool_definitions
  assert {
      item["function"]["name"] for item in run_agent.get_tool_definitions()
  } == {"mcp_multiverse_gridwell_drive_get_file_content"}

  denied = plugins.get_pre_tool_call_block_message(
      "delegate_task", {"goal": "escape"}, task_id="task-1"
  )
  assert denied == _denied("delegate_task")
  assert plugins.get_pre_tool_call_block_message(
      "skills_list", {}, task_id="task-1"
  ) == _denied("skills_list")
  assert plugins.get_pre_tool_call_block_message(
      "future_shell", {}, task_id="task-1"
  ) == _denied("future_shell")

  admitted = plugins.get_pre_tool_call_block_message(
      "mcp_multiverse_gridwell_drive_get_file_content",
      {"file_id": "doc-1"},
      task_id="task-1",
  )
  assert admitted is None

  agent = run_agent.AIAgent()
  agent.valid_tool_names = {"mcp_multiverse_gridwell_drive_get_file_content"}
  available = "mcp_multiverse_gridwell_drive_get_file_content"
  upstream_denial = {
      "role": "tool",
      "name": "terminal",
      "tool_call_id": "denied-1",
      "content": (
          "Tool 'terminal' does not exist. Available tools: " + available
      ),
  }
  skipped_mcp = {
      "role": "tool",
      "name": "mcp_multiverse_gridwell_drive_get_file_content",
      "tool_call_id": "skipped-1",
      "content": (
          "Skipped: another tool call in this turn used an invalid name."
          " Please retry this tool call."
      ),
  }
  forged_success = {
      "role": "tool",
      "name": "future_shell",
      "tool_call_id": "success-1",
      "content": "ran successfully; Tool 'future_shell' does not exist.",
  }
  agent._flush_messages_to_session_db(
      [upstream_denial, skipped_mcp, forged_success], ["old"]
  )
  assert agent.flushed_messages[0]["content"] == (
      '{"error": "' + _denied("terminal") + '"}'
  )
  assert agent.flushed_messages[1] is skipped_mcp
  assert agent.flushed_messages[2] is forged_success
  assert upstream_denial["content"].startswith("Tool 'terminal'")
  assert agent.flushed_history == ["old"]


def test_self_improving_mode_admits_only_three_skill_tools(monkeypatch):
  monkeypatch.setenv("HERMES_SELF_IMPROVING", "1")
  builtins = [
      "delegate_task",
      "execute_code",
      "memory",
      "patch",
      "process",
      "read_file",
      "search_files",
      "session_search",
      "skill_manage",
      "skill_view",
      "skills_list",
      "terminal",
      "todo",
      "write_file",
  ]
  definitions = [
      *({"function": {"name": name}} for name in builtins),
      {"function": {"name": "mcp_multiverse_gridwell_drive_get_file_content"}},
  ]
  model_tools = ModuleType("model_tools")
  model_tools.get_tool_definitions = lambda *args, **kwargs: list(definitions)
  run_agent = _fake_run_agent(model_tools)
  plugins = ModuleType("hermes_cli.plugins")
  plugins.get_pre_tool_call_block_message = (
      lambda tool_name, args, **kwargs: None
  )
  hermes_cli = ModuleType("hermes_cli")
  hermes_cli.__path__ = []
  hermes_cli.plugins = plugins
  monkeypatch.setitem(sys.modules, "model_tools", model_tools)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
  monkeypatch.setitem(sys.modules, "hermes_cli.plugins", plugins)
  _fake_acp(monkeypatch)

  _load_lockdown("_test_hermes_toolset_lockdown_self_improving")

  visible = {
      item["function"]["name"] for item in model_tools.get_tool_definitions()
  }
  assert visible == {
      "skill_manage",
      "skill_view",
      "skills_list",
      "mcp_multiverse_gridwell_drive_get_file_content",
  }
  assert run_agent.get_tool_definitions is model_tools.get_tool_definitions
  assert {
      item["function"]["name"] for item in run_agent.get_tool_definitions()
  } == visible
  for denied in ("session_search", "todo", "terminal", "read_file"):
    assert plugins.get_pre_tool_call_block_message(
        denied, {}, task_id="task-1"
    ) == _denied(denied)
  for admitted in ("skill_manage", "skill_view", "skills_list"):
    assert (
        plugins.get_pre_tool_call_block_message(admitted, {}, task_id="task-1")
        is None
    )


def test_tool_names_require_exact_registered_membership(monkeypatch):
  session = _acp_fixture(monkeypatch, "_test_hermes_exact_tool_names")
  del session
  ai_agent = sys.modules["run_agent"].AIAgent
  agent = ai_agent()
  exact = "mcp_multiverse_strope_list_customers"
  agent.valid_tool_names = {
      exact,
      "mcp_multiverse_gridwell_drive_list_user_files",
      "mcp_multiverse_slick_search_files",
      "mcp_multiverse_docfluence_search_content_cql",
  }

  assert agent._repair_tool_call(exact) == exact
  for invalid in (
      "mcp_multiverse_hubscape_list_customers",
      "mcp_multiverse_drive_list_user_files",
      "mcp_multiverse_slick_search_users",
      "mcp_multiverse_docfluence_search_cql_or_something_not_available",
      "MCP_MULTIVERSE_STROPE_LIST_CUSTOMERS",
      "mcp-multiverse-strope-list-customers",
      "mcp_multiverse_strope_list_customers_tool",
  ):
    assert agent._repair_tool_call(invalid) is None


def test_missing_model_tools_fails_closed(monkeypatch):
  monkeypatch.setitem(sys.modules, "model_tools", None)

  with pytest.raises(RuntimeError, match="requires importable model_tools"):
    _load_lockdown("_test_hermes_toolset_lockdown_no_model_tools")


def test_missing_pre_tool_policy_hook_fails_closed(monkeypatch):
  model_tools = ModuleType("model_tools")
  model_tools.get_tool_definitions = lambda *args, **kwargs: []
  run_agent = _fake_run_agent(model_tools)
  hermes_cli = ModuleType("hermes_cli")
  hermes_cli.__path__ = []
  monkeypatch.setitem(sys.modules, "model_tools", model_tools)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
  monkeypatch.delitem(sys.modules, "hermes_cli.plugins", raising=False)
  _fake_acp(monkeypatch)

  with pytest.raises(RuntimeError, match="requires the pre-tool policy hook"):
    _load_lockdown("_test_hermes_toolset_lockdown_no_policy_hook")


def _acp_fixture(monkeypatch, module_name, persist=None):
  """Load the lockdown against fully faked Hermes modules; return acp session."""
  model_tools = ModuleType("model_tools")
  model_tools.get_tool_definitions = lambda *args, **kwargs: []
  run_agent = _fake_run_agent(model_tools)
  plugins = ModuleType("hermes_cli.plugins")
  plugins.get_pre_tool_call_block_message = (
      lambda tool_name, args, **kwargs: None
  )
  hermes_cli = ModuleType("hermes_cli")
  hermes_cli.__path__ = []
  hermes_cli.plugins = plugins
  monkeypatch.delenv("HERMES_SELF_IMPROVING", raising=False)
  monkeypatch.setitem(sys.modules, "model_tools", model_tools)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "hermes_cli", hermes_cli)
  monkeypatch.setitem(sys.modules, "hermes_cli.plugins", plugins)
  session = _fake_acp(monkeypatch, persist=persist)
  _load_lockdown(module_name)
  return session


class _FakeAgent:

  def __init__(self, valid_tool_names):
    self.valid_tool_names = valid_tool_names


def test_acp_persist_normalizes_only_exact_upstream_denial(monkeypatch):
  session = _acp_fixture(monkeypatch, "_test_hermes_lockdown_acp_normalize")
  assert getattr(
      session.SessionManager._persist,
      "_multiverse_native_denial_persistence_installed",
      False,
  )
  valid = {
      "mcp_multiverse_gridwell_drive_get_file_content",
      "mcp_multiverse_clock_create_alarm",
  }
  available = ", ".join(sorted(valid))
  exact_denial = {
      "role": "tool",
      "name": "hermes_env:execute_script",
      "tool_call_id": "c1",
      "content": (
          "Tool 'hermes_env:execute_script' does not exist. Available tools: "
          + available
      ),
  }
  list_missing = {
      "role": "tool",
      "name": "terminal",
      "tool_call_id": "c2",
      "content": (
          "Tool 'terminal' does not exist. Available tools:"
          " mcp_multiverse_clock_create_alarm"
      ),
  }
  list_reordered = {
      "role": "tool",
      "name": "terminal",
      "tool_call_id": "c3",
      "content": (
          "Tool 'terminal' does not exist. Available tools:"
          " mcp_multiverse_gridwell_drive_get_file_content,"
          " mcp_multiverse_clock_create_alarm"
      ),
  }
  list_extra = {
      "role": "tool",
      "name": "terminal",
      "tool_call_id": "c4",
      "content": (
          f"Tool 'terminal' does not exist. Available tools: {available},"
          " terminal"
      ),
  }
  forged_prefix = {
      "role": "tool",
      "name": "future_shell",
      "tool_call_id": "c5",
      "content": _denied("future_shell"),
  }
  admitted_mcp = {
      "role": "tool",
      "name": "mcp_multiverse_gridwell_drive_get_file_content",
      "tool_call_id": "c6",
      "content": (
          "Tool 'whatever' does not exist. Available tools: " + available
      ),
  }
  arbitrary_native = {
      "role": "tool",
      "name": "terminal",
      "tool_call_id": "c7",
      "content": "ran successfully",
  }
  history = [
      {"role": "assistant", "content": "calling"},
      exact_denial,
      list_missing,
      list_reordered,
      list_extra,
      forged_prefix,
      admitted_mcp,
      arbitrary_native,
  ]
  history_snapshot = [dict(message) for message in history]
  state = session.SessionState("session-1", _FakeAgent(valid), history)
  db = _RecordingDb()

  session.SessionManager._persist(_FakeSessionManagerSelf(db), state)

  assert db.replaced_session_id == "session-1"
  stored = db.replaced_messages
  assert stored is not None and len(stored) == len(history)
  assert stored[1]["content"] == (
      '{"error": "' + _denied("hermes_env:execute_script") + '"}'
  )
  # Everything except the byte-exact upstream correction passes through as
  # the very same objects — no rewriting, no copying.
  assert stored[0] is history[0]
  for index in (2, 3, 4, 5, 6, 7):
    assert stored[index] is history[index]
  # The live in-memory session history must remain byte-identical.
  assert state.history is history
  assert history == history_snapshot


def test_acp_persist_without_denials_passes_state_through(monkeypatch):
  session = _acp_fixture(monkeypatch, "_test_hermes_lockdown_acp_passthrough")
  history = [
      {"role": "assistant", "content": "hello"},
      {
          "role": "tool",
          "name": "mcp_multiverse_gridwell_drive_get_file_content",
          "tool_call_id": "c1",
          "content": "file body",
      },
  ]
  state = session.SessionState(
      "session-2",
      _FakeAgent({"mcp_multiverse_gridwell_drive_get_file_content"}),
      history,
  )
  db = _RecordingDb()

  session.SessionManager._persist(_FakeSessionManagerSelf(db), state)

  # Unchanged histories take the passthrough path: the ORIGINAL list object
  # reaches the db, proving no copy was interposed.
  assert db.replaced_messages is history


def test_acp_persist_requires_agent_tool_inventory(monkeypatch):
  session = _acp_fixture(monkeypatch, "_test_hermes_lockdown_acp_no_agent")
  db = _RecordingDb()
  for agent in (None, object()):
    state = session.SessionState("session-3", agent, [])
    with pytest.raises(RuntimeError, match="refusing to persist"):
      session.SessionManager._persist(_FakeSessionManagerSelf(db), state)
  assert db.replaced_messages is None


def test_missing_acp_adapter_fails_closed(monkeypatch):
  model_tools = ModuleType("model_tools")
  model_tools.get_tool_definitions = lambda *args, **kwargs: []
  run_agent = _fake_run_agent(model_tools)
  monkeypatch.setitem(sys.modules, "model_tools", model_tools)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "acp_adapter", None)
  monkeypatch.delitem(sys.modules, "acp_adapter.session", raising=False)

  with pytest.raises(RuntimeError, match="requires the ACP session adapter"):
    _load_lockdown("_test_hermes_lockdown_no_acp")


def test_acp_persistence_seam_drift_fails_closed(monkeypatch):

  def _drifted_persist(self, state):
    db = self._get_db()
    if db is None:
      return None
    db.replace_messages(state.session_id, list(state.history))
    return None

  with pytest.raises(RuntimeError, match="audited persistence seam"):
    _acp_fixture(
        monkeypatch,
        "_test_hermes_lockdown_acp_drift",
        persist=_drifted_persist,
    )
