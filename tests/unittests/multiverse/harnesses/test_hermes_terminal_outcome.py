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

"""Regressions for Hermes's structured run_conversation sideband patch."""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import sys
from types import ModuleType
from types import SimpleNamespace

import pytest

_SOURCE = (
    Path(__file__).parents[4]
    / "docker/patches/hermes"
    / "multiverse_hermes_patches"
    / "terminal_outcome.py"
)
_RATE_LIMIT_SOURCE = _SOURCE.with_name("rate_limit_backoff.py")
_HERMES_DOCKERFILE = Path(__file__).parents[4] / "docker" / "hermes.Dockerfile"


class _CaptureStub(ModuleType):

  def __init__(self, captured=None):
    super().__init__("multiverse_hermes_patches.rate_limit_backoff")
    self.captured = list(captured or [])
    self.provider_events = []

  def begin_provider_disposition_capture(self, _root_session_id=""):
    return object()

  def finish_provider_disposition_capture(self, _token):
    return list(self.captured)

  def capture_provider_error(self, error, provider):
    self.provider_events.append(("error", error, provider))

  def capture_provider_response(self, response, provider):
    self.provider_events.append(("response", response, provider))

  def begin_provider_attempt(self, provider):
    return {"provider": provider, "attempt_ordinal": 99}

  def finish_provider_attempt(self, token, *, response=None, error=None):
    provider = token["provider"]
    if error is not None:
      self.provider_events.append(("error", error, provider))
    else:
      self.provider_events.append(("response", response, provider))
    return token["attempt_ordinal"]

  def provider_attempt_ordinal(self, _source):
    return 99

  def sdk_family_for_agent(self, agent):
    return getattr(agent, "provider", "unknown")

  def _provider_disposition(self, _error, _provider):
    return None


class _DeadlineStub(ModuleType):

  def __init__(self):
    super().__init__("multiverse_hermes_patches.model_call_deadline")
    self.turn_ends = 0

  def emit_turn_end(self):
    self.turn_ends += 1

  def invoke_agent_provider_call(
      self, _agent, provider_call, /, *args, **kwargs
  ):
    return provider_call(*args, **kwargs)


class _McpTransportStub(ModuleType):

  def __init__(self, failure=None):
    super().__init__("multiverse_hermes_patches.mcp_transport_outcome")
    self.failure = failure
    self.enabled = []
    self.on_timeout = []

  def begin_turn_capture(self, *, enabled, on_timeout=None):
    self.enabled.append(enabled)
    self.on_timeout.append(on_timeout)
    return object() if enabled else None

  def finish_turn_capture(self, _token):
    return self.failure


def _load_patch(
    monkeypatch,
    original,
    *,
    captured=None,
    provider_call=None,
    summary_call=None,
    mcp_failure=None,
):
  conversation_loop = ModuleType("agent.conversation_loop")
  conversation_loop.run_conversation = original
  conversation_loop.classify_api_error = lambda error, **_kwargs: error
  agent_package = ModuleType("agent")
  agent_package.__path__ = []
  agent_package.conversation_loop = conversation_loop
  run_agent = ModuleType("run_agent")

  class AIAgent:

    provider = "test-provider"

    def _interruptible_streaming_api_call(self, _kwargs):
      return "stream-response"

    def _interruptible_api_call(self, _kwargs):
      if provider_call is not None:
        return provider_call(self, _kwargs)
      return "response"

    def _handle_max_iterations(self, _messages, _api_call_count):
      if summary_call is not None:
        return summary_call(self, _messages, _api_call_count)
      return "summary-response"

  run_agent.AIAgent = AIAgent
  package = ModuleType("multiverse_hermes_patches")
  package.__path__ = []
  capture = _CaptureStub(captured)
  deadline = _DeadlineStub()
  mcp_transport = _McpTransportStub(mcp_failure)
  package.rate_limit_backoff = capture
  package.model_call_deadline = deadline
  package.mcp_transport_outcome = mcp_transport
  monkeypatch.setitem(sys.modules, "agent", agent_package)
  monkeypatch.setitem(sys.modules, "agent.conversation_loop", conversation_loop)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "multiverse_hermes_patches", package)
  monkeypatch.setitem(
      sys.modules, "multiverse_hermes_patches.rate_limit_backoff", capture
  )
  monkeypatch.setitem(
      sys.modules, "multiverse_hermes_patches.model_call_deadline", deadline
  )
  monkeypatch.setitem(
      sys.modules,
      "multiverse_hermes_patches.mcp_transport_outcome",
      mcp_transport,
  )
  spec = importlib.util.spec_from_file_location(
      "_test_hermes_terminal_outcome", _SOURCE
  )
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module, conversation_loop


