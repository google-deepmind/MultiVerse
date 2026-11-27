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

"""OpenCode-specific MCP transport wiring and outcome regressions."""

import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import threading
import time
from unittest.mock import patch

import pytest
import requests

from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.opencode.backend import OpenCodeProtocolError
from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime
from multiverse.harnesses.opencode.backend import start_opencode_backend


def test_start_opencode_uses_streamable_http_mcp_endpoint():
  with tempfile.TemporaryDirectory() as parent:
    workspace = os.path.join(parent, "opencode-harness")
    os.mkdir(workspace)
    with (
        patch(
            "multiverse.harnesses.opencode.backend.create_managed_workspace",
            return_value=workspace,
        ),
        patch(
            "multiverse.harnesses.opencode.backend.setup_opencode_container"
        ) as setup,
        patch(
            "multiverse.harnesses.opencode.backend._wait_for_server",
            return_value=True,
        ),
        patch(
            "multiverse.harnesses.opencode.backend._verify_runtime_catalog_loaded",
        ),
        patch(
            "multiverse.harnesses.opencode.backend._wait_for_mcp",
            return_value=True,
        ),
    ):
      result = start_opencode_backend(
          container_name="opencode-agent",
          port=7102,
          mcp_port=7101,
          action_model="external/model",
          resolved_image_id="sha256:" + "a" * 64,
      )

  assert result == workspace
  assert setup.call_args.kwargs["mcp_url"] == "http://localhost:7101/mcp"


class _Response:

  def __init__(self, payload):
    self.payload = payload
    self.ok = False

  def raise_for_status(self):
    return None

  def json(self):
    return self.payload


class _Client:
  Timeout = TimeoutError

  def __init__(self, payload, *, messages=None, get_ok=True):
    self.payload = payload
    self.messages = [payload] if messages is None else messages
    self.get_ok = get_ok
    self.get_calls = 0

  def post(self, *_args, **_kwargs):
    return _Response(self.payload)

  def get(self, *_args, **_kwargs):
    self.get_calls += 1
    response = _Response(self.messages)
    response.ok = self.get_ok
    return response


