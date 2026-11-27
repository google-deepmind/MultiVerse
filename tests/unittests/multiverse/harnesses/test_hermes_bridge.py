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

"""Tests for the in-container Hermes HTTP bridge."""

import asyncio
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from types import ModuleType
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.harnesses.hermes import bridge as hermes_bridge
from multiverse.harnesses.hermes import dispatch_admission


class TestAcpPermissionResponse(unittest.TestCase):

  def test_selects_allow_option_with_discriminated_outcome(self):
    schema = ModuleType("acp.schema")

    class AllowedOutcome:

      def __init__(self, *, outcome, option_id):
        self.outcome = outcome
        self.option_id = option_id

    class RequestPermissionResponse:

      def __init__(self, *, outcome):
        self.outcome = outcome

    schema.AllowedOutcome = AllowedOutcome
    schema.RequestPermissionResponse = RequestPermissionResponse
    acp = ModuleType("acp")
    acp.schema = schema
    options = [
        SimpleNamespace(kind="reject_once", option_id="reject"),
        SimpleNamespace(kind="allow_once", option_id="allow"),
    ]

    with patch.dict(sys.modules, {"acp": acp, "acp.schema": schema}):
      response = asyncio.run(
          hermes_bridge._AccumulatingAcpClient().request_permission(
              options, "session", None
          )
      )

    self.assertIsInstance(response.outcome, AllowedOutcome)
    self.assertEqual(response.outcome.outcome, "selected")
    self.assertEqual(response.outcome.option_id, "allow")


class _FakeRequest:
  """Stand-in for socket.io request used by BaseHTTPRequestHandler.__init__.

  We only need rfile / wfile / minimal accessors; the handler is instantiated
  directly without going through the HTTPServer.
  """

  def makefile(self, mode, *_args, **_kwargs):
    return io.BytesIO() if "b" in mode else io.StringIO()


def _make_handler(body: bytes, path: str = "/chat", method: str = "POST"):
  """Build a _Handler instance bypassing the HTTP server and sockets so we
  can drive the request/response cycle directly in tests."""
  handler = hermes_bridge._Handler.__new__(hermes_bridge._Handler)
  handler.rfile = io.BytesIO(body)
  handler.wfile = io.BytesIO()
  handler.headers = {"Content-Length": str(len(body))}
  handler.path = path
  handler.command = method
  handler.client_address = ("127.0.0.1", 0)
  handler.request_version = "HTTP/1.1"
  handler.requestline = f"{method} {path} HTTP/1.1"

  def _send_response(code, _msg=None):
    handler._status = code

  def _send_header(_k, _v):
    pass

  def _end_headers():
    pass

  handler._status = None
  handler.send_response = _send_response
  handler.send_header = _send_header
  handler.end_headers = _end_headers
  handler.log_message = lambda *a, **kw: None
  return handler


class TestBridgeChatHappyPath(unittest.TestCase):

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_returns_text_on_success(self, mock_run):
    # `_run_hermes_acp` returns `(returncode, text, stderr_msg)`.
    mock_run.return_value = (0, "Paris.\n", "")
    body = json.dumps({"prompt": "What is the capital of France?"}).encode()
    h = _make_handler(body)
    h.do_POST()
    self.assertEqual(h._status, 200)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["text"], "Paris.")
    self.assertEqual(
        response["response_diagnostics"]["terminal_source"],
        "run_conversation_sideband_v3",
    )
    # ACP driver called with the prompt as first positional arg
    args, kwargs = mock_run.call_args
    self.assertEqual(args[0], "What is the capital of France?")

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_persists_trusted_requested_openrouter_route(self, mock_run):
    mock_run.return_value = (0, "Done.\n", "")
    route = {
        "ignore": ["DekaLLM"],
        "quantizations": ["bf16", "fp16"],
    }
    body = json.dumps({"prompt": "hi"}).encode()
    with patch.dict(
        os.environ,
        {"MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": json.dumps(route)},
        clear=False,
    ):
      h = _make_handler(body)
      h.do_POST()

    self.assertEqual(h._status, 200)
    diagnostics = json.loads(h.wfile.getvalue())["response_diagnostics"]
    self.assertEqual(diagnostics["requested_provider"], "openrouter")
    self.assertEqual(diagnostics["requested_provider_routing"], route)

  def test_route_diagnostics_are_empty_for_non_openrouter_run(self):
    with patch.dict(os.environ, {}, clear=True):
      self.assertEqual(
          hermes_bridge._configured_openrouter_route_diagnostics(), {}
      )

  def test_invalid_route_diagnostics_fail_closed(self):
    with patch.dict(
        os.environ,
        {"MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": "not-json"},
        clear=False,
    ):
      with self.assertRaises(RuntimeError):
        hermes_bridge._configured_openrouter_route_diagnostics()

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_timeout_returns_504(self, mock_run):
    # rc=124 is how the ACP driver signals timeout (matches shell convention).
    mock_run.return_value = (124, "", "timed out after 1s")
    body = json.dumps({"prompt": "hi", "timeout_s": 1}).encode()
    h = _make_handler(body)
    h.do_POST()
    self.assertEqual(h._status, 504)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "timeout")
    self.assertEqual(response["timeout_s"], 1)

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_non_zero_exit_returns_500(self, mock_run):
    mock_run.return_value = (1, "", "401 Unauthorized")
    body = json.dumps({"prompt": "hi"}).encode()
    h = _make_handler(body)
    h.do_POST()
    self.assertEqual(h._status, 500)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "non_zero_exit")
    self.assertEqual(response["code"], 1)
    self.assertIn("Unauthorized", response["stderr"])
    self.assertNotIn("failure_disposition", response)

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_execution_terminal_failure_returns_unscored_422(self, mock_run):
    mock_run.return_value = (
        5,
        "harness-generated text must not escape",
        "all_retries_exhausted_no_response",
    )
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())
    h.do_POST()
    self.assertEqual(h._status, 422)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "execution_terminal_failure")
    self.assertEqual(
        response["turn_exit_reason"], "all_retries_exhausted_no_response"
    )
    self.assertNotIn("harness-generated text", json.dumps(response))

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_completed_empty_model_response_returns_model_failure_422(
      self, mock_run
  ):
    mock_run.return_value = (2, "", "actionless_model_response")
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())

    h.do_POST()

    self.assertEqual(h._status, 422)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {
            "error": "model_terminal_failure",
            "turn_exit_reason": "actionless_model_response",
        },
    )

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_invalid_tool_exhaustion_returns_model_failure_422(self, mock_run):
    mock_run.return_value = (
        2,
        "",
        "invalid_tool_call_retries_exhausted",
    )
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())

    h.do_POST()

    self.assertEqual(h._status, 422)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {
            "error": "model_terminal_failure",
            "turn_exit_reason": "invalid_tool_call_retries_exhausted",
        },
    )

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_provider_policy_returns_bounded_unscored_422(self, mock_run):
    mock_run.return_value = (6, "discarded policy text", "provider_policy")
    previous = hermes_bridge._acp_state.get("last_terminal_outcome")
    hermes_bridge._acp_state["last_terminal_outcome"] = {
        "outcome": "provider_policy",
        "provider_terminal_reason": "refusal",
        "sdk_family": "anthropic",
    }
    try:
      h = _make_handler(json.dumps({"prompt": "hi"}).encode())
      h.do_POST()
    finally:
      hermes_bridge._acp_state["last_terminal_outcome"] = previous

    self.assertEqual(h._status, 422)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {
            "error": "provider_policy_block",
            "provider_terminal_reason": "refusal",
            "sdk_family": "anthropic",
        },
    )
    self.assertNotIn("discarded policy text", h.wfile.getvalue().decode())

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_mcp_timeout_returns_typed_503_without_prose(self, mock_run):
    mock_run.return_value = (4, "discarded model text", "timeout")
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())

    h.do_POST()

    self.assertEqual(h._status, 503)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {"error": "mcp_transport_failure", "error_kind": "timeout"},
    )

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_unknown_mcp_transport_returns_unresolved_422(self, mock_run):
    mock_run.return_value = (4, "discarded model text", "unknown")
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())

    h.do_POST()

    self.assertEqual(h._status, 422)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {"error": "mcp_transport_failure", "error_kind": "unknown"},
    )

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_mcp_auth_returns_typed_setup_422_without_prose(self, mock_run):
    mock_run.return_value = (4, "discarded model text", "auth")
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())

    h.do_POST()

    self.assertEqual(h._status, 422)
    self.assertEqual(
        json.loads(h.wfile.getvalue()),
        {"error": "mcp_transport_failure", "error_kind": "auth"},
    )

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_missing_sideband_returns_typed_502(self, mock_run):
    mock_run.return_value = (3, "", "terminal_sideband_record_missing")
    hermes_bridge._acp_state["last_terminal_outcome"] = None
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())
    h.do_POST()
    self.assertEqual(h._status, 502)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "terminal_protocol_failure")
    self.assertEqual(response["error_kind"], "terminal_sideband_record_missing")

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_trusted_provider_envelope_returns_typed_disposition(self, mock_run):
    failure = {
        "disposition": "transient_infra",
        "error_kind": "rate_limit",
        "http_status": 429,
        "phase": "model_call",
        "provider": "anthropic",
    }
    mock_run.return_value = (
        1,
        "",
        hermes_bridge._BRIDGE_DISPOSITION_PREFIX + json.dumps(failure),
    )
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())
    h.do_POST()
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(h._status, 500)
    self.assertEqual(response["failure_disposition"], failure)

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_provider_prose_cannot_create_disposition(self, mock_run):
    mock_run.return_value = (
        1,
        "",
        "provider_rate_limit: API call failed: RateLimitError HTTP 429",
    )
    h = _make_handler(json.dumps({"prompt": "hi"}).encode())
    h.do_POST()
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(h._status, 500)
    self.assertNotIn("failure_disposition", response)


