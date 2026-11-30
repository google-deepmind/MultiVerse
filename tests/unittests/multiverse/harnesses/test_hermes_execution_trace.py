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

"""The verifier transcript must not be rewritten with compacted model context."""

import copy
import importlib.util
import json
from pathlib import Path
import sqlite3
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.harnesses.hermes import bridge
from multiverse.harnesses.hermes import dispatch_admission
from multiverse.harnesses.hermes.trace import read_hermes_native_turns


class _SessionDB:
  """SQLite fixture for the exact bridge columns; real Hermes is tested in-image."""

  def __init__(self, path):
    self.db_path = path
    self.conn = sqlite3.connect(path)
    self.conn.executescript(
        "CREATE TABLE sessions(id TEXT PRIMARY KEY, parent_session_id TEXT,"
        " started_at REAL, ended_at REAL, end_reason TEXT);"
        "INSERT INTO sessions VALUES ('root', NULL, 1, NULL, NULL);"
        "CREATE TABLE messages(id INTEGER PRIMARY KEY, session_id TEXT,"
        " role TEXT, content TEXT, tool_call_id TEXT, tool_calls TEXT);"
    )

  def _execute_write(self, function):
    with self.conn:
      return function(self.conn)

  @staticmethod
  def _encode_content(content):
    return (
        content
        if content is None or isinstance(content, str)
        else json.dumps(content)
    )

  def replace_messages(self, messages):
    with self.conn:
      self.conn.execute("DELETE FROM messages")
      self.conn.executemany(
          "INSERT INTO messages VALUES (?, 'root', ?, ?, ?, ?)",
          [
              (
                  i,
                  m["role"],
                  self._encode_content(m.get("content")),
                  m.get("tool_call_id"),
                  json.dumps(m["tool_calls"]) if m.get("tool_calls") else None,
              )
              for i, m in enumerate(messages)
          ],
      )


@pytest.fixture
def setup_trace(tmp_path, monkeypatch):
  class AIAgent:

    def _compress_context(self, messages, system_prompt):
      # Exact compaction boundary, not content matching: upstream provides
      # retained context, which is not a new assistant generation.
      return copy.deepcopy(self.compressed_history), system_prompt

  run_agent = ModuleType("run_agent")
  run_agent.AIAgent = AIAgent
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  lockdown = ModuleType("multiverse_hermes_patches.toolset_lockdown")
  # Existing lockdown tests cover exact-denial normalization; this fixture
  # exercises the recording/storage boundary independently of its installer.
  lockdown._normalize_denial_messages = lambda names, messages: (
      messages,
      False,
  )
  monkeypatch.setitem(
      sys.modules, "multiverse_hermes_patches.toolset_lockdown", lockdown
  )
  path = (
      Path(__file__).parents[4]
      / "docker/patches/hermes/multiverse_hermes_patches/execution_trace.py"
  )
  spec = importlib.util.spec_from_file_location("test_execution_trace", path)
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  db = _SessionDB(tmp_path / "state.db")
  agent = AIAgent()
  agent._session_db = db
  agent.platform = "acp"
  agent.session_id = "root"
  agent.valid_tool_names = {"mcp_multiverse_read"}
  monkeypatch.setattr(bridge, "_read_dispatch_admissions", lambda: (None, None))
  yield module, agent, db, tmp_path
  db.conn.close()


def _call(call_id, value):
  return {
      "id": call_id,
      "type": "function",
      "function": {
          "name": "mcp_multiverse_read",
          "arguments": json.dumps({"id": value}),
      },
  }


def _append_batch(messages, prefix):
  messages.append({
      "role": "assistant",
      "content": "Reading.",
      "tool_calls": [_call(prefix + "-a", 1), _call(prefix + "-b", 2)],
  })
  for suffix in ("a", "b"):
    messages.append({
        "role": "tool",
        "tool_call_id": prefix + "-" + suffix,
        "content": "original result",
    })


def _envelope(path):
  return bridge._read_latest_turn_log(str(path), "root")