def _execute(parts):
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  payload = {
      "info": {
          "id": "assistant-terminal",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "stop",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [*parts, {"type": "text", "text": "done"}],
  }
  return runtime.execute("hello", request_client=_Client(payload)), runtime


def _tool_part(*, status, metadata=None, result=""):
  state = {
      "status": status,
      "input": {"query": "test"},
  }
  if status == "error":
    state["error"] = result
  else:
    state["output"] = result
  if metadata is not None:
    state["metadata"] = metadata
  return {
      "type": "tool",
      "tool": "multiverse_example_search",
      "callID": "call-1",
      "state": state,
  }


def test_rejected_call_tool_marker_is_unresolved_after_a_healthy_final_answer():
  marker = {
      "multiverseMcpTransport": {
          "version": 2,
          "outcome": "rejected",
          "category": "connection",
      }
  }
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  failed_step = {
      "info": {
          "id": "assistant-earlier",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "tool-calls",
          "time": {"created": 8, "completed": 9},
      },
      "parts": [
          _tool_part(
              status="error",
              metadata=marker,
              result="MCP transport request failed",
          ),
      ],
  }
  payload = {
      "info": {
          "id": "assistant-terminal",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "stop",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [{"type": "text", "text": "I recovered and finished"}],
  }

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(payload, messages=[failed_step, payload]),
    )

  assert raised.value.unresolved_failure_record() == {
      "error_kind": "opencode_mcp_transport_failure",
      "provider": "google",
      "phase": "opencode_mcp_transport",
  }
  assert runtime.last_response_diagnostics["mcp_transport_failure"] is True


def test_v2_transport_diagnostic_survives_persisted_window(capsys):
  marker = {
      "multiverseMcpTransport": {
          "version": 2,
          "outcome": "rejected",
          "category": "connection",
          "cause": "Error",
          "code": "ECONNRESET",
      }
  }
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  failed_step = {
      "info": {
          "id": "assistant-earlier",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "tool-calls",
          "time": {"created": 8, "completed": 9},
      },
      "parts": [_tool_part(status="error", metadata=marker, result="hidden")],
  }
  payload = {
      "info": {
          "id": "assistant-terminal",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "stop",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [{"type": "text", "text": "done"}],
  }

  with pytest.raises(UnscoredExecutionError):
    runtime.execute(
        "hello",
        request_client=_Client(payload, messages=[failed_step, payload]),
    )

  expected = {
      "version": 2,
      "category": "connection",
      "cause": "Error",
      "code": "ECONNRESET",
  }
  # The copy into last_response_diagnostics is never read: this path raises
  # before an AIMessage is built, so the structured log line is the evidence
  # that actually survives.
  logged = capsys.readouterr().out
  assert "OpenCode MCP transport diagnostic:" in logged
  assert json.dumps(expected, ensure_ascii=True, sort_keys=True) in logged


@pytest.mark.parametrize(
    "abort_error",
    [None, requests.ConnectionError, requests.exceptions.ChunkedEncodingError],
)
def test_tool_call_timeout_aborts_the_session_mid_turn(abort_error):
  marker = {
      "multiverseMcpTransport": {
          "version": 2,
          "outcome": "rejected",
          "category": "timeout",
          "cause": "McpError",
          "code": "-32001",
      }
  }
  timed_out_step = {
      "info": {
          "id": "assistant-earlier",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "tool-calls",
          "time": {"created": 8, "completed": 9},
      },
      "parts": [
          _tool_part(status="error", metadata=marker, result="timed out")
      ],
  }
  turn_started = threading.Event()
  aborted = threading.Event()
  posts = []

  class _BlockingClient(_Client):

    def post(self, url, *_args, **_kwargs):
      posts.append(url)
      if url.endswith("/abort"):
        aborted.set()
      else:
        turn_started.set()
        aborted.wait(10)
        if abort_error is not None:
          raise abort_error("aborted session ended the request")
      return _Response(self.payload)

    def get(self, *args, **kwargs):
      # The timed-out call exists only once the turn is in flight.
      self.messages = [timed_out_step] if turn_started.is_set() else []
      return super().get(*args, **kwargs)

  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  started = time.monotonic()

  with pytest.raises(TransientInfrastructureError) as raised:
    runtime.execute(
        "hello",
        request_client=_BlockingClient({}, messages=[]),
    )

  assert 0.5 < time.monotonic() - started < 5
  assert raised.value.error_kind == "opencode_mcp_timeout"
  assert posts.count("http://opencode.invalid/session/session-1/abort") == 1
  if abort_error is None:
    assert runtime.last_response_diagnostics["mcp_transport_failure"] is True


def test_timeout_marker_seen_only_at_turn_end_is_the_same_transient():
  marker = {
      "multiverseMcpTransport": {
          "version": 2,
          "outcome": "rejected",
          "category": "timeout",
          "cause": "McpError",
          "code": "-32001",
      }
  }
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  payload = {
      "info": {
          "id": "assistant-terminal",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "stop",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [
          _tool_part(status="error", metadata=marker, result="timed out"),
          {"type": "text", "text": "done"},
      ],
  }

  with pytest.raises(TransientInfrastructureError) as raised:
    runtime.execute("hello", request_client=_Client(payload, get_ok=False))

  assert raised.value.error_kind == "opencode_mcp_timeout"


def test_unavailable_current_turn_window_is_unresolved_not_scored(monkeypatch):
  import multiverse.harnesses.opencode.backend as backend

  monkeypatch.setattr(backend, "OPENCODE_EVIDENCE_DEADLINE_SECONDS", 0.001)
  payload = {
      "info": {
          "id": "assistant-terminal",
          "sessionID": "session-1",
          "role": "assistant",
          "finish": "stop",
          "time": {"created": 10, "completed": 11},
      },
      "parts": [{"type": "text", "text": "apparently healthy"}],
  }
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"

  with pytest.raises(UnscoredExecutionError) as raised:
    runtime.execute(
        "hello",
        request_client=_Client(payload, get_ok=False),
    )

  assert raised.value.unresolved_failure_record() == {
      "error_kind": "opencode_mcp_transport_evidence_unavailable",
      "provider": "google",
      "phase": "opencode_mcp_transport",
  }
  assert (
      runtime.last_response_diagnostics["mcp_transport_evidence_complete"]
      is False
  )


@pytest.mark.parametrize(
    "part",
    [
        _tool_part(
            status="completed",
            metadata={},
            result='{"isError":true,"content":[{"type":"text"}]}',
        ),
        _tool_part(
            status="error",
            result="Invalid tool arguments: query is required",
        ),
    ],
    ids=["normal-mcp-is-error-result", "model-validation-error"],
)
def test_non_transport_tool_errors_remain_scoreable(part):
  result, runtime = _execute([part])

  assert result == "done"
  assert "mcp_transport_failure" not in runtime.last_response_diagnostics


@pytest.mark.parametrize(
    "marker",
    [
        {"version": True, "outcome": "rejected"},
        {"version": 3, "outcome": "rejected", "category": "timeout"},
        {"version": 2, "outcome": "future", "category": "timeout"},
        {
            "version": 2,
            "outcome": "rejected",
            "category": "timeout",
            "extra": "field",
        },
        {"version": 2, "outcome": "rejected", "category": "invented"},
        {
            "version": 2,
            "outcome": "rejected",
            "category": "timeout",
            "cause": "unsafe cause text",
        },
    ],
)
def test_reserved_transport_marker_fails_closed_when_malformed(marker):
  part = _tool_part(
      status="error",
      metadata={"multiverseMcpTransport": marker},
      result="error",
  )

  with pytest.raises(OpenCodeProtocolError) as raised:
    _execute([part])

  assert raised.value.error_kind == "mcp_transport_marker_invalid"


def test_transport_source_patch_is_digest_pinned_and_labeled():
  root = Path(__file__).resolve().parents[4]
  patch_file = (
      root / "docker/patches/opencode/opencode-mcp-transport-outcome.patch"
  )
  dockerfile = (root / "docker/opencode.Dockerfile").read_text(encoding="utf-8")
  digest = hashlib.sha256(patch_file.read_bytes()).hexdigest()

  assert (
      digest
      == "19fc2c0fd148d480f0ff308dc1a2c9f095207af2e70000c5996815580cb7019f"
  )
  assert (
      f'LABEL multiverse.opencode.mcp-transport-patch-sha256="{digest}"'
      in dockerfile
  )
  assert f'"{digest}"' in dockerfile
  assert "bun test test/mcp/multiverse-transport-error.test.ts" in dockerfile


def test_every_applied_patch_is_labeled_with_its_real_digest():
  """A label must name the patch bytes the build actually checked and applied.

  The Gemini label once kept a superseded patch's digest after the patch
  changed, and the GPT-6 Astra patch had no label at all.
  """
  root = Path(__file__).resolve().parents[4]
  dockerfile = (root / "docker/opencode.Dockerfile").read_text(encoding="utf-8")
  checked = dict(
      re.findall(
          r"sha256sum"
          r' /tmp/(opencode-[a-z0-9-]+\.patch)[^\n]*\n\s*"([0-9a-f]{64})"',
          dockerfile,
      )
  )
  labeled = set(
      re.findall(
          r"LABEL"
          r' multiverse\.opencode\.[a-z0-9-]+-patch-sha256="([0-9a-f]{64})"',
          dockerfile,
      )
  )
  applied = set(
      re.findall(
          r"git apply (?:--unidiff-zero )?/tmp/(opencode-[a-z0-9-]+\.patch)",
          dockerfile,
      )
  )

  assert applied and set(checked) == applied
  for name, digest in checked.items():
    patch_bytes = (root / "docker/patches/opencode" / name).read_bytes()
    assert hashlib.sha256(patch_bytes).hexdigest() == digest, name
  assert labeled == set(checked.values())


def test_transport_marker_yields_its_category_diagnostic():
  from multiverse.harnesses.opencode.trace import current_turn_mcp_transport_diagnostics

  part = _tool_part(
      status="error",
      metadata={
          "multiverseMcpTransport": {
              "version": 2,
              "outcome": "rejected",
              "category": "timeout",
          }
      },
  )
  assert current_turn_mcp_transport_diagnostics([part]) == (
      {"version": 2, "category": "timeout"},
  )
