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

"""Regressions for the OpenHands MCP exception-to-observation boundary."""

from __future__ import annotations

import asyncio
import importlib
import inspect
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openhands.transport import install_openhands_mcp_transport_capture
from multiverse.harnesses.openhands.transport import OpenHandsMCPTransportFailureLatch


def test_pinned_sdk_methods_are_instrumented_without_signature_drift():
  mcp_client = pytest.importorskip("openhands.sdk.mcp.client")
  mcp_tool = importlib.import_module("openhands.sdk.mcp.tool")
  methods = ("connect", "call_tool_mcp", "call_async_from_sync")
  before = {
      name: inspect.signature(getattr(mcp_client.MCPClient, name))
      for name in methods
  }
  executor_before = inspect.signature(mcp_tool.MCPToolExecutor.call_tool)
  executor_call_before = inspect.signature(mcp_tool.MCPToolExecutor.__call__)

  install_openhands_mcp_transport_capture()

  assert all(
      getattr(
          getattr(mcp_client.MCPClient, name),
          "_multiverse_transport_capture",
          False,
      )
      for name in methods
  )
  assert {
      name: inspect.signature(getattr(mcp_client.MCPClient, name))
      for name in methods
  } == before
  assert getattr(
      mcp_tool.MCPToolExecutor.call_tool,
      "_multiverse_transport_capture",
      False,
  )
  assert (
      inspect.signature(mcp_tool.MCPToolExecutor.call_tool) == executor_before
  )
  assert getattr(
      mcp_tool.MCPToolExecutor.__call__,
      "_multiverse_mcp_execution_capture",
      False,
  )
  assert (
      inspect.signature(mcp_tool.MCPToolExecutor.__call__)
      == executor_call_before
  )
  assert mcp_tool.MCPToolExecutor("tool", object()).timeout == 360.0


def test_pinned_sdk_reconnect_exception_is_captured_before_observation():
  mcp_client = pytest.importorskip("openhands.sdk.mcp.client")
  install_openhands_mcp_transport_capture()

  class DisconnectedClient:

    async def __aenter__(self):
      raise RuntimeError("exact SDK connect source wraps this exception")

  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    with pytest.raises(Exception):
      asyncio.run(mcp_client.MCPClient.connect(DisconnectedClient()))

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_mcp_reconnect_failed",
      "phase": "openhands_mcp_transport",
  }


def test_pinned_sdk_call_tool_result_is_error_remains_scoreable():
  mcp_client = pytest.importorskip("openhands.sdk.mcp.client")
  mcp_types = pytest.importorskip("mcp.types")
  install_openhands_mcp_transport_capture()
  result = mcp_types.CallToolResult(
      content=[mcp_types.TextContent(type="text", text="validation failed")],
      isError=True,
  )

  class Transport:

    @staticmethod
    def get_session_id():
      return "test-session"

  class Session:

    async def call_tool(self, **kwargs):
      del kwargs
      return result

  class ConnectedClient:
    name = "multiverse"
    transport = Transport()
    session = Session()
    _progress_handler = None
    _session_state = SimpleNamespace(session_task=None)

    async def _await_with_session_monitoring(self, coroutine):
      return await coroutine

  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    returned = asyncio.run(
        mcp_client.MCPClient.call_tool_mcp(
            ConnectedClient(), "tool", {"bad": "arg"}
        )
    )

  assert returned is result
  latch.raise_if_failed()


def test_pinned_sdk_closed_client_observation_is_captured():
  mcp_tool = pytest.importorskip("openhands.sdk.mcp.tool")
  install_openhands_mcp_transport_capture()

  class ClosedClient:
    _closed = True

    @staticmethod
    def is_connected():
      return False

  executor = mcp_tool.MCPToolExecutor(tool_name="tool", client=ClosedClient())
  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    observation = asyncio.run(executor.call_tool(object()))

  assert observation.is_error is True
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "openhands_mcp_client_closed"


