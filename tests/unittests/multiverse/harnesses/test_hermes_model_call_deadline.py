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

"""Regressions for Hermes's trusted provider-call deadline events."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
from types import ModuleType

import pytest

_SOURCE = (
    Path(__file__).parents[4]
    / "docker/patches/hermes"
    / "multiverse_hermes_patches"
    / "model_call_deadline.py"
)


def _load_patch(
    monkeypatch,
    *,
    api_call=None,
    streaming_call=None,
    summary_call=None,
    compression_call=None,
    codex_call=None,
    anthropic_call=None,
):
  run_agent = ModuleType("run_agent")

  class AIAgent:

    provider = "gemini"
    model = "gemini-3.5-flash"
    api_mode = ""

    def _interruptible_api_call(self, payload):
      if api_call is not None:
        return api_call(self, payload)
      return "api-response"

    def _interruptible_streaming_api_call(self, payload):
      if streaming_call is not None:
        return streaming_call(self, payload)
      return self._interruptible_api_call(payload)

    def _handle_max_iterations(self, _messages, _api_call_count):
      if summary_call is not None:
        return summary_call(self, _messages, _api_call_count)
      return "summary-response"

    def _run_codex_stream(self, payload):
      if codex_call is not None:
        return codex_call(self, payload)
      return "codex-response"

    def _anthropic_messages_create(self, payload):
      if anthropic_call is not None:
        return anthropic_call(self, payload)
      return "anthropic-response"

  run_agent.AIAgent = AIAgent
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)

  agent_package = ModuleType("agent")
  agent_package.__path__ = []
  context_compressor = ModuleType("agent.context_compressor")

  def call_llm(*args, **kwargs):
    if compression_call is not None:
      return compression_call(*args, **kwargs)
    return "compression-response"

  context_compressor.call_llm = call_llm
  agent_package.context_compressor = context_compressor
  monkeypatch.setitem(sys.modules, "agent", agent_package)
  monkeypatch.setitem(
      sys.modules, "agent.context_compressor", context_compressor
  )
  spec = importlib.util.spec_from_file_location(
      "_test_hermes_model_call_deadline", _SOURCE
  )
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module, AIAgent


def _watchdog_channel(monkeypatch, *, timeout="240"):
  read_fd, write_fd = os.pipe()
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_CALL_FD", str(write_fd))
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_CALL_NONCE", "nonce-1")
  if timeout is None:
    monkeypatch.delenv(
        "MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS", raising=False
    )
  else:
    monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS", timeout)
  return read_fd, write_fd


def _read_records(read_fd):
  payload = os.read(read_fd, 16 * 1024).decode("utf-8")
  return [json.loads(line) for line in payload.splitlines()]


def test_streaming_nested_nonstreaming_emits_one_outer_pair(monkeypatch):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, agent_type = _load_patch(monkeypatch)
    assert agent_type()._interruptible_streaming_api_call({}) == "api-response"
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert records[0]["call_id"] == records[1]["call_id"]
  assert {record["provider"] for record in records} == {"google"}
  assert {record["timeout_seconds"] for record in records} == {240.0}
  assert {record["stream_nonce"] for record in records} == {"nonce-1"}


def test_exception_still_emits_matching_end(monkeypatch):
  def fail(_agent, _payload):
    raise ConnectionError("provider failed")

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, agent_type = _load_patch(monkeypatch, api_call=fail)
    with pytest.raises(ConnectionError, match="provider failed"):
      agent_type()._interruptible_api_call({})
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert records[0]["call_id"] == records[1]["call_id"]


def test_max_iteration_local_work_does_not_arm_provider_deadline(
    monkeypatch,
):
  attempts = []

  def initial_then_retry(_agent, _messages, _api_call_count):
    attempts.extend(["empty-initial", "successful-retry"])
    return "summary-response"

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, agent_type = _load_patch(
        monkeypatch, summary_call=initial_then_retry
    )
    assert agent_type()._handle_max_iterations([], 90) == "summary-response"
    os.set_blocking(read_fd, False)
    with pytest.raises(BlockingIOError):
      os.read(read_fd, 16 * 1024)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert attempts == ["empty-initial", "successful-retry"]


@pytest.mark.parametrize(
    ("method_name", "provider", "api_mode", "expected_response"),
    [
        ("_run_codex_stream", "openai", "codex_responses", "codex-response"),
        (
            "_anthropic_messages_create",
            "anthropic",
            "anthropic_messages",
            "anthropic-response",
        ),
    ],
)
def test_exact_max_iteration_bound_method_arms_deadline(
    monkeypatch, method_name, provider, api_mode, expected_response
):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    module, agent_type = _load_patch(monkeypatch)
    agent = agent_type()
    agent.provider = provider
    agent.api_mode = api_mode

    assert (
        module.invoke_agent_provider_call(
            agent, getattr(agent, method_name), {"model": "fixture"}
        )
        == expected_response
    )
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert records[0]["call_id"] == records[1]["call_id"]


def test_bound_openai_summary_call_arms_only_the_provider_invocation(
    monkeypatch,
):
  calls = []

  def create(**kwargs):
    calls.append(kwargs)
    return "openai-response"

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    module, agent_type = _load_patch(monkeypatch)
    agent = agent_type()
    agent.provider = "openrouter"

    assert (
        module.invoke_agent_provider_call(
            agent, create, model="fixture", messages=[]
        )
        == "openai-response"
    )
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert calls == [{"model": "fixture", "messages": []}]
  assert [record["event"] for record in records] == ["start", "end"]
  assert {record["provider"] for record in records} == {"openai"}


def test_nested_max_iteration_method_and_helper_emit_one_pair(monkeypatch):
  holder = {}

  def nested(agent, payload):
    return holder["module"].invoke_agent_provider_call(
        agent, lambda **kwargs: kwargs["result"], **payload
    )

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    module, agent_type = _load_patch(monkeypatch, api_call=nested)
    holder["module"] = module
    agent = agent_type()
    agent.provider = "openai"
    assert agent._interruptible_api_call({"result": "done"}) == "done"
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]


def test_context_compression_call_uses_main_runtime_provider(monkeypatch):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, _agent_type = _load_patch(monkeypatch)
    context_compressor = sys.modules["agent.context_compressor"]
    assert (
        context_compressor.call_llm(
            task="compression",
            main_runtime={
                "provider": "anthropic",
                "model": "claude-sonnet-5",
                "api_mode": "anthropic_messages",
            },
            messages=[],
        )
        == "compression-response"
    )
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert records[0]["call_id"] == records[1]["call_id"]
  assert {record["provider"] for record in records} == {"anthropic"}
  # Compression is one logical provider invocation, so its matching event
  # pair contributes exactly one completed call to the bridge counter.
  assert len({record["call_id"] for record in records}) == 1


def test_context_compression_none_return_ends_and_remains_recoverable(
    monkeypatch,
):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, _agent_type = _load_patch(
        monkeypatch, compression_call=lambda *args, **kwargs: None
    )
    context_compressor = sys.modules["agent.context_compressor"]
    assert (
        context_compressor.call_llm(
            task="compression",
            main_runtime={"provider": "google"},
            messages=[],
        )
        is None
    )
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert (
      getattr(
          context_compressor.call_llm,
          "_multiverse_provider_capture_installed",
          False,
      )
      is False
  )


def test_context_compression_nested_primary_call_emits_one_pair(monkeypatch):
  holder = {}

  def nested_primary(*args, **kwargs):
    return holder["agent_type"]()._interruptible_api_call({})

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, agent_type = _load_patch(
        monkeypatch, compression_call=nested_primary
    )
    holder["agent_type"] = agent_type
    context_compressor = sys.modules["agent.context_compressor"]
    assert (
        context_compressor.call_llm(
            task="compression",
            main_runtime={"provider": "google"},
            messages=[],
        )
        == "api-response"
    )
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert [record["event"] for record in records] == ["start", "end"]
  assert records[0]["call_id"] == records[1]["call_id"]


def test_context_compression_without_attributable_runtime_fails_before_call(
    monkeypatch,
):
  called = False

  def compression_call(*args, **kwargs):
    nonlocal called
    called = True

  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, _agent_type = _load_patch(
        monkeypatch, compression_call=compression_call
    )
    context_compressor = sys.modules["agent.context_compressor"]
    with pytest.raises(
        RuntimeError,
        match="unable to attribute Hermes compression provider call",
    ):
      context_compressor.call_llm(
          task="compression", main_runtime={}, messages=[]
      )
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert called is False


def test_turn_end_is_an_exact_barrier_record(monkeypatch):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    module, _agent_type = _load_patch(monkeypatch)
    module.emit_turn_end()
    record = _read_records(read_fd)[0]
  finally:
    os.close(read_fd)
    os.close(write_fd)

  assert set(record) == {
      "record_type",
      "record_version",
      "stream_nonce",
      "event",
      "call_id",
      "provider",
      "timeout_seconds",
  }
  assert record["event"] == "turn_end"
  assert record["provider"] is None
  assert record["timeout_seconds"] is None


@pytest.mark.parametrize("timeout", [None, "0", "-1", "nan", "inf", "7201"])
def test_multiverse_channel_without_valid_bridge_timeout_fails_closed(
    monkeypatch, timeout
):
  called = False

  def original(_agent, _payload):
    nonlocal called
    called = True
    return "must not run"

  read_fd, write_fd = _watchdog_channel(monkeypatch, timeout=timeout)
  try:
    _module, agent_type = _load_patch(monkeypatch, api_call=original)
    with pytest.raises(
        RuntimeError, match="invalid Hermes bridge-owned model-call timeout"
    ):
      agent_type()._interruptible_api_call({})
  finally:
    os.close(read_fd)
    os.close(write_fd)
  assert called is False


def test_standalone_without_channel_preserves_upstream_behavior(monkeypatch):
  monkeypatch.delenv("MULTIVERSE_HERMES_MODEL_CALL_FD", raising=False)
  monkeypatch.delenv("MULTIVERSE_HERMES_MODEL_CALL_NONCE", raising=False)
  monkeypatch.delenv(
      "MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS", raising=False
  )
  _module, agent_type = _load_patch(monkeypatch)
  assert agent_type()._interruptible_api_call({}) == "api-response"


def test_incomplete_multiverse_channel_fails_closed(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_CALL_FD", "99")
  monkeypatch.delenv("MULTIVERSE_HERMES_MODEL_CALL_NONCE", raising=False)
  monkeypatch.setenv("MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS", "240")
  _module, agent_type = _load_patch(monkeypatch)
  with pytest.raises(
      RuntimeError, match="incomplete Hermes model-call watchdog channel"
  ):
    agent_type()._interruptible_api_call({})


@pytest.mark.parametrize(
    ("provider", "api_mode", "expected"),
    [
        ("gemini", "", "google"),
        ("google", "", "google"),
        ("anthropic", "", "anthropic"),
        ("custom", "anthropic_messages", "anthropic"),
        ("openrouter", "", "openai"),
    ],
)
def test_provider_is_canonicalized(monkeypatch, provider, api_mode, expected):
  read_fd, write_fd = _watchdog_channel(monkeypatch)
  try:
    _module, agent_type = _load_patch(monkeypatch)
    agent = agent_type()
    agent.provider = provider
    agent.api_mode = api_mode
    agent._interruptible_api_call({})
    records = _read_records(read_fd)
  finally:
    os.close(read_fd)
    os.close(write_fd)
  assert {record["provider"] for record in records} == {expected}