def _load_actual_capture_and_terminal(monkeypatch, original, provider_call):
  """Load the two production patch modules together around a fake Hermes."""
  conversation_loop = ModuleType("agent.conversation_loop")
  conversation_loop.run_conversation = original
  agent_package = ModuleType("agent")
  agent_package.__path__ = []
  agent_package.conversation_loop = conversation_loop
  run_agent = ModuleType("run_agent")

  class AIAgent:

    provider = "gemini"

    def __init__(self):
      self.session_id = "root"

    def _interruptible_streaming_api_call(self, payload):
      return self._interruptible_api_call(payload)

    def _interruptible_api_call(self, payload):
      return provider_call(self, payload)

    def _handle_max_iterations(self, _messages, _api_call_count):
      return "summary"

  run_agent.AIAgent = AIAgent
  package = ModuleType("multiverse_hermes_patches")
  package.__path__ = []
  deadline = _DeadlineStub()
  mcp_transport = _McpTransportStub()
  package.model_call_deadline = deadline
  package.mcp_transport_outcome = mcp_transport
  monkeypatch.setitem(sys.modules, "agent", agent_package)
  monkeypatch.setitem(sys.modules, "agent.conversation_loop", conversation_loop)
  monkeypatch.setitem(sys.modules, "run_agent", run_agent)
  monkeypatch.setitem(sys.modules, "multiverse_hermes_patches", package)
  monkeypatch.setitem(
      sys.modules, "multiverse_hermes_patches.model_call_deadline", deadline
  )
  monkeypatch.setitem(
      sys.modules,
      "multiverse_hermes_patches.mcp_transport_outcome",
      mcp_transport,
  )

  rate_spec = importlib.util.spec_from_file_location(
      "multiverse_hermes_patches.rate_limit_backoff", _RATE_LIMIT_SOURCE
  )
  rate_limit_backoff = importlib.util.module_from_spec(rate_spec)
  monkeypatch.setitem(
      sys.modules,
      "multiverse_hermes_patches.rate_limit_backoff",
      rate_limit_backoff,
  )
  package.rate_limit_backoff = rate_limit_backoff
  rate_spec.loader.exec_module(rate_limit_backoff)

  terminal_spec = importlib.util.spec_from_file_location(
      "_test_actual_hermes_terminal_outcome", _SOURCE
  )
  terminal = importlib.util.module_from_spec(terminal_spec)
  terminal_spec.loader.exec_module(terminal)
  return conversation_loop, AIAgent


def test_provider_call_boundary_records_both_return_and_exception(monkeypatch):
  _module, _conversation_loop = _load_patch(
      monkeypatch, lambda *_args, **_kwargs: {}
  )
  run_agent = sys.modules["run_agent"]
  agent = run_agent.AIAgent()
  assert agent._interruptible_api_call({}) == "response"
  capture = sys.modules["multiverse_hermes_patches.rate_limit_backoff"]
  assert capture.provider_events == [("response", "response", "test-provider")]

  def fail(_self, _kwargs):
    raise ConnectionError("transport prose")

  # Load a fresh module/Class so installation sees the failing original.
  _module, _conversation_loop = _load_patch(
      monkeypatch, lambda *_args, **_kwargs: {}, provider_call=fail
  )
  with pytest.raises(ConnectionError, match="transport prose"):
    sys.modules["run_agent"].AIAgent()._interruptible_api_call({})
  capture = sys.modules["multiverse_hermes_patches.rate_limit_backoff"]
  kind, error, provider = capture.provider_events[-1]
  assert kind == "error"
  assert isinstance(error, ConnectionError)
  assert provider == "test-provider"


def test_direct_max_iteration_boundary_records_return_and_exception(
    monkeypatch,
):
  module, _conversation_loop = _load_patch(
      monkeypatch, lambda *_args, **_kwargs: {}
  )
  agent = sys.modules["run_agent"].AIAgent()

  assert (
      module.invoke_captured_agent_provider_call(
          agent, lambda *, value: value, value="summary"
      )
      == "summary"
  )
  capture = sys.modules["multiverse_hermes_patches.rate_limit_backoff"]
  assert capture.provider_events == [("response", "summary", "test-provider")]

  original = ConnectionError("source-owned provider failure")

  def fail():
    raise original

  with pytest.raises(ConnectionError) as caught:
    module.invoke_captured_agent_provider_call(agent, fail)
  assert caught.value is original
  assert capture.provider_events[-1] == (
      "error",
      original,
      "test-provider",
  )