@pytest.fixture
def instrumented_client(monkeypatch):
  hooks = SimpleNamespace(secret_error=None, logger_error=None)

  class FakeMCPClient:

    def __init__(self):
      self.connect_result = None
      self.connect_error = None
      self.call_result = None
      self.call_error = None
      self.sync_result = None
      self.sync_error = None
      self.connection_check_error = None

    async def connect(self):
      if self.connect_error is not None:
        raise self.connect_error
      return self.connect_result

    async def call_tool_mcp(self, name, arguments):
      del name, arguments
      if self.call_error is not None:
        raise self.call_error
      return self.call_result

    def call_async_from_sync(self, awaitable_or_fn, *args, timeout, **kwargs):
      del awaitable_or_fn, args, timeout, kwargs
      if self.sync_error is not None:
        raise self.sync_error
      return self.sync_result

    def is_connected(self):
      if self.connection_check_error is not None:
        raise self.connection_check_error
      return not bool(getattr(self, "_closed", False))

  class FakeMCPToolExecutor:

    def __init__(self, client):
      self.client = client
      self.executor_error = None
      self.executor_result = SimpleNamespace(is_error=False)

    def __call__(self, action, conversation=None):
      del action, conversation
      self.client.is_connected()
      if self.executor_error is not None:
        raise self.executor_error
      return self.executor_result

    async def call_tool(self, action):
      if not self.client.is_connected() and self.client._closed:
        return SimpleNamespace(is_error=True, source="closed_client")
      return await self.client.call_tool_mcp(
          "tool", getattr(action, "data", {})
      )

    def _mask_observation(self, observation, conversation=None):
      del conversation
      return observation

  class FakeMCPToolAction:

    def __init__(self):
      self.model_dump_error = None
      self.arguments_error = None

    def model_dump(self):
      if self.model_dump_error is not None:
        raise self.model_dump_error
      return {}

    def to_mcp_arguments(self):
      if self.arguments_error is not None:
        raise self.arguments_error
      return {}

  class FakeMCPToolObservation:

    conversion_error = None

    @classmethod
    def from_call_tool_result(cls, tool_name, result):
      del tool_name
      if cls.conversion_error is not None:
        raise cls.conversion_error
      return result

  def expand_variable_references(value, **_kwargs):
    if hooks.secret_error is not None:
      raise hooks.secret_error
    return value

  def debug(*_args, **_kwargs):
    if hooks.logger_error is not None:
      raise hooks.logger_error

  client_module = ModuleType("openhands.sdk.mcp.client")
  client_module.MCPClient = FakeMCPClient
  tool_module = ModuleType("openhands.sdk.mcp.tool")
  tool_module.MCPToolExecutor = FakeMCPToolExecutor
  tool_module.expand_variable_references = expand_variable_references
  tool_module.logger = SimpleNamespace(debug=debug)
  definition_module = ModuleType("openhands.sdk.mcp.definition")
  definition_module.MCPToolAction = FakeMCPToolAction
  definition_module.MCPToolObservation = FakeMCPToolObservation
  monkeypatch.setitem(sys.modules, "openhands.sdk.mcp.client", client_module)
  monkeypatch.setitem(sys.modules, "openhands.sdk.mcp.tool", tool_module)
  monkeypatch.setitem(
      sys.modules, "openhands.sdk.mcp.definition", definition_module
  )
  install_openhands_mcp_transport_capture()
  return SimpleNamespace(
      client_class=FakeMCPClient,
      executor_class=FakeMCPToolExecutor,
      action_class=FakeMCPToolAction,
      observation_class=FakeMCPToolObservation,
      tool_module=tool_module,
      hooks=hooks,
  )


def _assert_transient(latch, *, error_kind):
  with pytest.raises(TransientInfrastructureError) as caught:
    latch.raise_if_failed()
  assert caught.value.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": error_kind,
      "phase": "openhands_mcp_transport",
  }


def test_generic_reconnect_exception_is_unresolved_not_transient(
    instrumented_client,
):
  error_type = type("MCPError", (RuntimeError,), {})
  error_type.__module__ = "openhands.sdk.mcp.exceptions"
  original = error_type("source exception text is not classification input")
  client = instrumented_client.client_class()
  client.connect_error = original
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(RuntimeError) as caught:
      asyncio.run(client.connect())
    assert caught.value is original

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "openhands_mcp_reconnect_failed"


def test_unknown_reconnect_exception_is_unresolved(instrumented_client):
  client = instrumented_client.client_class()
  client.connect_error = ValueError("unknown reconnect failure")
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(ValueError):
      asyncio.run(client.connect())

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_mcp_reconnect_failed",
      "phase": "openhands_mcp_transport",
  }


