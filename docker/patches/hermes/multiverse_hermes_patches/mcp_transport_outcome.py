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

"""Latch trusted MCP transport failures for the current Hermes turn.

Hermes's pinned MCP handler converts transport exceptions, a disconnected
session, and an open transport circuit breaker into ordinary JSON strings.
Those strings are then fed back to the model and are indistinguishable from a
normal tool result outside Hermes.

The pinned-source hooks installed by ``docker/hermes.Dockerfile`` call this
module only at those exact ownership boundaries. One bounded enum is latched
for the active ``run_conversation`` call and incorporated into MultiVerse's
private terminal sideband by :mod:`multiverse_hermes_patches.terminal_outcome`.

MCP ``CallToolResult.isError`` responses never reach these hooks. JSON-RPC
``INVALID_PARAMS`` and Pydantic validation errors are also deliberately
excluded: they are attributable tool/model outcomes and remain scoreable.
Unknown exceptions at the final transport catch are retained as ``unknown``;
that means public ``unresolved``, never a claim of transient infrastructure.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
from typing import Optional

_LOCK = threading.RLock()
_ACTIVE_CAPTURE: Optional[dict] = None
_SERVER_FAILURE_PROVENANCE: dict[str, dict[str, int | bool]] = {}
_KINDS = frozenset({"timeout", "connection", "auth", "unknown"})
_TRANSPORT_KINDS = frozenset({"timeout", "connection"})


def begin_turn_capture(*, enabled: bool, on_timeout=None) -> object | None:
  """Begin the one MultiVerse turn that may receive MCP failure events.

  ``on_timeout`` is called once, at the first MCP tool-call timeout, to stop
  the turn before the model sees the timeout and makes another call.
  """
  global _ACTIVE_CAPTURE
  if not enabled:
    return None
  with _LOCK:
    if _ACTIVE_CAPTURE is not None:
      raise RuntimeError("overlapping Hermes MCP transport captures")
    token = object()
    _ACTIVE_CAPTURE = {"token": token, "kind": None, "on_timeout": on_timeout}
    return token


def finish_turn_capture(token: object | None) -> Optional[dict[str, str]]:
  """Finish ``token`` and return its bounded terminal failure, if any."""
  global _ACTIVE_CAPTURE
  if token is None:
    return None
  with _LOCK:
    if _ACTIVE_CAPTURE is None or _ACTIVE_CAPTURE.get("token") is not token:
      raise RuntimeError("Hermes MCP transport capture token mismatch")
    kind = _ACTIVE_CAPTURE.get("kind")
    _ACTIVE_CAPTURE = None
  if kind not in _KINDS:
    return None
  return {"kind": kind}


def _latch(kind: str) -> None:
  if kind not in _KINDS:
    raise ValueError(f"invalid Hermes MCP failure kind: {kind!r}")
  with _LOCK:
    if _ACTIVE_CAPTURE is None:
      # Ordinary standalone Hermes does not create MultiVerse's sideband.
      return
    previous = _ACTIVE_CAPTURE.get("kind")
    if previous not in _KINDS:
      _ACTIVE_CAPTURE["kind"] = kind
    elif previous == kind:
      return
    elif previous in _TRANSPORT_KINDS and kind in _TRANSPORT_KINDS:
      # A timeout followed by a broken connection (or vice versa) is still a
      # proven transport failure. Connection is the conservative public
      # classification because it makes no timing claim.
      _ACTIVE_CAPTURE["kind"] = "connection"
    else:
      # Auth, unknown, and transport evidence cannot be collapsed into one
      # more-specific cause without guessing which event contaminated the
      # model's turn.
      _ACTIVE_CAPTURE["kind"] = "unknown"


def _record_server_failure(server_name: str, kind: str) -> None:
  if kind not in _KINDS:
    raise ValueError(f"invalid Hermes MCP failure kind: {kind!r}")
  with _LOCK:
    state = _SERVER_FAILURE_PROVENANCE.setdefault(
        server_name,
        {
            "proven_transport_count": 0,
            "unknown_seen": False,
            "auth_seen": False,
        },
    )
    if kind in _TRANSPORT_KINDS:
      count = int(state["proven_transport_count"])
      # Hermes's breaker threshold is tiny. Saturation keeps this trusted
      # provenance bounded even if a standalone process runs indefinitely.
      state["proven_transport_count"] = min(count + 1, 1_000_000)
    elif kind == "unknown":
      state["unknown_seen"] = True
    elif kind == "auth":
      state["auth_seen"] = True


def reset_server_transport_state(server_name: str) -> None:
  """Mirror Hermes closing one server's circuit after a proven success."""
  with _LOCK:
    _SERVER_FAILURE_PROVENANCE.pop(server_name, None)


def capture_disconnected(server_name: str) -> None:
  """Record the exact ``server/session is absent`` handler branch."""
  _record_server_failure(server_name, "connection")
  _latch("connection")


def capture_auth_failure(server_name: str) -> None:
  """Record exhausted source-owned OAuth recovery without reading prose."""
  _record_server_failure(server_name, "auth")
  _latch("auth")


