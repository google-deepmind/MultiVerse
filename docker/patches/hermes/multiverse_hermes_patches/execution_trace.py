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

"""Keep executed messages separate from Hermes's compactable model context.

The conversation loop constructs a RecordingMessages list at its existing
history-copy boundary. Only newly appended messages are recorded; loading
retained history or wrapping a compressor's return does not replay messages.
SQLite rows are append-only, so compaction, pruning and ACP replace_messages
cannot erase the original assistant generations or their parallel tool calls.
"""

from __future__ import annotations

import json
import threading


class _Recorder:

  def __init__(self, agent, history):
    self.agent = agent
    self.db = agent._session_db
    self.root_session_id = agent.session_id
    self.lock = threading.RLock()
    if not isinstance(self.root_session_id, str) or not self.root_session_id:
      raise RuntimeError("Hermes execution trace requires a session id")

    def initialize(conn):
      conn.execute(
          "CREATE TABLE IF NOT EXISTS multiverse_execution_sessions ("
          "session_id TEXT PRIMARY KEY, error TEXT NOT NULL DEFAULT '')"
      )
      conn.execute(
          "CREATE TABLE IF NOT EXISTS multiverse_execution_messages (id INTEGER"
          " PRIMARY KEY AUTOINCREMENT, session_id TEXT NOT NULL, role TEXT NOT"
          " NULL, content TEXT, tool_call_id TEXT, tool_calls TEXT,"
          " execution_session_id TEXT NOT NULL)"
      )
      existing = conn.execute(
          "SELECT error FROM multiverse_execution_sessions WHERE session_id=?",
          (self.root_session_id,),
      ).fetchone()
      if existing is None:
        if history:
          raise RuntimeError("Cannot reconstruct an unrecorded Hermes history")
        conn.execute(
            "INSERT INTO multiverse_execution_sessions(session_id) VALUES (?)",
            (self.root_session_id,),
        )
      elif existing[0]:
        raise RuntimeError("Hermes execution trace is already incomplete")

    self.db._execute_write(initialize)

  def _prepare(self, message):
    if not isinstance(message, dict):
      raise RuntimeError("Hermes appended a non-message to its conversation")
    if any(
        message.get(flag)
        for flag in (
            "_empty_recovery_synthetic",
            "_empty_terminal_sentinel",
            "_thinking_prefill",
        )
    ):
      return None
    # Apply precisely the existing persistence normalization for native
    # policy denials, without altering what the model receives.
    from multiverse_hermes_patches.toolset_lockdown import _normalize_denial_messages

    normalized, _ = _normalize_denial_messages(
        self.agent.valid_tool_names, [message]
    )
    saved = normalized[0]
    role = saved.get("role")
    if role not in {"system", "user", "assistant", "tool"}:
      raise RuntimeError("Hermes appended an invalid message role")
    content = saved.get("content")
    if role == "user":
      # ACP can supply an API-only user variant. Match Hermes's ordinary
      # persistence contract for that first appended user message.
      override = getattr(self.agent, "_persist_user_message_override", None)
      if getattr(self.agent, "_persist_user_message_idx", None) is None:
        if override is not None:
          content = override
    return (
        self.root_session_id,
        role,
        self.db._encode_content(content),
        saved.get("tool_call_id"),
        json.dumps(saved["tool_calls"]) if saved.get("tool_calls") else None,
        self.agent.session_id,
    )

  def record(self, message):
    try:
      values = self._prepare(message)
      if values is None:
        return
      self.db._execute_write(
          lambda conn: conn.execute(
              "INSERT INTO multiverse_execution_messages (session_id, role,"
              " content, tool_call_id, tool_calls, execution_session_id) VALUES"
              " (?, ?, ?, ?, ?, ?)",
              values,
          )
      )
    except Exception:
      # A later exporter must not silently use a partially written journal.
      self.db._execute_write(
          lambda conn: conn.execute(
              "UPDATE multiverse_execution_sessions SET error=? WHERE"
              " session_id=?",
              ("native_trace_recording_failed", self.root_session_id),
          )
      )
      raise


class RecordingMessages(list):
  """Normal model-context list with durable recording of new messages only."""

  def __init__(self, messages, recorder):
    super().__init__(messages)
    self.recorder = recorder

  def append(self, message):
    with self.recorder.lock:
      self.recorder.record(message)
      super().append(message)

  def extend(self, messages):
    for message in messages:
      self.append(message)

  def __iadd__(self, messages):
    self.extend(messages)
    return self


def start_messages(agent, conversation_history=None):
  """Replace only the loop's initial list copy; do not record replayed context."""
  if getattr(agent, "platform", None) != "acp":
    return list(conversation_history or [])
  if getattr(agent, "_session_db", None) is None:
    raise RuntimeError(
        "Hermes ACP execution trace requires its session database"
    )
  recorder = getattr(agent, "_multiverse_execution_recorder", None)
  if recorder is None:
    recorder = _Recorder(agent, conversation_history)
    agent._multiverse_execution_recorder = recorder
  return RecordingMessages(conversation_history or [], recorder)


def install():
  from run_agent import AIAgent

  original = AIAgent._compress_context
  if getattr(original, "_multiverse_execution_trace", False):
    return

  def compress_context(agent, messages, *args, **kwargs):
    result, system_prompt = original(agent, messages, *args, **kwargs)
    recorder = getattr(agent, "_multiverse_execution_recorder", None)
    if recorder is not None and not isinstance(result, RecordingMessages):
      # The summary and retained messages are context, not new agent output.
      result = RecordingMessages(result, recorder)
    return result, system_prompt

  compress_context._multiverse_execution_trace = True
  AIAgent._compress_context = compress_context


install()