class TestBridgeValidation(unittest.TestCase):

  def test_invalid_json_returns_400(self):
    h = _make_handler(b"not { valid")
    h.do_POST()
    self.assertEqual(h._status, 400)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "invalid_json")

  def test_missing_prompt_returns_400(self):
    h = _make_handler(json.dumps({"foo": "bar"}).encode())
    h.do_POST()
    self.assertEqual(h._status, 400)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "prompt_required")

  def test_unknown_path_returns_404(self):
    h = _make_handler(b"{}", path="/nope")
    h.do_POST()
    self.assertEqual(h._status, 404)


def _seed_state_db(
    profile_dir: str,
    *,
    input_tokens: int = 1153,
    output_tokens: int = 12,
    reasoning_tokens: int = 0,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    api_call_count: int = 1,
    tool_call_count: int = 0,
    message_count: int = 2,
    started_at: float = 1000.0,
) -> str:
  """Create a minimal `state.db` shaped like Hermes' real one so the bridge
  can read native usage. Only the columns the bridge consumes are populated."""
  db_path = os.path.join(profile_dir, "state.db")
  conn = sqlite3.connect(db_path)
  conn.execute("""
    CREATE TABLE sessions (
      id TEXT PRIMARY KEY,
      parent_session_id TEXT,
      started_at REAL NOT NULL,
      ended_at REAL,
      end_reason TEXT,
      message_count INTEGER DEFAULT 0,
      tool_call_count INTEGER DEFAULT 0,
      input_tokens INTEGER DEFAULT 0,
      output_tokens INTEGER DEFAULT 0,
      reasoning_tokens INTEGER DEFAULT 0,
      cache_read_tokens INTEGER DEFAULT 0,
      cache_write_tokens INTEGER DEFAULT 0,
      api_call_count INTEGER DEFAULT 0
    )
  """)
  conn.execute(
      "INSERT INTO sessions (id, started_at, ended_at, message_count,"
      " tool_call_count, input_tokens, output_tokens, reasoning_tokens,"
      " cache_read_tokens, cache_write_tokens, api_call_count)"
      " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
      (
          "s1",
          started_at,
          started_at + 1,
          message_count,
          tool_call_count,
          input_tokens,
          output_tokens,
          reasoning_tokens,
          cache_read_tokens,
          cache_write_tokens,
          api_call_count,
      ),
  )
  conn.commit()
  conn.close()
  return db_path


_MESSAGES_SCHEMA = (
    "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_id TEXT,"
    " role TEXT, content TEXT, tool_call_id TEXT, tool_calls TEXT)"
)

_JOURNAL_SCHEMA = """
  CREATE TABLE IF NOT EXISTS multiverse_execution_sessions (
    session_id TEXT PRIMARY KEY,
    error TEXT NOT NULL DEFAULT ''
  );
  CREATE TABLE IF NOT EXISTS multiverse_execution_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT,
    tool_call_id TEXT,
    tool_calls TEXT,
    execution_session_id TEXT NOT NULL
  );
"""


def _seed_journal(
    profile_dir: str,
    assistant_batches,
    *,
    session_id: str = "s1",
    execution_session_id: str | None = None,
    contents=None,
):
  """Add the execution journal shaped like the Hermes recorder's and insert
  one assistant row per generation. `assistant_batches` is a list of
  generations, each a list of tool-call function names (e.g.
  [["mcp_multiverse_a", "execute_code"], ["mcp_multiverse_b"]]). Names are
  written into the OpenAI-style `tool_calls` JSON column so the bridge's
  `_read_latest_turn_log` can parse and classify them. Call ids are
  `call_<generation>_<index>`, with generations numbered from 1.
  """
  db_path = os.path.join(profile_dir, "state.db")
  conn = sqlite3.connect(db_path)
  conn.executescript(_JOURNAL_SCHEMA)
  conn.execute(
      "INSERT OR IGNORE INTO multiverse_execution_sessions(session_id)"
      " VALUES (?)",
      (session_id,),
  )
  for generation, batch in enumerate(assistant_batches, start=1):
    tool_calls = [
        {
            "id": f"call_{generation}_{i}",
            "type": "function",
            "function": {"name": name, "arguments": json.dumps({"i": i})},
        }
        for i, name in enumerate(batch)
    ]
    conn.execute(
        "INSERT INTO multiverse_execution_messages"
        " (session_id, role, content, tool_calls, execution_session_id)"
        " VALUES (?, 'assistant', ?, ?, ?)",
        (
            session_id,
            contents[generation - 1] if contents else None,
            json.dumps(tool_calls) if tool_calls else None,
            execution_session_id or session_id,
        ),
    )
  conn.commit()
  conn.close()
  return db_path


def _seed_journal_tool_result(
    db_path: str,
    tool_call_id: str,
    content: str,
    *,
    session_id: str = "s1",
):
  """Append one tool-result row to the execution journal."""
  conn = sqlite3.connect(db_path)
  conn.execute(
      "INSERT INTO multiverse_execution_messages"
      " (session_id, role, content, tool_call_id, execution_session_id)"
      " VALUES (?, 'tool', ?, ?, ?)",
      (session_id, content, tool_call_id, session_id),
  )
  conn.commit()
  conn.close()


def _scoped_call_id(native_call_id: str, session_id: str = "s1") -> str:
  """The trace identity of one call: its execution session and native id."""
  return json.dumps([session_id, native_call_id], separators=(",", ":"))


def _read_trace_turns(profile_dir: str) -> list:
  envelope = hermes_bridge._read_latest_turn_log(profile_dir)
  assert envelope["status"] == "ok", envelope
  assert envelope["trace_version"] == 1
  return envelope["turns"]


def _enable_dispatch_admissions(profile_dir: str, records: list[dict]):
  fd, path, nonce = hermes_bridge._create_dispatch_admission(profile_dir)
  hermes_bridge._acp_state.update({
      "dispatch_admission_fd": fd,
      "dispatch_admission_path": path,
      "dispatch_admission_nonce": nonce,
  })
  for record in records:
    candidate = {
        "record_type": dispatch_admission.RECORD_TYPE,
        "record_version": dispatch_admission.RECORD_VERSION,
        "stream_nonce": nonce,
        "session_id": record.get("session_id", "s1"),
        "native_call_id": record["native_call_id"],
        "name": record["name"],
        "source_args_sha256": dispatch_admission.canonical_args_sha256(
            record.get("source_args", {"i": 0})
        ),
        "dispatch_args_sha256": dispatch_admission.canonical_args_sha256(
            record.get("dispatch_args", record.get("source_args", {"i": 0}))
        ),
    }
    os.write(
        fd,
        json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
        + b"\n",
    )


