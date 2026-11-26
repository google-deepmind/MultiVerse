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

"""Capture MCP transport failures that OpenHands turns into observations.

OpenHands SDK 1.40.1 deliberately converts reconnect, ``call_tool_mcp``, and
synchronous MCP timeout exceptions into model-visible ``MCPToolObservation``
objects.  A normal MCP ``CallToolResult(isError=True)`` is different: it is a
successful protocol exchange carrying an application/tool error and remains a
scoreable part of the trajectory.

This adapter instruments the exception sites before the SDK flattens them.  A
failure is retained only for the currently executing turn and is raised after
``Conversation.run()`` returns, so free-form observation text never becomes
classification authority.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
import importlib
import threading
from typing import Iterator

from multiverse.config import TOOL_CALL_TIMEOUT_SECONDS
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError

_ACTIVE_LATCH_LOCK = threading.Lock()
_ACTIVE_CAPTURE: tuple[OpenHandsMCPTransportFailureLatch, int] | None = None


@dataclass(frozen=True)
class _TransportFailure:
  error_kind: str
  transient: bool


def _exception_chain(error: BaseException) -> Iterator[BaseException]:
  """Yield a bounded, cycle-safe structural exception chain."""
  pending = [error]
  seen: set[int] = set()
  while pending and len(seen) < 8:
    current = pending.pop(0)
    if id(current) in seen:
      continue
    seen.add(id(current))
    yield current
    nested = current.__cause__
    if isinstance(nested, BaseException) and id(nested) not in seen:
      pending.append(nested)


def _is_structured_timeout(error: BaseException) -> bool:
  timeout_types = {
      ("anyio", "TimeoutError"),
      ("httpcore", "ConnectTimeout"),
      ("httpcore", "PoolTimeout"),
      ("httpcore", "ReadTimeout"),
      ("httpcore", "WriteTimeout"),
      ("httpx", "ConnectTimeout"),
      ("httpx", "PoolTimeout"),
      ("httpx", "ReadTimeout"),
      ("httpx", "TimeoutException"),
      ("httpx", "WriteTimeout"),
  }
  return any(
      isinstance(item, TimeoutError)
      or (type(item).__module__, type(item).__name__) in timeout_types
      for item in _exception_chain(error)
  )


def _is_structured_connection_failure(error: BaseException) -> bool:
  connection_types = {
      ("anyio", "BrokenResourceError"),
      ("anyio", "ClosedResourceError"),
      ("anyio", "EndOfStream"),
      ("httpcore", "ConnectError"),
      ("httpcore", "NetworkError"),
      ("httpcore", "ProtocolError"),
      ("httpcore", "ReadError"),
      ("httpcore", "RemoteProtocolError"),
      ("httpcore", "WriteError"),
      ("httpx", "ConnectError"),
      ("httpx", "NetworkError"),
      ("httpx", "ProtocolError"),
      ("httpx", "ReadError"),
      ("httpx", "RemoteProtocolError"),
      ("httpx", "WriteError"),
  }
  return any(
      isinstance(item, ConnectionError)
      or (type(item).__module__, type(item).__name__) in connection_types
      for item in _exception_chain(error)
  )


def _classify_transport_failure(
    stage: str, error: BaseException | None
) -> _TransportFailure:
  if stage == "closed_client":
    return _TransportFailure(
        error_kind="openhands_mcp_client_closed", transient=False
    )
  if stage == "observation_masking":
    return _TransportFailure(
        error_kind="openhands_mcp_observation_masking_failed", transient=False
    )
  assert error is not None
  if stage == "sync_timeout" or _is_structured_timeout(error):
    return _TransportFailure(error_kind="openhands_mcp_timeout", transient=True)
  if _is_structured_connection_failure(error):
    return _TransportFailure(
        error_kind="openhands_mcp_connection_failed", transient=True
    )
  if stage == "executor_boundary":
    return _TransportFailure(
        error_kind="openhands_mcp_executor_failure", transient=False
    )
  if stage == "reconnect":
    return _TransportFailure(
        error_kind="openhands_mcp_reconnect_failed", transient=False
    )
  if stage == "action_conversion":
    return _TransportFailure(
        error_kind="openhands_mcp_action_conversion_failed", transient=False
    )
  if stage == "result_conversion":
    return _TransportFailure(
        error_kind="openhands_mcp_result_conversion_failed", transient=False
    )
  if stage == "secret_expansion":
    return _TransportFailure(
        error_kind="openhands_mcp_secret_expansion_failed", transient=False
    )
  if stage == "request_logging":
    return _TransportFailure(
        error_kind="openhands_mcp_request_logging_failed", transient=False
    )
  # An exception from call_tool_mcp proves that no ordinary MCP result was
  # obtained, but an unknown exception class cannot prove a transient outage.
  return _TransportFailure(
      error_kind="openhands_mcp_call_failed", transient=False
  )


class OpenHandsMCPTransportFailureLatch:
  """Retain the first swallowed MCP transport failure for exactly one turn."""

  def __init__(self) -> None:
    self._lock = threading.Lock()
    self._failure: _TransportFailure | None = None
    self._generation = 0
    self._on_timeout = None
    self._turn_thread = None
    self._timed_out = False

  @contextmanager
  def capture_turn(self, on_timeout=None) -> Iterator[None]:
    """Make this latch the single active capture owner for one SDK turn.

    ``on_timeout`` is called once, at the first MCP tool-call timeout, to stop
    the turn before the model sees the timeout and makes another call.
    """
    global _ACTIVE_CAPTURE
    with self._lock:
      self._generation += 1
      generation = self._generation
      self._failure = None
      self._timed_out = False
      self._on_timeout = on_timeout
      self._turn_thread = threading.current_thread()
    with _ACTIVE_LATCH_LOCK:
      if _ACTIVE_CAPTURE is not None:
        raise HarnessInternalError(
            harness="openhands",
            error_kind="concurrent_mcp_transport_capture",
        )
      _ACTIVE_CAPTURE = (self, generation)
    try:
      yield
    finally:
      with self._lock:
        if generation == self._generation:
          self._on_timeout = None
      with _ACTIVE_LATCH_LOCK:
        if _ACTIVE_CAPTURE == (self, generation):
          _ACTIVE_CAPTURE = None

  def record(
      self, *, generation: int, stage: str, error: BaseException | None
  ) -> None:
    failure = _classify_transport_failure(stage, error)
    stop = None
    with self._lock:
      if generation != self._generation:
        return
      if self._failure is None:
        self._failure = failure
      if failure.error_kind == "openhands_mcp_timeout":
        self._timed_out = True
        stop, self._on_timeout = self._on_timeout, None
        on_turn_thread = threading.current_thread() is self._turn_thread
    if stop is None:
      return
    # The SDK runs tools on the turn thread while it holds the reentrant
    # conversation lock, so stopping there is immediate. From any other thread
    # (the MCP client loop) a direct pause would wait on that lock, so it runs
    # on a daemon thread instead.
    if on_turn_thread:
      _stop_quietly(stop)
    else:
      threading.Thread(target=_stop_quietly, args=(stop,), daemon=True).start()

  def raise_if_timed_out(self) -> None:
    """Raise the tool-call timeout transient if this turn had one."""
    with self._lock:
      timed_out = self._timed_out
    if timed_out:
      raise TransientInfrastructureError(
          error_kind="openhands_mcp_timeout",
          phase="openhands_mcp_transport",
          detail="an OpenHands MCP tool call hit the tool-call timeout",
      )

  def raise_if_failed(self) -> None:
    """Raise the typed, content-free outcome for the captured turn."""
    with self._lock:
      failure = self._failure
    if failure is None:
      return
    detail = (
        "OpenHands converted an MCP transport exception into an observation"
    )
    if failure.transient:
      raise TransientInfrastructureError(
          error_kind=failure.error_kind,
          phase="openhands_mcp_transport",
          detail=detail,
      )
    raise UnscoredExecutionError(
        error_kind=failure.error_kind,
        phase="openhands_mcp_transport",
        detail=detail,
    )


def _stop_quietly(stop) -> None:
  # The latched failure already makes the turn unscored; a failed stop only
  # means the turn runs on until it ends, as before.
  try:
    stop()
  except Exception as error:  # noqa: BLE001
    print(f"OpenHands tool-timeout interrupt failed: {error}")


def _record_active_failure(
    *, stage: str, error: BaseException | None = None
) -> None:
  with _ACTIVE_LATCH_LOCK:
    capture = _ACTIVE_CAPTURE
  if capture is not None:
    latch, generation = capture
    latch.record(generation=generation, stage=stage, error=error)


def _install_async_exception_capture(
    client_class, method_name: str, stage: str
):
  original = getattr(client_class, method_name)
  if getattr(original, "_multiverse_transport_capture", False):
    return

  @wraps(original)
  async def observed(self, *args, **kwargs):
    try:
      return await original(self, *args, **kwargs)
    except Exception as error:
      _record_active_failure(stage=stage, error=error)
      raise

  observed._multiverse_transport_capture = True
  setattr(client_class, method_name, observed)


def _install_sync_timeout_capture(client_class) -> None:
  original = client_class.call_async_from_sync
  if getattr(original, "_multiverse_transport_capture", False):
    return

  @wraps(original)
  def observed(self, *args, **kwargs):
    try:
      return original(self, *args, **kwargs)
    except TimeoutError as error:
      _record_active_failure(stage="sync_timeout", error=error)
      raise

  observed._multiverse_transport_capture = True
  client_class.call_async_from_sync = observed


def _install_closed_client_capture(executor_class) -> None:
  original = executor_class.call_tool
  if getattr(original, "_multiverse_transport_capture", False):
    return

  @wraps(original)
  async def observed(self, *args, **kwargs):
    # This mirrors the exact source-owned branch in OpenHands 1.40.1. It is
    # inspected before the original call because that branch returns an error
    # observation without touching any instrumented MCPClient method.
    client_closed = bool(getattr(self.client, "_closed", False))
    client_disconnected = not self.client.is_connected()
    result = await original(self, *args, **kwargs)
    if client_closed and client_disconnected:
      _record_active_failure(stage="closed_client")
    return result

  observed._multiverse_transport_capture = True
  executor_class.call_tool = observed


def _install_sync_exception_capture(
    owner, method_name: str, stage: str
) -> None:
  original = getattr(owner, method_name)
  if getattr(original, "_multiverse_mcp_execution_capture", False):
    return

  @wraps(original)
  def observed(*args, **kwargs):
    try:
      return original(*args, **kwargs)
    except Exception as error:
      _record_active_failure(stage=stage, error=error)
      raise

  observed._multiverse_mcp_execution_capture = True
  setattr(owner, method_name, observed)


def _install_classmethod_exception_capture(
    owner, method_name: str, stage: str
) -> None:
  descriptor = owner.__dict__[method_name]
  original = descriptor.__func__
  if getattr(original, "_multiverse_mcp_execution_capture", False):
    return

  @wraps(original)
  def observed(cls, *args, **kwargs):
    try:
      return original(cls, *args, **kwargs)
    except Exception as error:
      _record_active_failure(stage=stage, error=error)
      raise

  observed._multiverse_mcp_execution_capture = True
  setattr(owner, method_name, classmethod(observed))


def _install_module_function_capture(module, name: str, stage: str) -> None:
  original = getattr(module, name)
  if getattr(original, "_multiverse_mcp_execution_capture", False):
    return

  @wraps(original)
  def observed(*args, **kwargs):
    try:
      return original(*args, **kwargs)
    except Exception as error:
      _record_active_failure(stage=stage, error=error)
      raise

  observed._multiverse_mcp_execution_capture = True
  setattr(module, name, observed)


def _install_observation_masking_capture(executor_class) -> None:
  original = executor_class._mask_observation
  if getattr(original, "_multiverse_mcp_execution_capture", False):
    return

  @wraps(original)
  def observed(self, observation, conversation=None):
    result = original(self, observation, conversation)
    # In pinned 1.40.1 the only non-None-conversation path returning the exact
    # input object is the catch-all fallback after masking failed. A successful
    # Pydantic model_copy returns a distinct observation.
    if conversation is not None and result is observation:
      _record_active_failure(stage="observation_masking")
    return result

  observed._multiverse_mcp_execution_capture = True
  executor_class._mask_observation = observed


def _install_tool_call_timeout(executor_class) -> None:
  original = executor_class.__init__
  if getattr(original, "_multiverse_tool_call_timeout", False):
    return

  @wraps(original)
  def init(self, *args, **kwargs):
    original(self, *args, **kwargs)
    self.timeout = float(TOOL_CALL_TIMEOUT_SECONDS)

  init._multiverse_tool_call_timeout = True
  executor_class.__init__ = init


def install_openhands_mcp_transport_capture() -> None:
  """Instrument the exact exception sites swallowed by OpenHands 1.40.1."""
  mcp_client = importlib.import_module("openhands.sdk.mcp.client")
  client_class = mcp_client.MCPClient
  _install_async_exception_capture(client_class, "connect", "reconnect")
  _install_async_exception_capture(
      client_class, "call_tool_mcp", "call_tool_mcp"
  )
  _install_sync_timeout_capture(client_class)
  mcp_tool = importlib.import_module("openhands.sdk.mcp.tool")
  _install_tool_call_timeout(mcp_tool.MCPToolExecutor)
  # Agent._execute_action_event catches ValueError around every tool and turns
  # it into a normal AgentErrorEvent. Capture exceptions at the exact MCP
  # executor boundary before that broader agent catch can erase provenance.
  _install_sync_exception_capture(
      mcp_tool.MCPToolExecutor, "__call__", "executor_boundary"
  )
  _install_closed_client_capture(mcp_tool.MCPToolExecutor)
  _install_module_function_capture(
      mcp_tool, "expand_variable_references", "secret_expansion"
  )
  _install_sync_exception_capture(mcp_tool.logger, "debug", "request_logging")
  _install_observation_masking_capture(mcp_tool.MCPToolExecutor)
  definition = importlib.import_module("openhands.sdk.mcp.definition")
  _install_sync_exception_capture(
      definition.MCPToolAction, "model_dump", "action_conversion"
  )
  _install_sync_exception_capture(
      definition.MCPToolAction, "to_mcp_arguments", "action_conversion"
  )
  _install_classmethod_exception_capture(
      definition.MCPToolObservation,
      "from_call_tool_result",
      "result_conversion",
  )


__all__ = [
    "OpenHandsMCPTransportFailureLatch",
    "install_openhands_mcp_transport_capture",
]