def test_max_iteration_summary_is_not_a_provider_capture_boundary(monkeypatch):
  _module, _conversation_loop = _load_patch(
      monkeypatch, lambda *_args, **_kwargs: {}
  )
  agent = sys.modules["run_agent"].AIAgent()
  assert agent._handle_max_iterations([], 90) == "summary-response"
  capture = sys.modules["multiverse_hermes_patches.rate_limit_backoff"]
  assert capture.provider_events == []


def test_local_max_iteration_summary_exception_is_not_provider_infra(
    monkeypatch,
):
  def fail(_agent, _messages, _api_call_count):
    raise TimeoutError("structured summary timeout")

  _module, _conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: {},
      summary_call=fail,
  )
  agent = sys.modules["run_agent"].AIAgent()
  with pytest.raises(TimeoutError, match="structured summary timeout"):
    agent._handle_max_iterations([], 90)
  capture = sys.modules["multiverse_hermes_patches.rate_limit_backoff"]
  assert capture.provider_events == []


def _sideband_env(monkeypatch, tmp_path):
  path = tmp_path / "terminal.jsonl"
  path.touch(mode=0o600)
  os.chmod(path, 0o600)
  monkeypatch.setenv("MULTIVERSE_HERMES_TERMINAL_SIDEBAND", str(path))
  monkeypatch.setenv("MULTIVERSE_HERMES_TERMINAL_NONCE", "nonce-1")
  return path


def _records(path):
  return [json.loads(line) for line in path.read_text().splitlines()]


def _captured_event(
    provider_failure,
    source_error=None,
    *,
    model_failure=None,
    ordinal=7,
):
  sdk_family = (
      provider_failure.get("provider")
      if isinstance(provider_failure, dict)
      else "openai"
  )
  return {
      "attempt_ordinal": ordinal,
      "source_response": None,
      "source_error": source_error,
      "sdk_family": sdk_family,
      "response_type": "sdk_exception",
      "response_kind": "provider_error",
      "provider_terminal_reason": None,
      "has_error": True,
      "content_present": None,
      "provider_failure": provider_failure,
      "provider_context_code": (
          "CONTEXT_LENGTH_EXCEEDED"
          if model_failure == "context_window"
          else None
      ),
  }


def _response_event(
    kind,
    *,
    sdk_family="openai",
    reason="stop",
    content_present=True,
    ordinal=7,
    source_response=None,
):
  response_type = {
      "anthropic": "anthropic_message",
      "google": "google_chat_completion",
      "openai": "openai_chat_completion",
  }[sdk_family]
  return {
      "attempt_ordinal": ordinal,
      "source_response": source_response,
      "source_error": None,
      "sdk_family": sdk_family,
      "response_type": response_type,
      "response_kind": kind,
      "provider_terminal_reason": reason,
      "has_error": False,
      "content_present": content_present,
      "provider_failure": None,
      "provider_context_code": None,
  }


def _bind(expected, ordinal=7):
  expected["_multiverse_terminal_provider_attempt_ordinal"] = ordinal
  return expected


def test_healthy_return_emits_one_bound_record_and_preserves_result(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  agent = SimpleNamespace(session_id="root-session")
  expected = {
      "final_response": "done",
      "completed": True,
      "failed": False,
      "interrupted": False,
      "turn_exit_reason": "text_response(finish_reason=stop)",
  }
  _bind(expected)

  def original(_agent, _user_message, **_kwargs):
    return expected

  _module, conversation_loop = _load_patch(
      monkeypatch, original, captured=[_response_event("text_stop")]
  )
  actual = conversation_loop.run_conversation(
      agent, "hello", task_id="root-session"
  )

  assert actual is expected
  assert len(_records(path)) == 1
  record = _records(path)[0]
  assert record["record_version"] == 3
  assert record["stream_nonce"] == "nonce-1"
  assert record["root_session_id"] == "root-session"
  assert record["agent_session_id"] == "root-session"
  assert record["turn_index"] == 0
  assert record["outcome"] == "model_response"
  assert record["response_text"] == "done"
  assert record["mcp_failure"] is None
  assert (
      sys.modules["multiverse_hermes_patches.model_call_deadline"].turn_ends
      == 1
  )


@pytest.mark.parametrize(
    ("reason", "response"),
    [
        ("actionless_model_response", "(empty)"),
        ("text_response(finish_reason=stop)", ""),
        ("text_response(finish_reason=stop)", "   "),
    ],
)
def test_completed_empty_or_actionless_response_is_model_malformed(
    monkeypatch, tmp_path, reason, response
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": response,
      "completed": True,
      "failed": False,
      "interrupted": False,
      "turn_exit_reason": reason,
  }
  _bind(expected)

  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[_response_event("empty_stop", content_present=False)],
  )
  actual = conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert actual is expected
  record = _records(path)[0]
  assert record["outcome"] == "model_malformed"
  assert record["response_text"] is None