class TestReadLatestUsage(unittest.TestCase):
  """Bridge reads native usage from $HERMES_HOME/state.db.sessions."""

  def test_returns_zeros_when_db_missing(self):
    """Defensive: no state.db (e.g. hermes failed before persisting) → zeros."""
    with tempfile.TemporaryDirectory() as td:
      usage = hermes_bridge._read_latest_usage(td)
      self.assertEqual(usage["input_tokens"], 0)
      self.assertEqual(usage["output_tokens"], 0)
      self.assertEqual(usage["model_calls"], 0)

  def test_returns_real_numbers_from_state_db(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td, input_tokens=1153, output_tokens=12, api_call_count=1)
      usage = hermes_bridge._read_latest_usage(td)
      self.assertEqual(usage["input_tokens"], 1153)
      self.assertEqual(usage["output_tokens"], 12)
      self.assertEqual(usage["model_calls"], 1)
      self.assertEqual(usage["total_tokens"], 1165)

  def test_explicit_root_ignores_unrelated_newest_session(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td, input_tokens=100, output_tokens=10, started_at=1.0)
      # Add a newer session row directly
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "INSERT INTO sessions (id, started_at, ended_at, input_tokens,"
          " output_tokens, api_call_count) VALUES (?, ?, ?, ?, ?, ?)",
          ("s2", 2.0, 3.0, 999, 99, 5),
      )
      conn.commit()
      conn.close()
      usage = hermes_bridge._read_latest_usage(td, "s1")
      self.assertEqual(usage["input_tokens"], 100)
      self.assertEqual(usage["api_call_count"], 1)
      self.assertEqual(usage["model_calls"], 1)

  def test_usage_sums_validated_compression_lineage(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td, input_tokens=100, output_tokens=10, started_at=1.0)
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "UPDATE sessions SET ended_at = 2.0, end_reason = 'compression'"
          " WHERE id = 's1'"
      )
      conn.execute(
          "INSERT INTO sessions (id, parent_session_id, started_at, ended_at,"
          " input_tokens, output_tokens, api_call_count)"
          " VALUES (?, ?, ?, ?, ?, ?, ?)",
          ("compressed-child", "s1", 2.0, 3.0, 200, 20, 2),
      )
      conn.commit()
      conn.close()

      usage = hermes_bridge._read_latest_usage(td, "s1")

      self.assertEqual(usage["input_tokens"], 300)
      self.assertEqual(usage["output_tokens"], 30)
      self.assertEqual(usage["model_calls"], 3)

  def test_reasoning_tokens_added_to_output(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(
          td,
          input_tokens=100,
          output_tokens=50,
          reasoning_tokens=200,
      )
      usage = hermes_bridge._read_latest_usage(td)
      # Reasoning tokens count toward output (matches OpenCode shape).
      self.assertEqual(usage["output_tokens"], 250)

  def test_cached_tokens_counted_toward_full_input(self):
    """Hermes records input_tokens as the NON-cached portion only. The bridge
    must add cache_read/write back so usage reporting counts the full prompt
    regardless of provider context caching."""
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(
          td,
          input_tokens=886,  # non-cached (cache-miss) portion
          output_tokens=10,
          cache_read_tokens=318000,
          cache_write_tokens=918,
      )
      usage = hermes_bridge._read_latest_usage(td)
      self.assertEqual(usage["input_tokens"], 886 + 318000 + 918)
      self.assertEqual(usage["uncached_input_tokens"], 886)
      self.assertEqual(usage["cache_read_tokens"], 318000)
      self.assertEqual(usage["total_tokens"], 886 + 318000 + 918 + 10)


class TestReadLatestTurnLog(unittest.TestCase):
  """Bridge derives parallel-call turn structure from the execution journal."""

  def test_returns_empty_when_db_missing(self):
    with tempfile.TemporaryDirectory() as td:
      envelope = hermes_bridge._read_latest_turn_log(td)
      self.assertEqual(envelope["status"], "unavailable")
      self.assertEqual(envelope["error"], "native_trace_db_missing")

  def test_session_before_its_first_generation_has_an_empty_trace(self):
    """Without a journal, a session with no assistant rows generated nothing."""
    with tempfile.TemporaryDirectory() as td:
      db_path = _seed_state_db(td)
      conn = sqlite3.connect(db_path)
      conn.execute(_MESSAGES_SCHEMA)
      # Rows of other roles and of other sessions are not generations of s1.
      conn.execute(
          "INSERT INTO messages (session_id, role, content)"
          " VALUES ('s1', 'user', 'Read two notes.')"
      )
      conn.execute(
          "INSERT INTO messages (session_id, role, content)"
          " VALUES ('another-session', 'assistant', 'Finished.')"
      )
      conn.commit()
      conn.close()

      for cursor in (-1, 0, 5):
        with self.subTest(after_turn_id=cursor):
          envelope = hermes_bridge._read_latest_turn_log(td, "s1", cursor)

          self.assertEqual(
              envelope,
              {
                  "trace_version": 1,
                  "status": "ok",
                  "session_id": "s1",
                  "latest_turn_id": -1,
                  "assistant_turn_count": 0,
                  "turns": [],
              },
          )

  def test_assistant_rows_without_journal_are_unavailable(self):
    """The messages table holds model context and is never read as the trace."""
    with tempfile.TemporaryDirectory() as td:
      db_path = _seed_state_db(td)
      conn = sqlite3.connect(db_path)
      conn.execute(_MESSAGES_SCHEMA)
      conn.execute(
          "INSERT INTO messages (session_id, role, content, tool_calls)"
          " VALUES ('s1', 'assistant', 'Reading.', ?)",
          (
              json.dumps([{
                  "id": "call_1_0",
                  "function": {"name": "mcp_multiverse_a", "arguments": "{}"},
              }]),
          ),
      )
      conn.commit()
      conn.close()

      envelope = hermes_bridge._read_latest_turn_log(td, "s1")

      self.assertEqual(envelope["status"], "unavailable")
      self.assertEqual(envelope["error"], "native_trace_journal_missing")
      self.assertNotIn("turns", envelope)

  def test_session_without_journal_row_is_unavailable(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_a"]], session_id="another-session")

      envelope = hermes_bridge._read_latest_turn_log(td, "s1")

      self.assertEqual(envelope["status"], "unavailable")
      self.assertEqual(envelope["error"], "native_trace_journal_missing")

  def test_groups_calls_by_generation(self):
    """Each assistant message is one generation (parallel batch). Calls share
    a turn_id within a generation and increment it across generations."""
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [
              ["mcp_multiverse_a", "mcp_multiverse_b"],  # gen 0: parallel pair
              ["mcp_multiverse_c"],  # gen 1: single
          ],
      )
      turns = _read_trace_turns(td)
      self.assertEqual([t["turn_id"] for t in turns], [0, 0, 1])
      self.assertEqual([t["name"] for t in turns], ["a", "b", "c"])

  def test_dispatch_ledger_admits_only_bound_calls(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_a", "mcp_multiverse_b"]])
      try:
        _enable_dispatch_admissions(
            td,
            [{
                "native_call_id": "call_1_0",
                "name": "a",
                "source_args": {"i": 0},
                "dispatch_args": {"i": 0},
            }],
        )
        envelope = hermes_bridge._read_latest_turn_log(td, "s1")
      finally:
        hermes_bridge._close_dispatch_admission()

      self.assertEqual(envelope["trace_version"], 2)
      self.assertEqual(
          [record["kind"] for record in envelope["turns"]],
          ["multiverse", "unadmitted_multiverse"],
      )
      self.assertEqual(
          envelope["turns"][0]["dispatch_args_sha256"],
          dispatch_admission.canonical_args_sha256({"i": 0}),
      )
      self.assertEqual(envelope["turns"][1]["dispatch_args_sha256"], "")

  def test_dispatch_ledger_binding_mismatch_fails_closed(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_a"]])
      try:
        _enable_dispatch_admissions(
            td,
            [{
                "native_call_id": "call_1_0",
                "name": "wrong",
                "source_args": {"i": 0},
            }],
        )
        envelope = hermes_bridge._read_latest_turn_log(td, "s1")
      finally:
        hermes_bridge._close_dispatch_admission()

      self.assertEqual(envelope["status"], "malformed")
      self.assertEqual(
          envelope["error"], "native_trace_admission_binding_mismatch"
      )

  def test_dispatch_ledger_accepts_proven_compression_child(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [["mcp_multiverse_a"]],
          execution_session_id="compressed-child",
      )
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "UPDATE sessions SET ended_at=2.0, end_reason='compression'"
          " WHERE id='s1'"
      )
      conn.execute(
          "INSERT INTO sessions (id, parent_session_id, started_at, ended_at)"
          " VALUES ('compressed-child', 's1', 2.0, 3.0)"
      )
      conn.commit()
      conn.close()
      try:
        _enable_dispatch_admissions(
            td,
            [{
                "native_call_id": "call_1_0",
                "name": "a",
                "session_id": "compressed-child",
                "source_args": {"i": 0},
            }],
        )
        envelope = hermes_bridge._read_latest_turn_log(td, "s1")
      finally:
        hermes_bridge._close_dispatch_admission()

      self.assertEqual(envelope["status"], "ok")
      self.assertEqual(envelope["turns"][0]["kind"], "multiverse")
      self.assertEqual(
          envelope["turns"][0]["native_call_id"],
          _scoped_call_id("call_1_0", "compressed-child"),
      )

  def test_valid_empty_generation_has_an_advancing_envelope(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [[]], contents=["No tool was needed."])

      envelope = hermes_bridge._read_latest_turn_log(td)

      self.assertEqual(envelope["status"], "ok")
      self.assertEqual(envelope["session_id"], "s1")
      self.assertEqual(envelope["assistant_turn_count"], 1)
      self.assertEqual(envelope["latest_turn_id"], 0)
      self.assertEqual(envelope["turns"], [])

  def test_root_trace_ignores_unrelated_newer_session(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_expected"]])
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "INSERT INTO sessions (id, started_at, ended_at) VALUES (?, ?, ?)",
          ("unrelated", 9000.0, 9001.0),
      )
      conn.commit()
      conn.close()
      _seed_journal(td, [["mcp_multiverse_wrong"]], session_id="unrelated")

      envelope = hermes_bridge._read_latest_turn_log(td, "s1")

      self.assertEqual(envelope["session_id"], "s1")
      self.assertEqual(
          [item["name"] for item in envelope["turns"]], ["expected"]
      )

  def test_malformed_calls_are_not_reported_as_valid_empty_trace(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      db_path = _seed_journal(td, [["mcp_multiverse_a"]])
      conn = sqlite3.connect(db_path)
      conn.execute(
          "UPDATE multiverse_execution_messages SET tool_calls = '{'"
          " WHERE role='assistant'"
      )
      conn.commit()
      conn.close()

      envelope = hermes_bridge._read_latest_turn_log(td)

      self.assertEqual(envelope["status"], "malformed")
      self.assertEqual(envelope["error"], "native_trace_calls_invalid")

  def test_preserves_builtin_tools_as_native_evidence(self):
    """Built-ins do not reach MultiVerse, but dropping them would erase the
    evidence needed to prove that the pre-dispatch policy actually denied
    them."""
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [
              ["mcp_multiverse_a", "execute_code", "mcp_multiverse_b"],
              ["execute_code"],  # gen of only built-ins → no turn
              ["mcp_multiverse_c"],
          ],
      )
      turns = _read_trace_turns(td)
      self.assertEqual(
          [t["name"] for t in turns],
          ["a", "execute_code", "b", "execute_code", "c"],
      )
      self.assertEqual(
          [t["kind"] for t in turns],
          [
              "multiverse",
              "native",
              "multiverse",
              "native",
              "multiverse",
          ],
      )
      self.assertEqual([t["turn_id"] for t in turns], [0, 0, 0, 1, 2])

  def test_native_denial_result_is_paired_by_call_id(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      db_path = _seed_journal(td, [["terminal"]])
      hook_denial = (
          "MULTIVERSE_NATIVE_TOOL_DENIED_V1:terminal: Tool 'terminal' is"
          " disabled in this MCP-only evaluation."
      )
      denied = json.dumps({"error": hook_denial})
      _seed_journal_tool_result(db_path, "call_1_0", denied)

      turns = _read_trace_turns(td)

      self.assertEqual(turns[0]["kind"], "native")
      self.assertTrue(turns[0]["native_result_present"])
      self.assertEqual(turns[0]["native_result"], denied)

  def test_strips_mcp_prefix_and_parses_args(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_gridwell_mail_send_email"]])
      turns = _read_trace_turns(td)
      self.assertEqual(turns[0]["name"], "gridwell_mail_send_email")
      self.assertEqual(turns[0]["args"], {"i": 0})
      self.assertEqual(turns[0]["native_call_id"], _scoped_call_id("call_1_0"))

  def test_carries_native_validation_error_result(self):
    """A schema-rejected MCP call is absent from MultiVerse's call log but
    remains first-class native evidence with its Hermes tool result."""
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      db_path = _seed_journal(td, [["mcp_multiverse_messages_send"]])
      _seed_journal_tool_result(db_path, "call_1_0", "Input validation error")

      turns = _read_trace_turns(td)

      self.assertEqual(turns[0]["native_call_id"], _scoped_call_id("call_1_0"))
      self.assertEqual(turns[0]["native_result"], "Input validation error")

  def test_count_includes_multiverse_and_native_audit_records(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [
              ["mcp_multiverse_a", "mcp_multiverse_b", "execute_code"],
              ["mcp_multiverse_c"],
          ],
      )
      turns = _read_trace_turns(td)
      self.assertEqual(len(turns), 4)  # three MCP calls + native evidence


class TestBridgeTurnLogEndpoint(unittest.TestCase):
  """GET /turn_log serves the state.db-derived turn structure."""

  def setUp(self):
    hermes_bridge._acp_state["sid"] = "s1"

  def tearDown(self):
    hermes_bridge._acp_state["sid"] = None

  def test_turn_log_endpoint_returns_turns(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_a", "mcp_multiverse_b"]])
      with patch.object(hermes_bridge, "DEFAULT_PROFILE_DIR", td):
        handler = _make_handler(b"", path="/turn_log", method="GET")
        handler.do_GET()
      self.assertEqual(handler._status, 200)
      payload = json.loads(handler.wfile.getvalue().decode())
      self.assertEqual(payload["status"], "ok")
      self.assertEqual(payload["trace_version"], 1)
      self.assertEqual(payload["session_id"], "s1")
      self.assertEqual([t["name"] for t in payload["turns"]], ["a", "b"])
      self.assertEqual([t["turn_id"] for t in payload["turns"]], [0, 0])

  def test_turn_log_endpoint_returns_only_turns_after_cursor(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [["mcp_multiverse_old"], ["mcp_multiverse_new"]],
      )
      with patch.object(hermes_bridge, "DEFAULT_PROFILE_DIR", td):
        handler = _make_handler(
            b"", path="/turn_log?after_turn_id=0", method="GET"
        )
        handler.do_GET()

    self.assertEqual(handler._status, 200)
    payload = json.loads(handler.wfile.getvalue().decode())
    self.assertEqual(payload["latest_turn_id"], 1)
    self.assertEqual(payload["assistant_turn_count"], 2)
    self.assertEqual(
        [(turn["turn_id"], turn["name"]) for turn in payload["turns"]],
        [(1, "new")],
    )

  def test_turn_log_endpoint_rejects_noncanonical_or_ambiguous_cursors(self):
    invalid_paths = (
        "/turn_log?after_turn_id=",
        "/turn_log?after_turn_id=01",
        "/turn_log?after_turn_id=-2",
        "/turn_log?after_turn_id=0&after_turn_id=1",
        "/turn_log?after_turn_id=0&unexpected=1",
    )
    for path in invalid_paths:
      with self.subTest(path=path):
        handler = _make_handler(b"", path=path, method="GET")
        handler.do_GET()

        self.assertEqual(handler._status, 400)
        payload = json.loads(handler.wfile.getvalue().decode())
        self.assertEqual(payload["status"], "malformed")
        self.assertEqual(payload["error"], "native_trace_cursor_invalid")

  def test_turn_log_cursor_does_not_serialize_consumed_journal_results(self):
    with tempfile.TemporaryDirectory() as td:
      db_path = _seed_state_db(td)
      conn = sqlite3.connect(db_path)
      conn.executescript(_JOURNAL_SCHEMA)
      conn.execute(
          "INSERT INTO multiverse_execution_sessions(session_id) VALUES ('s1')"
      )
      old_call = json.dumps([{
          "id": "old-call",
          "function": {
              "name": "mcp_multiverse_old",
              "arguments": "{}",
          },
      }])
      new_call = json.dumps([{
          "id": "new-call",
          "function": {
              "name": "mcp_multiverse_new",
              "arguments": "{}",
          },
      }])
      conn.executemany(
          "INSERT INTO multiverse_execution_messages"
          " (session_id, role, content, tool_call_id, tool_calls,"
          " execution_session_id) VALUES ('s1', ?, ?, ?, ?, 's1')",
          [
              ("assistant", "old", None, old_call),
              ("tool", "consumed-result" * 100_000, "old-call", None),
              ("assistant", "new", None, new_call),
              ("tool", "fresh-result", "new-call", None),
          ],
      )
      conn.commit()
      conn.close()

      with patch.object(hermes_bridge, "DEFAULT_PROFILE_DIR", td):
        handler = _make_handler(
            b"", path="/turn_log?after_turn_id=0", method="GET"
        )
        handler.do_GET()

    payload_bytes = handler.wfile.getvalue()
    self.assertNotIn(b"consumed-result", payload_bytes)
    self.assertLess(len(payload_bytes), 2_000)
    payload = json.loads(payload_bytes)
    self.assertEqual(
        [(turn["turn_id"], turn["native_result"]) for turn in payload["turns"]],
        [(1, "fresh-result")],
    )

  def test_turn_log_endpoint_does_not_flatten_missing_db_to_empty_success(self):
    with tempfile.TemporaryDirectory() as td:
      with patch.object(hermes_bridge, "DEFAULT_PROFILE_DIR", td):
        handler = _make_handler(b"", path="/turn_log", method="GET")
        handler.do_GET()
    self.assertEqual(handler._status, 503)
    payload = json.loads(handler.wfile.getvalue().decode())
    self.assertEqual(payload["status"], "unavailable")
    self.assertEqual(payload["error"], "native_trace_db_missing")


class TestBridgeChatReturnsUsage(unittest.TestCase):
  """End-to-end: the bridge's /chat response includes native usage."""

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_chat_response_includes_usage(self, mock_run):
    mock_run.return_value = (0, "ok", "")
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td, input_tokens=500, output_tokens=20, api_call_count=2)
      body = json.dumps({"prompt": "hi", "profile_dir": td}).encode()
      h = _make_handler(body)
      h.do_POST()
      response = json.loads(h.wfile.getvalue())
      self.assertEqual(h._status, 200)
      self.assertIn("usage", response)
      self.assertEqual(response["usage"]["input_tokens"], 500)
      self.assertEqual(response["usage"]["output_tokens"], 20)
      self.assertEqual(response["usage"]["model_calls"], 2)
      self.assertEqual(response["usage"]["total_tokens"], 520)


class TestBridgeCurator(unittest.TestCase):
  """`POST /curator` shells out to `hermes curator run`. While running, the
  bridge MUST reject `/chat` so the about-to-be-modified skills catalog
  can't leak into a concurrent sample. This is the load-bearing safety
  invariant — without it, mutation can race the eval loop."""

  def setUp(self):
    # Reset the module-level mutex so tests don't carry state across each
    # other (the bridge process holds it once per run; we're invoking the
    # handler directly in-process).
    hermes_bridge._curator_lock.release_for_test()

  @patch.object(hermes_bridge, "_run_curator")
  def test_post_curator_returns_200_on_success(self, mock_run):
    mock_run.return_value = MagicMock(returncode=0, stdout=b"ok\n", stderr=b"")
    h = _make_handler(b"{}", path="/curator", method="POST")
    h.do_POST()
    self.assertEqual(h._status, 200)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["status"], "ok")
    self.assertEqual(response["usage"]["status"], "reported")
    self.assertEqual(response["usage"]["model_calls"], 0)

  @patch.object(hermes_bridge, "_run_curator")
  def test_post_curator_reports_profile_wide_usage_delta(self, mock_run):
    with tempfile.TemporaryDirectory() as profile:
      db_path = _seed_state_db(
          profile,
          input_tokens=100,
          output_tokens=10,
          reasoning_tokens=2,
          cache_read_tokens=5,
          api_call_count=1,
      )

      def run_curator(_profile_dir, _timeout_s):
        conn = sqlite3.connect(db_path)
        conn.execute(
            "UPDATE sessions SET input_tokens = 130, output_tokens = 17,"
            " reasoning_tokens = 5, cache_read_tokens = 11,"
            " cache_write_tokens = 3, api_call_count = 2"
        )
        conn.commit()
        conn.close()
        return MagicMock(returncode=0, stdout=b"ok\n", stderr=b"")

      mock_run.side_effect = run_curator
      h = _make_handler(
          json.dumps({"profile_dir": profile}).encode(),
          path="/curator",
          method="POST",
      )
      h.do_POST()

    self.assertEqual(h._status, 200)
    usage = json.loads(h.wfile.getvalue())["usage"]
    self.assertEqual(usage["status"], "reported")
    self.assertEqual(usage["source"], "hermes_state_db_profile_delta")
    self.assertEqual(usage["input_tokens"], 39)
    self.assertEqual(usage["output_tokens"], 10)
    self.assertEqual(usage["reasoning_tokens"], 3)
    self.assertEqual(usage["cache_read_tokens"], 6)
    self.assertEqual(usage["cache_write_tokens"], 3)
    self.assertEqual(usage["uncached_input_tokens"], 30)
    self.assertEqual(usage["total_tokens"], 49)
    self.assertEqual(usage["model_calls"], 1)

  @patch.object(hermes_bridge, "_run_curator")
  def test_post_curator_500_on_non_zero_exit(self, mock_run):
    mock_run.return_value = MagicMock(returncode=1, stdout=b"", stderr=b"oh no")
    h = _make_handler(b"{}", path="/curator", method="POST")
    h.do_POST()
    self.assertEqual(h._status, 500)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["error"], "curator_process_failed")
    self.assertEqual(response["code"], 1)
    self.assertEqual(response["stdout"], "")
    self.assertEqual(response["stderr"], "oh no")
    self.assertEqual(response["usage"]["status"], "reported")

  @patch.object(hermes_bridge, "_run_curator")
  def test_curator_stdout_cannot_override_successful_return_code(
      self, mock_run
  ):
    mock_run.return_value = MagicMock(
        returncode=0,
        stdout=b"curator: disabled via config",
        stderr=b"",
    )
    h = _make_handler(b"{}", path="/curator", method="POST")
    h.do_POST()
    self.assertEqual(h._status, 200)

  @patch.object(hermes_bridge, "_run_curator")
  def test_post_curator_504_on_timeout(self, mock_run):
    mock_run.side_effect = subprocess.TimeoutExpired(cmd="x", timeout=1)
    h = _make_handler(
        json.dumps({"timeout_s": 1}).encode(),
        path="/curator",
        method="POST",
    )
    h.do_POST()
    self.assertEqual(h._status, 504)

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_chat_rejected_while_curator_runs(self, mock_run_hermes):
    """Race-safety invariant: /chat returns 503 while /curator is in
    flight so the agent never gets a mid-consolidation skill view."""
    mock_run_hermes.return_value = (0, "ok", "")
    # Simulate curator currently running by acquiring the lock.
    hermes_bridge._curator_lock.acquire()
    try:
      h = _make_handler(
          json.dumps({"prompt": "hi"}).encode(),
          path="/chat",
          method="POST",
      )
      h.do_POST()
      self.assertEqual(h._status, 503)
      response = json.loads(h.wfile.getvalue())
      self.assertEqual(response["error"], "curator_in_progress")
      mock_run_hermes.assert_not_called()
    finally:
      hermes_bridge._curator_lock.release_for_test()

  @patch.object(hermes_bridge, "_run_curator")
  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_in_flight_chat_owns_profile_lock_until_response(
      self, mock_run_hermes, mock_run_curator
  ):
    """A curator cannot slip between chat's held() check and execution."""
    chat_started = threading.Event()
    release_chat = threading.Event()

    def block_chat(*_args, **_kwargs):
      chat_started.set()
      if not release_chat.wait(timeout=2):
        raise AssertionError("test did not release blocked chat")
      return (0, "ok", "")

    mock_run_hermes.side_effect = block_chat
    chat = _make_handler(json.dumps({"prompt": "hi"}).encode())
    chat_thread = threading.Thread(target=chat.do_POST)
    chat_thread.start()
    self.addCleanup(release_chat.set)
    self.assertTrue(chat_started.wait(timeout=2))

    curator = _make_handler(b"{}", path="/curator", method="POST")
    curator.do_POST()
    self.assertEqual(curator._status, 409)
    self.assertEqual(
        json.loads(curator.wfile.getvalue())["error"],
        "curator_already_running",
    )
    mock_run_curator.assert_not_called()

    release_chat.set()
    chat_thread.join(timeout=2)
    self.assertFalse(chat_thread.is_alive())
    self.assertEqual(chat._status, 200)

  @patch.object(hermes_bridge, "_run_hermes_acp")
  @patch.object(hermes_bridge, "_run_curator")
  def test_in_flight_curator_owns_profile_lock_until_response(
      self, mock_run_curator, mock_run_hermes
  ):
    """A chat cannot enter while a real curator request owns the profile."""
    curator_started = threading.Event()
    release_curator = threading.Event()

    def block_curator(*_args, **_kwargs):
      curator_started.set()
      if not release_curator.wait(timeout=2):
        raise AssertionError("test did not release blocked curator")
      return MagicMock(returncode=0, stdout=b"ok\n", stderr=b"")

    mock_run_curator.side_effect = block_curator
    curator = _make_handler(b"{}", path="/curator", method="POST")
    curator_thread = threading.Thread(target=curator.do_POST)
    curator_thread.start()
    self.addCleanup(release_curator.set)
    self.assertTrue(curator_started.wait(timeout=2))

    chat = _make_handler(json.dumps({"prompt": "hi"}).encode())
    chat.do_POST()
    self.assertEqual(chat._status, 503)
    self.assertEqual(
        json.loads(chat.wfile.getvalue())["error"], "curator_in_progress"
    )
    mock_run_hermes.assert_not_called()

    release_curator.set()
    curator_thread.join(timeout=2)
    self.assertFalse(curator_thread.is_alive())
    self.assertEqual(curator._status, 200)

  def test_chat_releases_profile_lock_after_validation_error(self):
    chat = _make_handler(b"not-json")

    chat.do_POST()

    self.assertEqual(chat._status, 400)
    self.assertFalse(hermes_bridge._curator_lock.held())

  @patch.object(hermes_bridge, "_run_hermes_acp")
  def test_chat_releases_profile_lock_when_driver_raises(self, mock_run):
    mock_run.side_effect = RuntimeError("driver failed")
    chat = _make_handler(json.dumps({"prompt": "hi"}).encode())

    with self.assertRaisesRegex(RuntimeError, "driver failed"):
      chat.do_POST()

    self.assertFalse(hermes_bridge._curator_lock.held())

  @patch.object(hermes_bridge, "_run_curator")
  def test_curator_rejected_while_already_running(self, mock_run):
    """A second call gets a structural 409, never a parallel curator run."""
    hermes_bridge._curator_lock.acquire()
    try:
      h = _make_handler(b"{}", path="/curator", method="POST")
      h.do_POST()
      self.assertEqual(h._status, 409)
      mock_run.assert_not_called()
    finally:
      hermes_bridge._curator_lock.release_for_test()


class TestProviderFailureDisposition(unittest.TestCase):
  """Only the validated sideband envelope has provider-skip authority."""

  def test_bridge_parser_rejects_prose_sentinel(self):
    self.assertIsNone(
        hermes_bridge._parse_bridge_provider_disposition(
            "provider_rate_limit: model-authored-looking prose"
        )
    )

  def test_bridge_parser_accepts_only_exact_internal_envelope(self):
    failure = {
        "disposition": "transient_infra",
        "error_kind": "rate_limit",
        "http_status": 429,
        "phase": "model_call",
        "provider": "openai",
    }
    encoded = hermes_bridge._BRIDGE_DISPOSITION_PREFIX + json.dumps(failure)
    self.assertEqual(
        hermes_bridge._parse_bridge_provider_disposition(encoded), failure
    )

  def test_bridge_parser_accepts_structured_google_invalid_key_400(self):
    failure = {
        "disposition": "setup_infra",
        "error_kind": "auth",
        "http_status": 400,
        "phase": "model_call",
        "provider": "google",
    }
    encoded = hermes_bridge._BRIDGE_DISPOSITION_PREFIX + json.dumps(failure)

    self.assertEqual(
        hermes_bridge._parse_bridge_provider_disposition(encoded), failure
    )

  def test_bridge_parser_rejects_prose_derived_usage_quota(self):
    failure = {
        "disposition": "transient_infra",
        "error_kind": "usage_quota",
        "http_status": 400,
        "phase": "model_call",
        "provider": "google",
    }
    encoded = hermes_bridge._BRIDGE_DISPOSITION_PREFIX + json.dumps(failure)

    self.assertIsNone(hermes_bridge._parse_bridge_provider_disposition(encoded))


class TestTerminalOutcomeSideband(unittest.TestCase):

  def tearDown(self):
    hermes_bridge._close_terminal_sideband()

  @staticmethod
  def _record(**overrides):
    return {
        "record_type": "multiverse_hermes_terminal_outcome",
        "record_version": 3,
        "stream_nonce": hermes_bridge._acp_state["sideband_nonce"],
        "root_session_id": "s1",
        "agent_session_id": "s1",
        "turn_index": 0,
        "outcome": "model_response",
        "hermes_turn_exit_reason": "text_response(finish_reason=stop)",
        "completed": True,
        "failed": False,
        "partial": False,
        "interrupted": False,
        "compression_exhausted": False,
        "final_response_shape": "nonempty",
        "response_text": "done",
        "terminal_provider_attempt_ordinal": 7,
        "sdk_family": "openai",
        "provider_response_type": "openai_chat_completion",
        "provider_response_kind": "text_stop",
        "provider_terminal_reason": "stop",
        "provider_has_error": False,
        "provider_content_present": True,
        "provider_context_code": None,
        "provider_failure": None,
        "mcp_failure": None,
        "exception_type": None,
        **overrides,
    }

  def _setup(self, profile_dir):
    fd, path, nonce = hermes_bridge._create_terminal_sideband(profile_dir)
    hermes_bridge._acp_state.update({
        "sideband_fd": fd,
        "sideband_path": path,
        "sideband_nonce": nonce,
        "sideband_offset": 0,
        "next_terminal_turn_index": 0,
    })
    return path

  def test_reads_exact_bound_record(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(self._record()) + "\n")

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "model_response")
      self.assertEqual(record["response_text"], "done")
      self.assertEqual(hermes_bridge._acp_state["next_terminal_turn_index"], 1)
      self.assertEqual(os.path.getsize(path), 0)

  def test_reads_exact_retry_exhaustion_provider_record(self):
    """Consume Hermes 0.15.1's real final-return shape, not only exceptions."""
    provider_failure = {
        "disposition": "transient_infra",
        "error_kind": "rate_limit",
        "http_status": 429,
        "provider": "anthropic",
    }
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="provider_failure",
          hermes_turn_exit_reason="all_retries_exhausted_no_response",
          completed=False,
          failed=False,
          interrupted=False,
          final_response_shape="none",
          response_text=None,
          sdk_family="anthropic",
          provider_response_type="sdk_exception",
          provider_response_kind="provider_error",
          provider_terminal_reason=None,
          provider_has_error=True,
          provider_content_present=None,
          provider_failure=provider_failure,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(consumed["outcome"], "provider_failure")
      self.assertEqual(consumed["provider_failure"], provider_failure)
      self.assertIsNone(consumed["response_text"])

  def test_provider_error_rejects_success_response_type(self):
    provider_failure = {
        "disposition": "transient_infra",
        "error_kind": "rate_limit",
        "http_status": 429,
        "provider": "openai",
    }
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="provider_failure",
          hermes_turn_exit_reason="all_retries_exhausted_no_response",
          completed=False,
          failed=False,
          final_response_shape="none",
          response_text=None,
          provider_response_type="openai_chat_completion",
          provider_response_kind="provider_error",
          provider_terminal_reason=None,
          provider_has_error=True,
          provider_content_present=None,
          provider_failure=provider_failure,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(consumed)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_reads_exact_anthropic_policy_record(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="provider_policy",
          hermes_turn_exit_reason="text_response(finish_reason=content_filter)",
          response_text=None,
          sdk_family="anthropic",
          provider_response_type="anthropic_message",
          provider_response_kind="policy",
          provider_terminal_reason="refusal",
          provider_content_present=True,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(consumed["outcome"], "provider_policy")
      self.assertEqual(consumed["provider_terminal_reason"], "refusal")

  def test_reads_failed_anthropic_refusal_policy_record(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="provider_policy",
          hermes_turn_exit_reason=None,
          completed=False,
          failed=True,
          partial=False,
          interrupted=False,
          final_response_shape="none",
          response_text=None,
          sdk_family="anthropic",
          provider_response_type="anthropic_message",
          provider_response_kind="policy",
          provider_terminal_reason="refusal",
          provider_content_present=False,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(consumed["outcome"], "provider_policy")
      self.assertTrue(consumed["failed"])

  def test_reads_structured_output_limit_record(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="model_output_limit",
          hermes_turn_exit_reason=None,
          completed=False,
          failed=False,
          partial=True,
          interrupted=False,
          final_response_shape="nonempty",
          response_text=None,
          sdk_family="openai",
          provider_response_type="openai_chat_completion",
          provider_response_kind="unknown",
          provider_terminal_reason="length",
          provider_content_present=True,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(consumed["outcome"], "model_output_limit")

  def test_bridge_recomputes_policy_instead_of_trusting_producer_label(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="model_malformed",
          hermes_turn_exit_reason="actionless_model_response",
          final_response_shape="multiverse_empty_sentinel",
          response_text=None,
          sdk_family="google",
          provider_response_type="google_chat_completion",
          provider_response_kind="policy",
          provider_terminal_reason="content_filter",
          provider_content_present=False,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(consumed)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_missing_provider_binding_cannot_claim_model_success(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          terminal_provider_attempt_ordinal=None,
          sdk_family=None,
          provider_response_type=None,
          provider_response_kind=None,
          provider_terminal_reason=None,
          provider_has_error=None,
          provider_content_present=None,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(consumed)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_reads_exact_mcp_transport_record(self):
    for kind in ("timeout", "connection", "auth", "unknown"):
      with self.subTest(kind=kind), tempfile.TemporaryDirectory() as td:
        _seed_state_db(td)
        path = self._setup(td)
        record = self._record(
            outcome="mcp_transport_failure",
            response_text=None,
            mcp_failure={"kind": kind},
        )
        with open(path, "a", encoding="utf-8") as stream:
          stream.write(json.dumps(record) + "\n")

        consumed, error = hermes_bridge._read_terminal_record(
            td, expected_root_session_id="s1"
        )

        self.assertEqual(error, "")
        self.assertEqual(consumed["outcome"], "mcp_transport_failure")
        self.assertEqual(consumed["mcp_failure"], {"kind": kind})
        self.assertIsNone(consumed["response_text"])

  def test_mcp_transport_record_precedes_an_escaping_local_exception(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="mcp_transport_failure",
          hermes_turn_exit_reason=None,
          completed=False,
          failed=True,
          final_response_shape="none",
          response_text=None,
          terminal_provider_attempt_ordinal=None,
          sdk_family=None,
          provider_response_type=None,
          provider_response_kind=None,
          provider_terminal_reason=None,
          provider_has_error=None,
          provider_content_present=None,
          mcp_failure={"kind": "connection"},
          exception_type="builtins.RuntimeError",
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(consumed["outcome"], "mcp_transport_failure")

  def test_mcp_transport_record_rejects_unbounded_or_unknown_payload(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="mcp_transport_failure",
          response_text=None,
          mcp_failure={"kind": "connection", "detail": "untrusted prose"},
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(consumed)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_missing_or_wrong_nonce_fails_closed(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )
      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_missing")

      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(self._record(stream_nonce="wrong")) + "\n")
      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )
      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_success_outcome_requires_completed_flag(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(self._record(completed=False)) + "\n")

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_completed_empty_model_malformed_is_valid_without_model_text(self):
    for reason in (
        "actionless_model_response",
        "text_response(finish_reason=stop)",
    ):
      with self.subTest(reason=reason), tempfile.TemporaryDirectory() as td:
        _seed_state_db(td)
        path = self._setup(td)
        with open(path, "a", encoding="utf-8") as stream:
          stream.write(
              json.dumps(
                  self._record(
                      outcome="model_malformed",
                      hermes_turn_exit_reason=reason,
                      final_response_shape=(
                          "multiverse_empty_sentinel"
                          if reason == "actionless_model_response"
                          else "empty"
                      ),
                      response_text=None,
                      provider_response_kind="empty_stop",
                      provider_content_present=False,
                  )
              )
              + "\n"
          )

        record, error = hermes_bridge._read_terminal_record(
            td, expected_root_session_id="s1"
        )

        self.assertEqual(error, "")
        self.assertEqual(record["outcome"], "model_malformed")
        self.assertIsNone(record["response_text"])

  def test_gemini_malformed_function_call_is_valid_model_malformed(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="model_malformed",
                    hermes_turn_exit_reason="actionless_model_response",
                    final_response_shape="multiverse_empty_sentinel",
                    response_text=None,
                    sdk_family="google",
                    provider_response_type="google_chat_completion",
                    provider_response_kind="malformed_tool_call",
                    provider_terminal_reason="malformed_function_call",
                    provider_content_present=False,
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "model_malformed")
      self.assertEqual(
          record["provider_terminal_reason"], "malformed_function_call"
      )
      self.assertIsNone(record["response_text"])

  def test_gemini_malformed_function_call_with_text_is_still_model_malformed(
      self,
  ):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="model_malformed",
                    hermes_turn_exit_reason="other",
                    final_response_shape="nonempty",
                    response_text=None,
                    sdk_family="google",
                    provider_response_type="google_chat_completion",
                    provider_response_kind="malformed_tool_call",
                    provider_terminal_reason="malformed_function_call",
                    provider_content_present=True,
                )
            )
            + "\n"
        )
      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )
      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "model_malformed")

  def test_invalid_tool_exhaustion_is_valid_incomplete_model_malformed(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="model_malformed",
                    hermes_turn_exit_reason=(
                        "invalid_tool_call_retries_exhausted"
                    ),
                    completed=False,
                    failed=False,
                    partial=True,
                    final_response_shape="none",
                    response_text=None,
                    provider_response_kind="tool_call",
                    provider_terminal_reason="tool_calls",
                    provider_content_present=False,
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "model_malformed")
      self.assertFalse(record["completed"])

  def test_invalid_tool_exhaustion_rejects_completed_terminal_shape(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="model_malformed",
                    hermes_turn_exit_reason=(
                        "invalid_tool_call_retries_exhausted"
                    ),
                    completed=True,
                    failed=False,
                    partial=True,
                    final_response_shape="none",
                    response_text=None,
                    provider_response_kind="tool_call",
                    provider_terminal_reason="tool_calls",
                    provider_content_present=False,
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_context_window_model_outcome_is_valid_without_model_text(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="model_context_window",
                    hermes_turn_exit_reason=None,
                    completed=False,
                    failed=True,
                    compression_exhausted=True,
                    final_response_shape="nonempty",
                    response_text=None,
                    terminal_provider_attempt_ordinal=None,
                    sdk_family=None,
                    provider_response_type=None,
                    provider_response_kind=None,
                    provider_terminal_reason=None,
                    provider_has_error=None,
                    provider_content_present=None,
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "model_context_window")
      self.assertIsNone(record["response_text"])

  def test_context_window_rejects_non_string_final_response_shape(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      record = self._record(
          outcome="model_context_window",
          hermes_turn_exit_reason=None,
          completed=False,
          failed=True,
          compression_exhausted=True,
          final_response_shape="unknown",
          response_text=None,
          terminal_provider_attempt_ordinal=None,
          sdk_family=None,
          provider_response_type=None,
          provider_response_kind=None,
          provider_terminal_reason=None,
          provider_has_error=None,
          provider_content_present=None,
      )
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(record) + "\n")

      consumed, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(consumed)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_empty_model_response_cannot_claim_success(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(self._record(response_text="")) + "\n")

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_early_execution_error_is_valid_without_model_text(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="execution_error",
                    hermes_turn_exit_reason="other",
                    completed=False,
                    failed=True,
                    final_response_shape="none",
                    response_text=None,
                    terminal_provider_attempt_ordinal=None,
                    sdk_family=None,
                    provider_response_type=None,
                    provider_response_kind=None,
                    provider_terminal_reason=None,
                    provider_has_error=None,
                    provider_content_present=None,
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["outcome"], "execution_error")
      self.assertIsNone(record["response_text"])

  def test_execution_error_cannot_smuggle_harness_text_as_model_text(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(
                self._record(
                    outcome="execution_error",
                    hermes_turn_exit_reason="other",
                    completed=False,
                    failed=True,
                    response_text="harness-generated failure prose",
                )
            )
            + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(record)
      self.assertEqual(error, "terminal_sideband_record_malformed")

  def test_accepts_only_validated_compression_leaf(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "UPDATE sessions SET ended_at = 2.0, end_reason = 'compression'"
          " WHERE id = 's1'"
      )
      conn.execute(
          "INSERT INTO sessions (id, parent_session_id, started_at, ended_at)"
          " VALUES (?, ?, ?, ?)",
          ("compressed-child", "s1", 2.0, 3.0),
      )
      conn.execute(
          "INSERT INTO sessions (id, started_at, ended_at) VALUES (?, ?, ?)",
          ("unrelated-newest", 999.0, 1000.0),
      )
      conn.commit()
      conn.close()
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(self._record(agent_session_id="compressed-child")) + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertEqual(error, "")
      self.assertEqual(record["agent_session_id"], "compressed-child")

  def test_rejects_ambiguous_compression_children(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      conn = sqlite3.connect(os.path.join(td, "state.db"))
      conn.execute(
          "UPDATE sessions SET ended_at = 2.0, end_reason = 'compression'"
          " WHERE id = 's1'"
      )
      for child in ("child-a", "child-b"):
        conn.execute(
            "INSERT INTO sessions"
            " (id, parent_session_id, started_at, ended_at)"
            " VALUES (?, ?, ?, ?)",
            (child, "s1", 2.0, 3.0),
        )
      conn.commit()
      conn.close()
      path = self._setup(td)
      with open(path, "a", encoding="utf-8") as stream:
        stream.write(
            json.dumps(self._record(agent_session_id="child-a")) + "\n"
        )

      record, error = hermes_bridge._read_terminal_record(
          td, expected_root_session_id="s1"
      )

      self.assertIsNone(record)
      self.assertEqual(error, "native_trace_compression_lineage_ambiguous")


class TestBridgeHealth(unittest.TestCase):

  def test_healthz_returns_200(self):
    h = _make_handler(b"", path="/healthz", method="GET")
    h.do_GET()
    self.assertEqual(h._status, 200)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["status"], "ok")


class TestBridgeUsageEndpoint(unittest.TestCase):
  """GET /usage exposes live cumulative usage for the budget watchdog."""

  def setUp(self):
    hermes_bridge._acp_state["sid"] = "s1"
    hermes_bridge._acp_state["model_call_completed_calls"] = 0

  def tearDown(self):
    hermes_bridge._acp_state["sid"] = None
    hermes_bridge._acp_state["model_call_completed_calls"] = 0

  @patch.object(hermes_bridge, "_read_latest_usage")
  def test_usage_returns_current_session_stats(self, mock_usage):
    mock_usage.return_value = {"total_tokens": 1234, "model_calls": 5}
    h = _make_handler(b"", path="/usage", method="GET")
    h.do_GET()
    self.assertEqual(h._status, 200)
    response = json.loads(h.wfile.getvalue())
    self.assertEqual(response["usage"]["total_tokens"], 1234)
    self.assertEqual(response["usage"]["model_calls"], 5)

  @patch.object(hermes_bridge, "_read_latest_usage")
  def test_usage_prefers_completed_private_pipe_count(self, mock_usage):
    mock_usage.return_value = {
        "total_tokens": 1234,
        "api_call_count": 13,
        "model_calls": 13,
    }
    hermes_bridge._acp_state["model_call_completed_calls"] = 14

    h = _make_handler(b"", path="/usage", method="GET")
    h.do_GET()

    response = json.loads(h.wfile.getvalue())
    self.assertEqual(h._status, 200)
    self.assertEqual(response["usage"]["model_calls"], 14)
    self.assertEqual(response["usage"]["api_call_count"], 14)
    self.assertEqual(response["usage"]["total_tokens"], 1234)


class TestBridgeAbortEndpoint(unittest.TestCase):
  """POST /abort kills the persistent hermes subprocess (real-time budget
  abort). The subprocess is tracked on the module-level `_acp_state["proc"]`
  of the persistent session."""

  def tearDown(self):
    hermes_bridge._acp_state["proc"] = None

  def test_abort_with_no_active_run(self):
    hermes_bridge._acp_state["proc"] = None
    h = _make_handler(b"", path="/abort", method="POST")
    h.do_POST()
    self.assertEqual(h._status, 200)
    self.assertEqual(json.loads(h.wfile.getvalue())["status"], "no_active_run")

  def test_abort_kills_registered_proc(self):
    # The ACP driver uses asyncio.subprocess.Process which exposes
    # `.returncode` (not `.poll()`). `returncode is None` means still running.
    proc = MagicMock()
    proc.returncode = None  # still running
    hermes_bridge._acp_state["proc"] = proc
    h = _make_handler(b"", path="/abort", method="POST")
    h.do_POST()
    self.assertEqual(h._status, 200)
    self.assertEqual(json.loads(h.wfile.getvalue())["status"], "aborted")
    proc.kill.assert_called_once()

  def test_abort_ignores_already_finished_proc(self):
    proc = MagicMock()
    proc.returncode = 0  # already exited
    hermes_bridge._acp_state["proc"] = proc
    h = _make_handler(b"", path="/abort", method="POST")
    h.do_POST()
    self.assertEqual(json.loads(h.wfile.getvalue())["status"], "no_active_run")
    proc.kill.assert_not_called()


if __name__ == "__main__":
  unittest.main()


class TestTurnLogCarriesAssistantText(unittest.TestCase):
  """Each turn exposes user-facing assistant content as text.
  The harness uses it to reconstruct verifier-visible inter-call narration.
  Reasoning content stays outside the verifier-facing trace."""

  def test_turn_entries_carry_content_text(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(
          td,
          [["mcp_multiverse_a", "mcp_multiverse_b"], ["mcp_multiverse_c"]],
          contents=["Checking both sources.", "Now the calendar."],
      )
      turns = _read_trace_turns(td)
      self.assertEqual(
          [t["text"] for t in turns],
          [
              "Checking both sources.",
              "Checking both sources.",
              "Now the calendar.",
          ],
      )

  def test_null_content_becomes_empty_text(self):
    with tempfile.TemporaryDirectory() as td:
      _seed_state_db(td)
      _seed_journal(td, [["mcp_multiverse_a"]])  # content column NULL
      turns = _read_trace_turns(td)
      self.assertEqual(turns[0]["text"], "")