def test_reconnect_trusts_explicit_cause_not_suppressed_context(
    instrumented_client,
):
  explicit = RuntimeError("wrapper")
  explicit.__cause__ = ConnectionError("source connection failure")
  client = instrumented_client.client_class()
  client.connect_error = explicit
  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    with pytest.raises(RuntimeError):
      asyncio.run(client.connect())
  _assert_transient(latch, error_kind="openhands_mcp_connection_failed")

  try:
    raise ConnectionError("already handled")
  except ConnectionError:
    try:
      raise RuntimeError("separate local bug") from None
    except RuntimeError as error:
      suppressed = error
  client.connect_error = suppressed
  with latch.capture_turn():
    with pytest.raises(RuntimeError):
      asyncio.run(client.connect())
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "openhands_mcp_reconnect_failed"


def test_call_tool_connection_exception_is_typed_transient(
    instrumented_client,
):
  original = ConnectionError("connection prose is not classification input")
  client = instrumented_client.client_class()
  client.call_error = original
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(ConnectionError) as caught:
      asyncio.run(client.call_tool_mcp("tool", {}))
    assert caught.value is original

  _assert_transient(latch, error_kind="openhands_mcp_connection_failed")


def test_unknown_call_tool_exception_is_unresolved_not_transient(
    instrumented_client,
):
  client = instrumented_client.client_class()
  client.call_error = ValueError("unknown source failure")
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(ValueError):
      asyncio.run(client.call_tool_mcp("tool", {}))

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_mcp_call_failed",
      "phase": "openhands_mcp_transport",
  }


def test_synchronous_executor_timeout_is_latched_as_transient(
    instrumented_client,
):
  original = TimeoutError("timeout prose is not classification input")
  client = instrumented_client.client_class()
  client.sync_error = original
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(TimeoutError) as caught:
      client.call_async_from_sync(object(), timeout=5)
    assert caught.value is original

  _assert_transient(latch, error_kind="openhands_mcp_timeout")


def test_first_tool_timeout_stops_the_turn_once(instrumented_client):
  client = instrumented_client.client_class()
  latch = OpenHandsMCPTransportFailureLatch()
  stops = []

  with latch.capture_turn(on_timeout=lambda: stops.append("stop")):
    client.call_error = ConnectionError("not a timeout")
    with pytest.raises(ConnectionError):
      asyncio.run(client.call_tool_mcp("tool", {}))
    assert stops == []
    client.sync_error = TimeoutError()
    for _ in range(2):
      with pytest.raises(TimeoutError):
        client.call_async_from_sync(object(), timeout=5)

  assert stops == ["stop"]
  _assert_transient(latch, error_kind="openhands_mcp_connection_failed")
  with pytest.raises(TransientInfrastructureError) as caught:
    latch.raise_if_timed_out()
  assert caught.value.error_kind == "openhands_mcp_timeout"

  with latch.capture_turn():
    pass
  latch.raise_if_timed_out()


def test_closed_mcp_client_is_unresolved_even_without_an_exception(
    instrumented_client,
):
  client = instrumented_client.client_class()
  client._closed = True
  executor = instrumented_client.executor_class(client)
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    observation = asyncio.run(executor.call_tool(SimpleNamespace(data={})))

  assert observation.is_error is True
  assert observation.source == "closed_client"
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_mcp_client_closed",
      "phase": "openhands_mcp_transport",
  }


def test_normal_mcp_is_error_result_is_not_latched(instrumented_client):
  # OpenHands turns this protocol-success/application-error result into an
  # MCPToolObservation too, but no exception crossed the transport boundary.
  result = SimpleNamespace(isError=True, content=["validation failed"])
  client = instrumented_client.client_class()
  client.call_result = result
  executor = instrumented_client.executor_class(client)
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    returned = asyncio.run(
        executor.call_tool(SimpleNamespace(data={"bad": "arg"}))
    )

  assert returned is result
  latch.raise_if_failed()


def test_inner_agent_value_error_catch_cannot_hide_mcp_executor_failure(
    instrumented_client,
):
  """Mirror Agent._execute_action_event's ValueError-to-event conversion."""
  client = instrumented_client.client_class()
  client.connection_check_error = ValueError(
      "MCP client connectivity check failed"
  )
  executor = instrumented_client.executor_class(client)
  latch = OpenHandsMCPTransportFailureLatch()

  def agent_tool_runner():
    try:
      return executor(object(), conversation=object())
    except ValueError:
      return SimpleNamespace(kind="AgentErrorEvent")

  with latch.capture_turn():
    event = agent_tool_runner()

  assert event.kind == "AgentErrorEvent"
  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.unresolved_failure_record() == {
      "error_kind": "openhands_mcp_executor_failure",
      "phase": "openhands_mcp_transport",
  }