def test_gemini_malformed_function_call_is_model_malformed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": "(empty)",
      "completed": True,
      "failed": False,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": "actionless_model_response",
  }
  _bind(expected)

  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "malformed_tool_call",
              sdk_family="google",
              reason="malformed_function_call",
              content_present=False,
          )
      ],
  )
  actual = conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert actual is expected
  record = _records(path)[0]
  assert record["outcome"] == "model_malformed"
  assert record["provider_response_kind"] == "malformed_tool_call"
  assert record["provider_terminal_reason"] == "malformed_function_call"
  assert record["response_text"] is None


def test_gemini_malformed_finish_with_text_stays_model_malformed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": "partial text",
      "completed": True,
      "failed": False,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": "other",
  }
  _bind(expected)
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "malformed_tool_call",
              sdk_family="google",
              reason="malformed_function_call",
              content_present=True,
          )
      ],
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )
  record = _records(path)[0]
  assert record["outcome"] == "model_malformed"
  assert record["response_text"] is None


def test_image_patch_adds_source_owned_invalid_tool_exhaustion_reason():
  dockerfile = _HERMES_DOCKERFILE.read_text(encoding="utf-8")

  assert (
      '"turn_exit_reason": "invalid_tool_call_retries_exhausted"' in dockerfile
  )
  assert (
      "Hermes invalid-tool exhaustion has a typed model outcome" in dockerfile
  )


def test_repeated_invalid_tool_name_exhaustion_is_model_malformed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": None,
      "completed": False,
      "failed": False,
      "interrupted": False,
      "partial": True,
      "turn_exit_reason": "invalid_tool_call_retries_exhausted",
      # This prose deliberately has no classification authority.
      "error": "opaque harness text",
  }
  _bind(expected)

  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "tool_call", reason="tool_calls", content_present=False
          )
      ],
  )
  actual = conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert actual is expected
  record = _records(path)[0]
  assert record["outcome"] == "model_malformed"
  assert (
      record["hermes_turn_exit_reason"] == "invalid_tool_call_retries_exhausted"
  )
  assert record["completed"] is False
  assert record["response_text"] is None
  assert "opaque harness text" not in path.read_text()


@pytest.mark.parametrize(
    ("sdk_family", "provider_reason"),
    [
        ("openai", "content_filter"),
        ("google", "content_filter"),
        ("anthropic", "refusal"),
    ],
)
def test_nonempty_policy_response_is_bound_to_exact_attempt(
    monkeypatch, tmp_path, sdk_family, provider_reason
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": "Provider supplied a bounded refusal",
      "completed": True,
      "failed": False,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": "text_response(finish_reason=content_filter)",
  })
  event = _response_event(
      "policy",
      sdk_family=sdk_family,
      reason=provider_reason,
      content_present=True,
  )
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[event],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "provider_policy"
  assert (
      record["hermes_turn_exit_reason"]
      == "text_response(finish_reason=content_filter)"
  )
  assert record["provider_terminal_reason"] == provider_reason
  assert record["terminal_provider_attempt_ordinal"] == 7
  assert record["response_text"] is None
  assert "bounded refusal" not in path.read_text()


def test_failed_anthropic_refusal_is_provider_policy(monkeypatch, tmp_path):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": None,
      "completed": False,
      "failed": True,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": None,
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "policy",
              sdk_family="anthropic",
              reason="refusal",
              content_present=False,
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "provider_policy"
  assert record["final_response_shape"] == "none"
  assert record["failed"] is True


