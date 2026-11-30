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

"""Regressions for Hermes's source-owned MCP transport latch."""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
from types import ModuleType

from mcp.shared.exceptions import McpError
from mcp.types import ErrorData
from pydantic import BaseModel
from pydantic import ValidationError
import pytest

_SOURCE = (
    Path(__file__).parents[4]
    / "docker/patches/hermes"
    / "multiverse_hermes_patches"
    / "mcp_transport_outcome.py"
)


def _load_patch(monkeypatch):
  tools = ModuleType("tools")
  tools.__path__ = []
  mcp_tool = ModuleType("tools.mcp_tool")
  reset_calls = []

  def _reset_server_error(server_name):
    reset_calls.append(server_name)

  mcp_tool._reset_server_error = _reset_server_error
  tools.mcp_tool = mcp_tool
  monkeypatch.setitem(sys.modules, "tools", tools)
  monkeypatch.setitem(sys.modules, "tools.mcp_tool", mcp_tool)
  spec = importlib.util.spec_from_file_location(
      "_test_hermes_mcp_transport_outcome", _SOURCE
  )
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module, mcp_tool, reset_calls


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        (TimeoutError("untrusted prose"), "timeout"),
        (ConnectionError("untrusted prose"), "connection"),
        (RuntimeError("untrusted prose"), "unknown"),
    ],
)
def test_exact_final_exception_is_reduced_to_bounded_kind(
    monkeypatch, error, kind
):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)

  assert module.capture_exception("multiverse", error) == kind

  assert module.finish_turn_capture(token) == {"kind": kind}


def test_first_tool_timeout_stops_the_turn_once(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  stops = []
  token = module.begin_turn_capture(
      enabled=True, on_timeout=lambda: stops.append("stop")
  )

  module.capture_exception("multiverse", ConnectionError())
  assert stops == []
  module.capture_exception("multiverse", TimeoutError())
  module.capture_exception("multiverse", TimeoutError())

  assert stops == ["stop"]
  assert module.finish_turn_capture(token) == {"kind": "connection"}


def test_failed_stop_keeps_the_timeout_latched(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)

  def stop():
    raise RuntimeError("interrupt failed")

  token = module.begin_turn_capture(enabled=True, on_timeout=stop)

  assert module.capture_exception("multiverse", TimeoutError()) == "timeout"
  assert module.finish_turn_capture(token) == {"kind": "timeout"}


def test_transport_reset_is_queued_on_the_server_owning_loop(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  callbacks = []

  class Event:

    def set(self):
      callbacks.append("set")

  class Loop:

    @staticmethod
    def is_running():
      return True

    @staticmethod
    def call_soon_threadsafe(callback):
      callbacks.append(callback)

  server = type("Server", (), {"_reconnect_event": Event()})()
  assert module.request_transport_reset("multiverse", server, Loop()) is True
  assert len(callbacks) == 1
  callbacks[0]()
  assert callbacks == [callbacks[0], "set"]


@pytest.mark.parametrize("loop", [None, object()])
def test_transport_reset_fails_closed_when_loop_is_unavailable(
    monkeypatch, loop
):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  server = type(
      "Server",
      (),
      {"_reconnect_event": type("Event", (), {"set": lambda s: None})()},
  )()

  assert module.request_transport_reset("multiverse", server, loop) is False


def test_disconnected_session_is_connection_failure(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)

  module.capture_disconnected("multiverse")

  assert module.finish_turn_capture(token) == {"kind": "connection"}


def test_invalid_params_and_client_validation_remain_scoreable(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  invalid_params = McpError(
      ErrorData(code=-32602, message="model-controlled prose")
  )

  class Args(BaseModel):
    required: int

  try:
    Args.model_validate({"required": "not-an-integer"})
  except ValidationError as error:
    validation_error = error
  else:  # pragma: no cover - Pydantic must reject this fixture.
    raise AssertionError("invalid Pydantic fixture unexpectedly validated")

  module.capture_exception("multiverse", invalid_params)
  module.capture_exception("multiverse", validation_error)

  assert module.finish_turn_capture(token) is None


def test_other_json_rpc_error_is_unresolved_not_transient(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  protocol_error = McpError(ErrorData(code=-32603, message="opaque"))

  module.capture_exception("multiverse", protocol_error)

  assert module.finish_turn_capture(token) == {"kind": "unknown"}


def test_scoreable_errors_cannot_turn_circuit_into_infra(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)

  # Hermes may have opened its own breaker after MCP isError/invalid-params
  # results, but no exact transport event was recorded here.
  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(token) is None


def test_transport_backed_circuit_is_connection_failure(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  for _ in range(3):
    module.capture_disconnected("multiverse")

  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(token) == {"kind": "connection"}


def test_unknown_failures_never_become_connection_at_breaker(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  for _ in range(3):
    module.capture_exception("multiverse", RuntimeError("opaque"))

  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(token) == {"kind": "unknown"}


def test_exhausted_auth_recovery_is_setup_failure(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)

  module.capture_auth_failure("multiverse")

  assert module.finish_turn_capture(token) == {"kind": "auth"}


def test_auth_only_breaker_remains_auth(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  module.capture_auth_failure("multiverse")

  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(token) == {"kind": "auth"}


def test_mixed_auth_and_transport_breaker_is_unresolved(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)
  token = module.begin_turn_capture(enabled=True)
  module.capture_auth_failure("multiverse")
  module.capture_disconnected("multiverse")

  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(token) == {"kind": "unknown"}


def test_success_reset_clears_transport_breaker_provenance(monkeypatch):
  module, mcp_tool, reset_calls = _load_patch(monkeypatch)
  first = module.begin_turn_capture(enabled=True)
  module.capture_disconnected("multiverse")
  assert module.finish_turn_capture(first) == {"kind": "connection"}

  mcp_tool._reset_server_error("multiverse")
  second = module.begin_turn_capture(enabled=True)
  module.capture_circuit_breaker("multiverse", threshold=3)

  assert reset_calls == ["multiverse"]
  assert module.finish_turn_capture(second) is None


def test_success_reset_clears_auth_and_unknown_provenance(monkeypatch):
  module, mcp_tool, _reset_calls = _load_patch(monkeypatch)
  first = module.begin_turn_capture(enabled=True)
  module.capture_auth_failure("multiverse")
  module.capture_exception("multiverse", RuntimeError("opaque"))
  assert module.finish_turn_capture(first) == {"kind": "unknown"}

  mcp_tool._reset_server_error("multiverse")
  second = module.begin_turn_capture(enabled=True)
  module.capture_circuit_breaker("multiverse", threshold=3)

  assert module.finish_turn_capture(second) is None


def test_standalone_hermes_capture_is_noop(monkeypatch):
  module, _mcp_tool, _reset_calls = _load_patch(monkeypatch)

  token = module.begin_turn_capture(enabled=False)
  module.capture_disconnected("multiverse")

  assert token is None
  assert module.finish_turn_capture(token) is None