def test_uncompacted_session_trace_lists_every_generation(setup_trace):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  messages.append({"role": "user", "content": "Read two records."})
  _append_batch(messages, "one")
  messages.append({"role": "assistant", "content": "Finished."})
  db.replace_messages(messages)
  recorded = _envelope(path)
  assert recorded["status"] == "ok"
  assert recorded["session_id"] == "root"
  assert recorded["assistant_turn_count"] == 2
  assert recorded["latest_turn_id"] == 1
  assert recorded["turns"] == [
      {
          "turn_id": 0,
          "kind": "multiverse",
          "name": "read",
          "args": {"id": value},
          "text": "Reading.",
          "native_call_id": json.dumps(
              ["root", f"one-{suffix}"], separators=(",", ":")
          ),
          "native_result_present": True,
          "native_result": "original result",
      }
      for suffix, value in (("a", 1), ("b", 2))
  ]


def test_session_trace_is_empty_before_its_first_conversation_loop(setup_trace):
  module, agent, db, path = setup_trace
  empty = {
      "trace_version": 1,
      "status": "ok",
      "session_id": "root",
      "latest_turn_id": -1,
      "assistant_turn_count": 0,
      "turns": [],
  }
  # No journal yet, and nothing generated: a valid empty trace.
  assert _envelope(path) == empty
  # Starting the loop creates the journal; the trace stays the same.
  module.start_messages(agent)
  assert _envelope(path) == empty

  # The journal exists, but a session that has not started has no row in it.
  with db.conn:
    db.conn.execute(
        "INSERT INTO sessions VALUES ('other-root', NULL, 2, NULL, NULL)"
    )
  other = bridge._read_latest_turn_log(str(path), "other-root")
  assert other["status"] == "unavailable"
  assert other["error"] == "native_trace_journal_missing"


def test_assistant_rows_without_a_journal_are_not_a_trace(setup_trace):
  _module, _agent, db, path = setup_trace
  # The messages table holds model context. Generations there with no journal
  # were never recorded, so the bridge reports no trace instead of reading it.
  context = []
  _append_batch(context, "one")
  db.replace_messages(context)
  missing = _envelope(path)
  assert missing["status"] == "unavailable"
  assert missing["error"] == "native_trace_journal_missing"
  assert "turns" not in missing


def test_calls_under_another_mcp_server_prefix_are_native_activity(
    setup_trace,
):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "current")
  with db.conn:
    db.conn.execute(
        "UPDATE multiverse_execution_messages SET tool_calls ="
        " replace(tool_calls, 'mcp_multiverse_', 'mcp_other_')"
    )
  result = _envelope(path)
  assert result["status"] == "ok"
  assert all(row["kind"] == "native" for row in result["turns"])
  assert all(row["name"] == "mcp_other_read" for row in result["turns"])


def test_multiple_compactions_preserve_parallel_batches_and_mt(setup_trace):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  messages.append({"role": "user", "content": "Read two records."})
  _append_batch(messages, "one")
  for prefix in ("two", "three"):
    agent.compressed_history = [
        {"role": "assistant", "content": "Synthetic summary"}
    ]
    messages, _ = agent._compress_context(messages, "system")
    assert isinstance(messages, module.RecordingMessages)
    _append_batch(messages, prefix)
    db.replace_messages(messages)
  messages.append({"role": "assistant", "content": "Finished."})
  # A later user turn replays retained context without recording it twice.
  messages = module.start_messages(agent, messages)
  messages.append({"role": "user", "content": "Now do it again."})
  _append_batch(messages, "four")
  db.replace_messages(messages)
  result = _envelope(path)
  assert result["status"] == "ok"
  assert [json.loads(r["native_call_id"])[1] for r in result["turns"]] == [
      f"{prefix}-{suffix}"
      for prefix in ("one", "two", "three", "four")
      for suffix in ("a", "b")
  ]
  assert [r["turn_id"] for r in result["turns"]] == [0, 0, 1, 1, 2, 2, 4, 4]
  assert result["assistant_turn_count"] == 5
  assert "Synthetic summary" not in json.dumps(result)