def test_failed_google_policy_return_remains_execution_error(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": None,
      "completed": False,
      "failed": True,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": None,
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "policy",
              sdk_family="google",
              reason="content_filter",
              content_present=False,
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert _records(path)[0]["outcome"] == "execution_error"


@pytest.mark.parametrize(
    ("sdk_family", "provider_reason"),
    [("anthropic", "max_tokens"), ("google", "length"), ("openai", "length")],
)
def test_structured_output_limit_is_model_output_limit(
    monkeypatch, tmp_path, sdk_family, provider_reason
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": "partial response",
      "completed": False,
      "failed": False,
      "partial": True,
      "interrupted": False,
      "turn_exit_reason": None,
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "unknown",
              sdk_family=sdk_family,
              reason=provider_reason,
              content_present=True,
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "model_output_limit"
  assert record["partial"] is True


def test_unknown_terminal_reason_is_not_output_limit(monkeypatch, tmp_path):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": "partial response",
      "completed": False,
      "failed": False,
      "partial": True,
      "interrupted": False,
      "turn_exit_reason": None,
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "unknown",
              sdk_family="openai",
              reason="other",
              content_present=True,
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert _records(path)[0]["outcome"] == "execution_error"


def test_empty_google_policy_response_is_not_model_malformed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": "(empty)",
      "completed": True,
      "failed": False,
      "partial": False,
      "interrupted": False,
      "turn_exit_reason": "actionless_model_response",
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "policy",
              sdk_family="google",
              reason="content_filter",
              content_present=False,
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "provider_policy"
  assert record["final_response_shape"] == "multiverse_empty_sentinel"


def test_recovered_policy_does_not_override_later_healthy_attempt(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind(
      {
          "final_response": "healthy answer",
          "completed": True,
          "failed": False,
          "interrupted": False,
          "turn_exit_reason": "text_response(finish_reason=stop)",
      },
      ordinal=8,
  )
  events = [
      _response_event(
          "policy",
          reason="content_filter",
          content_present=False,
          ordinal=7,
      ),
      _response_event("text_stop", ordinal=8),
  ]
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=events,
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "model_response"
  assert record["terminal_provider_attempt_ordinal"] == 8
  assert record["response_text"] == "healthy answer"


def test_policy_then_unrelated_local_failure_has_no_terminal_binding(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": "local failure prose",
      "completed": False,
      "failed": True,
      "interrupted": False,
      "turn_exit_reason": "later_local_failure",
  }
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "policy", reason="content_filter", content_present=False
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["terminal_provider_attempt_ordinal"] is None
  assert "local failure prose" not in path.read_text()


def test_policy_shape_disagreement_is_unresolved_not_malformed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = _bind({
      "final_response": "(empty)",
      "completed": True,
      "failed": False,
      "interrupted": False,
      "turn_exit_reason": "actionless_model_response",
  })
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      captured=[
          _response_event(
              "policy", reason="content_filter", content_present=True
          )
      ],
  )

  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert _records(path)[0]["outcome"] == "execution_error"


@pytest.mark.parametrize("kind", ["timeout", "connection", "auth", "unknown"])
def test_mcp_transport_latch_overrides_normal_looking_response(
    monkeypatch, tmp_path, kind
):
  path = _sideband_env(monkeypatch, tmp_path)
  expected = {
      "final_response": "normal-looking answer after transport JSON",
      "completed": True,
      "failed": False,
      "interrupted": False,
      "turn_exit_reason": "text_response(finish_reason=stop)",
  }

  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: expected,
      mcp_failure={"kind": kind},
  )
  actual = conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert actual is expected
  record = _records(path)[0]
  assert record["outcome"] == "mcp_transport_failure"
  assert record["mcp_failure"] == {"kind": kind}
  assert record["response_text"] is None
  assert "normal-looking answer" not in path.read_text()


def test_tool_timeout_interrupts_the_agent_and_stays_transport_failure(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  interrupted = {
      "final_response": None,
      "completed": False,
      "failed": False,
      "interrupted": True,
      "turn_exit_reason": "interrupted",
  }
  _module, conversation_loop = _load_patch(
      monkeypatch,
      lambda *_args, **_kwargs: interrupted,
      mcp_failure={"kind": "timeout"},
  )
  agent = SimpleNamespace(session_id="root", interrupt=lambda: None)

  conversation_loop.run_conversation(agent, "hello", task_id="root")

  stub = sys.modules["multiverse_hermes_patches.mcp_transport_outcome"]
  assert stub.on_timeout == [agent.interrupt]
  record = _records(path)[0]
  assert record["outcome"] == "mcp_transport_failure"
  assert record["mcp_failure"] == {"kind": "timeout"}


def test_mcp_transport_latch_overrides_later_escaping_exception(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  original_error = RuntimeError("unrelated local failure")

  def original(*_args, **_kwargs):
    raise original_error

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      mcp_failure={"kind": "connection"},
  )

  with pytest.raises(RuntimeError) as caught:
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  assert caught.value is original_error
  record = _records(path)[0]
  assert record["outcome"] == "mcp_transport_failure"
  assert record["mcp_failure"] == {"kind": "connection"}
  assert record["exception_type"] == "builtins.RuntimeError"


def test_compression_leaf_is_recorded_without_changing_root_binding(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  agent = SimpleNamespace(session_id="root-session")

  def original(_agent, _user_message, **_kwargs):
    _agent.session_id = "compression-child"
    return {
        "final_response": "done",
        "completed": True,
        "failed": False,
        "interrupted": False,
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }

  _module, conversation_loop = _load_patch(monkeypatch, original)
  conversation_loop.run_conversation(agent, "hello", task_id="root-session")

  record = _records(path)[0]
  assert record["root_session_id"] == "root-session"
  assert record["agent_session_id"] == "compression-child"


def test_failed_provider_return_uses_sdk_fact_and_drops_error_text(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }

  def original(_agent, _user_message, **_kwargs):
    return _bind({
        "final_response": "API call failed after 10 retries: secret prose",
        "completed": False,
        "failed": True,
        "interrupted": False,
    })

  _module, conversation_loop = _load_patch(
      monkeypatch, original, captured=[_captured_event(provider)]
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "provider_failure"
  assert record["provider_failure"] == provider
  assert record["response_text"] is None
  assert "secret prose" not in path.read_text()


def test_source_context_exhaustion_is_a_typed_model_outcome(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return {
        "final_response": "context error prose",
        "completed": False,
        "failed": True,
        "interrupted": False,
        "compression_exhausted": True,
    }

  _module, conversation_loop = _load_patch(monkeypatch, original)
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "model_context_window"
  assert record["hermes_turn_exit_reason"] is None
  assert record["response_text"] is None
  assert "context error prose" not in path.read_text()


def test_source_context_with_non_string_response_is_unresolved(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return {
        "final_response": {"unexpected": "shape"},
        "completed": False,
        "failed": True,
        "interrupted": False,
        "compression_exhausted": True,
    }

  _module, conversation_loop = _load_patch(monkeypatch, original)
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["final_response_shape"] == "unknown"
  assert record["response_text"] is None


def test_final_context_code_is_a_typed_model_outcome(monkeypatch, tmp_path):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return _bind({
        "final_response": "context error prose",
        "completed": False,
        "failed": True,
        "interrupted": False,
    })

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(None, model_failure="context_window")],
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "model_context_window"
  assert record["hermes_turn_exit_reason"] is None
  assert record["response_text"] is None


def test_intermediate_provider_error_cannot_authorize_later_execution_error(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }

  def original(_agent, _user_message, **_kwargs):
    return {
        "final_response": "content policy blocked",
        "completed": False,
        "failed": True,
        "interrupted": False,
    }

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(provider), _captured_event(None)],
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["provider_failure"] is None
  assert record["response_text"] is None
  assert "content policy blocked" not in path.read_text()


def test_retry_exhaustion_uses_explicit_terminal_provider_ordinal(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }

  def original(_agent, _user_message, **_kwargs):
    return _bind({
        "final_response": "API call failed after 10 retries: secret prose",
        "completed": False,
        # Hermes 0.15.1 does not set failed=True on this exact exit path.
        "failed": False,
        "interrupted": False,
        "turn_exit_reason": "all_retries_exhausted_no_response",
    })

  _module, conversation_loop = _load_patch(
      monkeypatch, original, captured=[_captured_event(provider)]
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "provider_failure"
  assert record["provider_failure"] == provider
  assert record["response_text"] is None
  assert "secret prose" not in path.read_text()


def test_provider_failure_with_non_string_response_is_unresolved(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }

  def original(_agent, _user_message, **_kwargs):
    return _bind({
        "final_response": ["unexpected", "shape"],
        "completed": False,
        "failed": True,
        "interrupted": False,
    })

  _module, conversation_loop = _load_patch(
      monkeypatch, original, captured=[_captured_event(provider)]
  )
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["final_response_shape"] == "unknown"
  assert record["response_text"] is None


@pytest.mark.parametrize(
    "reason",
    [
        "error_near_max_iterations(provider text)",
        "max_iterations_reached(90/90)",
        "partial_stream_recovery",
        None,
    ],
)
def test_every_non_allowlisted_return_is_execution_error(
    monkeypatch, tmp_path, reason
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return {
        "final_response": "Hermes-generated explanation",
        "completed": True,
        "failed": False,
        "interrupted": False,
        "turn_exit_reason": reason,
    }

  _module, conversation_loop = _load_patch(monkeypatch, original)
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["response_text"] is None
  assert "Hermes-generated explanation" not in path.read_text()


def test_stop_reason_without_completed_flag_is_not_healthy(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return {
        "final_response": "partial answer",
        "completed": False,
        "failed": False,
        "interrupted": False,
        "turn_exit_reason": "text_response(finish_reason=stop)",
    }

  _module, conversation_loop = _load_patch(monkeypatch, original)
  conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["response_text"] is None


def test_unknown_non_mapping_return_is_bound_harness_failure(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    return "unexpected early return"

  _module, conversation_loop = _load_patch(monkeypatch, original)
  actual = conversation_loop.run_conversation(
      SimpleNamespace(session_id="root"), "hello", task_id="root"
  )

  assert actual == "unexpected early return"
  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["exception_type"] == "InvalidRunConversationReturn"
  assert record["response_text"] is None
  assert "unexpected early return" not in path.read_text()


def test_exception_emits_one_harness_failure_then_reraises(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)

  def original(_agent, _user_message, **_kwargs):
    raise LookupError("untrusted exception prose")

  _module, conversation_loop = _load_patch(monkeypatch, original)
  with pytest.raises(LookupError, match="untrusted exception prose"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  records = _records(path)
  assert len(records) == 1
  assert records[0]["outcome"] == "harness_failure"
  assert records[0]["exception_type"] == "builtins.LookupError"
  assert "untrusted exception prose" not in path.read_text()
  assert (
      sys.modules["multiverse_hermes_patches.model_call_deadline"].turn_ends
      == 1
  )


def test_stale_provider_event_cannot_relabel_unrelated_escaping_exception(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  stale_provider_failure = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "anthropic",
  }

  def original(_agent, _user_message, **_kwargs):
    raise LookupError("unrelated Hermes bug")

  stale_error = type("ProviderError", (), {"status_code": 429})()
  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(stale_provider_failure, stale_error)],
  )
  with pytest.raises(LookupError, match="unrelated Hermes bug"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_failure"] is None


def test_suppressed_exception_context_is_not_a_provider_cause(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  stale_error = type(
      "ProviderRateLimitError",
      (Exception,),
      {"__module__": "google.genai.errors", "status_code": 429},
  )()
  provider_failure = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "http_status": 429,
      "provider": "google",
  }

  def original(_agent, _user_message, **_kwargs):
    try:
      raise stale_error
    except BaseException:
      raise ValueError("handler bug") from None

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(provider_failure, stale_error)],
  )
  with pytest.raises(ValueError, match="handler bug"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_failure"] is None


def test_exact_captured_builtin_timeout_keeps_provider_attribution(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  timeout = TimeoutError("provider timeout")
  provider_failure = {
      "disposition": "transient_infra",
      "error_kind": "timeout",
      "http_status": 408,
      "provider": "google",
  }

  def original(_agent, _user_message, **_kwargs):
    raise timeout

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(provider_failure, timeout)],
  )
  with pytest.raises(TimeoutError, match="provider timeout"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "provider_failure"
  assert record["provider_failure"] == provider_failure


def test_error_inside_a_response_cannot_type_an_escaping_exception(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  timeout = TimeoutError("provider response error")
  provider_failure = {
      "disposition": "transient_infra",
      "error_kind": "timeout",
      "http_status": 408,
      "provider": "google",
  }
  event = _captured_event(provider_failure, timeout)
  event["response_type"] = "provider_error_response"

  def original(_agent, _user_message, **_kwargs):
    raise timeout

  _module, conversation_loop = _load_patch(
      monkeypatch, original, captured=[event]
  )
  with pytest.raises(TimeoutError, match="provider response error"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_response_type"] == "provider_error_response"
  assert record["response_text"] is None


def test_explicit_wrapper_cause_keeps_exact_captured_provider_attribution(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  timeout = TimeoutError("provider timeout")
  provider_failure = {
      "disposition": "transient_infra",
      "error_kind": "timeout",
      "http_status": 408,
      "provider": "google",
  }

  def original(_agent, _user_message, **_kwargs):
    try:
      raise timeout
    except TimeoutError as error:
      raise RuntimeError("explicit provider wrapper") from error

  _module, conversation_loop = _load_patch(
      monkeypatch,
      original,
      captured=[_captured_event(provider_failure, timeout)],
  )
  with pytest.raises(RuntimeError, match="explicit provider wrapper"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "provider_failure"
  assert record["provider_failure"] == provider_failure


def test_actual_capture_module_binds_builtin_timeout_to_google(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  timeout = TimeoutError("provider timeout prose")

  def provider_call(_agent, _payload):
    raise timeout

  def original(agent, _user_message, **_kwargs):
    return agent._interruptible_api_call({})

  conversation_loop, agent_type = _load_actual_capture_and_terminal(
      monkeypatch, original, provider_call
  )
  with pytest.raises(TimeoutError, match="provider timeout prose"):
    conversation_loop.run_conversation(agent_type(), "hello", task_id="root")

  record = _records(path)[0]
  assert record["outcome"] == "provider_failure"
  assert record["provider_failure"] == {
      "disposition": "transient_infra",
      "error_kind": "timeout",
      "http_status": 408,
      "provider": "google",
  }
  assert "provider timeout prose" not in path.read_text()


def test_actual_capture_binds_google_length_to_output_limit(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="length",
              message=SimpleNamespace(content="partial", tool_calls=[]),
          )
      ],
      error=None,
  )

  def provider_call(_agent, _payload):
    return response

  def original(agent, _user_message, **_kwargs):
    agent._interruptible_api_call({})
    return {
        "final_response": "partial",
        "completed": False,
        "failed": False,
        "partial": True,
        "interrupted": False,
        "turn_exit_reason": None,
        "_multiverse_terminal_provider_attempt_ordinal": getattr(
            agent, "_multiverse_provider_attempt_ordinal"
        ),
    }

  conversation_loop, agent_type = _load_actual_capture_and_terminal(
      monkeypatch, original, provider_call
  )
  conversation_loop.run_conversation(agent_type(), "hello", task_id="root")

  record = _records(path)[0]
  assert record["outcome"] == "model_output_limit"
  assert record["provider_terminal_reason"] == "length"


def test_hermes_rewrite_cannot_relabel_provider_stop_as_output_limit(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  response = SimpleNamespace(
      choices=[
          SimpleNamespace(
              finish_reason="stop",
              message=SimpleNamespace(content="partial", tool_calls=[]),
          )
      ],
      error=None,
  )

  def provider_call(_agent, _payload):
    return response

  def original(agent, _user_message, **_kwargs):
    captured_response = agent._interruptible_api_call({})
    # Reproduce Hermes' local Ollama/GLM heuristic after the trusted provider
    # boundary has captured the upstream stop reason.
    captured_response.choices[0].finish_reason = "length"
    return {
        "final_response": "partial",
        "completed": False,
        "failed": False,
        "partial": True,
        "interrupted": False,
        "turn_exit_reason": None,
        "_multiverse_terminal_provider_attempt_ordinal": getattr(
            agent, "_multiverse_provider_attempt_ordinal"
        ),
    }

  conversation_loop, agent_type = _load_actual_capture_and_terminal(
      monkeypatch, original, provider_call
  )
  agent = agent_type()
  agent.provider = "openrouter"
  conversation_loop.run_conversation(agent, "hello", task_id="root")

  record = _records(path)[0]
  assert record["outcome"] == "execution_error"
  assert record["provider_terminal_reason"] == "stop"


def test_actual_capture_module_does_not_reuse_prior_429_for_internal_error(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider_error = type(
      "ProviderRateLimitError", (Exception,), {"status_code": 429}
  )("rate limit prose")

  def provider_call(_agent, _payload):
    raise provider_error

  def original(agent, _user_message, **_kwargs):
    try:
      agent._interruptible_api_call({})
    except BaseException:
      raise LookupError("later internal bug") from None

  conversation_loop, agent_type = _load_actual_capture_and_terminal(
      monkeypatch, original, provider_call
  )
  with pytest.raises(LookupError, match="later internal bug"):
    conversation_loop.run_conversation(agent_type(), "hello", task_id="root")

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_failure"] is None
  assert "rate limit prose" not in path.read_text()
  assert "later internal bug" not in path.read_text()


def test_uncaptured_structural_provider_cause_is_not_guessed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider_error = type(
      "APITimeoutError", (Exception,), {"__module__": "anthropic"}
  )

  def original(_agent, _user_message, **_kwargs):
    try:
      raise provider_error("provider timeout")
    except provider_error as error:
      raise RuntimeError("Hermes wrapper") from error

  _module, conversation_loop = _load_patch(monkeypatch, original)
  with pytest.raises(RuntimeError, match="Hermes wrapper"):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_failure"] is None


def test_uncaptured_structural_provider_connection_is_not_guessed(
    monkeypatch, tmp_path
):
  path = _sideband_env(monkeypatch, tmp_path)
  provider_error = type(
      "APIConnectionError", (Exception,), {"__module__": "openai"}
  )

  def original(_agent, _user_message, **_kwargs):
    raise provider_error("untrusted transport prose")

  _module, conversation_loop = _load_patch(monkeypatch, original)
  with pytest.raises(provider_error):
    conversation_loop.run_conversation(
        SimpleNamespace(session_id="root"), "hello", task_id="root"
    )

  record = _records(path)[0]
  assert record["outcome"] == "harness_failure"
  assert record["provider_failure"] is None
  assert "untrusted transport prose" not in path.read_text()
