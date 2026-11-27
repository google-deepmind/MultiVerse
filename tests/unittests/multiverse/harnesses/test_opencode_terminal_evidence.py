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

"""Exact-ID and hard-deadline regressions for OpenCode terminal evidence."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
import requests

from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.opencode import backend
from multiverse.harnesses.opencode import evidence
from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime
from multiverse.harnesses.opencode.evidence import OPENCODE_EVIDENCE_DEADLINE_SECONDS
from multiverse.harnesses.opencode.evidence import OpenCodeEvidenceFetch
from multiverse.harnesses.opencode.evidence import OpenCodeEvidenceResult
from multiverse.harnesses.opencode.evidence import OpenCodeProtocolError
from multiverse.harnesses.opencode.evidence import poll_opencode_terminal_evidence
from multiverse.harnesses.opencode.evidence import validate_opencode_terminal_envelope


def _assistant(
    message_id: str,
    *,
    finish: str | None = "stop",
    error: dict | None = None,
    complete: bool = True,
    parts: list[dict] | None = None,
) -> dict:
  info = {
      "id": message_id,
      "sessionID": "session-1",
      "role": "assistant",
      "time": {"created": 10},
      "tokens": {"total": 7},
  }
  if complete:
    info["time"]["completed"] = 11
  if finish is not None:
    info["finish"] = finish
  if error is not None:
    info["error"] = error
  return {
      "info": info,
      "parts": (
          parts
          if parts is not None
          else [
              {"type": "step-start"},
              {"type": "text", "text": "done"},
              {"type": "step-finish"},
          ]
      ),
  }


def _mcp_rejection_part() -> dict:
  return {
      "type": "tool",
      "tool": "multiverse_example_search",
      "callID": "call-1",
      "state": {
          "status": "error",
          "input": {"query": "test"},
          "error": "MCP transport request failed",
          "metadata": {
              "multiverseMcpTransport": {
                  "version": 2,
                  "outcome": "rejected",
                  "category": "connection",
              }
          },
      },
  }


class _FakeClock:

  def __init__(self):
    self.now = 0.0

  def __call__(self) -> float:
    return self.now

  async def sleep(self, seconds: float) -> None:
    self.now += seconds
    await asyncio.sleep(0)


class _SequenceFetch:

  def __init__(self, clock: _FakeClock, windows: list[list[dict]]):
    self.clock = clock
    self.windows = windows
    self.calls: list[float] = []

  async def __call__(self) -> OpenCodeEvidenceFetch:
    self.calls.append(self.clock())
    index = min(len(self.calls) - 1, len(self.windows) - 1)
    return OpenCodeEvidenceFetch(
        messages=self.windows[index],
        category="ok",
    )


class _BytesContent:

  def __init__(self, body: bytes):
    self.body = body
    self.position = 0

  async def read(self, size: int) -> bytes:
    chunk = self.body[self.position : self.position + size]
    self.position += len(chunk)
    return chunk


def _poll_with_fake_time(
    windows: list[list[dict]],
    *,
    deadline: float = 0.2,
):
  clock = _FakeClock()
  fetch = _SequenceFetch(clock, windows)
  terminal = validate_opencode_terminal_envelope(
      _assistant("assistant-terminal")
  )
  result = asyncio.run(
      poll_opencode_terminal_evidence(
          url="http://opencode.invalid/session/session-1/message",
          assistant_base=0,
          terminal=terminal,
          deadline=deadline,
          fetch_window=fetch,
          clock=clock,
          sleep=clock.sleep,
      )
  )
  return result, fetch


def test_empty_then_partial_then_complete_exact_id_is_accepted():
  partial = _assistant("assistant-terminal", complete=False)
  complete = _assistant("assistant-terminal")

  result, fetch = _poll_with_fake_time([[], [partial], [complete]])

  assert result.complete is True
  assert result.attempts == 3
  assert result.model_calls == 1
  assert len(fetch.calls) == 3


def test_exact_id_waits_until_an_earlier_record_is_complete():
  earlier_partial = _assistant(
      "assistant-earlier",
      finish="tool-calls",
      complete=False,
  )
  earlier_complete = _assistant(
      "assistant-earlier",
      finish="tool-calls",
  )
  terminal = _assistant("assistant-terminal")

  result, _fetch = _poll_with_fake_time([
      [earlier_partial, terminal],
      [earlier_complete, terminal],
  ])

  assert result.complete is True
  assert result.attempts == 2
  assert result.model_calls == 2


def test_foreign_complete_id_is_not_terminal_proof():
  foreign = _assistant("assistant-earlier", finish="tool-calls")
  terminal = _assistant("assistant-terminal")

  result, fetch = _poll_with_fake_time([
      [foreign],
      [foreign, terminal],
  ])

  assert result.complete is True
  assert result.attempts == 2
  assert len(fetch.calls) == 2


def test_no_get_starts_at_or_after_the_outer_deadline():
  foreign = _assistant("assistant-earlier", finish="tool-calls")
  result, fetch = _poll_with_fake_time(
      [[foreign]],
      deadline=OPENCODE_EVIDENCE_DEADLINE_SECONDS,
  )

  assert result.complete is False
  assert result.last_category == "terminal_id_absent"
  assert fetch.calls
  assert all(
      started < OPENCODE_EVIDENCE_DEADLINE_SECONDS for started in fetch.calls
  )


def test_evidence_returned_at_the_deadline_is_not_accepted():
  clock = _FakeClock()
  terminal_payload = _assistant("assistant-terminal")
  terminal = validate_opencode_terminal_envelope(terminal_payload)

  async def late_fetch():
    clock.now = OPENCODE_EVIDENCE_DEADLINE_SECONDS
    return OpenCodeEvidenceFetch(
        messages=[terminal_payload],
        category="ok",
    )

  result = asyncio.run(
      poll_opencode_terminal_evidence(
          url="http://opencode.invalid/session/session-1/message",
          assistant_base=0,
          terminal=terminal,
          deadline=OPENCODE_EVIDENCE_DEADLINE_SECONDS,
          fetch_window=late_fetch,
          clock=clock,
          sleep=clock.sleep,
      )
  )

  assert result.complete is False
  assert result.last_category == "deadline"


def test_duplicate_exact_terminal_id_is_protocol_failure():
  terminal = _assistant("assistant-terminal")

  with pytest.raises(OpenCodeProtocolError) as raised:
    _poll_with_fake_time([[terminal, terminal]])

  assert raised.value.error_kind == "evidence_terminal_id_duplicate"


def test_conflicting_exact_terminal_shape_is_protocol_failure():
  conflicting = _assistant("assistant-terminal", finish="length")

  with pytest.raises(OpenCodeProtocolError) as raised:
    _poll_with_fake_time([[conflicting]])

  assert raised.value.error_kind == "evidence_terminal_shape_conflict"


def test_non_monotonic_assistant_identity_list_is_protocol_failure():
  first = _assistant("assistant-first", finish="tool-calls")
  replacement = _assistant("assistant-replacement", finish="tool-calls")

  with pytest.raises(OpenCodeProtocolError) as raised:
    _poll_with_fake_time([[first], [replacement]])

  assert raised.value.error_kind == "evidence_window_identity_conflict"


def test_shrinking_window_is_not_accepted_before_identity_recovers():
  earlier_partial = _assistant(
      "assistant-earlier",
      finish="tool-calls",
      complete=False,
  )
  earlier_complete = _assistant(
      "assistant-earlier",
      finish="tool-calls",
  )
  terminal = _assistant("assistant-terminal")

  result, fetch = _poll_with_fake_time([
      [earlier_partial],
      [],
      [earlier_complete, terminal],
  ])

  assert result.complete is True
  assert result.attempts == 3
  assert result.model_calls == 2
  assert len(fetch.calls) == 3


def test_post_terminal_message_requires_non_empty_id():
  payload = _assistant("assistant-terminal")
  payload["info"].pop("id")

  with pytest.raises(OpenCodeProtocolError) as raised:
    validate_opencode_terminal_envelope(payload)

  assert raised.value.error_kind == "terminal_message_id_invalid"


def test_persisted_assistant_uses_the_same_non_empty_id_rule():
  persisted = _assistant("assistant-terminal")
  persisted["info"].pop("id")

  with pytest.raises(OpenCodeProtocolError) as raised:
    _poll_with_fake_time([[persisted]])

  assert raised.value.error_kind == "terminal_message_id_invalid"


def test_malformed_persisted_marker_is_protocol_failure():
  malformed = _assistant(
      "assistant-earlier",
      finish="tool-calls",
      parts=[{
          **_mcp_rejection_part(),
          "state": {
              **_mcp_rejection_part()["state"],
              "metadata": {
                  "multiverseMcpTransport": {
                      "version": True,
                      "outcome": "rejected",
                  }
              },
          },
      }],
  )

  with pytest.raises(OpenCodeProtocolError) as raised:
    _poll_with_fake_time([[malformed]])

  assert raised.value.error_kind == "mcp_transport_marker_invalid"


class _Response:

  def __init__(self, payload, *, ok=True, status_code=200):
    self.payload = payload
    self.ok = ok
    self.status_code = status_code

  def raise_for_status(self):
    return None

  def json(self):
    return self.payload


class _Client:
  Timeout = requests.Timeout

  def __init__(self, terminal, windows=None, *, get_ok=True):
    self.terminal = terminal
    self.windows = list(windows or [])
    self.get_ok = get_ok
    self.get_calls = 0

  def post(self, *_args, **_kwargs):
    return _Response(self.terminal)

  def get(self, *_args, **_kwargs):
    self.get_calls += 1
    if not self.windows:
      if self.get_ok:
        raise AssertionError("unexpected evidence GET")
      return _Response([], ok=False, status_code=503)
    index = min(self.get_calls - 1, len(self.windows) - 1)
    return _Response(
        self.windows[index],
        ok=self.get_ok,
        status_code=200 if self.get_ok else 503,
    )


class _NoThreadWatchdog:

  def __init__(self, *_args, **_kwargs):
    self.last_tokens = 0
    self.last_calls = 0

  def __enter__(self):
    return self

  def __exit__(self, *_args):
    return False

  def raise_if_tripped(self, *_args, **_kwargs):
    return None


class _TrippedWatchdog(_NoThreadWatchdog):

  def __init__(self, *_args, **_kwargs):
    super().__init__()
    self.last_tokens = 40
    self.last_calls = 4

  def raise_if_tripped(self, *_args, **_kwargs):
    raise RuntimeError("OpenCode model-call budget exceeded")


class _MeasuredTeardownWatchdog(_NoThreadWatchdog):
  instances = []

  def __init__(self, *_args, **_kwargs):
    super().__init__()
    self.teardown_started = None
    self.teardown_finished = None
    self.__class__.instances.append(self)

  def __exit__(self, *_args):
    self.teardown_started = time.monotonic()
    time.sleep(0.02)
    self.teardown_finished = time.monotonic()
    return False


def _runtime() -> OpenCodeTurnRuntime:
  runtime = OpenCodeTurnRuntime(
      url="http://opencode.invalid",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=10,
      max_model_calls=None,
  )
  runtime.session_id = "session-1"
  return runtime


def test_normal_success_has_one_evidence_get_and_no_usage_stash(monkeypatch):
  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  terminal = _assistant("assistant-terminal")
  client = _Client(terminal, [[terminal]])

  assert _runtime().execute("hello", request_client=client) == "done"
  assert client.get_calls == 1


def test_exact_post_mcp_rejection_needs_no_follow_up_get(monkeypatch):
  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  terminal = _assistant(
      "assistant-terminal",
      parts=[_mcp_rejection_part(), {"type": "text", "text": "failed"}],
  )
  client = _Client(terminal)

  with pytest.raises(UnscoredExecutionError) as raised:
    _runtime().execute("hello", request_client=client)

  assert raised.value.error_kind == "opencode_mcp_transport_failure"
  assert client.get_calls == 0


def test_tripped_watchdog_uses_cached_counters_without_get(monkeypatch):
  monkeypatch.setattr(backend, "ModelCallWatchdog", _TrippedWatchdog)
  terminal = _assistant("assistant-terminal")
  client = _Client(terminal)
  runtime = _runtime()

  with pytest.raises(RuntimeError, match="model-call budget exceeded"):
    runtime.execute("hello", request_client=client)

  assert client.get_calls == 0
  assert runtime.last_usage["model_calls"] == 4
  assert runtime.last_usage["model_calls_complete"] is False


def test_evidence_deadline_starts_after_watchdog_teardown(monkeypatch):
  _MeasuredTeardownWatchdog.instances.clear()
  monkeypatch.setattr(
      backend,
      "ModelCallWatchdog",
      _MeasuredTeardownWatchdog,
  )
  captured = {}

  def poll(**kwargs):
    captured.update(kwargs)
    return OpenCodeEvidenceResult(
        complete=True,
        model_calls=1,
        mcp_transport_failure=False,
        attempts=1,
        elapsed_bucket="lt_100ms",
        last_category="complete",
    )

  monkeypatch.setattr(backend, "run_opencode_terminal_evidence_poll", poll)
  terminal = _assistant("assistant-terminal")
  runtime = _runtime()

  assert runtime.execute("hello", request_client=_Client(terminal)) == "done"

  watchdog = _MeasuredTeardownWatchdog.instances[0]
  assert watchdog.teardown_finished is not None
  assert captured["deadline"] == pytest.approx(
      watchdog.teardown_finished + OPENCODE_EVIDENCE_DEADLINE_SECONDS,
      abs=0.005,
  )
  assert runtime.last_response_diagnostics["watchdog_teardown"] == "lt_100ms"


@pytest.mark.parametrize(
    "terminal",
    [
        _assistant("assistant-terminal"),
        _assistant("assistant-terminal", finish="length"),
        _assistant("assistant-terminal", finish="content-filter"),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={
                "name": "ProviderAuthError",
                "data": {"providerID": "google", "message": "rejected"},
            },
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={"name": "UnknownError", "data": {"message": "unknown"}},
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={"name": "MessageOutputLengthError", "data": {}},
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={
                "name": "MessageAbortedError",
                "data": {"message": "aborted"},
            },
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={
                "name": "StructuredOutputError",
                "data": {"message": "invalid", "retries": 1},
            },
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={
                "name": "ContextOverflowError",
                "data": {"message": "too long"},
            },
        ),
        _assistant(
            "assistant-terminal",
            finish=None,
            error={
                "name": "APIError",
                "data": {
                    "message": "retry",
                    "statusCode": 429,
                    "isRetryable": True,
                },
            },
        ),
    ],
    ids=[
        "success",
        "length",
        "content-filter",
        "provider-auth",
        "unknown-error",
        "message-output-length",
        "message-aborted",
        "structured-output",
        "context-overflow",
        "api-error",
    ],
)
def test_missing_window_precedes_every_terminal_disposition(
    monkeypatch,
    terminal,
):
  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  monkeypatch.setattr(backend, "OPENCODE_EVIDENCE_DEADLINE_SECONDS", 0.001)
  client = _Client(terminal, get_ok=False)

  with pytest.raises(UnscoredExecutionError) as raised:
    _runtime().execute("hello", request_client=client)

  assert raised.value.error_kind == (
      "opencode_mcp_transport_evidence_unavailable"
  )


def test_persisted_mcp_failure_precedes_output_length(monkeypatch):
  monkeypatch.setattr(backend, "ModelCallWatchdog", _NoThreadWatchdog)
  earlier = _assistant(
      "assistant-earlier",
      finish="tool-calls",
      parts=[_mcp_rejection_part()],
  )
  terminal = _assistant("assistant-terminal", finish="length")
  client = _Client(terminal, [[earlier, terminal]])

  with pytest.raises(UnscoredExecutionError) as raised:
    _runtime().execute("hello", request_client=client)

  assert raised.value.error_kind == "opencode_mcp_transport_failure"


def test_outer_deadline_cancels_a_pending_evidence_fetch():
  async def scenario():
    cancelled = asyncio.Event()

    async def blocked_fetch():
      try:
        await asyncio.Future()
      finally:
        cancelled.set()

    terminal = validate_opencode_terminal_envelope(
        _assistant("assistant-terminal")
    )
    result = await poll_opencode_terminal_evidence(
        url="http://opencode.invalid/session/session-1/message",
        assistant_base=0,
        terminal=terminal,
        deadline=time.monotonic() + 0.03,
        fetch_window=blocked_fetch,
    )
    assert result.complete is False
    assert cancelled.is_set()

  asyncio.run(scenario())


def test_outer_deadline_cancels_incremental_json_decode(monkeypatch):
  monkeypatch.setattr(
      evidence,
      "OPENCODE_EVIDENCE_DECODE_CHUNK_BYTES",
      1,
  )

  async def scenario():
    body = b"[" + (b"0," * 20_000) + b"0]"
    content = _BytesContent(body)
    client_closed = asyncio.Event()

    class Client:

      async def __aenter__(self):
        return self

      async def __aexit__(self, *_args):
        client_closed.set()

      async def fetch(self):
        messages = await evidence._decode_opencode_evidence_json(content)
        return OpenCodeEvidenceFetch(messages=messages, category="ok")

    terminal = validate_opencode_terminal_envelope(
        _assistant("assistant-terminal")
    )
    result = await poll_opencode_terminal_evidence(
        url="http://opencode.invalid/session/session-1/message",
        assistant_base=0,
        terminal=terminal,
        deadline=time.monotonic() + 0.03,
        client_factory=lambda _url: Client(),
    )
    assert result.complete is False
    assert content.position < len(body)
    assert client_closed.is_set()

  asyncio.run(scenario())


def test_incremental_json_decoder_requires_one_top_level_list():
  assert (
      asyncio.run(evidence._decode_opencode_evidence_json(_BytesContent(b"[]")))
      == []
  )

  with pytest.raises(OpenCodeProtocolError) as invalid:
    asyncio.run(evidence._decode_opencode_evidence_json(_BytesContent(b"{")))
  assert invalid.value.error_kind == "evidence_response_json_invalid"

  with pytest.raises(OpenCodeProtocolError) as wrong_shape:
    asyncio.run(evidence._decode_opencode_evidence_json(_BytesContent(b"{}")))
  assert wrong_shape.value.error_kind == "evidence_response_shape_invalid"


def test_outer_deadline_cancels_retry_wait():
  async def scenario():
    cancelled = asyncio.Event()

    async def unavailable_fetch():
      return OpenCodeEvidenceFetch(messages=None, category="transport_error")

    async def blocked_sleep(_seconds):
      try:
        await asyncio.Future()
      finally:
        cancelled.set()

    terminal = validate_opencode_terminal_envelope(
        _assistant("assistant-terminal")
    )
    result = await poll_opencode_terminal_evidence(
        url="http://opencode.invalid/session/session-1/message",
        assistant_base=0,
        terminal=terminal,
        deadline=time.monotonic() + 0.03,
        fetch_window=unavailable_fetch,
        sleep=blocked_sleep,
    )
    assert result.complete is False
    assert cancelled.is_set()

  asyncio.run(scenario())


def test_outer_deadline_cancels_client_cleanup():
  async def scenario():
    cleanup_started = asyncio.Event()
    cleanup_cancelled = asyncio.Event()
    terminal_payload = _assistant("assistant-terminal")

    class Client:

      async def __aenter__(self):
        return self

      async def __aexit__(self, *_args):
        cleanup_started.set()
        try:
          await asyncio.Future()
        finally:
          cleanup_cancelled.set()

      async def fetch(self):
        return OpenCodeEvidenceFetch(
            messages=[terminal_payload],
            category="ok",
        )

    terminal = validate_opencode_terminal_envelope(terminal_payload)
    result = await poll_opencode_terminal_evidence(
        url="http://opencode.invalid/session/session-1/message",
        assistant_base=0,
        terminal=terminal,
        deadline=time.monotonic() + 0.03,
        client_factory=lambda _url: Client(),
    )
    assert result.complete is False
    assert cleanup_started.is_set()
    assert cleanup_cancelled.is_set()

  asyncio.run(scenario())


def test_real_async_json_response_is_accepted():
  async def scenario():
    terminal_payload = _assistant("assistant-terminal")
    body = json.dumps([terminal_payload], separators=(",", ":")).encode()

    async def handler(reader, writer):
      await reader.readuntil(b"\r\n\r\n")
      writer.write(
          b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
          + f"Content-Length: {len(body)}\r\n\r\n".encode()
          + body
      )
      await writer.drain()
      writer.close()
      await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
      result = await poll_opencode_terminal_evidence(
          url=f"http://127.0.0.1:{port}/session/session-1/message",
          assistant_base=0,
          terminal=validate_opencode_terminal_envelope(terminal_payload),
          deadline=time.monotonic() + 0.5,
      )
    finally:
      server.close()
      await server.wait_closed()

    assert result.complete is True
    assert result.model_calls == 1

  asyncio.run(scenario())


@pytest.mark.parametrize("drip_phase", ["status", "headers", "body"])
def test_real_drip_response_is_cancelled_by_outer_deadline(drip_phase):
  async def scenario():
    peer_closed = asyncio.Event()
    handler_done = asyncio.Event()
    handler_tasks: set[asyncio.Task] = set()

    async def handler(reader, writer):
      current = asyncio.current_task()
      assert current is not None
      handler_tasks.add(current)
      drip_task = None
      try:
        await reader.readuntil(b"\r\n\r\n")
        if drip_phase == "status":
          writer.write(b"HTTP/1.1 200")
        elif drip_phase == "headers":
          writer.write(
              b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nX-Drip: "
          )
        else:
          writer.write(
              b"HTTP/1.1 200 OK\r\n"
              b"Content-Type: application/json\r\n"
              b"Content-Length: 1000000\r\n\r\n["
          )
        await writer.drain()

        async def drip():
          while True:
            writer.write(b" ")
            await writer.drain()
            await asyncio.sleep(0.01)

        drip_task = asyncio.create_task(drip())
        assert await reader.read(1) == b""
        peer_closed.set()
      except (ConnectionError, asyncio.IncompleteReadError):
        peer_closed.set()
      finally:
        if drip_task is not None:
          drip_task.cancel()
          await asyncio.gather(drip_task, return_exceptions=True)
        writer.close()
        try:
          await writer.wait_closed()
        except ConnectionError:
          pass
        handler_tasks.discard(current)
        handler_done.set()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    terminal = validate_opencode_terminal_envelope(
        _assistant("assistant-terminal")
    )
    started = time.monotonic()
    try:
      result = await poll_opencode_terminal_evidence(
          url=f"http://127.0.0.1:{port}/session/session-1/message",
          assistant_base=0,
          terminal=terminal,
          deadline=time.monotonic() + 0.12,
      )
      elapsed = time.monotonic() - started
      assert result.complete is False
      assert elapsed < 0.5
      await asyncio.wait_for(peer_closed.wait(), timeout=0.5)
      await asyncio.wait_for(handler_done.wait(), timeout=0.5)
      assert not handler_tasks
    finally:
      server.close()
      await server.wait_closed()
      for task in tuple(handler_tasks):
        task.cancel()
      if handler_tasks:
        await asyncio.gather(*handler_tasks, return_exceptions=True)

  asyncio.run(scenario())