def test_full_admission_ledger_still_reconciles_after_compaction(
    setup_trace, monkeypatch
):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "one")
  records = [
      {
          "session_id": "root",
          "native_call_id": f"one-{suffix}",
          "name": "read",
          "source_args_sha256": dispatch_admission.canonical_args_sha256(
              {"id": i}
          ),
          "dispatch_args_sha256": dispatch_admission.canonical_args_sha256(
              {"id": i}
          ),
      }
      for suffix, i in (("a", 1), ("b", 2))
  ]
  monkeypatch.setattr(
      bridge, "_read_dispatch_admissions", lambda: (records, None)
  )
  agent.compressed_history = [{"role": "user", "content": "Summary"}]
  with db.conn:
    db.conn.execute(
        "UPDATE sessions SET ended_at=2, end_reason='compression' WHERE"
        " id='root'"
    )
    db.conn.execute(
        "INSERT INTO sessions VALUES ('child', 'root', 2, NULL, NULL)"
    )
  agent.session_id = "child"
  messages, _ = agent._compress_context(messages, "system")
  # A provider may restart raw call ids after compaction.
  _append_batch(messages, "one")
  records.extend(
      [
          dict(
              record,
              session_id="child",
          )
          for record in records[:2]
      ]
  )
  with db.conn:
    db.conn.execute(
        "UPDATE sessions SET ended_at=3, end_reason='compression' WHERE"
        " id='child'"
    )
    db.conn.execute(
        "INSERT INTO sessions VALUES ('grandchild', 'child', 3, NULL, NULL)"
    )
  agent.session_id = "grandchild"
  messages, _ = agent._compress_context(messages, "system")
  db.replace_messages(messages)
  result = _envelope(path)
  assert result["status"] == "ok"
  assert len(result["turns"]) == 4
  assert len({row["native_call_id"] for row in result["turns"]}) == 4
  assert {json.loads(row["native_call_id"])[0] for row in result["turns"]} == {
      "root",
      "child",
  }
  trusted_calls = [
      {"id": f"trusted-{i}", "name": row["name"], "args": row["args"]}
      for i, row in enumerate(result["turns"])
  ]
  trusted_results = [
      {"id": call["id"], "response": "original result"}
      for call in trusted_calls
  ]
  turns, cursor, session_id = read_hermes_native_turns(
      harness_url="http://fixture",
      turn_base=None,
      tool_calls=trusted_calls,
      tool_results=trusted_results,
      tool_call_request_args={
          call["id"]: call["args"] for call in trusted_calls
      },
      request_get=lambda *a, **kw: SimpleNamespace(
          status_code=200, json=lambda: result
      ),
      log=lambda _: None,
  )
  assert session_id == "root" and cursor == 1
  assert [len(turn["calls"]) for turn in turns] == [2, 2]
  assert [call["id"] for turn in turns for call in turn["calls"]] == [
      call["id"] for call in trusted_calls
  ]
  records.append(dict(records[0], native_call_id="not-recorded"))
  assert _envelope(path)["error"] == "native_trace_admission_orphan"


def test_cursor_still_rejects_admission_without_a_journal_call(
    setup_trace, monkeypatch
):
  module, agent, _db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "one")
  _append_batch(messages, "two")
  records = [
      {
          "session_id": "root",
          "native_call_id": f"{prefix}-{suffix}",
          "name": "read",
          "source_args_sha256": dispatch_admission.canonical_args_sha256(
              {"id": value}
          ),
          "dispatch_args_sha256": dispatch_admission.canonical_args_sha256(
              {"id": value}
          ),
      }
      for prefix in ("one", "two")
      for suffix, value in (("a", 1), ("b", 2))
  ]
  records.append(dict(records[-1], native_call_id="not-recorded"))
  monkeypatch.setattr(
      bridge, "_read_dispatch_admissions", lambda: (records, None)
  )

  result = bridge._read_latest_turn_log(str(path), "root", after_turn_id=0)

  assert result["status"] == "malformed"
  assert result["error"] == "native_trace_admission_orphan"