def capture_circuit_breaker(server_name: str, threshold: int) -> None:
  """Record an open circuit only when transport failures contributed.

  Hermes also increments its circuit for ordinary MCP ``isError`` results.
  A breaker opened exclusively by those scoreable results is therefore not an
  infrastructure signal. A mixed breaker is conservatively ``unknown``;
  only a breaker backed by at least ``threshold`` exact transport failures is
  a proven connection failure.
  """
  with _LOCK:
    state = dict(_SERVER_FAILURE_PROVENANCE.get(server_name, {}))
  count = int(state.get("proven_transport_count", 0))
  unknown_seen = state.get("unknown_seen") is True
  auth_seen = state.get("auth_seen") is True
  if unknown_seen or (auth_seen and count):
    _latch("unknown")
  elif auth_seen:
    _latch("auth")
  elif count >= threshold:
    _latch("connection")
  elif count:
    _latch("unknown")


def _mcp_error_code(error: BaseException) -> Optional[int]:
  try:
    from mcp.shared.exceptions import McpError
  except ImportError:
    return None
  if not isinstance(error, McpError):
    return None
  code = getattr(getattr(error, "error", None), "code", None)
  return code if isinstance(code, int) and not isinstance(code, bool) else 0


def _classify_leaf(error: BaseException) -> Optional[str]:
  # A JSON-RPC response proves that the transport completed. Invalid params is
  # the canonical model/tool-validation case; other protocol errors are not
  # safe to attribute and remain unresolved rather than transient.
  mcp_code = _mcp_error_code(error)
  if mcp_code is not None:
    return None if mcp_code == -32602 else "unknown"

  try:
    from pydantic import ValidationError

    if isinstance(error, ValidationError):
      return None
  except ImportError:
    pass

  if isinstance(error, (TimeoutError, asyncio.TimeoutError)):
    return "timeout"

  try:
    import httpx

    if isinstance(error, httpx.TimeoutException):
      return "timeout"
    if isinstance(error, httpx.TransportError):
      return "connection"
  except ImportError:
    pass

  try:
    import anyio

    if isinstance(
        error,
        (
            anyio.BrokenResourceError,
            anyio.ClosedResourceError,
            anyio.EndOfStream,
        ),
    ):
      return "connection"
  except (AttributeError, ImportError):
    pass

  if isinstance(error, (ConnectionError, EOFError)):
    return "connection"
  return "unknown"


def classify_transport_exception(error: BaseException) -> Optional[str]:
  """Classify source-owned structure without consulting exception prose."""
  if isinstance(error, BaseExceptionGroup):
    kinds = {
        kind
        for nested in error.exceptions
        if (kind := classify_transport_exception(nested)) is not None
    }
    if not kinds:
      return None
    if "unknown" in kinds or len(kinds) > 1:
      return "unknown"
    return next(iter(kinds))
  return _classify_leaf(error)


def capture_exception(server_name: str, error: BaseException) -> Optional[str]:
  """Record and return the bounded kind for one final transport exception."""
  kind = classify_transport_exception(error)
  if kind is None:
    return None
  _record_server_failure(server_name, kind)
  _latch(kind)
  if kind == "timeout":
    _request_turn_stop()
  return kind


def _request_turn_stop() -> None:
  with _LOCK:
    stop = None
    if _ACTIVE_CAPTURE is not None:
      stop = _ACTIVE_CAPTURE.pop("on_timeout", None)
  if stop is None:
    return
  # The latched kind already makes the turn unscored; a failed stop only
  # means the turn runs on until it ends, as before.
  try:
    stop()
  except Exception as error:  # noqa: BLE001
    logging.getLogger(__name__).warning(
        "MCP tool-timeout interrupt failed: %s", type(error).__name__
    )


def request_transport_reset(server_name: str, server, loop) -> bool:
  """Queue teardown of the exact MCP session after a transport failure.

  Hermes runs MCP I/O on its own asyncio loop. Its sync tool handler cannot
  safely mutate the session object directly, but the server lifecycle already
  owns a reconnect event whose normal path closes the current transport before
  constructing a replacement. Queue that event on the owning loop. The
  terminal latch remains authoritative even if reset cannot be requested.
  """
  if not isinstance(server_name, str) or not server_name:
    return False
  reconnect_event = getattr(server, "_reconnect_event", None)
  call_soon_threadsafe = getattr(loop, "call_soon_threadsafe", None)
  is_running = getattr(loop, "is_running", None)
  if (
      reconnect_event is None
      or not callable(getattr(reconnect_event, "set", None))
      or not callable(call_soon_threadsafe)
      or not callable(is_running)
  ):
    return False
  try:
    if not is_running():
      return False
    call_soon_threadsafe(reconnect_event.set)
  except (RuntimeError, TypeError):
    return False
  return True


def install() -> None:
  """Mirror Hermes's successful circuit reset for transport provenance."""
  try:
    from tools import mcp_tool
  except ImportError:
    return
  original = mcp_tool._reset_server_error
  if getattr(original, "_multiverse_mcp_transport_reset_installed", False):
    return

  @functools.wraps(original)
  def _patched(server_name: str) -> None:
    original(server_name)
    reset_server_transport_state(server_name)

  _patched._multiverse_mcp_transport_reset_installed = True
  mcp_tool._reset_server_error = _patched


install()
