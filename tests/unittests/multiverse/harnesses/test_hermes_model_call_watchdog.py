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

"""Regressions for the bridge-owned Hermes model-call inactivity deadline."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

from multiverse.harnesses.hermes import bridge


@pytest.fixture(autouse=True)
def _restore_bridge_state():
  saved = dict(bridge._acp_state)
  try:
    yield
  finally:
    bridge._acp_state.clear()
    bridge._acp_state.update(saved)


class _FakeProc:

  def __init__(self):
    self.returncode = None
    self.kill_count = 0

  def kill(self):
    self.kill_count += 1
    self.returncode = -9


class _DelayedReturnProc(_FakeProc):

  def kill(self):
    self.kill_count += 1

  async def wait(self):
    self.returncode = -9
    return self.returncode


class _Queue:

  async def join(self):
    return None


class _ConnInternals:

  def __init__(self):
    self._queue = _Queue()
    self._tasks = SimpleNamespace(_tasks=set())


class _PromptConn:

  def __init__(self, prompt):
    self._prompt = prompt
    self._conn = _ConnInternals()

  async def prompt(self, **kwargs):
    return await self._prompt(**kwargs)


class _Client:

  def __init__(self):
    self.text_chunks = []


def _install_acp_schema(monkeypatch):
  schema = ModuleType("acp.schema")

  class TextContentBlock:

    def __init__(self, **kwargs):
      self.__dict__.update(kwargs)

  class AgentMessageChunk:
    pass

  class AgentThoughtChunk:
    pass

  schema.TextContentBlock = TextContentBlock
  schema.AgentMessageChunk = AgentMessageChunk
  schema.AgentThoughtChunk = AgentThoughtChunk
  acp = ModuleType("acp")
  acp.__path__ = []
  acp.schema = schema
  monkeypatch.setitem(sys.modules, "acp", acp)
  monkeypatch.setitem(sys.modules, "acp.schema", schema)


def _install_acp_start_modules(monkeypatch):
  _install_acp_schema(monkeypatch)
  schema = sys.modules["acp.schema"]
  schema.ClientCapabilities = type("ClientCapabilities", (), {})
  schema.Implementation = type("Implementation", (), {})
  client_package = ModuleType("acp.client")
  client_package.__path__ = []
  connection = ModuleType("acp.client.connection")
  connection.ClientSideConnection = type("ClientSideConnection", (), {})
  client_package.connection = connection
  monkeypatch.setitem(sys.modules, "acp.client", client_package)
  monkeypatch.setitem(sys.modules, "acp.client.connection", connection)


def _prompt_state(proc, conn, client=None):
  generation = {
      "proc": proc,
      "nonce": "test-generation",
      "termination_future": asyncio.get_running_loop().create_future(),
      "model_call_deadline_handle": None,
      "model_call_deadline_epoch": 0,
  }
  bridge._acp_state.update({
      "proc": proc,
      "conn": conn,
      "client": client or _Client(),
      "sid": "session-1",
      "profile_dir": "/profile",
      "stderr_tail": bridge.collections.deque(maxlen=200),
      "last_prompt_diagnostics": {},
      "last_terminal_outcome": None,
      "model_call_generation": generation,
      "active_model_call": None,
      "model_call_deadline_failure": None,
      "model_call_watchdog_error": None,
      "model_call_turn_completions": 0,
      "model_call_current_turn_calls": 0,
      "model_call_last_turn_call_count": None,
      "model_call_completed_calls": 0,
      "proc_abort_requested": False,
  })


def _record(*, nonce, event, call_id="a" * 32, provider="google", timeout=1.0):
  if event == "turn_end":
    provider = None
    timeout = None
  return {
      "record_type": "multiverse_hermes_model_call",
      "record_version": 1,
      "stream_nonce": nonce,
      "event": event,
      "call_id": call_id,
      "provider": provider,
      "timeout_seconds": timeout,
  }


def _write(write_fd, record):
  os.write(
      write_fd,
      (json.dumps(record, separators=(",", ":")) + "\n").encode("utf-8"),
  )


async def _wait_for_active_call():
  for _ in range(100):
    if isinstance(bridge._acp_state.get("active_model_call"), dict):
      return
    await asyncio.sleep(0.001)
  raise AssertionError("model-call start was not observed")


def _reset(proc):
  generation = {
      "proc": proc,
      "nonce": "test-generation",
      "termination_future": asyncio.get_running_loop().create_future(),
      "model_call_deadline_handle": None,
      "model_call_deadline_epoch": 0,
  }
  bridge._acp_state.update({
      "proc": proc,
      "model_call_generation": generation,
      "active_model_call": None,
      "model_call_deadline_failure": None,
      "model_call_watchdog_error": None,
      "model_call_turn_completions": 0,
      "model_call_current_turn_calls": 0,
      "model_call_last_turn_call_count": None,
      "model_call_completed_calls": 0,
      "proc_abort_requested": False,
  })


def test_live_pipe_inactivity_kills_exact_proc_and_returns_typed_timeout(
    monkeypatch,
):
  async def scenario():
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 0.02)
    proc = _FakeProc()
    _reset(proc)
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    _write(
        write_fd,
        _record(nonce="nonce", event="start", timeout=0.02),
    )
    await asyncio.sleep(0.08)
    os.close(write_fd)
    await task
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        1,
        "",
        bridge._BRIDGE_DISPOSITION_PREFIX
        + '{"disposition":"transient_infra","error_kind":"timeout",'
        '"http_status":408,"phase":"model_call","provider":"google"}',
    )
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_bound_session_progress_extends_active_call_inactivity_window(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 0.2)
    proc = _FakeProc()
    _reset(proc)
    generation = bridge._acp_state["model_call_generation"]
    client = bridge._AccumulatingAcpClient(generation)
    client.session_id = "session-1"
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            generation,
            read_fd,
            "nonce",
        )
    )

    _write(
        write_fd,
        _record(nonce="nonce", event="start", timeout=0.2),
    )
    await _wait_for_active_call()
    original_epoch = generation["model_call_deadline_epoch"]
    await asyncio.sleep(0.08)
    await client.session_update(
        "session-1", sys.modules["acp.schema"].AgentThoughtChunk()
    )
    # The original timer would have fired after 0.12 more seconds. Remaining
    # alive for 0.14 proves the trusted progress event started a fresh window.
    await asyncio.sleep(0.14)

    assert proc.kill_count == 0
    assert generation["model_call_deadline_epoch"] > original_epoch
    _write(
        write_fd,
        _record(nonce="nonce", event="end", timeout=0.2),
    )
    _write(write_fd, _record(nonce="nonce", event="turn_end"))
    await asyncio.sleep(0.01)
    bridge._acp_state["proc_abort_requested"] = True
    os.close(write_fd)
    await task
    assert proc.kill_count == 0
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_progress_does_not_prevent_eventual_inactivity_timeout(monkeypatch):
  async def scenario():
    _install_acp_schema(monkeypatch)
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 0.1)
    proc = _FakeProc()
    _reset(proc)
    generation = bridge._acp_state["model_call_generation"]
    client = bridge._AccumulatingAcpClient(generation)
    client.session_id = "session-1"
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            generation,
            read_fd,
            "nonce",
        )
    )

    _write(
        write_fd,
        _record(nonce="nonce", event="start", timeout=0.1),
    )
    await _wait_for_active_call()
    await asyncio.sleep(0.03)
    await client.session_update(
        "session-1", sys.modules["acp.schema"].AgentThoughtChunk()
    )
    await asyncio.sleep(0.15)

    assert proc.kill_count == 1
    os.close(write_fd)
    await task
    assert bridge._consume_model_call_watchdog_outcome() == (
        1,
        "",
        bridge._BRIDGE_DISPOSITION_PREFIX
        + '{"disposition":"transient_infra","error_kind":"timeout",'
        '"http_status":408,"phase":"model_call","provider":"google"}',
    )

  asyncio.run(scenario())


def test_stale_wrong_session_and_no_active_updates_do_not_extend_deadline(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 1.0)
    current_proc = _FakeProc()
    stale_proc = _FakeProc()
    _reset(current_proc)
    generation = bridge._acp_state["model_call_generation"]
    current_client = bridge._AccumulatingAcpClient(generation)
    current_client.session_id = "session-1"
    thought = sys.modules["acp.schema"].AgentThoughtChunk()

    # A real update outside an active model call is not a provider-call
    # liveness signal and must not create a timer.
    await current_client.session_update("session-1", thought)
    assert generation["model_call_deadline_handle"] is None
    assert generation["model_call_deadline_epoch"] == 0

    active = _record(nonce="nonce", event="start")
    bridge._acp_state["active_model_call"] = active
    assert bridge._arm_model_call_inactivity_deadline(
        current_proc, generation, active
    )
    current_handle = generation["model_call_deadline_handle"]
    current_epoch = generation["model_call_deadline_epoch"]

    # Neither a wrong session on the live client nor a delayed callback from
    # a retired process generation may extend the exact live call.
    await current_client.session_update("another-session", thought)
    stale_generation = {
        "proc": stale_proc,
        "model_call_deadline_handle": None,
        "model_call_deadline_epoch": 0,
    }
    stale_client = bridge._AccumulatingAcpClient(stale_generation)
    stale_client.session_id = "session-1"
    await stale_client.session_update("session-1", thought)

    assert generation["model_call_deadline_handle"] is current_handle
    assert generation["model_call_deadline_epoch"] == current_epoch
    assert stale_generation["model_call_deadline_handle"] is None
    assert stale_generation["model_call_deadline_epoch"] == 0
    bridge._cancel_model_call_inactivity_deadline(generation)

  asyncio.run(scenario())


def test_pipe_setup_failure_closes_new_terminal_sideband(monkeypatch, tmp_path):
  _install_acp_start_modules(monkeypatch)

  def fail_pipe(_flags):
    raise OSError("pipe allocation failed")

  monkeypatch.setattr(bridge.os, "pipe2", fail_pipe)

  async def scenario():
    with pytest.raises(OSError, match="pipe allocation failed"):
      await bridge._async_start_session(str(tmp_path))

  asyncio.run(scenario())
  assert bridge._acp_state["sideband_fd"] is None
  assert bridge._acp_state["sideband_path"] is None
  assert list(tmp_path.glob(".multiverse-terminal-*.jsonl")) == []


def test_exact_expected_timeout_mismatch_is_protocol_failure(monkeypatch):
  async def scenario():
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 1.0)
    proc = _FakeProc()
    _reset(proc)
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    _write(
        write_fd,
        _record(nonce="nonce", event="start", timeout=2.0),
    )
    await asyncio.sleep(0.02)
    os.close(write_fd)
    await task
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_record_malformed",
    )

  asyncio.run(scenario())


def test_matching_start_end_and_turn_barrier_complete_cleanly(monkeypatch):
  async def scenario():
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 1.0)
    proc = _FakeProc()
    _reset(proc)
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    _write(write_fd, _record(nonce="nonce", event="start"))
    _write(write_fd, _record(nonce="nonce", event="end"))
    _write(write_fd, _record(nonce="nonce", event="turn_end"))
    await asyncio.sleep(0.02)
    bridge._acp_state["proc_abort_requested"] = True
    os.close(write_fd)
    await task
    assert proc.kill_count == 0
    assert bridge._acp_state["active_model_call"] is None
    assert bridge._acp_state["model_call_turn_completions"] == 1
    assert bridge._acp_state["model_call_last_turn_call_count"] == 1
    assert bridge._acp_state["model_call_completed_calls"] == 1
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_unexpected_channel_eof_while_child_lives_fails_closed():
  async def scenario():
    proc = _FakeProc()
    _reset(proc)
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    os.close(write_fd)
    await task
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_unexpected_eof",
    )

  asyncio.run(scenario())


def test_expected_abort_allows_channel_eof_without_false_protocol_failure():
  async def scenario():
    proc = _FakeProc()
    _reset(proc)
    bridge._acp_state["proc_abort_requested"] = True
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    os.close(write_fd)
    await task
    assert proc.kill_count == 0
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_turn_end_while_call_active_is_protocol_failure(monkeypatch):
  async def scenario():
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 1.0)
    proc = _FakeProc()
    _reset(proc)
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    _write(write_fd, _record(nonce="nonce", event="start"))
    _write(write_fd, _record(nonce="nonce", event="turn_end"))
    await asyncio.sleep(0.02)
    os.close(write_fd)
    await task
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_turn_ended_active",
    )

  asyncio.run(scenario())


def test_missing_turn_barrier_kills_instead_of_accepting_ambiguous_success():
  async def scenario():
    proc = _FakeProc()
    _reset(proc)
    await bridge._wait_for_model_call_turn_barrier(
        proc, 0, timeout_seconds=0.01
    )
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_turn_barrier_missing",
    )

  asyncio.run(scenario())


def test_duplicate_turn_barrier_is_not_rebound_to_one_serialized_prompt():
  async def scenario():
    proc = _FakeProc()
    _reset(proc)
    bridge._acp_state["model_call_turn_completions"] = 2
    await bridge._wait_for_model_call_turn_barrier(proc, 0)
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_turn_sequence_invalid",
    )

  asyncio.run(scenario())


def test_async_prompt_consumes_deadline_before_generic_acp_error(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      bridge._acp_state["model_call_deadline_failure"] = {
          "disposition": "transient_infra",
          "error_kind": "timeout",
          "http_status": 408,
          "provider": "google",
          "phase": "model_call",
      }
      raise RuntimeError("generic ACP stream closed")

    _prompt_state(proc, _PromptConn(prompt))
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("terminal sideband must not outrank watchdog")
        ),
    )
    result = await bridge._async_prompt("hello", 30)
    assert result == (
        1,
        "",
        bridge._BRIDGE_DISPOSITION_PREFIX
        + '{"disposition":"transient_infra","error_kind":"timeout",'
        '"http_status":408,"phase":"model_call","provider":"google"}',
    )
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_async_prompt_wakes_immediately_when_model_call_deadline_fires(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    prompt_cancelled = asyncio.Event()

    async def prompt(**_kwargs):
      try:
        await asyncio.Future()
      finally:
        prompt_cancelled.set()

    _prompt_state(proc, _PromptConn(prompt))

    async def expire_call():
      await asyncio.sleep(0.01)
      bridge._acp_state["active_model_call"] = {
          "call_id": "a" * 32,
          "provider": "google",
      }
      bridge._expire_model_call(
          proc,
          bridge._acp_state["model_call_generation"],
          {
              "call_id": "a" * 32,
              "provider": "google",
          },
      )

    expiry_task = asyncio.create_task(expire_call())
    started = asyncio.get_running_loop().time()
    result = await bridge._async_prompt("hello", 30)
    elapsed = asyncio.get_running_loop().time() - started
    await expiry_task

    assert elapsed < 1
    assert result == (
        1,
        "",
        bridge._BRIDGE_DISPOSITION_PREFIX
        + '{"disposition":"transient_infra","error_kind":"timeout",'
        '"http_status":408,"phase":"model_call","provider":"google"}',
    )
    assert prompt_cancelled.is_set()
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_async_prompt_wakes_immediately_on_watchdog_protocol_failure(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      await asyncio.Future()

    _prompt_state(proc, _PromptConn(prompt))

    async def reject_channel():
      await asyncio.sleep(0.01)
      bridge._kill_for_model_call_watchdog(
          proc, protocol_error="model_call_watchdog_record_malformed"
      )

    rejection_task = asyncio.create_task(reject_channel())
    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_watchdog_record_malformed",
    )
    await rejection_task
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_async_prompt_fails_closed_if_generation_ends_without_outcome(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      await asyncio.Future()

    _prompt_state(proc, _PromptConn(prompt))
    bridge._acp_state["model_call_generation"]["termination_future"].set_result(
        None
    )
    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_generation_terminated_without_outcome",
    )
    assert proc.kill_count == 1

  asyncio.run(scenario())


def test_stale_process_cannot_wake_current_generation():
  async def scenario():
    stale_proc = _FakeProc()
    current_proc = _FakeProc()
    _reset(current_proc)
    current_future = bridge._acp_state["model_call_generation"][
        "termination_future"
    ]

    bridge._kill_for_model_call_watchdog(
        stale_proc, protocol_error="model_call_watchdog_unexpected_eof"
    )

    assert not current_future.done()
    assert current_proc.kill_count == 0
    assert stale_proc.kill_count == 0
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_completed_generation_is_not_alive_before_returncode_updates():
  async def scenario():
    proc = _DelayedReturnProc()
    _reset(proc)
    assert bridge._proc_alive()

    bridge._kill_for_model_call_watchdog(
        proc,
        generation=bridge._acp_state["model_call_generation"],
        protocol_error="model_call_watchdog_record_malformed",
    )

    assert proc.returncode is None
    assert proc.kill_count == 1
    assert not bridge._proc_alive()

  asyncio.run(scenario())


def test_abort_wakes_pending_prompt_without_waiting_for_acp_eof(monkeypatch):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      await asyncio.Future()

    _prompt_state(proc, _PromptConn(prompt))

    async def abort():
      await asyncio.sleep(0.01)
      assert bridge._abort_current_proc()

    abort_task = asyncio.create_task(abort())
    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_session_aborted",
    )
    await abort_task
    assert proc.kill_count == 1

  asyncio.run(scenario())


def test_abort_cancels_active_inactivity_timer_without_reclassification(
    monkeypatch,
):
  async def scenario():
    monkeypatch.setattr(bridge, "EXPECTED_MODEL_CALL_TIMEOUT_S", 0.01)
    proc = _FakeProc()
    _reset(proc)
    generation = bridge._acp_state["model_call_generation"]
    active = _record(nonce="nonce", event="start")
    bridge._acp_state["active_model_call"] = active
    assert bridge._arm_model_call_inactivity_deadline(proc, generation, active)

    assert bridge._abort_current_proc()
    await asyncio.sleep(0.03)

    assert proc.kill_count == 1
    assert generation["model_call_deadline_handle"] is None
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_session_aborted",
    )
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_parent_cancellation_cleans_prompt_but_not_generation(monkeypatch):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    prompt_cancelled = asyncio.Event()

    async def prompt(**_kwargs):
      try:
        await asyncio.Future()
      finally:
        prompt_cancelled.set()

    _prompt_state(proc, _PromptConn(prompt))
    generation_future = bridge._acp_state["model_call_generation"][
        "termination_future"
    ]
    task = asyncio.create_task(bridge._async_prompt("hello", 30))
    await asyncio.sleep(0.01)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
      await task
    assert prompt_cancelled.is_set()
    assert not generation_future.done()

  asyncio.run(scenario())


def test_generation_operation_wakes_on_process_termination():
  async def scenario():
    proc = _FakeProc()
    _reset(proc)
    generation = bridge._acp_state["model_call_generation"]
    operation_cancelled = asyncio.Event()

    async def operation():
      try:
        await asyncio.Future()
      finally:
        operation_cancelled.set()

    async def terminate():
      await asyncio.sleep(0.01)
      bridge._kill_for_model_call_watchdog(
          proc,
          generation=generation,
          protocol_error="model_call_watchdog_unexpected_eof",
      )

    termination_task = asyncio.create_task(terminate())
    with pytest.raises(RuntimeError, match="acp_process_generation_terminated"):
      await bridge._await_acp_generation_operation(operation(), generation)
    await termination_task
    assert operation_cancelled.is_set()

  asyncio.run(scenario())


def test_retirement_closes_tasks_and_reaps_before_replacement():
  async def scenario():
    proc = _DelayedReturnProc()
    _reset(proc)
    generation = bridge._acp_state["model_call_generation"]
    conn_closed = asyncio.Event()

    class Conn:

      async def close(self):
        conn_closed.set()

    async def pending():
      await asyncio.Future()

    watchdog_task = asyncio.create_task(pending())
    drain_task = asyncio.create_task(pending())
    generation.update({
        "conn": Conn(),
        "watchdog_task": watchdog_task,
        "drain_task": drain_task,
    })
    bridge._acp_state.update({
        "conn": generation["conn"],
        "watchdog_task": watchdog_task,
        "drain_task": drain_task,
        "sid": "old-session",
    })

    await bridge._async_retire_model_call_generation(generation)

    assert conn_closed.is_set()
    assert proc.kill_count == 1
    assert proc.returncode == -9
    assert watchdog_task.done()
    assert drain_task.done()
    assert bridge._acp_state["proc"] is None
    assert bridge._acp_state["model_call_generation"] is None
    assert bridge._acp_state["sid"] is None

  asyncio.run(scenario())


def test_async_prompt_consumes_protocol_failure_before_missing_sideband(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      bridge._acp_state["model_call_watchdog_error"] = (
          "model_call_watchdog_record_malformed"
      )
      raise RuntimeError("generic ACP stream closed")

    _prompt_state(proc, _PromptConn(prompt))
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (None, "terminal_sideband_record_missing"),
    )
    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_watchdog_record_malformed",
    )
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_async_prompt_waits_for_turn_barrier_before_terminal_sideband(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    client = _Client()
    client.text_chunks = ["done"]

    async def prompt(**_kwargs):
      def complete_turn():
        bridge._acp_state["model_call_last_turn_call_count"] = 1
        bridge._acp_state["model_call_turn_completions"] = 1

      asyncio.get_running_loop().call_later(0.02, complete_turn)
      return SimpleNamespace(stop_reason="end_turn")

    _prompt_state(proc, _PromptConn(prompt), client)
    terminal_read_after_barrier = []

    def read_terminal(*_args, **_kwargs):
      terminal_read_after_barrier.append(
          bridge._acp_state["model_call_turn_completions"]
      )
      return (
          {
              "outcome": "model_response",
              "response_text": "done",
              "hermes_turn_exit_reason": "text_response(finish_reason=stop)",
              "provider_terminal_reason": "stop",
              "terminal_provider_attempt_ordinal": 7,
              "sdk_family": "openai",
              "agent_session_id": "session-1",
              "turn_index": 0,
              "mcp_failure": None,
          },
          "",
      )

    monkeypatch.setattr(bridge, "_read_terminal_record", read_terminal)
    assert await bridge._async_prompt("hello", 30) == (0, "done", "")
    assert terminal_read_after_barrier == [1]
    assert not bridge._acp_state["model_call_generation"][
        "termination_future"
    ].done()

  asyncio.run(scenario())


@pytest.mark.parametrize(
    "terminal_outcome",
    ["model_response", "provider_failure"],
)
def test_async_prompt_rejects_clean_outcome_when_provider_boundary_was_bypassed(
    monkeypatch, terminal_outcome
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    client = _Client()
    client.text_chunks = ["apparently clean"]

    async def prompt(**_kwargs):
      bridge._acp_state["model_call_last_turn_call_count"] = 0
      bridge._acp_state["model_call_turn_completions"] = 1
      return SimpleNamespace(stop_reason="end_turn")

    _prompt_state(proc, _PromptConn(prompt), client)
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (
            {
                "outcome": terminal_outcome,
                "response_text": "apparently clean",
                "hermes_turn_exit_reason": "text_response(finish_reason=stop)",
                "provider_terminal_reason": None,
                "terminal_provider_attempt_ordinal": None,
                "sdk_family": None,
                "agent_session_id": "session-1",
                "turn_index": 0,
                "mcp_failure": None,
            },
            "",
        ),
    )

    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_watchdog_turn_uncovered",
    )
    assert proc.kill_count == 1
    assert bridge._consume_model_call_watchdog_outcome() is None

  asyncio.run(scenario())


def test_async_prompt_allows_execution_error_before_any_provider_call(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      bridge._acp_state["model_call_last_turn_call_count"] = 0
      bridge._acp_state["model_call_turn_completions"] = 1
      return SimpleNamespace(stop_reason="end_turn")

    _prompt_state(proc, _PromptConn(prompt))
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (
            {
                "outcome": "execution_error",
                "response_text": None,
                "hermes_turn_exit_reason": "other",
                "provider_terminal_reason": None,
                "terminal_provider_attempt_ordinal": None,
                "sdk_family": None,
                "agent_session_id": "session-1",
                "turn_index": 0,
                "mcp_failure": None,
            },
            "",
        ),
    )

    assert await bridge._async_prompt("hello", 30) == (
        5,
        "",
        "other",
    )
    assert proc.kill_count == 0

  asyncio.run(scenario())


def test_async_prompt_allows_bound_harness_failure_before_any_provider_call(
    monkeypatch,
):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()

    async def prompt(**_kwargs):
      bridge._acp_state["model_call_last_turn_call_count"] = 0
      bridge._acp_state["model_call_turn_completions"] = 1
      return SimpleNamespace(stop_reason="end_turn")

    _prompt_state(proc, _PromptConn(prompt))
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (
            {
                "outcome": "harness_failure",
                "response_text": None,
                "hermes_turn_exit_reason": None,
                "provider_terminal_reason": None,
                "terminal_provider_attempt_ordinal": None,
                "sdk_family": None,
                "agent_session_id": "session-1",
                "turn_index": 0,
                "exception_type": "builtins.RuntimeError",
                "mcp_failure": None,
            },
            "",
        ),
    )

    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "builtins.RuntimeError",
    )
    assert proc.kill_count == 0

  asyncio.run(scenario())


def test_async_prompt_cannot_succeed_without_turn_barrier(monkeypatch):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    client = _Client()
    client.text_chunks = ["ambiguous"]

    async def prompt(**_kwargs):
      return SimpleNamespace(stop_reason="end_turn")

    _prompt_state(proc, _PromptConn(prompt), client)
    original_wait = bridge._wait_for_model_call_turn_barrier

    async def short_wait(current_proc, previous_completions):
      await original_wait(
          current_proc, previous_completions, timeout_seconds=0.01
      )

    monkeypatch.setattr(bridge, "_wait_for_model_call_turn_barrier", short_wait)
    monkeypatch.setattr(
        bridge,
        "_read_terminal_record",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("terminal sideband cannot replace missing barrier")
        ),
    )
    assert await bridge._async_prompt("hello", 30) == (
        3,
        "",
        "model_call_watchdog_turn_barrier_missing",
    )
    assert proc.kill_count == 1

  asyncio.run(scenario())


def test_dead_child_eof_is_unscored_protocol_failure_not_provider_failure():
  async def scenario():
    proc = _FakeProc()
    proc.returncode = -9
    _reset(proc)
    proc.returncode = -9
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    task = asyncio.create_task(
        bridge._watch_model_call_events(
            proc,
            bridge._acp_state["model_call_generation"],
            read_fd,
            "nonce",
        )
    )
    os.close(write_fd)
    await task
    # A process crash has no provider-failure authority, but the trusted pipe
    # still wakes the request with an unscored protocol failure.
    assert proc.kill_count == 0
    assert bridge._consume_model_call_watchdog_outcome() == (
        3,
        "",
        "model_call_watchdog_unexpected_eof",
    )

  asyncio.run(scenario())


def test_dead_child_eof_wakes_a_hanging_prompt(monkeypatch):
  async def scenario():
    _install_acp_schema(monkeypatch)
    proc = _FakeProc()
    proc.returncode = -9

    async def prompt(**_kwargs):
      await asyncio.Future()

    _prompt_state(proc, _PromptConn(prompt))
    generation = bridge._acp_state["model_call_generation"]
    read_fd, write_fd = os.pipe2(os.O_CLOEXEC)
    watcher = asyncio.create_task(
        bridge._watch_model_call_events(proc, generation, read_fd, "nonce")
    )
    prompt_task = asyncio.create_task(bridge._async_prompt("hello", 30))
    await asyncio.sleep(0.01)
    os.close(write_fd)

    assert await asyncio.wait_for(prompt_task, timeout=1) == (
        3,
        "",
        "model_call_watchdog_unexpected_eof",
    )
    await watcher
    assert proc.kill_count == 0

  asyncio.run(scenario())