def test_reused_id_in_same_execution_session_still_fails_closed(setup_trace):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "one")
  _append_batch(messages, "one")
  assert _envelope(path)["error"] == "native_trace_result_invalid"


def test_journal_origin_must_belong_to_proven_session_lineage(setup_trace):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "one")
  with db.conn:
    db.conn.execute(
        "UPDATE multiverse_execution_messages SET"
        " execution_session_id='unrelated'"
    )
  assert _envelope(path)["error"] == "native_trace_execution_session_invalid"


def test_journal_survives_without_final_persistence_and_context_mutation(
    setup_trace,
):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  _append_batch(messages, "one")
  messages[1]["content"] = "[pruned]"
  messages[0]["content"] = "changed model context"
  result = _envelope(path)
  assert result["turns"][0]["text"] == "Reading."
  assert result["turns"][0]["native_result"] == "original result"


def test_identical_generations_not_deduplicated_and_scaffolding_not_recorded(
    setup_trace,
):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  messages += [{"role": "assistant", "content": "Identical"}] * 2
  messages.extend([
      {
          "role": "assistant",
          "content": "Synthetic",
          "_empty_terminal_sentinel": True,
      },
      {
          "role": "assistant",
          "content": "Retry",
          "_empty_recovery_synthetic": True,
      },
      {"role": "assistant", "content": "", "_thinking_prefill": True},
  ])
  assert _envelope(path)["assistant_turn_count"] == 2


def test_initial_user_override_and_unrecorded_history_rejection(setup_trace):
  module, agent, db, path = setup_trace
  agent._persist_user_message_override = "Original user request"
  agent._persist_user_message_idx = None
  messages = module.start_messages(agent)
  messages.append({"role": "user", "content": "API-only user variant"})
  saved = db.conn.execute(
      "SELECT content FROM multiverse_execution_messages"
  ).fetchone()[0]
  assert saved == "Original user request"
  assert messages[0]["content"] == "API-only user variant"
  agent._persist_user_message_idx = 0
  messages.append({"role": "assistant", "content": "First turn completed"})
  agent._persist_user_message_idx = None
  agent._persist_user_message_override = "Second original request"
  messages = module.start_messages(agent, messages)
  messages.append({"role": "user", "content": "Second API-only variant"})
  saved_users = db.conn.execute(
      "SELECT content FROM multiverse_execution_messages WHERE role='user'"
      " ORDER BY id"
  ).fetchall()
  assert saved_users == [
      ("Original user request",),
      ("Second original request",),
  ]
  agent2 = SimpleNamespace(
      platform="acp", _session_db=db, session_id="unrecorded-root"
  )
  with pytest.raises(RuntimeError, match="unrecorded"):
    module.start_messages(
        agent2, [{"role": "assistant", "content": "Unknown prior execution"}]
    )


def test_failed_recording_is_not_silently_exported(setup_trace, monkeypatch):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  with db.conn:
    db.conn.execute(
        "CREATE TRIGGER deny_message BEFORE INSERT ON"
        " multiverse_execution_messages BEGIN SELECT RAISE(FAIL, 'disk write"
        " failed'); END"
    )
  with pytest.raises(sqlite3.IntegrityError):
    messages.append({"role": "assistant", "content": "Cannot save this"})
  assert _envelope(path)["error"] == "native_trace_recording_failed"


@pytest.mark.parametrize(
    "message",
    [
        "not-a-message",
        {"role": "invalid"},
        {"role": "assistant", "tool_calls": {object()}},
    ],
)
def test_invalid_record_preparation_marks_journal_incomplete(
    setup_trace, message
):
  module, agent, db, path = setup_trace
  messages = module.start_messages(agent)
  with pytest.raises((RuntimeError, TypeError)):
    messages.append(message)
  assert _envelope(path)["error"] == "native_trace_recording_failed"