def test_normal_mcp_executor_return_is_not_latched(instrumented_client):
  executor = instrumented_client.executor_class(
      instrumented_client.client_class()
  )
  executor.executor_result = SimpleNamespace(is_error=True)
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    result = executor(object(), conversation=object())

  assert result.is_error is True
  latch.raise_if_failed()


@pytest.mark.parametrize(
    ("method_name", "error_kind"),
    [
        ("model_dump", "openhands_mcp_action_conversion_failed"),
        ("to_mcp_arguments", "openhands_mcp_action_conversion_failed"),
    ],
)
def test_action_conversion_failure_is_unresolved(
    instrumented_client, method_name, error_kind
):
  action = instrumented_client.action_class()
  attribute = (
      "model_dump_error" if method_name == "model_dump" else "arguments_error"
  )
  setattr(action, attribute, RuntimeError("internal conversion failure"))
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    with pytest.raises(RuntimeError):
      getattr(action, method_name)()

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == error_kind


def test_result_conversion_failure_is_unresolved(instrumented_client):
  observation = instrumented_client.observation_class
  observation.conversion_error = TypeError("bad result structure")
  latch = OpenHandsMCPTransportFailureLatch()
  try:
    with latch.capture_turn():
      with pytest.raises(TypeError):
        observation.from_call_tool_result("tool", object())
  finally:
    observation.conversion_error = None

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "openhands_mcp_result_conversion_failed"


@pytest.mark.parametrize(
    ("hook_name", "invoke", "error_kind"),
    [
        (
            "secret_error",
            lambda fixture: fixture.tool_module.expand_variable_references({}),
            "openhands_mcp_secret_expansion_failed",
        ),
        (
            "logger_error",
            lambda fixture: fixture.tool_module.logger.debug("request"),
            "openhands_mcp_request_logging_failed",
        ),
    ],
)
def test_swallowed_mcp_helper_failure_is_unresolved(
    instrumented_client, hook_name, invoke, error_kind
):
  setattr(
      instrumented_client.hooks,
      hook_name,
      RuntimeError("internal helper failure"),
  )
  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    with pytest.raises(RuntimeError):
      invoke(instrumented_client)

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == error_kind


def test_masking_fallback_identity_is_unresolved(instrumented_client):
  executor = instrumented_client.executor_class(
      instrumented_client.client_class()
  )
  observation = object()
  latch = OpenHandsMCPTransportFailureLatch()

  with latch.capture_turn():
    assert executor._mask_observation(observation, object()) is observation

  with pytest.raises(UnscoredExecutionError) as caught:
    latch.raise_if_failed()
  assert caught.value.error_kind == "openhands_mcp_observation_masking_failed"


def test_failure_does_not_contaminate_the_next_turn(instrumented_client):
  client = instrumented_client.client_class()
  client.call_error = ConnectionError("first turn")
  latch = OpenHandsMCPTransportFailureLatch()
  with latch.capture_turn():
    with pytest.raises(ConnectionError):
      asyncio.run(client.call_tool_mcp("tool", {}))
  _assert_transient(latch, error_kind="openhands_mcp_connection_failed")

  client.call_error = None
  client.call_result = SimpleNamespace(isError=False)
  with latch.capture_turn():
    asyncio.run(client.call_tool_mcp("tool", {}))
  latch.raise_if_failed()


def test_installation_is_idempotent(instrumented_client):
  first = {
      name: getattr(instrumented_client.client_class, name)
      for name in ("connect", "call_tool_mcp", "call_async_from_sync")
  }
  first_executor = instrumented_client.executor_class.call_tool
  first_executor_call = instrumented_client.executor_class.__call__

  install_openhands_mcp_transport_capture()

  assert {
      name: getattr(instrumented_client.client_class, name) for name in first
  } == first
  assert instrumented_client.executor_class.call_tool is first_executor
  assert instrumented_client.executor_class.__call__ is first_executor_call
