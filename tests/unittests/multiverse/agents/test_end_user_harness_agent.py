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

"""Tests for EndUserHarnessAgent — focuses on the agent contract and the assumptions
the eval pipeline relies on."""

import copy
import json
import os
import sys
import tempfile
from types import ModuleType
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from requests import ConnectionError as RequestsConnectionError
from requests import HTTPError
from requests import ReadTimeout

from multiverse.agents.base import BaseAgent
from multiverse.agents.end_user_harness_agent import _send_failure_owns_terminal_outcome
from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.config import FINAL_ASSERTION_BUDGET_SECONDS
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.prompt_composition import action_system_prompt_digest
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_user_prompt_with_developer_instruction
from multiverse.execution.prompt_composition import developer_instruction_digest
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.harnesses.common.execution import HarnessToolExecutionContext
from multiverse.harnesses.common.trace_reconcile import native_turns_cover_trusted_calls
from multiverse.harnesses.common.trace_reconcile import reconcile_native_turns_with_trusted_calls
from multiverse.harnesses.openclaw.projection import ValidatedGateCall
from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime
from multiverse.harnesses.openclaw.trace import openclaw_block_text
from multiverse.harnesses.openclaw.trace import read_secured_openclaw_terminal_error
from multiverse.harnesses.openclaw.trace import split_openclaw_blocks
from multiverse.harnesses.openclaw.trace import translate_openclaw_exec
from multiverse.harnesses.openhands.trace import clean_openhands_tool_call_id
from multiverse.harnesses.openhands.trace import openhands_content_text
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import ToolMessage
from multiverse.utils.watchdog import WatchdogTimeout


def _with_system_prompt_digest(config):
  """Model the worker's setup-file delivery in otherwise host-only fixtures.

  Explicit digest values are never replaced, so handshake failure tests still
  exercise the real constructor guard.
  """
  config = dict(config)
  if config.get("harness_type", "opencode") in ("hermes", "opencode"):
    prompt = build_action_system_prompt(
        is_multiturn=bool(config.get("is_multiturn_sample", False)),
        is_cursor=bool(config.get("is_cursor_sample", False)),
        model_name=config.get("model", ""),
        developer_instruction_text=config.get("developer_instruction_text"),
        global_context_variables=config.get("global_context_variables"),
        include_developer_instruction=developer_instruction_in_system(),
    )
    config.setdefault(
        "harness_system_prompt_digest", action_system_prompt_digest(prompt)
    )
  return config


def _end_user_harness_agent(config, *, tools):
  return EndUserHarnessAgent(_with_system_prompt_digest(config), tools=tools)


def test_send_failure_precedence_requires_structured_exception_type():
  assert _send_failure_owns_terminal_outcome(
      UnscoredExecutionError(
          error_kind="terminal_failure",
          phase="harness",
          detail="typed",
      )
  )
  assert not _send_failure_owns_terminal_outcome(
      RuntimeError("[error_gate] malformed: model-controlled lookalike")
  )


def test_send_failure_precedence_preserves_scored_budget_aborts():
  """A watchdog budget abort kills the harness, so the follow-up trace read
  fails by construction; that must never relabel the scored termination."""
  for label in ("Hermes", "OpenCode", "OpenHands"):
    assert _send_failure_owns_terminal_outcome(
        RuntimeError(
            f"{label} model-call budget exceeded (budget: 320, used: 321)"
        )
    )
  # Model-controlled lookalikes with extra prose stay unowned (anchored match).
  assert not _send_failure_owns_terminal_outcome(
      RuntimeError(
          "tool output said: Hermes model-call budget exceeded"
          " (budget: 320, used: 321) trailing"
      )
  )
  assert not _send_failure_owns_terminal_outcome(
      RuntimeError("Hermes model-call budget exceeded (budget: over, used: n)")
  )


class TestRequiredProjectionTransaction(unittest.TestCase):

  @staticmethod
  def _agent():
    agent = object.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = SimpleNamespace(
        secured=True,
        assistant_base=2,
        compaction_calls_base=1,
        _last_compaction_model_calls=0,
        reported_calls=3,
        last_usage={"model_calls": 1},
        last_response_diagnostics={"before": True},
        last_response_projection={"native_turn_index": 1},
        gate_instance_id="a" * 32,
        seen_gate_call_ids={"b" * 32},
        projection_event_count=4,
        projection_event_digest="c" * 64,
        projection_calls={"b" * 32: "before"},
        projection_evidence_status="validated",
    )
    agent._execution_context = HarnessToolExecutionContext()
    agent._execution_context.add_call("before", {}, "before")
    agent._execution_context.add_result("before", "ok", "before")
    agent._trusted_tool_failure = {"before": True}
    agent._trusted_tool_unresolved_failure = {"before": True}
    agent._last_usage = {"model_calls": 1}
    agent._is_first_turn = False
    return agent

  def test_failure_after_each_candidate_stage_rolls_back_every_cursor(self):
    for failure_stage in range(1, 5):
      with self.subTest(failure_stage=failure_stage):
        agent = self._agent()
        history = [HumanMessage(content="before")]
        runtime_before = copy.deepcopy(agent._openclaw_runtime.__dict__)
        context_before = copy.deepcopy(agent._execution_context.__dict__)
        history_before = [message.to_dict() for message in history]

        def fail_after_candidate_stages(_history, _call_type):
          runtime = agent._openclaw_runtime
          runtime.projection_event_count = 99
          runtime.projection_event_digest = "d" * 64
          runtime.seen_gate_call_ids.add("e" * 32)
          if failure_stage >= 2:
            runtime.assistant_base = 99
            runtime.reported_calls = 99
            runtime.last_usage = {"model_calls": 99}
          if failure_stage >= 3:
            agent._execution_context.clear()
            agent._execution_context.add_call("after", {}, "after")
            agent._trusted_tool_failure = {"after": True}
            agent._last_usage = {"model_calls": 99}
          if failure_stage >= 4:
            _history.append(AIMessage(content="unaccepted"))
            agent._is_first_turn = True
          raise HarnessSecurityError("injected_projection_failure")

        agent._step_impl = fail_after_candidate_stages

        with self.assertRaisesRegex(
            HarnessSecurityError, "injected_projection_failure"
        ):
          agent.step(history)

        self.assertEqual(agent._openclaw_runtime.__dict__, runtime_before)
        self.assertEqual(agent._execution_context.__dict__, context_before)
        self.assertEqual(
            [message.to_dict() for message in history], history_before
        )
        self.assertEqual(agent._trusted_tool_failure, {"before": True})
        self.assertEqual(
            agent._trusted_tool_unresolved_failure, {"before": True}
        )
        self.assertEqual(agent._last_usage, {"model_calls": 1})
        self.assertFalse(agent._is_first_turn)


def _ack_call_log_reset(mock_requests):
  """Serve the exact acknowledgement emitted by the trusted control route."""
  mock_requests.delete.return_value = MagicMock(
      status_code=200,
      **{"json.return_value": {"status": "cleared"}},
  )


def _trusted_call(
    call_id,
    tool_name,
    args,
    result,
    *,
    status="success",
    **extra,
):
  return {
      "id": call_id,
      "tool_name": tool_name,
      "args": args,
      "result": result,
      "status": status,
      **extra,
  }


def _trusted_log(*calls):
  return {"calls": list(calls), "count": len(calls)}


def _native_turns(*calls):
  return [
      {
          "text": "",
          "narration": "",
          "calls": [{
              "name": call["tool_name"],
              "args": call["args"],
              "id": call["id"],
              "result": call["result"],
          }],
          "native_activity": [],
      }
      for call in calls
  ]


def _json_response(payload, *, status_code=200):
  return MagicMock(
      ok=status_code == 200,
      status_code=status_code,
      content=json.dumps(payload).encode(),
      json=MagicMock(return_value=payload),
      raise_for_status=MagicMock(),
  )


def _opencode_assistant_info(
    *,
    finish="stop",
    error=None,
    message_id="assistant-terminal",
):
  """Build the source-owned OpenCode assistant fields used by test fakes."""

  info = {
      "id": message_id,
      "sessionID": "sess-1",
      "role": "assistant",
      "time": {"created": 10, "completed": 11},
  }
  if finish is not None:
    info["finish"] = finish
  if error is not None:
    info["error"] = error
  return info


def _stub_trusted_call_log(
    mock_requests,
    *calls,
    opencode_terminal=None,
):
  """Serve trusted call-log and default OpenCode session evidence routes."""
  call_log_response = _json_response(_trusted_log(*calls))
  usage_response = _json_response({"total": 0})

  def get(url, *args, **kwargs):
    del args, kwargs
    if str(url).endswith("/_control/call_log"):
      return call_log_response
    if str(url).endswith("/budget/usage"):
      return usage_response
    if "/session/" in str(url) and str(url).endswith("/message"):
      # OpenCode's hardened adapter requires the persisted current-turn window,
      # not just the final POST body. These shared happy-path fixtures use one
      # response object for session creation and message completion, so mirror
      # that exact assistant envelope into the source-owned GET route.
      payload = opencode_terminal
      if payload is None:
        payload = mock_requests.post.return_value.json()
      if not isinstance(payload, dict):
        raise AssertionError("mocked OpenCode POST payload is not an object")
      return _json_response([payload])
    raise AssertionError(f"unexpected mocked GET: {url}")

  mock_requests.get.side_effect = get


def _valid_native_trace(agent, *calls):
  """Patch the native reader with an explicit valid current-turn trace."""
  return patch.object(
      agent, "_get_native_turns", return_value=_native_turns(*calls)
  )


def _openclaw_runtime(
    *,
    config_dir="",
    sessions_dir="",
    logs_dir="",
    terminal=None,
    session_key="",
    session_id="",
    transcript_filename="",
    run_id="",
    sample_id="",
    side_effect_policy_digest="f" * 64,
):
  return OpenClawTurnRuntime(
      url="http://localhost:18789",
      token="test-token",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=900,
      max_model_calls=None,
      multiverse_url="http://localhost:7100",
      session_key=session_key,
      session_id=session_id,
      transcript_filename=transcript_filename,
      run_id=run_id,
      sample_id=sample_id,
      config_dir=config_dir,
      sessions_dir=sessions_dir,
      logs_dir=logs_dir,
      terminal=terminal or {},
      side_effect_policy_digest=side_effect_policy_digest,
  )


class TestHarnessToolExecutionContext(unittest.TestCase):
  """HarnessToolExecutionContext records calls and results in a fixed format."""

  def test_add_call_format(self):
    ctx = HarnessToolExecutionContext()
    ctx.add_call("gridwell_mail_send", {"to": "a@b.com"}, "call-1")
    self.assertEqual(len(ctx.tool_calls), 1)
    self.assertEqual(ctx.tool_calls[0]["name"], "gridwell_mail_send")
    self.assertEqual(ctx.tool_calls[0]["args"], {"to": "a@b.com"})
    self.assertEqual(ctx.tool_calls[0]["id"], "call-1")

  def test_add_result_format(self):
    ctx = HarnessToolExecutionContext()
    ctx.add_result("gridwell_mail_send", {"status": "sent"}, "call-1")
    self.assertEqual(len(ctx.tool_results), 1)
    self.assertEqual(ctx.tool_results[0]["function_name"], "gridwell_mail_send")
    self.assertEqual(ctx.tool_results[0]["response"], {"status": "sent"})
    self.assertEqual(ctx.tool_results[0]["id"], "call-1")
    self.assertEqual(ctx.tool_results[0]["status"], "success")

  def test_clear(self):
    ctx = HarnessToolExecutionContext()
    ctx.add_call("a", {}, "1")
    ctx.add_result("a", {}, "1")
    ctx.clear()
    self.assertEqual(len(ctx.tool_calls), 0)
    self.assertEqual(len(ctx.tool_results), 0)


class TestEndUserHarnessAgentContract(unittest.TestCase):
  """EndUserHarnessAgent must satisfy the agent contract so the engine's
  isinstance checks work."""

  def _make_agent(self, harness_type="opencode", **extra_config):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": harness_type,
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "",
        **extra_config,
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail", "contacts"])

  def test_is_base_agent(self):
    agent = self._make_agent()
    self.assertIsInstance(agent, BaseAgent)

  def test_isinstance_check_for_eval_bypass(self):
    """The engine uses isinstance(agent, EndUserHarnessAgent) to bypass the
    iterative tool loop."""
    agent = self._make_agent()
    # This is the actual check the engine does
    self.assertTrue(isinstance(agent, EndUserHarnessAgent))

  def test_non_human_input_raises_typed_internal_error(self):
    agent = self._make_agent()

    with self.assertRaises(HarnessInternalError) as raised:
      agent.step([AIMessage(content="not a new user turn")])

    self.assertEqual(raised.exception.harness, "opencode")
    self.assertEqual(
        raised.exception.error_kind, "invalid_conversation_history"
    )
    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  def test_harness_turns_are_not_wrapped_in_provider_capacity(self):
    for harness_type in ("opencode", "openclaw", "openhands", "hermes"):
      with self.subTest(harness_type=harness_type):
        agent = self._make_agent(harness_type=harness_type)
        runtime = getattr(agent, f"_{harness_type}_runtime")
        runtime.execute = MagicMock(return_value="done")
        send = getattr(agent, f"_send_to_{harness_type}")

        with patch(
            "multiverse.providers.provider_capacity.provider_capacity"
        ) as capacity:
          self.assertEqual(send("prompt"), "done")

        capacity.assert_not_called()
        runtime.execute.assert_called_once()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openhands_native_conversion_diagnostics_reach_response(
      self, mock_requests
  ):
    agent = self._make_agent(harness_type="openhands")
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    class _ConvertibleEvent:

      @staticmethod
      def events_to_messages(_events):
        raise AssertionError("empty conversion must not be attempted")

    sdk = ModuleType("openhands.sdk")
    sdk.LLMConvertibleEvent = _ConvertibleEvent
    package = ModuleType("openhands")
    package.sdk = sdk

    def send(_prompt):
      agent._openhands_runtime.last_events = [object()]
      return "Done"

    with (
        patch.dict(sys.modules, {"openhands": package, "openhands.sdk": sdk}),
        patch.object(agent, "_send_to_openhands", side_effect=send),
    ):
      response, _ = agent.step([HumanMessage(content="hello")])

    self.assertEqual(
        response.response_diagnostics["native_message_conversion"],
        "no_convertible_events",
    )
    self.assertEqual(
        response.response_diagnostics["native_convertible_events"], 0
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openhands_conversion_failure_diagnostics_reach_failed_response(
      self, mock_requests
  ):
    agent = self._make_agent(harness_type="openhands")
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    class _ConvertibleEvent:

      @staticmethod
      def events_to_messages(_events):
        raise ValueError("opaque SDK conversion failure")

    sdk = ModuleType("openhands.sdk")
    sdk.LLMConvertibleEvent = _ConvertibleEvent
    package = ModuleType("openhands")
    package.sdk = sdk

    def send(_prompt):
      agent._openhands_runtime.last_events = [_ConvertibleEvent()]
      return "Done"

    history = [HumanMessage(content="hello")]
    with (
        patch.dict(sys.modules, {"openhands": package, "openhands.sdk": sdk}),
        patch.object(agent, "_send_to_openhands", side_effect=send),
        self.assertRaises(NativeTraceMalformedError),
    ):
      agent.step(history)

    self.assertIsInstance(history[-1], AIMessage)
    self.assertEqual(history[-1].content, "Done")
    self.assertEqual(
        history[-1].response_diagnostics["native_message_conversion"],
        "failed",
    )
    self.assertEqual(
        history[-1].response_diagnostics["native_message_conversion_error"],
        "ValueError",
    )

  def test_keeps_multiverse_rest_origin_separate_from_control_plane(self):
    agent = self._make_agent(
        harness_rest_url="http://localhost:7100",
        harness_control_url="http://localhost:7103",
    )
    self.assertEqual(agent._multiverse_url, "http://localhost:7100")
    self.assertEqual(agent._control_url, "http://localhost:7103")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_returns_ai_message_and_dict(self, mock_requests):
    """step() must return (AIMessage, dict) with tool_calls and function_responses."""
    agent = self._make_agent()

    # Mock OpenCode session create
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "Done"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_call = _trusted_call("c1", "gridwell_mail_send", {"to": "x"}, "ok")
    _stub_trusted_call_log(mock_requests, trusted_call)
    # Mock call log clear
    _ack_call_log_reset(mock_requests)

    history = [HumanMessage(content="Send an email")]
    with _valid_native_trace(agent, trusted_call):
      model_response, response_dict = agent.step(history)

    self.assertIsInstance(model_response, AIMessage)
    self.assertIn("function_call", response_dict)
    self.assertIn("function_responses", response_dict)
    self.assertTrue(response_dict["function_call"])
    # Final response has no tool_calls (clean for serialization)
    self.assertEqual(len(model_response.tool_calls), 0)
    # Intermediate AI message in history also has the tool calls
    ai_intermediate = history[1]
    self.assertIsInstance(ai_intermediate, AIMessage)
    self.assertEqual(len(ai_intermediate.tool_calls), 1)
    self.assertEqual(
        ai_intermediate.tool_calls[0]["name"], "gridwell_mail_send"
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_raises_trusted_tool_provider_failure(self, mock_requests):
    agent = self._make_agent()
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "tool failed"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_call = _trusted_call(
        "c1",
        "device_actions_open_app",
        {"app_name": "Calendar"},
        None,
        status="error",
        error="provider-specific detail",
        failure_disposition={
            "disposition": "setup_infra",
            "error_kind": "authentication",
            "provider": "google",
            "http_status": 401,
            "phase": "tool_call",
            "provider_reason": "api_key_invalid",
        },
    )
    _stub_trusted_call_log(mock_requests, trusted_call)
    _ack_call_log_reset(mock_requests)
    history = [HumanMessage(content="Open Calendar")]

    with (
        _valid_native_trace(agent, trusted_call),
        self.assertRaises(ProviderInfrastructureError) as raised,
    ):
      agent.step(history)

    self.assertEqual(raised.exception.disposition, "setup_infra")
    self.assertEqual(raised.exception.error_kind, "authentication")
    self.assertEqual(raised.exception.phase, "tool_call")
    self.assertEqual(raised.exception.provider_reason, "api_key_invalid")
    self.assertEqual(len(history), 3)
    self.assertEqual(
        history[1].tool_calls[0]["name"], "device_actions_open_app"
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_raises_trusted_tool_unresolved_after_preserving_trace(
      self, mock_requests
  ):
    agent = self._make_agent()
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "tool failed"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_call = _trusted_call(
        "c1",
        "device_actions_open_app",
        {"app_name": "Calendar"},
        None,
        status="error",
        error="opaque non-scoreable tool failure",
        unresolved_failure={
            "error_kind": "tool_provider_unclassified",
            "provider": "google",
            "http_status": 400,
            "phase": "tool_call",
        },
    )
    _stub_trusted_call_log(mock_requests, trusted_call)
    _ack_call_log_reset(mock_requests)
    history = [HumanMessage(content="Open Calendar")]

    with (
        _valid_native_trace(agent, trusted_call),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step(history)

    self.assertEqual(raised.exception.error_kind, "tool_provider_unclassified")
    self.assertEqual(raised.exception.provider, "google")
    self.assertEqual(raised.exception.http_status, 400)
    self.assertEqual(len(history), 3)
    self.assertEqual(
        history[1].tool_calls[0]["name"], "device_actions_open_app"
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_retrieve_rejects_call_with_two_outcome_authorities(
      self, mock_requests
  ):
    agent = self._make_agent()
    _stub_trusted_call_log(
        mock_requests,
        _trusted_call(
            "c1",
            "device_actions_open_app",
            {},
            None,
            status="error",
            failure_disposition={
                "disposition": "transient_infra",
                "error_kind": "rate_limit",
            },
            unresolved_failure={
                "error_kind": "tool_provider_unclassified",
                "phase": "tool_call",
            },
        ),
    )

    with self.assertRaisesRegex(
        (HarnessSecurityError, NativeTraceMalformedError),
        "call_log_outcome_conflict",
    ):
      agent._retrieve_tool_calls()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_retrieve_rejects_invalid_trusted_failure_mapping(
      self, mock_requests
  ):
    agent = self._make_agent()
    _stub_trusted_call_log(
        mock_requests,
        _trusted_call(
            "c1",
            "device_actions_open_app",
            {},
            None,
            status="error",
            failure_disposition={
                "disposition": "security_failure",
                "error_kind": "forged",
            },
        ),
    )

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_failure_disposition_invalid"
    ):
      agent._retrieve_tool_calls()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_rejects_non_human_message(self, mock_requests):
    agent = self._make_agent()
    history = [AIMessage(content="I am the AI")]
    with self.assertRaises(HarnessInternalError) as raised:
      agent.step(history)
    self.assertEqual(
        raised.exception.error_kind, "invalid_conversation_history"
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_clears_call_log_before_each_turn(self, mock_requests):
    """Each turn must clear the call log so only that turn's calls are captured."""
    agent = self._make_agent()

    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "ok"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with _valid_native_trace(agent):
      agent.step([HumanMessage(content="turn 1")])

    # Verify DELETE was called on the call log
    delete_calls = [
        c
        for c in mock_requests.delete.call_args_list
        if "/_control/call_log" in str(c)
    ]
    self.assertGreaterEqual(len(delete_calls), 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_valid_empty_receipt_and_empty_native_trace_can_score(
      self, mock_requests
  ):
    """An explicit pair of empty trusted sources proves no tools were used."""
    agent = self._make_agent()
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with (
        patch.object(agent, "_send_to_opencode", return_value="Done"),
        _valid_native_trace(agent),
    ):
      response, response_dict = agent.step([HumanMessage(content="hello")])

    self.assertEqual(response.content, "Done")
    self.assertFalse(response_dict["function_call"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_missing_native_trace_blocks_an_otherwise_successful_turn(
      self, mock_requests
  ):
    agent = self._make_agent()
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with (
        patch.object(agent, "_send_to_opencode", return_value="Done"),
        patch.object(agent, "_get_native_turns", return_value=None),
        self.assertRaisesRegex(
            NativeTraceMalformedError, "native_trace_unavailable_after_turn"
        ),
    ):
      agent.step([HumanMessage(content="hello")])


class TestEndUserHarnessAgentOpenClaw(unittest.TestCase):
  """OpenClaw-specific behavior."""

  def _make_agent(self, **extra):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "test-token",
        "openclaw_side_effect_policy_digest": "f" * 64,
        **extra,
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  def test_secured_run_requires_prebound_session_identity(self):
    with self.assertRaisesRegex(RuntimeError, "session binding is invalid"):
      self._make_agent(
          openclaw_terminal={
              "gate_control_url": "http://127.0.0.1:1/_control",
              "gate_control_key_file": "/key/gate",
              "cleanup_control_url": "http://127.0.0.1:2/_control",
              "cleanup_control_key_file": "/key/cleanup",
          }
      )

  def test_secured_run_reads_only_the_prebound_transcript(self):
    with tempfile.TemporaryDirectory() as tmp:
      sessions = os.path.join(tmp, "sessions")
      os.makedirs(sessions)
      session_id = "12345678-1234-4123-8123-123456789abc"
      exact_name = f"{session_id}.jsonl"
      exact_path = os.path.join(sessions, exact_name)
      decoy_path = os.path.join(sessions, "newer-decoy.jsonl")
      with open(exact_path, "w") as f:
        f.write('{"type":"session","id":"bound"}\n')
      with open(decoy_path, "w") as f:
        f.write('{"type":"session","id":"decoy"}\n')
      os.utime(decoy_path, (2_000_000_000, 2_000_000_000))
      agent = self._make_agent(
          openclaw_sessions_dir=sessions,
          openclaw_session_key="agent:main:multiverse-task-" + "a" * 32,
          openclaw_session_id=session_id,
          openclaw_transcript_filename=exact_name,
          openclaw_run_id="runner-123",
          openclaw_sample_id="sample-456",
          openclaw_terminal={
              "gate_control_url": "http://127.0.0.1:1/_control",
              "gate_control_key_file": "/key/gate",
              "cleanup_control_url": "http://127.0.0.1:2/_control",
              "cleanup_control_key_file": "/key/cleanup",
          },
      )

      self.assertEqual(agent._openclaw_runtime.transcript_path(), exact_path)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_first_turn_scoreable_terminal_retains_native_v2_boundary(
      self, mock_requests
  ):
    session_id = "12345678-1234-4123-8123-123456789abc"
    agent = self._make_agent(
        openclaw_session_key="agent:main:multiverse-task-" + "a" * 32,
        openclaw_session_id=session_id,
        openclaw_transcript_filename=f"{session_id}.jsonl",
        openclaw_run_id="runner-123",
        openclaw_sample_id="sample-456",
        openclaw_terminal={"enabled": True},
    )
    runtime = agent._openclaw_runtime
    _ack_call_log_reset(mock_requests)

    def fail_with_structured_terminal(_prompt):
      agent._runtime_started = True
      runtime._resolve_structured_terminal(
          response_text="",
          terminal={
              "version": 1,
              "outcome": "model_termination",
              "code": "content_filter",
          },
      )

    def read_empty_terminal_turn():
      runtime.last_response_projection = {
          "native_turn_id": "assistant-refusal",
          "native_turn_index": 0,
          "already_projected": False,
          "semantic_batch_count": 0,
      }
      return []

    history = [HumanMessage(content="hello")]
    with (
        patch.object(agent, "_send_to_openclaw", fail_with_structured_terminal),
        patch.object(agent, "_retrieve_tool_calls"),
        patch.object(agent, "_get_native_turns", read_empty_terminal_turn),
        self.assertRaises(ScoreableModelError) as raised,
    ):
      agent.step(history)

    self.assertEqual(raised.exception.error_kind, "content_filter")
    self.assertEqual(len(history), 2)
    marker = history[-1]
    self.assertIsInstance(marker, AIMessage)
    self.assertEqual(marker.content, "")
    self.assertEqual(marker.tool_calls, [])
    self.assertEqual(marker.trace_projection_version, 2)
    self.assertEqual(marker.native_turn_id, "assistant-refusal")
    self.assertEqual(marker.native_turn_index, 0)
    self.assertEqual(marker.semantic_batch_count, 0)
    self.assertEqual(marker.terminal_outcome["status"], "content_filter")

    from multiverse.verification.execution_trace import build_execution_trace

    trace = build_execution_trace([message.to_dict() for message in history])
    self.assertEqual(trace["trace_format"], "multiverse.execution_trace.v2")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_sends_auth_header(self, mock_requests):
    agent = self._make_agent()

    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={"choices": [{"message": {"content": "ok"}}]}
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with _valid_native_trace(agent):
      agent.step([HumanMessage(content="hello")])

    # Find the chat completions POST call
    post_calls = mock_requests.post.call_args_list
    chat_call = [c for c in post_calls if "/v1/chat/completions" in str(c)]
    self.assertGreaterEqual(len(chat_call), 1)
    headers = chat_call[0].kwargs.get("headers", {})
    self.assertIn("Authorization", headers)
    self.assertEqual(headers["Authorization"], "Bearer test-token")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_pins_session_key_and_sends_only_new_turn(
      self, mock_requests
  ):
    """Multi-turn continuity is held SERVER-SIDE: every chat-completions POST
    carries the task's pinned `X-Openclaw-Session-Key` (so the gateway threads
    the new turn onto the existing session) and the request body contains ONLY
    the new user turn — never a replayed client-side history. The agent keeps
    no client-side `self._messages` list."""
    agent = self._make_agent()

    def _resp(text):
      return MagicMock(
          status_code=200,
          content=json.dumps(
              {"choices": [{"message": {"content": text}}]}
          ).encode(),
          json=MagicMock(
              return_value={"choices": [{"message": {"content": text}}]}
          ),
          raise_for_status=MagicMock(),
      )

    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with _valid_native_trace(agent):
      mock_requests.post.return_value = _resp("turn 1 response")
      agent.step([HumanMessage(content="turn 1")])
      mock_requests.post.return_value = _resp("turn 2 response")
      agent.step([HumanMessage(content="turn 2")])

    # No client-side history is maintained.
    self.assertFalse(hasattr(agent, "_messages"))

    chat_calls = [
        c
        for c in mock_requests.post.call_args_list
        if "/v1/chat/completions" in str(c)
    ]
    self.assertEqual(len(chat_calls), 2)
    keys = []
    for turn, c in enumerate(chat_calls, start=1):
      messages = c.kwargs["json"]["messages"]
      # Assert the security property directly rather than by message count:
      # exactly one user turn, carrying only THIS turn's text, and no
      # assistant/tool history replayed from the client side.
      self.assertEqual([m["role"] for m in messages], ["system", "user"])
      self.assertEqual(messages[0]["content"], agent._system_prompt)
      self.assertEqual(f"turn {turn}", messages[1]["content"])
      other_turn = 2 if turn == 1 else 1
      self.assertNotIn(f"turn {other_turn}", messages[1]["content"])
      keys.append(c.kwargs["headers"]["X-Openclaw-Session-Key"])
    # Both turns pin the SAME per-task session key (server-side continuity).
    self.assertEqual(keys[0], keys[1])
    self.assertTrue(keys[0].startswith("multiverse-task-"))

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_sends_developer_instruction_as_system_on_every_turn(
      self, mock_requests
  ):
    """The DI rides a system-role message, which the pinned gateway folds into
    `extraSystemPrompt` and APPENDS to its own agent prompt.

    It must ride EVERY turn: `extraSystemPrompt` is run-scoped, not
    session-persisted, so first-turn-only injection would silently drop the
    developer instruction from turn 2 onward. It must never also appear in the
    user turn (double injection), and the user turn must still carry only the
    new turn's text.
    """
    agent = self._make_agent(
        developer_instruction_text="Always output [NEEDLE TEST]",
        global_context_variables="timezone: UTC",
    )

    def _resp(text):
      payload = {"choices": [{"message": {"content": text}}]}
      return MagicMock(
          status_code=200,
          content=json.dumps(payload).encode(),
          json=MagicMock(return_value=payload),
          raise_for_status=MagicMock(),
      )

    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)

    with _valid_native_trace(agent):
      mock_requests.post.return_value = _resp("turn 1 response")
      agent.step([HumanMessage(content="turn 1")])
      mock_requests.post.return_value = _resp("turn 2 response")
      agent.step([HumanMessage(content="turn 2")])

    chat_calls = [
        c
        for c in mock_requests.post.call_args_list
        if "/v1/chat/completions" in str(c)
    ]
    self.assertEqual(len(chat_calls), 2)
    for c in chat_calls:
      body = c.kwargs["json"]
      messages = body["messages"]
      self.assertEqual([m["role"] for m in messages], ["system", "user"])
      self.assertIn("Always output [NEEDLE TEST]", messages[0]["content"])
      self.assertEqual(messages[0]["content"], agent._system_prompt)
      self.assertLess(
          messages[0]["content"].index("timezone: UTC"),
          messages[0]["content"].index("Always output [NEEDLE TEST]"),
      )
      # Exactly once across the whole serialized request: no double injection.
      self.assertEqual(
          json.dumps(body).count("ADDITIONAL MANDATORY INSTRUCTIONS"), 1
      )
      # Never in the user role.
      self.assertNotIn("[NEEDLE TEST]", messages[1]["content"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_user_di_follows_system_context_and_precedes_query(
      self, mock_requests
  ):
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      agent = self._make_agent(
          developer_instruction_text="Always output [NEEDLE TEST]",
          global_context_variables="timezone: UTC",
      )
      first_user = build_user_prompt_with_developer_instruction(
          "Send an email", "Always output [NEEDLE TEST]"
      )
      payload = {"choices": [{"message": {"content": "ok"}}]}
      _stub_trusted_call_log(mock_requests)
      _ack_call_log_reset(mock_requests)
      mock_requests.post.return_value = MagicMock(
          status_code=200,
          content=json.dumps(payload).encode(),
          json=MagicMock(return_value=payload),
          raise_for_status=MagicMock(),
      )
      with _valid_native_trace(agent):
        agent.step([HumanMessage(content=first_user)])
        agent.step([HumanMessage(content="Follow up")])

    chat_calls = [
        call
        for call in mock_requests.post.call_args_list
        if "/v1/chat/completions" in str(call)
    ]
    self.assertEqual(len(chat_calls), 2)
    for call, expected_user in zip(chat_calls, (first_user, "Follow up")):
      messages = call.kwargs["json"]["messages"]
      self.assertEqual(
          messages,
          [
              {"role": "system", "content": agent._system_prompt},
              {"role": "user", "content": expected_user},
          ],
      )
      self.assertIn("timezone: UTC", messages[0]["content"])
      self.assertNotIn("[NEEDLE TEST]", messages[0]["content"])
    self.assertLess(
        first_user.index("[NEEDLE TEST]"), first_user.index("Send an email")
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_without_developer_instruction_sends_benchmark_system_prompt(
      self, mock_requests
  ):
    """Benchmark instructions use the native channel even without a DI."""
    agent = self._make_agent()
    payload = {"choices": [{"message": {"content": "ok"}}]}
    _stub_trusted_call_log(mock_requests)
    _ack_call_log_reset(mock_requests)
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        content=json.dumps(payload).encode(),
        json=MagicMock(return_value=payload),
        raise_for_status=MagicMock(),
    )
    with _valid_native_trace(agent):
      agent.step([HumanMessage(content="hello")])

    chat_calls = [
        c
        for c in mock_requests.post.call_args_list
        if "/v1/chat/completions" in str(c)
    ]
    self.assertEqual(
        chat_calls[0].kwargs["json"]["messages"],
        [
            {"role": "system", "content": agent._system_prompt},
            {"role": "user", "content": "hello"},
        ],
    )


class TestEndUserHarnessAgentSystemPrompt(unittest.TestCase):
  """_build_system_prompt covers every sample type and DI placement.

  Benchmark instructions and context always use the native system channel.
  DI either follows context there or precedes the query in the user turn.
  """

  def _agent(self, **config_overrides):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    config.update(config_overrides)
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  def _build(self, **config_overrides):
    return self._agent(**config_overrides)._system_prompt

  def test_st_default_uses_single_turn_action_prompt(self):
    """ST without developer instructions uses the ordinary action prompt."""
    from multiverse.execution.prompts import SINGLE_TURN_ACTION_SYSTEM_PROMPT

    prompt = self._build()
    self.assertIn("autonomous assistant agent", prompt)
    self.assertIn(
        SINGLE_TURN_ACTION_SYSTEM_PROMPT.format().split("\n")[0], prompt
    )

  def test_st_developer_instruction_uses_the_system_prompt(self):
    """ST benchmark instructions and DI share the native system channel."""
    agent = self._agent(
        developer_instruction_text="Custom instruction for this task"
    )
    self.assertIn("autonomous assistant agent", agent._system_prompt)
    self.assertIn("Custom instruction for this task", agent._system_prompt)
    self.assertEqual(
        agent._system_prompt.count("ADDITIONAL MANDATORY INSTRUCTIONS"), 1
    )
    self.assertIn(
        "Custom instruction for this task", agent._developer_instruction_block
    )
    self.assertIn(
        "ADDITIONAL MANDATORY INSTRUCTIONS", agent._developer_instruction_block
    )

  def test_st_with_global_context_variables(self):
    """ST with global_context_variables → appended to prompt."""
    prompt = self._build(global_context_variables="timezone: UTC")
    self.assertIn("timezone: UTC", prompt)

  def test_st_cursor_sample(self):
    """A Cursor-tagged ST sample uses the Cursor action prompt."""
    prompt = self._build(is_cursor_sample=True)
    self.assertIn("AI coding assistant", prompt)
    self.assertIn("cursor", prompt)

  def test_st_cursor_developer_instruction_uses_the_system_channel(self):
    """Cursor ST keeps its base prompt; the DI rides the system channel."""
    agent = self._agent(
        is_cursor_sample=True, developer_instruction_text="Override cursor"
    )
    self.assertIn("AI coding assistant", agent._system_prompt)
    self.assertIn("Override cursor", agent._system_prompt)
    self.assertIn("Override cursor", agent._developer_instruction_block)

  def test_mt_uses_multi_turn_action_system_prompt(self):
    """Every MT action agent starts with the multi-turn action prompt."""
    from multiverse.execution.prompts import MULTI_TURN_ACTION_SYSTEM_PROMPT

    prompt = self._build(is_multiturn_sample=True)
    self.assertIn(MULTI_TURN_ACTION_SYSTEM_PROMPT[:20], prompt)

  def test_mt_with_developer_instruction(self):
    """MT developer instructions ride the system channel, not the user turn."""
    agent = self._agent(
        is_multiturn_sample=True,
        developer_instruction_text="Follow these rules",
    )
    self.assertIn("Follow these rules", agent._system_prompt)
    self.assertIn("Follow these rules", agent._developer_instruction_block)

  def test_mt_with_global_context_variables(self):
    """MT with global_context_variables → appended."""
    prompt = self._build(
        is_multiturn_sample=True,
        global_context_variables="user prefers formal tone",
    )
    self.assertIn("user prefers formal tone", prompt)

  def test_mt_all_parts_combined(self):
    """MT uses benchmark instructions, context, then DI in that order."""
    agent = self._agent(
        is_multiturn_sample=True,
        developer_instruction_text="Developer rules",
        global_context_variables="Context vars",
    )
    prompt = agent._system_prompt
    self.assertIn("Context vars", prompt)
    self.assertIn("Developer rules", prompt)
    self.assertIn("Developer rules", agent._developer_instruction_block)
    # Verify order: the base action prompt comes first.
    from multiverse.execution.prompts import MULTI_TURN_ACTION_SYSTEM_PROMPT

    idx_action = prompt.index(MULTI_TURN_ACTION_SYSTEM_PROMPT[:20])
    idx_ctx = prompt.index("Context vars")
    idx_di = prompt.index("Developer rules")
    self.assertLess(idx_action, idx_ctx)
    self.assertLess(idx_ctx, idx_di)

  def test_user_placement_moves_only_the_developer_instruction(self):
    """Only DI moves to the first user turn, not benchmark instructions/context."""
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      agent = self._agent(
          developer_instruction_text="Custom instruction for this task"
      )
    self.assertNotIn("Custom instruction for this task", agent._system_prompt)
    self.assertNotIn("ADDITIONAL MANDATORY INSTRUCTIONS", agent._system_prompt)
    self.assertIn("autonomous assistant agent", agent._system_prompt)
    self.assertEqual(agent._developer_instruction_block, "")

  def test_user_placement_keeps_global_context_in_system_prompt(self):
    """Only DI changes role; context remains after benchmark instructions."""
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      agent = self._agent(
          developer_instruction_text="Custom instruction for this task",
          global_context_variables="timezone: UTC",
      )
    self.assertNotIn("Custom instruction for this task", agent._system_prompt)
    self.assertIn("timezone: UTC", agent._system_prompt)
    self.assertLess(
        agent._system_prompt.index("autonomous assistant agent"),
        agent._system_prompt.index("timezone: UTC"),
    )
    self.assertEqual(agent._developer_instruction_block, "")

  def test_missing_setup_digest_fails_closed(self):
    """A DI-bearing sample whose harness published no digest must not run.

    This is the silent drop: the worker wrote nothing (or wrote another
    sample's block), so the model would never see the developer instruction
    while the result would still look scoreable.
    """
    with self.assertRaises(HarnessSecurityError) as caught:
      self._agent(
          developer_instruction_text="Custom instruction",
          harness_system_prompt_digest="",
      )
    self.assertEqual(
        caught.exception.code, "developer_instruction_channel_mismatch"
    )

  def test_mismatched_setup_digest_fails_closed(self):
    """A digest for a different block must not be accepted."""
    with self.assertRaises(HarnessSecurityError):
      self._agent(
          developer_instruction_text="Custom instruction",
          harness_system_prompt_digest="a" * 64,
      )

  def test_user_placement_without_di_still_requires_setup_digest(self):
    """The handshake protects benchmark instructions/context in both arms."""
    for placement in ("system", "user"):
      with (
          self.subTest(placement=placement),
          patch.dict(
              os.environ,
              {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": placement},
          ),
          self.assertRaises(HarnessSecurityError),
      ):
        self._agent(harness_system_prompt_digest="")

  def test_context_mismatch_fails_even_when_di_digest_matches(self):
    """A valid DI digest cannot hide a different setup-file global context."""
    correct = self._agent(
        developer_instruction_text="Custom instruction",
        global_context_variables="timezone: UTC",
    )
    with self.assertRaises(HarnessSecurityError):
      self._agent(
          developer_instruction_text="Custom instruction",
          developer_instruction_system_digest=developer_instruction_digest(
              "Custom instruction"
          ),
          global_context_variables="timezone: Asia/Seoul",
          harness_system_prompt_digest=action_system_prompt_digest(
              correct._system_prompt
          ),
      )


class TestEndUserHarnessAgentDeveloperInstructionUserPayload(unittest.TestCase):
  """User turns carry DI exactly once only under user placement."""

  _DI = "Always output [NEEDLE TEST] at the end of your response."

  def _config(self, harness_type, **extra):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": harness_type,
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
        "developer_instruction_text": self._DI,
        "developer_instruction_system_digest": developer_instruction_digest(
            self._DI
        ),
        **extra,
    }
    return config

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_user_placement_sends_the_developer_instruction_exactly_once(
      self, mock_req
  ):
    """The evaluator's DI-first user turn is forwarded without another prefix."""
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      config = self._config("opencode")
      config.pop("developer_instruction_system_digest")
      agent = _end_user_harness_agent(config, tools=["gridwell_mail"])
      mock_req.post.return_value = MagicMock(
          status_code=200,
          json=MagicMock(
              return_value={
                  "id": "sess-1",
                  "info": _opencode_assistant_info(),
                  "parts": [{"type": "text", "text": "done"}],
              }
          ),
          raise_for_status=MagicMock(),
      )
      _stub_trusted_call_log(mock_req)
      _ack_call_log_reset(mock_req)

      with _valid_native_trace(agent):
        agent.step([
            HumanMessage(
                content=build_user_prompt_with_developer_instruction(
                    "Send an email", self._DI
                )
            )
        ])

    message_calls = [
        c for c in mock_req.post.call_args_list if "/message" in str(c)
    ]
    self.assertTrue(message_calls)
    first_body = json.dumps(message_calls[0].kwargs["json"])
    self.assertEqual(first_body.count("[NEEDLE TEST]"), 1)
    self.assertEqual(first_body.count("ADDITIONAL MANDATORY INSTRUCTIONS"), 1)
    self.assertNotIn("autonomous assistant agent", first_body)
    self.assertLess(
        first_body.index("[NEEDLE TEST]"), first_body.index("Send an email")
    )

  def test_only_system_placement_carries_the_instruction_in_system_suffix(self):
    """System and user placement have mutually exclusive DI channels."""
    for placement in ("system", "user"):
      with self.subTest(placement=placement):
        with patch.dict(
            os.environ,
            {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": placement},
        ):
          config = self._config("opencode")
          if placement == "user":
            config.pop("developer_instruction_system_digest")
          agent = _end_user_harness_agent(config, tools=["gridwell_mail"])
        self.assertEqual(
            agent._system_prompt.count("[NEEDLE TEST]"),
            int(placement == "system"),
        )
        self.assertEqual(
            agent._developer_instruction_block.count("[NEEDLE TEST]"),
            int(placement == "system"),
        )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_user_placement_does_not_repeat_the_prefix_on_followup(
      self, mock_req
  ):
    """Subsequent user turns retain their original bytes."""
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      config = self._config("opencode")
      config.pop("developer_instruction_system_digest")
      agent = _end_user_harness_agent(config, tools=["gridwell_mail"])
      mock_req.post.return_value = MagicMock(
          status_code=200,
          json=MagicMock(
              return_value={
                  "id": "sess-1",
                  "info": _opencode_assistant_info(),
                  "parts": [{"type": "text", "text": "done"}],
              }
          ),
          raise_for_status=MagicMock(),
      )
      _stub_trusted_call_log(mock_req)
      _ack_call_log_reset(mock_req)
      agent._is_first_turn = False

      with _valid_native_trace(agent):
        agent.step([HumanMessage(content="Send an email")])

    message_calls = [
        c for c in mock_req.post.call_args_list if "/message" in str(c)
    ]
    self.assertTrue(message_calls)
    self.assertEqual(
        message_calls[0].kwargs["json"]["parts"],
        [{"type": "text", "text": "Send an email"}],
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_user_message_carries_the_task_only(self, mock_req):
    agent = _end_user_harness_agent(
        self._config("opencode"), tools=["gridwell_mail"]
    )
    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "done"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      agent.step([HumanMessage(content="Send an email")])

    message_calls = [
        c for c in mock_req.post.call_args_list if "/message" in str(c)
    ]
    self.assertTrue(message_calls)
    for call in message_calls:
      body = json.dumps(call.kwargs.get("json") or {})
      self.assertNotIn("ADDITIONAL MANDATORY INSTRUCTIONS", body)
      self.assertNotIn("[NEEDLE TEST]", body)
    self.assertIn("Send an email", json.dumps(message_calls[0].kwargs["json"]))

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_prompt_carries_the_task_only(self, mock_hermes, mock_req):
    """Hermes' DI lives in SOUL.md, written by the worker; the ACP prompt this
    process sends must therefore be DI-free."""
    mock_hermes.return_value = (
        "done",
        {
            "input_tokens": 1,
            "output_tokens": 1,
            "total_tokens": 2,
            "model_calls": 1,
        },
    )
    config = self._config(
        "hermes",
        harness_url="http://localhost:7102",
        harness_container="hermes-w0",
    )
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])
    call_log = MagicMock(status_code=200)
    call_log.json.return_value = {"calls": [], "count": 0}
    trace = MagicMock(status_code=200)
    trace.json.return_value = {
        "trace_version": 1,
        "status": "ok",
        "session_id": "session-1",
        "latest_turn_id": 0,
        "assistant_turn_count": 1,
        "turns": [],
    }
    mock_req.get.side_effect = [call_log, trace]
    _ack_call_log_reset(mock_req)

    agent.step([HumanMessage(content="Send an email")])

    self.assertTrue(mock_hermes.call_args_list)
    sent = json.dumps([
        {
            "args": [str(arg) for arg in call.args],
            "kwargs": {key: str(value) for key, value in call.kwargs.items()},
        }
        for call in mock_hermes.call_args_list
    ])
    self.assertIn("Send an email", sent)
    self.assertNotIn("ADDITIONAL MANDATORY INSTRUCTIONS", sent)
    self.assertNotIn("[NEEDLE TEST]", sent)

  def test_evidence_record_is_hashes_and_booleans_only(self):
    """The result file must be auditable for placement without re-running the
    sample, and without ever carrying prompt text."""
    agent = _end_user_harness_agent(
        self._config("opencode"), tools=["gridwell_mail"]
    )

    record = agent.developer_instruction_injection()

    self.assertEqual(
        record,
        {
            "channel": "setup_file",
            "placement": "system",
            "needle_present": True,
            "sha256": developer_instruction_digest(self._DI),
            "verified_by": "setup_digest_handshake",
        },
    )
    serialized = json.dumps(record)
    self.assertNotIn("NEEDLE", serialized)
    self.assertNotIn("ADDITIONAL MANDATORY INSTRUCTIONS", serialized)

  def test_evidence_record_names_the_in_process_channel(self):
    config = self._config(
        "openclaw",
        harness_url="http://localhost:18789",
        openclaw_side_effect_policy_digest="f" * 64,
    )
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    record = agent.developer_instruction_injection()

    self.assertEqual(record["channel"], "request")
    self.assertEqual(record["verified_by"], "harness_payload_guard")
    self.assertIs(record["needle_present"], True)

  def test_evidence_record_marks_a_sample_without_developer_instructions(self):
    config = self._config("opencode")
    config.pop("developer_instruction_text")
    config.pop("developer_instruction_system_digest")
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    record = agent.developer_instruction_injection()

    self.assertIs(record["needle_present"], False)
    self.assertEqual(record["sha256"], "")

  def test_evidence_record_reports_the_user_placement(self):
    """The "user" arm of an A/B must be unambiguous in its result: the DI is
    still present, but the harness's native channel carried none of it."""
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      agent = _end_user_harness_agent(
          self._config("opencode"), tools=["gridwell_mail"]
      )

      record = agent.developer_instruction_injection()

    self.assertEqual(
        record,
        {
            "channel": "user_prompt",
            "placement": "user",
            "needle_present": True,
            "sha256": "",
            "verified_by": "prompt_composition",
        },
    )

  def test_openhands_runtime_receives_the_full_system_suffix_separately(self):
    """The native runtime receives benchmark instructions/context/DI together."""
    agent = _end_user_harness_agent(
        self._config("openhands"), tools=["gridwell_mail"]
    )

    self.assertIn(
        "[NEEDLE TEST]", agent._openhands_runtime.system_prompt_suffix
    )
    self.assertEqual(
        agent._openhands_runtime.system_prompt_suffix, agent._system_prompt
    )
    self.assertIn("autonomous assistant agent", agent._system_prompt)

    captured = []
    with patch.object(
        agent._openhands_runtime,
        "execute",
        side_effect=lambda prompt: captured.append(prompt) or "done",
    ):
      agent._send_to_openhands("Send an email")

    self.assertEqual(captured, ["Send an email"])

  def test_openhands_user_arm_still_receives_benchmark_and_context_suffix(self):
    with patch.dict(
        os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
    ):
      agent = _end_user_harness_agent(
          self._config("openhands", global_context_variables="timezone: UTC"),
          tools=["gridwell_mail"],
      )

    suffix = agent._openhands_runtime.system_prompt_suffix
    self.assertEqual(suffix, agent._system_prompt)
    self.assertLess(
        suffix.index("autonomous assistant agent"),
        suffix.index("timezone: UTC"),
    )
    self.assertNotIn(self._DI, suffix)


class TestEndUserHarnessAgentDBState(unittest.TestCase):
  """get_final_db_state must fetch from harness server."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_get_final_db_state_fetches_per_module(self, mock_requests):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "test",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail", "contacts"])

    mock_requests.get.return_value = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"users": {"me": {}}}),
    )

    state = agent.get_final_db_state(["gridwell_mail", "contacts"])

    self.assertEqual(len(state), 2)
    self.assertIn("gridwell_mail", state)
    self.assertIn("contacts", state)

    # Verify correct URLs were called
    urls = [
        c.args[0] if c.args else c.kwargs.get("url", "")
        for c in mock_requests.get.call_args_list
    ]
    self.assertTrue(any("/gridwell_mail/_db_state" in u for u in urls))
    self.assertTrue(any("/contacts/_db_state" in u for u in urls))


class TestEndUserHarnessAgentMultiMessageFormat(unittest.TestCase):
  """step() must produce multi-message conversation history matching
  bare harness agent's iterative format: AI(tool_calls) → Tool(result) → AI(content).
  This ensures log_openai renders Function call before String content."""

  def _make_agent(self, harness_type="opencode"):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": harness_type,
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "test-token",
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail", "contacts"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_with_tools_appends_intermediate_messages(self, mock_req):
    """When tool calls exist, step() appends AI(tool_calls) + ToolMessages
    to conversation_history before returning AI(content)."""
    agent = self._make_agent()

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "Email sent."}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_calls = (
        _trusted_call("c1", "gridwell_mail_send", {"to": "a@b.com"}, "ok"),
        _trusted_call("c2", "contacts_list", {}, [{"name": "Alice"}]),
    )
    _stub_trusted_call_log(mock_req, *trusted_calls)
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="Send an email")]
    with _valid_native_trace(agent, *trusted_calls):
      model_response, response_dict = agent.step(history)

    # Final response should have content but NO tool_calls
    self.assertEqual(model_response.content, "Email sent.")
    self.assertEqual(len(model_response.tool_calls), 0)

    # conversation_history should have intermediate messages appended in
    # 1:1 pairs (AI(one_tool_call) → ToolMessage(its_result)). This preserves
    # the actual execution order from the harness log instead of collapsing
    # everything into a single parallel-style AIMessage.
    # Original: [HumanMessage]
    # After step: [HumanMessage, AI(c1), Tool(c1), AI(c2), Tool(c2)]
    self.assertEqual(len(history), 5)

    from multiverse.providers.messages import ToolMessage

    # First pair: AI(gridwell_mail_send) → Tool(c1)
    ai_c1 = history[1]
    self.assertIsInstance(ai_c1, AIMessage)
    self.assertEqual(ai_c1.content, "")
    self.assertEqual(len(ai_c1.tool_calls), 1)
    self.assertEqual(ai_c1.tool_calls[0]["name"], "gridwell_mail_send")
    self.assertIsInstance(history[2], ToolMessage)
    self.assertEqual(history[2].content, "ok")

    # Second pair: AI(contacts_list) → Tool(c2)
    ai_c2 = history[3]
    self.assertIsInstance(ai_c2, AIMessage)
    self.assertEqual(ai_c2.content, "")
    self.assertEqual(len(ai_c2.tool_calls), 1)
    self.assertEqual(ai_c2.tool_calls[0]["name"], "contacts_list")
    self.assertIsInstance(history[4], ToolMessage)

    # The response carries execution results; calls live in canonical history.
    self.assertTrue(response_dict["function_call"])
    self.assertEqual(len(response_dict["function_responses"]), 2)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_without_tools_no_intermediate_messages(self, mock_req):
    """When no tool calls, step() returns AI(content) with no
    intermediate messages appended."""
    agent = self._make_agent()

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "I don't know."}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="What time is it?")]
    with _valid_native_trace(agent):
      model_response, response_dict = agent.step(history)

    # No intermediate messages appended
    self.assertEqual(len(history), 1)
    self.assertEqual(model_response.content, "I don't know.")
    self.assertEqual(len(model_response.tool_calls), 0)
    self.assertFalse(response_dict["function_call"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_multiturn_keeps_turns_separate(self, mock_req):
    """Each step() call appends only its own turn's intermediate messages.
    Tool calls from turn 1 must not leak into turn 2's messages."""
    agent = self._make_agent(harness_type="openclaw")

    def make_chat_response(text):
      return MagicMock(
          status_code=200,
          json=MagicMock(
              return_value={"choices": [{"message": {"content": text}}]}
          ),
          raise_for_status=MagicMock(),
      )

    # Turn 1: 1 tool call
    mock_req.post.return_value = make_chat_response("Turn 1 done.")
    turn1_call = _trusted_call("t1c1", "gridwell_mail_send", {}, "sent")
    _stub_trusted_call_log(mock_req, turn1_call)
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="Turn 1")]
    with _valid_native_trace(agent, turn1_call):
      resp1, _ = agent.step(history)
    # 1:1 pairing: 1 tool call → AI(c1) + Tool(c1)
    # history: [Human, AI(c1), Tool(c1)]
    turn1_len = len(history)
    self.assertEqual(turn1_len, 3)  # Human + AI(c1) + Tool(c1)

    # Simulate eval loop appending the final response + next human
    history.append(resp1)
    history.append(HumanMessage(content="Turn 2"))

    # Turn 2: 2 tool calls
    mock_req.post.return_value = make_chat_response("Turn 2 done.")
    turn2_calls = (
        _trusted_call("t2c1", "contacts_list", {}, "[]"),
        _trusted_call("t2c2", "contacts_search", {"q": "Bob"}, "found"),
    )
    _stub_trusted_call_log(mock_req, *turn2_calls)

    with _valid_native_trace(agent, *turn2_calls):
      resp2, _ = agent.step(history)
    # 1:1 pairing: turn 2 has 2 tool calls → 2 (AI, Tool) pairs appended
    # [Human, AI(c1), Tool(c1), AI(resp1), Human2, AI(t2c1), Tool(t2c1), AI(t2c2), Tool(t2c2)]
    self.assertEqual(len(history), 9)

    # Verify turn 2's intermediate AI messages only carry turn 2's tool calls
    # (one tool_call per AIMessage under the 1:1 pairing scheme).
    turn2_ai_c1 = history[5]
    turn2_ai_c2 = history[7]
    self.assertIsInstance(turn2_ai_c1, AIMessage)
    self.assertIsInstance(turn2_ai_c2, AIMessage)
    self.assertEqual(len(turn2_ai_c1.tool_calls), 1)
    self.assertEqual(len(turn2_ai_c2.tool_calls), 1)
    self.assertEqual(turn2_ai_c1.tool_calls[0]["name"], "contacts_list")
    self.assertEqual(turn2_ai_c2.tool_calls[0]["name"], "contacts_search")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_serialized_format_matches_bare_harness_agent(self, mock_req):
    """After messages_to_dict, the format should produce the same
    ordering as bare harness agent: Function call before String content."""
    from multiverse.providers.messages import messages_to_dict

    agent = self._make_agent()

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "The URL is abc.com"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_call = _trusted_call("c1", "zira_get_webhooks", {}, "abc.com")
    _stub_trusted_call_log(mock_req, trusted_call)
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="Get webhook")]
    with _valid_native_trace(agent, trusted_call):
      model_response, _ = agent.step(history)
    history.append(model_response)  # eval loop appends final response

    serialized = messages_to_dict(history)

    # Find AI entries in order
    ai_entries = [e for e in serialized if e.get("type") == "ai"]
    tool_entries = [e for e in serialized if e.get("type") == "tool"]

    # First AI entry: has tool_calls, no meaningful content
    self.assertEqual(len(ai_entries[0]["data"].get("tool_calls", [])), 1)
    self.assertEqual(ai_entries[0]["data"]["content"], "")

    # Tool entry comes after first AI
    ai0_idx = serialized.index(ai_entries[0])
    tool0_idx = serialized.index(tool_entries[0])
    self.assertGreater(tool0_idx, ai0_idx)

    # Second AI entry: has content, no tool_calls
    self.assertGreater(len(ai_entries[1]["data"]["content"]), 0)
    self.assertEqual(len(ai_entries[1]["data"].get("tool_calls", [])), 0)

    # Second AI comes after tool
    ai1_idx = serialized.index(ai_entries[1])
    self.assertGreater(ai1_idx, tool0_idx)


class TestEndUserHarnessAgentOpenCodeTimeout(unittest.TestCase):
  """OpenCode session deadlines retain typed infrastructure evidence."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_structured_unknown_error_is_unscored_without_prose_guessing(
      self, mock_req
  ):
    """The trusted terminal error matters; embedded 504 prose does not."""
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "UnknownError",
                        "data": {
                            "message": (
                                '{"code":504,"message":"Upstream idle timeout'
                                ' exceeded","metadata":{"error_type":"timeout"}}'
                            )
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(raised.exception.error_kind, "opencode_unknown_error")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_structured_summary_tool_denial_is_unscored(self, mock_req):
    """A source-owned failed terminal is unscored even when blame is unclear."""
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_sheets"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "UnknownError",
                        "data": {
                            "message": (
                                "Tool call not allowed while generating"
                                " summary:"
                                " multiverse_gridwell_sheets_get_spreadsheet"
                            )
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(raised.exception.error_kind, "opencode_unknown_error")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_timeout_raises(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    # First call (session create) succeeds; message POST raises Timeout.
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, real_requests.Timeout()]
    call_log_response = _json_response(_trusted_log())
    empty_session_response = _json_response([])

    def get(url, *_args, **_kwargs):
      if str(url).endswith("/_control/call_log"):
        return call_log_response
      if "/session/" in str(url) and str(url).endswith("/message"):
        return empty_session_response
      raise AssertionError(f"unexpected mocked GET: {url}")

    mock_req.get.side_effect = get
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(HarnessInternalError) as ctx,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(ctx.exception.error_kind, "turn_deadline_no_progress")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_normal_response_no_raise(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "Done!"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(mock_req)
    control_get = mock_req.get.side_effect
    session_messages = _json_response([message_resp.json.return_value])

    def get(url, *args, **kwargs):
      if "/session/" in str(url) and str(url).endswith("/message"):
        return session_messages
      return control_get(url, *args, **kwargs)

    mock_req.get.side_effect = get
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      resp, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(resp.content, "Done!")
    self.assertEqual(
        resp.terminal_outcome,
        {"source": "opencode", "status": "completed", "provider": "google"},
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_completed_empty_response_keeps_normal_terminal(
      self, mock_req
  ):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": ""}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(mock_req)
    control_get = mock_req.get.side_effect
    session_messages = _json_response([message_resp.json.return_value])

    def get(url, *args, **kwargs):
      if "/session/" in str(url) and str(url).endswith("/message"):
        return session_messages
      return control_get(url, *args, **kwargs)

    mock_req.get.side_effect = get
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      response, response_dict = agent.step([HumanMessage(content="hello")])

    self.assertEqual(response.content, "")
    self.assertEqual(
        response.terminal_outcome,
        {"source": "opencode", "status": "completed", "provider": "google"},
    )
    self.assertEqual(response_dict["usage"]["model_calls"], 1)
    self.assertIs(response_dict["usage"]["model_calls_complete"], True)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_nonretryable_api_error_is_unscored(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "APIError",
                        "data": {
                            "statusCode": 400,
                            "isRetryable": False,
                            "message": "invalid model-selected tool arguments",
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        raised.exception.error_kind, "opencode_api_error_unclassified"
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_message_aborted_is_unresolved(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "MessageAbortedError",
                        "data": {"message": "Aborted"},
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])

    self.assertEqual(raised.exception.error_kind, "opencode_message_aborted")
    self.assertEqual(raised.exception.phase, "opencode_terminal")
    self.assertEqual(raised.exception.provider, "google")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_structured_rate_limit_remains_transient(self, mock_req):
    import requests as real_requests

    from multiverse.exceptions import ProviderInfrastructureError

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "APIError",
                        "data": {
                            "statusCode": 429,
                            "isRetryable": True,
                            "message": "quota",
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(ProviderInfrastructureError) as ctx,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(ctx.exception.disposition, "transient_infra")
    self.assertEqual(ctx.exception.http_status, 429)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_unknown_terminal_is_unscored_without_prose_guessing(
      self, mock_req
  ):
    """A trusted failed terminal is enough; prose does not choose a subtype.

    Deliberately NOT the exact string "The operation timed out." -- that one
    literal, source-owned OpenCode message is a narrow, verified exception
    (see test_opencode_exact_timeout_terminal_is_transient_infra below).
    Everything else, including prose that merely mentions timing out, must
    stay unscored.
    """
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "UnknownError",
                        "data": {
                            "message": (
                                "The request timed out after retrying twice."
                            )
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(raised.exception.error_kind, "opencode_unknown_error")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_exact_timeout_terminal_is_transient_infra(self, mock_req):
    """The one narrow, verified exception to the rule above.

    Both retained-evidence Kimi UnknownError samples carried this exact,
    unparameterized OpenCode-owned string -- not a substring or a heuristic
    keyword match. Covering it through the full EndUserHarnessAgent.step() path
    (not just OpenCodeTurnRuntime.execute directly) so this integration
    entry point cannot silently regress again.
    """
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "UnknownError",
                        "data": {"message": "The operation timed out."},
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(ProviderInfrastructureError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(raised.exception.disposition, "transient_infra")
    self.assertEqual(raised.exception.error_kind, "timeout")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_archived_schema_prose_cannot_become_setup_infra(
      self, mock_req
  ):
    """Without a typed code, schema-looking prose has no skip authority."""
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )
    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    archived_message = (
        "* GenerateContentRequest.tools[0].function_declarations[11]"
        ".parameters.properties[weeks_of_month].items: field predicate"
        " failed: $type == Type.ARRAY\n"
        "* GenerateContentRequest.tools[0].function_declarations[11]"
        ".parameters.properties[weeks_of_month].any_of[0].items: missing"
        " field."
    )
    message_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "info": _opencode_assistant_info(
                    finish=None,
                    error={
                        "name": "APIError",
                        "data": {
                            "message": archived_message,
                            "statusCode": 400,
                            "isRetryable": False,
                        },
                    },
                ),
                "parts": [],
            }
        ),
        raise_for_status=MagicMock(),
    )
    mock_req.post.side_effect = [session_resp, message_resp]
    _stub_trusted_call_log(
        mock_req,
        opencode_terminal=message_resp.json.return_value,
    )
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        raised.exception.error_kind, "opencode_api_error_unclassified"
    )


class TestEndUserHarnessAgentOpenClawTimeout(unittest.TestCase):
  """OpenClaw session deadlines require trusted progress evidence."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_timeout_raises(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "tok",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    mock_req.post.side_effect = real_requests.Timeout()
    _ack_call_log_reset(mock_req)

    with self.assertRaises(HarnessInternalError) as ctx:
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(ctx.exception.error_kind, "turn_deadline_no_progress")


class TestEndUserHarnessAgentResponseCannotSelfSkip(unittest.TestCase):
  """Model response prose cannot select benchmark infrastructure status."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_rate_limit_prose_is_not_infra_marked(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "tok",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "choices": [{
                    "message": {
                        "content": (
                            "⚠️ API rate limit reached. Please try again later."
                        )
                    }
                }]
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      response, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        response.content, "⚠️ API rate limit reached. Please try again later."
    )
    from multiverse.utils.error_gate import is_infra_marked_error

    self.assertFalse(is_infra_marked_error(response.content))

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_normal_response_no_raise(self, mock_req):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "tok",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={"choices": [{"message": {"content": "Done!"}}]}
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      resp, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(resp.content, "Done!")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_bad_request_terminal_is_unscored(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "openclaw",
            "harness_url": "http://localhost:18789",
            "harness_control_url": "http://localhost:7018",
            "harness_token": "tok",
        },
        tools=["gridwell_mail"],
    )
    mock_req.post.return_value = MagicMock(
        content=b'{"error":true}',
        status_code=200,
        json=MagicMock(
            return_value={
                "error": {
                    "code": "bad_request",
                    "status": 400,
                    "message": "invalid model-selected tool arguments",
                }
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(UnscoredExecutionError) as raised,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(raised.exception.error_kind, "openclaw_error_unclassified")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_structured_rate_limit_remains_transient(self, mock_req):
    import requests as real_requests

    from multiverse.exceptions import ProviderInfrastructureError

    mock_req.Timeout = real_requests.Timeout
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "openclaw",
            "harness_url": "http://localhost:18789",
            "harness_control_url": "http://localhost:7018",
            "harness_token": "tok",
        },
        tools=["gridwell_mail"],
    )
    mock_req.post.return_value = MagicMock(
        content=b'{"error":true}',
        status_code=200,
        json=MagicMock(
            return_value={
                "error": {
                    "code": "rate_limit",
                    "status": 429,
                    "message": "quota exhausted",
                }
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with (
        _valid_native_trace(agent),
        self.assertRaises(ProviderInfrastructureError) as ctx,
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(ctx.exception.disposition, "transient_infra")
    self.assertEqual(ctx.exception.http_status, 429)


class TestEndUserHarnessAgentModelProse(unittest.TestCase):
  """Model-authored prose cannot select any benchmark outcome."""

  def _make_agent(self, harness_type="openclaw"):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": harness_type,
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "tok",
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_transient_infra_prose_passes_through(self, mock_req):
    agent = self._make_agent("openclaw")

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "choices": [{
                    "message": {
                        "content": "Some confusing body the gate flags as 503."
                    }
                }]
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      response, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        response.content, "Some confusing body the gate flags as 503."
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_auth_prose_passes_through(self, mock_req):
    """Even plausible auth prose has no trusted outcome authority."""
    agent = self._make_agent("openclaw")

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={"choices": [{"message": {"content": "auth body"}}]}
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      response, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(response.content, "auth body")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_context_window_prose_passes_through(self, mock_req):
    """Only a source-owned terminal marker can prove context exhaustion."""
    agent = self._make_agent("openclaw")

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "choices": [{
                    "message": {
                        "content": (
                            "Context overflow: prompt too large for the"
                            " model. Try /reset (or /new) to start a fresh"
                            " session, or use a larger-context model."
                        )
                    }
                }]
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      response, _ = agent.step([HumanMessage(content="hello")])
    self.assertIn("Context overflow", response.content)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_normal_prose_passes_through(self, mock_req):
    agent = self._make_agent("openclaw")

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={"choices": [{"message": {"content": "Done!"}}]}
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      resp, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(resp.content, "Done!")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_response_mentioning_rate_limit_does_not_raise(self, mock_req):
    """A legitimate response mentioning 'rate limit' must NOT raise.

    A substring check on the response would trigger on tool outputs and
    answers that merely contain the phrase.
    """
    agent = self._make_agent("openclaw")

    mock_req.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "choices": [{
                    "message": {
                        "content": (
                            "Sent the Slick message about API rate limits "
                            "in our developer docs."
                        )
                    }
                }]
            }
        ),
        raise_for_status=MagicMock(),
    )
    _stub_trusted_call_log(mock_req)
    _ack_call_log_reset(mock_req)

    with _valid_native_trace(agent):
      resp, _ = agent.step([HumanMessage(content="hello")])
    self.assertIn("rate limit", resp.content.lower())


class TestAgentFactory(unittest.TestCase):
  """agent_factory must recognize end_user_harness_agent."""

  def test_create_end_user_harness_agent(self):
    from multiverse.agents.agent_factory import create_agent

    config = {
        "agent_type": "end_user_harness_agent",
        "model": "test",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = create_agent(_with_system_prompt_digest(config), ["gridwell_mail"])
    self.assertIsInstance(agent, EndUserHarnessAgent)

  def test_unknown_agent_raises(self):
    from multiverse.agents.agent_factory import create_agent

    with self.assertRaises(ValueError):
      create_agent({"agent_type": "nonexistent"}, [])


class TestPortAllocation(unittest.TestCase):
  """Port allocation must not collide across workers."""

  def test_no_port_collision_across_workers(self):
    """4 workers must have non-overlapping port ranges."""
    all_ports = set()
    for worker_id in range(4):
      base = 7100 + (worker_id * 10)
      rest = base
      mcp = base + 1
      agent = base + 2
      browser = base + 4  # openclaw browser = gateway + 2
      ports = {rest, mcp, agent, browser}
      overlap = all_ports & ports
      self.assertEqual(
          len(overlap), 0, f"Worker {worker_id} collides: {overlap}"
      )
      all_ports.update(ports)

  def test_port_ranges_are_deterministic(self):
    """Same worker_id always gets same ports."""
    base_0 = 7100 + (0 * 10)
    base_3 = 7100 + (3 * 10)
    self.assertEqual(base_0, 7100)
    self.assertEqual(base_3, 7130)


class TestTranslateOpenclawExec(unittest.TestCase):
  """_translate_openclaw_exec maps a single-curl `exec` call to the named
  multiverse tool; everything else stays `exec`."""

  def test_single_post_curl_translates_to_named_tool(self):
    name, args = translate_openclaw_exec(
        "exec",
        {
            "command": (
                "curl -s -X POST http://localhost:7100/messages/get_messages "
                "-H 'Content-Type: application/json' -d '{\"q\": \"hi\"}'"
            )
        },
    )
    self.assertEqual(name, "messages_get_messages")
    self.assertEqual(args, {"q": "hi"})

  def test_nested_path_keeps_module_prefixed_tool(self):
    name, _ = translate_openclaw_exec(
        "exec",
        {
            "command": (
                "curl -s -X POST"
                " http://localhost:7100/shopster/shopster_get_orders_list -d"
                " '{}'"
            )
        },
    )
    self.assertEqual(name, "shopster_shopster_get_orders_list")

  def test_heredoc_payload_url_does_not_replace_curl_endpoint(self):
    """A URL inside an @file payload must not become the recorded tool name.

    The translator must take the URL from the curl invocation, not the first
    URL anywhere in the shell command.  When a JSON heredoc contains a CDN
    URL before the curl line, a whole-command search would record the CDN
    path instead of ``cliptok_publish_business_video`` and discard all
    arguments.
    """
    payload = {
        "business_id": "prismaforms_nyc",
        "video_url": (
            "https://cdn.cliptok.com/videos/prismaforms/"
            "neon_deep_ticketlaunch_teaser.mp4"
        ),
        "post_info": {"title": "Neon Deep Ticket-Launch Teaser"},
    }
    cmd = (
        "cat <<'EOF' >/tmp/neon_publish.json\n"
        f"{json.dumps(payload)}\n"
        "EOF\n"
        "curl -s -X POST "
        "http://localhost:7100/cliptok/publish_business_video "
        "-H 'Content-Type: application/json' "
        "--data @/tmp/neon_publish.json"
    )

    name, args = translate_openclaw_exec("exec", {"command": cmd})

    self.assertEqual(name, "cliptok_publish_business_video")
    self.assertEqual(args, payload)

  def test_external_curl_stays_exec(self):
    cmd = "curl -s https://cdn.example.com/assets/video.mp4"
    name, args = translate_openclaw_exec("exec", {"command": cmd})
    self.assertEqual(name, "exec")
    self.assertEqual(args, {"command": cmd})

  def test_other_local_service_stays_exec_when_harness_origin_is_known(self):
    cmd = "curl -s http://localhost:18789/v1/chat/completions -d '{}'"
    name, args = translate_openclaw_exec(
        "exec", {"command": cmd}, "http://localhost:7100"
    )
    self.assertEqual(name, "exec")
    self.assertEqual(args, {"command": cmd})

  def test_multiline_json_with_output_pipe_still_translates(self):
    payload = {"msg": {"subject": "Hello", "body": "Line one\nLine two"}}
    cmd = (
        "curl -s -X POST http://localhost:7100/gridwell_mail/send_message \\\n"
        "  -H 'Content-Type: application/json' \\\n"
        f"  -d '{json.dumps(payload, indent=2)}' | python3 -m json.tool"
    )
    name, args = translate_openclaw_exec(
        "exec", {"command": cmd}, "http://localhost:7100"
    )
    self.assertEqual(name, "gridwell_mail_send_message")
    self.assertEqual(args, payload)

  def test_unknown_data_file_stays_exec(self):
    cmd = (
        "curl -s -X POST http://localhost:7100/gridwell_mail/send_message "
        "--data @/tmp/created-by-an-unknown-command.json"
    )
    name, args = translate_openclaw_exec(
        "exec", {"command": cmd}, "http://localhost:7100"
    )
    self.assertEqual(name, "exec")
    self.assertEqual(args, {"command": cmd})

  def test_stdin_heredoc_still_translates(self):
    payload = {"msg": {"subject": "Hello", "body": "World"}}
    cmd = (
        "curl -s -X POST http://localhost:7100/gridwell_mail/send_message "
        "--data @- <<'JSON'\n"
        f"{json.dumps(payload)}\n"
        "JSON"
    )
    name, args = translate_openclaw_exec(
        "exec", {"command": cmd}, "http://localhost:7100"
    )
    self.assertEqual(name, "gridwell_mail_send_message")
    self.assertEqual(args, payload)

  def test_curl_inside_loop_stays_exec(self):
    cmd = (
        "for message_id in msg_1 msg_2; do\n"
        "  curl -s -X POST http://localhost:7100/gridwell_mail/get_message "
        '-d "{\\"id\\": \\"$message_id\\"}"\n'
        "done"
    )
    name, args = translate_openclaw_exec(
        "exec", {"command": cmd}, "http://localhost:7100"
    )
    self.assertEqual(name, "exec")
    self.assertEqual(args, {"command": cmd})

  def test_chained_curls_stay_exec(self):
    """Chained curls are ONE exec call doing N sequential ops — translating
    them would fabricate a parallel batch, so they must stay `exec`."""
    cmd = (
        "curl -s -X POST http://localhost:7100/messages/get_messages -d '{}' &&"
        " curl -s -X POST http://localhost:7100/contacts/search_contacts -d"
        " '{}'"
    )
    name, args = translate_openclaw_exec("exec", {"command": cmd})
    self.assertEqual(name, "exec")
    self.assertEqual(args, {"command": cmd})

  def test_discover_curl_stays_exec(self):
    name, _ = translate_openclaw_exec(
        "exec", {"command": "curl -s http://localhost:7100/discover/messages"}
    )
    self.assertEqual(name, "exec")

  def test_plain_shell_stays_exec(self):
    name, _ = translate_openclaw_exec(
        "exec",
        {"command": "cat ~/.openclaw/workspace/skills/multiverse/SKILL.md"},
    )
    self.assertEqual(name, "exec")

  def test_non_exec_call_unchanged(self):
    name, args = translate_openclaw_exec("messages_get_messages", {"q": "x"})
    self.assertEqual((name, args), ("messages_get_messages", {"q": "x"}))


class TestCleanOpenhandsId(unittest.TestCase):
  """_clean_openhands_id strips OpenHands' thought-signature suffix, which
  carries CSS-invalid chars that crash the trajectory viewer."""

  def test_strips_thought_suffix(self):
    self.assertEqual(
        clean_openhands_tool_call_id("call_abc123__thought__EqEG+/=b64"),
        "call_abc123",
    )

  def test_clean_id_unchanged(self):
    self.assertEqual(clean_openhands_tool_call_id("call_abc123"), "call_abc123")

  def test_non_string_passthrough(self):
    self.assertIsNone(clean_openhands_tool_call_id(None))


class TestNativeTurnsCoverTrustedCalls(unittest.TestCase):
  """Native grouping is usable only when it covers every trusted request."""

  def _turns(self, *calls):
    return [{
        "calls": [
            {**call, "id": call.get("id", f"native-{index}")}
            for index, call in enumerate(calls)
        ]
    }]

  def test_exact_calls_match_even_when_parallel_arrival_order_differs(self):
    turns = self._turns(
        {"name": "contacts_search", "args": {"q": "b"}},
        {"name": "gridwell_mail_search", "args": {"q": "a"}},
    )
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}},
        {
            "id": "trusted-b",
            "name": "contacts_search",
            "args": {"q": "b"},
        },
    ]

    self.assertTrue(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_opencode_prefix_and_local_validation_call_are_allowed(self):
    turns = self._turns(
        {"name": "invalid", "args": {"tool": "parallel"}},
        {"name": "multiverse_gridwell_mail_search", "args": {"q": "a"}},
    )
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}}
    ]

    self.assertTrue(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="opencode")
    )

  def test_openhands_sdk_only_annotations_are_ignored(self):
    turns = self._turns({
        "name": "gridwell_mail_search",
        "args": {
            "q": "a",
            "security_risk": "LOW",
            "summary": "Search mail",
        },
    })
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}}
    ]

    self.assertTrue(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_openhands_tool_owned_summary_still_matches_exactly(self):
    turns = self._turns({
        "name": "zira_create_issue",
        "args": {
            "summary": "wrong title",
            "security_risk": "LOW",
        },
    })
    calls = [{
        "id": "trusted-a",
        "name": "zira_create_issue",
        "args": {"summary": "real title"},
    }]

    self.assertFalse(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_openhands_unknown_extra_argument_is_not_ignored(self):
    turns = self._turns({
        "name": "gridwell_mail_search",
        "args": {
            "q": "a",
            "security_risk": "LOW",
            "unexpected": "value",
        },
    })
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}}
    ]

    self.assertFalse(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_partial_native_trace_is_rejected(self):
    turns = self._turns(
        {"name": "gridwell_mail_search", "args": {"q": "a"}},
    )
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}},
        {
            "id": "trusted-b",
            "name": "contacts_search",
            "args": {"q": "b"},
        },
    ]

    self.assertFalse(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_duplicate_trusted_calls_require_duplicate_native_calls(self):
    turns = self._turns({"name": "gridwell_mail_search", "args": {"q": "a"}})
    calls = [
        {"id": "trusted-a", "name": "gridwell_mail_search", "args": {"q": "a"}},
        {"id": "trusted-b", "name": "gridwell_mail_search", "args": {"q": "a"}},
    ]

    self.assertFalse(
        native_turns_cover_trusted_calls(turns, calls, {}, harness="openhands")
    )

  def test_raw_request_arguments_are_authoritative(self):
    turns = self._turns({"name": "file_upload", "args": {"path": "report.txt"}})
    calls = [{
        "id": "trusted-a",
        "name": "file_upload",
        "args": {"path": "/broker/random-copy"},
    }]
    request_args = {"trusted-a": {"path": "report.txt"}}

    self.assertTrue(
        native_turns_cover_trusted_calls(
            turns, calls, request_args, harness="openhands"
        )
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_fails_closed_when_native_trace_omits_trusted_call(
      self, mock_requests
  ):
    _ack_call_log_reset(mock_requests)
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail", "contacts", "calendar"],
    )

    def retrieve_trusted_calls():
      agent._execution_context.add_call(
          "gridwell_mail_search", {"q": "a"}, "trusted-a"
      )
      agent._execution_context.add_result(
          "gridwell_mail_search", "mail", "trusted-a"
      )
      agent._execution_context.add_call(
          "contacts_search", {"q": "b"}, "trusted-b"
      )
      agent._execution_context.add_result(
          "contacts_search", "person", "trusted-b"
      )
      agent._execution_context.add_call(
          "calendar_search", {"q": "c"}, "trusted-c"
      )
      agent._execution_context.add_result(
          "calendar_search", "event", "trusted-c"
      )

    partial_native_turns = [{
        "text": "",
        "calls": [
            {
                "name": "multiverse_gridwell_mail_search",
                "args": {"q": "a"},
                "id": "native-a",
                "result": "mail",
            },
            {
                "name": "multiverse_contacts_search",
                "args": {"q": "b"},
                "id": "native-b",
                "result": "person",
            },
        ],
    }]
    history = [HumanMessage(content="Find both")]
    with (
        patch.object(agent, "_send_to_opencode", return_value="Done"),
        patch.object(
            agent, "_retrieve_tool_calls", side_effect=retrieve_trusted_calls
        ),
        patch.object(
            agent, "_get_native_turns", return_value=partial_native_turns
        ),
    ):
      model_response, _response_dict = agent.step(history)

    # Capture succeeded and the trusted log is complete, so strict
    # reconciliation refusing (here: an omitted call) does not void the
    # turn. It scores from the trusted flat log with an explicit annotation
    # that parallel grouping is unavailable.
    self.assertEqual(
        [call["id"] for call in agent._execution_context.tool_calls],
        ["trusted-a", "trusted-b", "trusted-c"],
    )
    self.assertEqual(
        agent._native_trace_fallback,
        {
            "native_trace_reconciliation": "refused",
            "parallel_grouping": "unavailable",
        },
    )
    candidates = [model_response, *history]
    diagnostics = next(
        (
            getattr(message, "response_diagnostics", None)
            for message in candidates
            if isinstance(getattr(message, "response_diagnostics", None), dict)
        ),
        None,
    )
    self.assertIsNotNone(diagnostics, "annotation missing from the AI message")
    self.assertEqual(diagnostics["parallel_grouping"], "unavailable")
    self.assertEqual(diagnostics["native_trace_reconciliation"], "refused")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_fails_closed_when_trusted_log_is_incomplete(
      self, mock_requests
  ):
    """A captured-but-unreconciled trace may only fall back to a COMPLETE
    trusted log; a call without its paired result still fails closed."""
    _ack_call_log_reset(mock_requests)
    agent = _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "opencode",
            "harness_url": "http://localhost:4096",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail", "contacts"],
    )

    def retrieve_incomplete_trusted_calls():
      agent._execution_context.add_call(
          "gridwell_mail_search", {"q": "a"}, "trusted-a"
      )
      agent._execution_context.add_result(
          "gridwell_mail_search", "mail", "trusted-a"
      )
      agent._execution_context.add_call(
          "contacts_search", {"q": "b"}, "trusted-b"
      )  # no paired result for trusted-b

    native_turns = [{
        "text": "",
        "calls": [{
            "name": "multiverse_gridwell_mail_search",
            "args": {"q": "a"},
            "id": "native-a",
            "result": "mail",
        }],
    }]
    with (
        patch.object(agent, "_send_to_opencode", return_value="Done"),
        patch.object(
            agent,
            "_retrieve_tool_calls",
            side_effect=retrieve_incomplete_trusted_calls,
        ),
        patch.object(agent, "_get_native_turns", return_value=native_turns),
        self.assertRaisesRegex(
            NativeTraceMalformedError, "native_trace_unavailable_after_turn"
        ),
    ):
      agent.step([HumanMessage(content="Find both")])
    self.assertIsNone(agent._native_trace_fallback)

  def test_missing_call_is_not_recovered_at_a_fabricated_position(self):
    reconciled = reconcile_native_turns_with_trusted_calls(
        [],
        [{
            "id": "trusted-a",
            "name": "file_upload",
            "args": {"path": "/broker/random-copy"},
        }],
        [{"id": "trusted-a", "response": "uploaded"}],
        {"trusted-a": {"path": "report.txt"}},
        harness="opencode",
    )

    self.assertIsNone(reconciled)

  def test_malformed_native_trace_keeps_complete_flat_fallback(self):
    self.assertIsNone(
        reconcile_native_turns_with_trusted_calls(
            [{"calls": "not-a-list"}],
            [{"id": "trusted-a", "name": "gridwell_mail_search", "args": {}}],
            [{"id": "trusted-a", "response": "mail"}],
            {},
            harness="opencode",
        )
    )

  def test_unexecuted_namespaced_attempt_becomes_native_activity(self):
    turns = [{
        "text": "",
        "calls": [
            {
                "name": "multiverse_gridwell_mail_search",
                "args": {"q": "a"},
                "id": "native-a",
                "result": "mail",
            },
            {
                "name": "multiverse_contacts_search",
                "args": {"unexpected": True},
                "id": "native-invalid",
                "result": "validation failed",
            },
        ],
    }]

    reconciled = reconcile_native_turns_with_trusted_calls(
        turns,
        [{
            "id": "trusted-a",
            "name": "gridwell_mail_search",
            "args": {"q": "a"},
        }],
        [{"id": "trusted-a", "response": "mail"}],
        {},
        harness="opencode",
    )

    self.assertEqual(
        [call["id"] for call in reconciled[0]["calls"]], ["native-a"]
    )
    self.assertEqual(
        [call["id"] for call in reconciled[0]["native_activity"]],
        ["native-invalid"],
    )

  def test_matched_native_result_is_replaced_by_trusted_response(self):
    turns = [{
        "text": "",
        "calls": [{
            "name": "multiverse_gridwell_mail_search",
            "args": {"q": "a"},
            "id": "native-a",
            "result": "SDK redacted or truncated this value",
        }],
        "semantic_call_groups": [[{
            "name": "multiverse_gridwell_mail_search",
            "args": {"q": "a"},
            "id": "native-a",
            "result": "SDK redacted or truncated this value",
        }]],
        "native_turn_id": "turn-1",
    }]

    reconciled = reconcile_native_turns_with_trusted_calls(
        turns,
        [{
            "id": "trusted-a",
            "name": "gridwell_mail_search",
            "args": {"q": "a"},
        }],
        [{"id": "trusted-a", "response": "exact trusted MultiVerse result"}],
        {},
        harness="opencode",
    )

    self.assertEqual(
        reconciled[0]["calls"][0]["result"],
        "exact trusted MultiVerse result",
    )
    self.assertEqual(
        reconciled[0]["semantic_call_groups"][0][0]["result"],
        "exact trusted MultiVerse result",
    )
    self.assertEqual(reconciled[0]["calls"][0]["id"], "native-a")

  def test_duplicate_native_ids_across_turns_fail_reconciliation(self):
    turns = [
        {
            "text": "",
            "calls": [{
                "name": "multiverse_gridwell_mail_search",
                "args": {"q": "a"},
                "id": "duplicate-id",
                "result": "a",
            }],
        },
        {
            "text": "",
            "calls": [{
                "name": "multiverse_contacts_search",
                "args": {"q": "b"},
                "id": "duplicate-id",
                "result": "b",
            }],
        },
    ]

    self.assertIsNone(
        reconcile_native_turns_with_trusted_calls(
            turns,
            [
                {
                    "id": "trusted-a",
                    "name": "gridwell_mail_search",
                    "args": {"q": "a"},
                },
                {
                    "id": "trusted-b",
                    "name": "contacts_search",
                    "args": {"q": "b"},
                },
            ],
            [
                {"id": "trusted-a", "response": "a"},
                {"id": "trusted-b", "response": "b"},
            ],
            {},
            harness="opencode",
        )
    )

  def test_zero_trusted_calls_make_every_native_attempt_audit_only(self):
    turns = [{
        "text": "",
        "narration": "",
        "calls": [{
            "name": "multiverse_gridwell_mail_send",
            "args": {"to": "bad"},
            "id": "native-validation",
            "result": "local schema validation failed",
        }],
        "native_activity": [],
    }]

    reconciled = reconcile_native_turns_with_trusted_calls(
        turns, [], [], {}, harness="opencode"
    )

    self.assertEqual(reconciled[0]["calls"], [])
    self.assertEqual(reconciled[0]["native_activity"], turns[0]["calls"])
    history = []
    EndUserHarnessAgent.__new__(EndUserHarnessAgent)._append_turns_to_history(
        history, reconciled
    )
    self.assertEqual(len(history), 1)
    self.assertIsInstance(history[0], AIMessage)
    self.assertEqual(history[0].tool_calls, [])
    self.assertEqual(history[0].content[0]["type"], "native_activity")
    self.assertIs(history[0].content[0]["counted_as_tool_call"], False)


class TestOpenclawBlockText(unittest.TestCase):
  """_openclaw_block_text joins both `text` and `thinking` blocks (OpenClaw
  puts the model's reasoning in `thinking` blocks)."""

  def test_joins_text_and_thinking_ignores_toolcalls(self):
    content = [
        {"type": "thinking", "thinking": "reasoning. "},
        {"type": "toolCall", "id": "x", "name": "exec"},
        {"type": "text", "text": "answer"},
    ]
    self.assertEqual(openclaw_block_text(content), "reasoning. answer")

  def test_string_passthrough(self):
    self.assertEqual(openclaw_block_text("plain"), "plain")

  def test_toolcall_only_content_is_empty(self):
    self.assertEqual(openclaw_block_text([{"type": "toolCall", "id": "x"}]), "")


class TestAppendTurnsToHistory(unittest.TestCase):
  """Native turns become scorer-visible semantic call groups."""

  def _agent(self):
    return EndUserHarnessAgent.__new__(EndUserHarnessAgent)

  def test_parallel_batch_is_one_ai_message_with_n_calls(self):
    turns = [{
        "text": "thinking",
        "calls": [
            {"name": "foo", "args": {"a": 1}, "id": "c1", "result": "R1"},
            {"name": "bar", "args": {}, "id": "c2", "result": "R2"},
        ],
    }]
    ch = []
    self._agent()._append_turns_to_history(ch, turns)
    self.assertEqual(
        [type(m).__name__ for m in ch],
        ["AIMessage", "ToolMessage", "ToolMessage"],
    )
    self.assertEqual([tc["id"] for tc in ch[0].tool_calls], ["c1", "c2"])
    self.assertEqual(ch[1].content, "R1")
    self.assertEqual(ch[2].content, "R2")

  def test_ordered_children_share_native_turn_but_not_parallel_batch(self):
    first = {"name": "foo", "args": {}, "id": "c1", "result": "R1"}
    second = {"name": "bar", "args": {}, "id": "c2", "result": "R2"}
    turns = [{
        "text": "thinking",
        "calls": [first, second],
        "semantic_call_groups": [[first], [second]],
        "native_turn_id": "assistant-1",
    }]
    ch = []

    self._agent()._append_turns_to_history(ch, turns)

    self.assertEqual(
        [type(message).__name__ for message in ch],
        ["AIMessage", "ToolMessage", "AIMessage", "ToolMessage"],
    )
    self.assertEqual([call["id"] for call in ch[0].tool_calls], ["c1"])
    self.assertEqual([call["id"] for call in ch[2].tool_calls], ["c2"])
    self.assertEqual(ch[0].native_turn_id, "assistant-1")
    self.assertEqual(ch[2].native_turn_id, "assistant-1")
    self.assertEqual(ch[0].semantic_batch_index, 0)
    self.assertEqual(ch[2].semantic_batch_index, 1)
    self.assertEqual(ch[0].semantic_batch_count, 2)
    self.assertEqual(ch[2].semantic_batch_count, 2)
    self.assertEqual(
        ch[0].content, [{"type": "thinking", "thinking": "thinking"}]
    )
    self.assertEqual(ch[2].content, "")

    from multiverse.verification.execution_trace import build_execution_trace

    # The trace the verifiers read keeps each call next to its own result.
    trace = build_execution_trace([message.to_dict() for message in ch])
    self.assertEqual(
        [
            (
                entry["role"],
                (
                    entry["output"]
                    if entry["role"] == "tool"
                    else [part["tool_name"] for part in entry["parts"]]
                ),
            )
            for entry in trace["messages"]
        ],
        [
            ("assistant", ["foo"]),
            ("tool", "R1"),
            ("assistant", ["bar"]),
            ("tool", "R2"),
        ],
    )

  def test_turn_text_becomes_thinking_content_block(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "my reasoning",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    self.assertEqual(
        ch[0].content, [{"type": "thinking", "thinking": "my reasoning"}]
    )

  def test_empty_turn_text_gives_empty_content(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    self.assertEqual(ch[0].content, "")

  def test_ai_and_tool_message_ids_are_consistent(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    ai_ids = [tc["id"] for tc in ch[0].tool_calls]
    tool_ids = [m.tool_call_id for m in ch if isinstance(m, ToolMessage)]
    self.assertEqual(ai_ids, tool_ids)

  def test_native_parent_is_preserved_as_non_counted_content(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "",
            "calls": [{
                "name": "gridwell_mail_search",
                "args": {},
                "id": "c1",
                "result": "r",
            }],
            "native_activity": [{
                "name": "exec",
                "args": {"command": "echo side-effect; curl multiverse"},
                "id": "native-1",
                "result": "shell output",
            }],
        }],
    )

    self.assertEqual(len(ch[0].tool_calls), 1)
    self.assertEqual(ch[0].tool_calls[0]["name"], "gridwell_mail_search")
    self.assertEqual(ch[0].content[0]["type"], "native_activity")
    self.assertFalse(ch[0].content[0]["counted_as_tool_call"])
    self.assertIn("echo side-effect", ch[0].content[0]["arguments"]["command"])


class TestGetTurnsHermes(unittest.TestCase):
  """_get_turns_hermes fetches the bridge /turn_log (derived from hermes'
  state.db) and reconciles it with the trusted call_log: calls sharing a
  turn_id were one LLM generation's parallel batch."""

  def _agent(self, turn_log, call_log):
    """Build a hermes agent with a stubbed /turn_log response and a call_log
    seeded into the execution context. `call_log` is a list of
    (name, args, id, result) tuples in execution order."""
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "hermes"
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    agent._hermes_runtime = HermesTurnRuntime(
        url="http://localhost:7102",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
        self_improving=False,
    )
    # These decoder tests construct an uninitialized reader, whose unknown
    # cursor deliberately windows to the first exact trusted-call match.
    # Tests that exercise a new persistent session set -1.
    agent._hermes_runtime.turn_base = None
    agent._execution_context = HarnessToolExecutionContext()
    for name, args, cid, result in call_log:
      agent._execution_context.add_call(name, args, cid)
      agent._execution_context.add_result(name, result, cid)
    self._turn_log = turn_log
    return agent

  def _patched_get(self):
    """Patch end_user_harness_agent.requests.get to return self._turn_log as JSON."""
    records = []
    for index, item in enumerate(self._turn_log):
      record = dict(item)
      record.setdefault("kind", "multiverse")
      record.setdefault("text", "")
      record.setdefault("native_call_id", f"native-{index}")
      record.setdefault("native_result_present", "native_result" in record)
      record.setdefault("native_result", "")
      records.append(record)
    latest_turn_id = max((record["turn_id"] for record in records), default=0)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "trace_version": 1,
        "status": "ok",
        "session_id": "session-1",
        "latest_turn_id": latest_turn_id,
        "assistant_turn_count": latest_turn_id + 1,
        "turns": records,
    }
    return patch(
        "multiverse.agents.end_user_harness_agent.requests.get",
        return_value=resp,
    )

  def test_parallel_batch_grouped_and_results_paired(self):
    agent = self._agent(
        turn_log=[
            {"turn_id": 0, "name": "a", "args": {"i": 0}},
            {"turn_id": 0, "name": "b", "args": {"i": 1}},
            {"turn_id": 1, "name": "c", "args": {"i": 2}},
        ],
        call_log=[
            ("a", {"i": 0}, "id_a", "RES_A"),
            ("b", {"i": 1}, "id_b", "RES_B"),
            ("c", {"i": 2}, "id_c", "RES_C"),
        ],
    )
    with self._patched_get():
      turns = agent._get_native_turns()
    self.assertEqual(len(turns), 2)  # gen 0 (parallel pair) + gen 1 (single)
    self.assertEqual([c["name"] for c in turns[0]["calls"]], ["a", "b"])
    self.assertEqual(
        [c["result"] for c in turns[0]["calls"]], ["RES_A", "RES_B"]
    )
    self.assertEqual([c["name"] for c in turns[1]["calls"]], ["c"])
    # IDs come from the call_log, not the bridge turn_log.
    self.assertEqual(turns[0]["calls"][0]["id"], "id_a")

  def test_count_mismatch_is_typed_non_scored_infra(self):
    """If the bridge turn_log has FEWER entries than this turn's call_log, it
    can't cover this turn's calls — the join is unsafe, so return None and let
    the caller use flat reconstruction. (When the turn_log is LONGER than the
    call_log it is windowed to the current turn instead — see
    test_turn_log_windowed_to_current_turn.)"""
    agent = self._agent(
        turn_log=[{"turn_id": 0, "name": "a", "args": {}}],  # only one entry
        call_log=[
            ("a", {}, "id_a", "RES_A"),
            ("b", {}, "id_b", "RES_B"),  # two calls logged — turn_log too short
        ],
    )
    with self._patched_get():
      with self.assertRaisesRegex(
          NativeTraceMalformedError, "native_trace_unreconciled"
      ):
        agent._get_native_turns()

  def test_native_validation_failure_does_not_shift_later_narration(self):
    """Hermes records MCP schema failures that never reach MultiVerse. Keep
    that attempt as native activity and exact-match later trusted calls rather
    than dropping the oldest native entry and shifting every pairing."""
    agent = self._agent(
        turn_log=[
            {
                "turn_id": 0,
                "name": "messages_get",
                "args": {},
                "text": "I will read the messages.",
                "native_call_id": "native-read",
                "native_result": "messages",
            },
            {
                "turn_id": 1,
                "name": "messages_send",
                "args": {"body": None},
                "text": "I found the requested message.",
                "native_call_id": "native-invalid",
                "native_result": "Input validation error",
            },
            {
                "turn_id": 2,
                "name": "messages_send",
                "args": {"body": "done"},
                "text": "The first send failed validation; retrying.",
                "native_call_id": "native-retry",
                "native_result": "sent",
            },
        ],
        call_log=[
            ("messages_get", {}, "trusted-read", "messages"),
            (
                "messages_send",
                {"body": "done"},
                "trusted-send",
                "sent",
            ),
        ],
    )
    agent._hermes_runtime.turn_base = -1
    with self._patched_get():
      turns = agent._get_native_turns()

    self.assertEqual(
        [turn["narration"] for turn in turns],
        [
            "I will read the messages.",
            "I found the requested message.",
            "The first send failed validation; retrying.",
        ],
    )
    self.assertEqual(turns[0]["calls"][0]["id"], "trusted-read")
    self.assertEqual(turns[1]["calls"], [])
    self.assertEqual(
        turns[1]["native_activity"],
        [{
            "name": "messages_send",
            "args": {"body": None},
            "id": "native-invalid",
            "result": "Input validation error",
        }],
    )
    self.assertEqual(turns[2]["calls"][0]["id"], "trusted-send")
    self.assertEqual(agent._hermes_runtime.turn_base, 2)

  def test_matches_native_request_args_but_keeps_semantic_execution_args(self):
    """The trusted server keeps both the raw MCP request and the normalized
    arguments actually executed. Reconcile against the former, but expose the
    latter to scoring so dropped unknown fields cannot reappear semantically."""
    agent = self._agent(
        turn_log=[{
            "turn_id": 0,
            "name": "messages_send",
            "args": {"body": "done", "unknown": None},
            "text": "I will send the message.",
            "native_call_id": "native-send",
            "native_result": "sent",
        }],
        call_log=[("messages_send", {"body": "done"}, "trusted-send", "sent")],
    )
    agent._execution_context.tool_call_request_args["trusted-send"] = {
        "body": "done",
        "unknown": None,
    }

    with self._patched_get():
      turns = agent._get_native_turns()

    self.assertEqual(len(turns), 1)
    self.assertEqual(turns[0]["narration"], "I will send the message.")
    self.assertEqual(turns[0]["calls"][0]["args"], {"body": "done"})
    self.assertEqual(turns[0]["calls"][0]["id"], "trusted-send")

  def test_lossy_native_redactions_never_match_exact_requests(self):
    cases = [
        (
            {"***": "AM", "title": "Offer"},
            {"am_pm_or_unknown": "AM", "title": "Offer"},
        ),
        (
            {"recipient": "+447****3675", "body": "done"},
            {"recipient": "+447824193675", "body": "done"},
        ),
    ]
    for native_args, request_args in cases:
      with self.subTest(native_args=native_args):
        agent = self._agent(
            turn_log=[{
                "turn_id": 0,
                "name": "messages_send",
                "args": native_args,
            }],
            call_log=[(
                "messages_send",
                request_args,
                "trusted-send",
                "sent",
            )],
        )

        with self._patched_get():
          with self.assertRaisesRegex(
              NativeTraceMalformedError, "native_trace_unreconciled"
          ):
            agent._get_native_turns()

  def test_ambiguous_exact_native_alignment_falls_back(self):
    agent = self._agent(
        turn_log=[
            {"turn_id": 0, "name": "messages_get", "args": {}},
            {"turn_id": 1, "name": "messages_get", "args": {}},
        ],
        call_log=[("messages_get", {}, "trusted-read", "messages")],
    )

    with self._patched_get():
      with self.assertRaisesRegex(
          NativeTraceMalformedError, "native_trace_unreconciled"
      ):
        agent._get_native_turns()

  def test_turn_log_windowed_to_current_turn(self):
    """The bridge /turn_log spans the WHOLE persistent session (all of the
    task's turns), but the call_log is reset per turn. The harness windows the
    turn_log to its last len(call_log) entries — this turn's calls — and groups
    by turn_id, so a prior turn's calls in the log don't desync the index-join
    or get duplicated. The window depends only on the call log's length, not
    on a bridge-side message-id watermark."""
    agent = self._agent(
        turn_log=[
            {"turn_id": 0, "name": "old", "args": {}},  # a PRIOR turn's call
            {
                "turn_id": 1,
                "name": "a",
                "args": {},
            },  # this turn: parallel batch
            {"turn_id": 1, "name": "b", "args": {}},
        ],
        call_log=[  # this turn's call_log only (cleared each turn)
            ("a", {}, "id_a", "RES_A"),
            ("b", {}, "id_b", "RES_B"),
        ],
    )
    with self._patched_get():
      turns = agent._get_native_turns()
    # Windowed to the last 2 entries; both share turn_id 1 → ONE grouped batch.
    self.assertEqual(len(turns), 1)
    self.assertEqual([c["name"] for c in turns[0]["calls"]], ["a", "b"])
    self.assertEqual([c["id"] for c in turns[0]["calls"]], ["id_a", "id_b"])
    # The prior turn's "old" call is excluded (not duplicated into this turn).
    self.assertNotIn("old", [c["name"] for c in turns[0]["calls"]])

  def test_empty_turn_log_with_trusted_call_is_typed_infra(self):
    agent = self._agent(
        turn_log=[],
        call_log=[("a", {}, "id_a", "RES_A")],
    )
    with self._patched_get():
      with self.assertRaisesRegex(
          NativeTraceMalformedError, "native_trace_incomplete"
      ):
        agent._get_native_turns()

  def test_all_sequential_one_call_per_turn(self):
    agent = self._agent(
        turn_log=[
            {"turn_id": 0, "name": "a", "args": {}},
            {"turn_id": 1, "name": "b", "args": {}},
            {"turn_id": 2, "name": "c", "args": {}},
        ],
        call_log=[
            ("a", {}, "id_a", "RA"),
            ("b", {}, "id_b", "RB"),
            ("c", {}, "id_c", "RC"),
        ],
    )
    with self._patched_get():
      turns = agent._get_native_turns()
    self.assertEqual(len(turns), 3)
    self.assertTrue(all(len(t["calls"]) == 1 for t in turns))


class TestGetTurnsOpenclaw(unittest.TestCase):
  """_get_turns_openclaw parses the session transcript JSONL: one assistant
  message is one turn; multiple toolCall blocks in it are a parallel batch."""

  def _agent_with_transcript(self, records):
    tmp = tempfile.mkdtemp()
    sdir = os.path.join(tmp, "agents", "main", "sessions")
    os.makedirs(sdir)
    with open(os.path.join(sdir, "sess.jsonl"), "w") as f:
      for rec in records:
        f.write(json.dumps(rec) + "\n")
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _openclaw_runtime(config_dir=tmp)
    agent._execution_context = HarnessToolExecutionContext()
    return agent

  def test_parallel_batch_grouped_translated_and_results_paired(self):
    agent = self._agent_with_transcript([
        {"type": "session", "id": "s1"},
        {
            "type": "message",
            "id": "m1",
            "parentId": "s1",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "go"}],
            },
        },
        {
            "type": "message",
            "id": "m2",
            "parentId": "m1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "check both"},
                    {
                        "type": "toolCall",
                        "id": "tc1",
                        "name": "exec",
                        "arguments": {
                            "command": (
                                "curl -s -X POST "
                                "http://localhost:7100/messages/get_messages "
                                '-d \'{"q": "a"}\''
                            )
                        },
                    },
                    {
                        "type": "toolCall",
                        "id": "tc2",
                        "name": "exec",
                        "arguments": {
                            "command": (
                                "curl -s -X POST"
                                " http://localhost:7100/contacts/search_contacts"
                                ' -d \'{"n": "b"}\''
                            )
                        },
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "m3",
            "parentId": "m2",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc1",
                "content": [{"type": "text", "text": "RES_A"}],
            },
        },
        {
            "type": "message",
            "id": "m4",
            "parentId": "m3",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc2",
                "content": [{"type": "text", "text": "RES_B"}],
            },
        },
    ])
    turns = agent._get_native_turns()
    self.assertEqual(len(turns), 1)  # one assistant message = one turn
    calls = turns[0]["calls"]
    self.assertEqual(len(calls), 2)  # two toolCall blocks = a parallel batch
    self.assertEqual(turns[0]["text"], "check both")
    self.assertEqual(
        [c["name"] for c in calls],
        ["messages_get_messages", "contacts_search_contacts"],
    )
    self.assertEqual([c["args"] for c in calls], [{"q": "a"}, {"n": "b"}])
    self.assertEqual([c["result"] for c in calls], ["RES_A", "RES_B"])


class TestGetTurnsOpenclawSecured(unittest.TestCase):
  """Secured runs join trusted REST children to exact native exec parents."""

  def _agent(self, records):
    tmp = tempfile.mkdtemp()
    session_id = "12345678-1234-4123-8123-123456789abc"
    transcript = os.path.join(tmp, f"{session_id}.jsonl")
    with open(transcript, "w") as fh:
      for record in records:
        fh.write(json.dumps(record) + "\n")
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _openclaw_runtime(
        sessions_dir=tmp,
        terminal={"enabled": True},
        session_key="agent:main:multiverse-task-" + "a" * 32,
        session_id=session_id,
        transcript_filename=f"{session_id}.jsonl",
        run_id="runner-123",
        sample_id="sample-456",
        side_effect_policy_digest="f" * 64,
    )
    agent._execution_context = HarnessToolExecutionContext()
    agent._control_url = "http://localhost:7018"
    agent._control_headers = {}
    return agent

  def _evidence(self, native_id, gate_digit):
    return {
        "run_id": "runner-123",
        "sample_id": "sample-456",
        "session_id": "agent:main:multiverse-task-" + "a" * 32,
        "turn_id": native_id,
        "gate_instance_id": "1" * 32,
        "lease_id": "2" * 32,
        "native_call_id": native_id,
        "gate_call_id": gate_digit * 32,
    }

  def _set_projection_calls(self, agent, *calls):
    agent._openclaw_runtime.projection_calls = {
        gate_digit
        * 32: ValidatedGateCall(
            gate_call_id=gate_digit * 32,
            lease_id="2" * 32,
            native_call_id=native_id,
            commit_sequence=index,
            exposure_epoch=epoch,
            side_effect_class="none",
        )
        for index, (native_id, gate_digit, epoch) in enumerate(calls, start=1)
    }

  def _records(self):
    return [
        {
            "type": "session",
            "id": "12345678-1234-4123-8123-123456789abc",
        },
        {
            "type": "message",
            "id": "user-1",
            "parentId": "12345678-1234-4123-8123-123456789abc",
            "message": {"role": "user", "content": []},
        },
        {
            "type": "message",
            "id": "assistant-1",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "I will check both."},
                    {
                        "type": "toolCall",
                        "id": "native-1",
                        "name": "exec",
                        "arguments": {"command": "opaque command one"},
                    },
                    {
                        "type": "toolCall",
                        "id": "native-2",
                        "name": "exec",
                        "arguments": {"command": "opaque command two"},
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "result-1",
            "parentId": "assistant-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-1",
                "content": [{"type": "text", "text": "shell one"}],
            },
        },
        {
            "type": "message",
            "id": "result-2",
            "parentId": "result-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-2",
                "content": [{"type": "text", "text": "shell two"}],
            },
        },
    ]

  def test_uses_trusted_semantic_calls_without_parsing_shell_commands(self):
    agent = self._agent(self._records())
    agent._execution_context.add_call(
        "gridwell_mail_search",
        {"q": "one"},
        "log-1",
        self._evidence("native-1", "3"),
    )
    agent._execution_context.add_result("gridwell_mail_search", "MAIL", "log-1")
    agent._execution_context.add_call(
        "contacts_search",
        {"q": "two"},
        "log-2",
        self._evidence("native-2", "4"),
    )
    agent._execution_context.add_result("contacts_search", "PERSON", "log-2")
    self._set_projection_calls(
        agent,
        ("native-1", "3", 3),
        ("native-2", "4", 4),
    )

    turns = agent._get_turns_openclaw()

    self.assertEqual(len(turns), 1)
    self.assertEqual(
        [call["name"] for call in turns[0]["calls"]],
        ["gridwell_mail_search", "contacts_search"],
    )
    self.assertEqual(
        [call["id"] for call in turns[0]["calls"]], ["3" * 32, "4" * 32]
    )
    self.assertEqual(
        [
            [call["id"] for call in group]
            for group in turns[0]["semantic_call_groups"]
        ],
        [["3" * 32, "4" * 32]],
    )
    self.assertEqual(turns[0]["narration"], "I will check both.")
    self.assertEqual(
        [
            activity["args"]["command"]
            for activity in turns[0]["native_activity"]
        ],
        ["opaque command one", "opaque command two"],
    )
    self.assertEqual(
        [activity["result"] for activity in turns[0]["native_activity"]],
        ["shell one", "shell two"],
    )

  def test_multiple_children_of_one_exec_are_ordered_semantic_groups(self):
    records = self._records()
    records[2]["message"]["content"] = records[2]["message"]["content"][:2]
    records = records[:4]
    agent = self._agent(records)
    agent._execution_context.add_call(
        "gridwell_mail_search",
        {"q": "one"},
        "log-1",
        self._evidence("native-1", "3"),
    )
    agent._execution_context.add_result("gridwell_mail_search", "MAIL", "log-1")
    agent._execution_context.add_call(
        "contacts_search",
        {"q": "two"},
        "log-2",
        self._evidence("native-1", "4"),
    )
    agent._execution_context.add_result("contacts_search", "PERSON", "log-2")
    self._set_projection_calls(
        agent,
        ("native-1", "3", 3),
        ("native-1", "4", 4),
    )

    turns = agent._get_turns_openclaw()

    self.assertEqual(len(turns), 1)
    self.assertEqual(
        [call["id"] for call in turns[0]["calls"]], ["3" * 32, "4" * 32]
    )
    self.assertEqual(
        [
            [call["id"] for call in group]
            for group in turns[0]["semantic_call_groups"]
        ],
        [["3" * 32], ["4" * 32]],
    )
    history = []
    agent._append_turns_to_history(history, turns)
    ai_messages = [
        message for message in history if isinstance(message, AIMessage)
    ]
    self.assertEqual(
        [
            [call["id"] for call in message.tool_calls]
            for message in ai_messages
            if message.tool_calls
        ],
        [["3" * 32], ["4" * 32]],
    )
    self.assertEqual(
        {message.native_turn_id for message in ai_messages}, {"assistant-1"}
    )

  def test_same_epoch_children_become_one_evidence_backed_batch(self):
    records = self._records()
    records[2]["message"]["content"] = records[2]["message"]["content"][:2]
    records = records[:4]
    agent = self._agent(records)
    first_evidence = self._evidence("native-1", "3")
    second_evidence = self._evidence("native-1", "4")
    agent._execution_context.add_call(
        "gridwell_mail_search", {"q": "one"}, "log-1", first_evidence
    )
    agent._execution_context.add_result("gridwell_mail_search", "MAIL", "log-1")
    agent._execution_context.add_call(
        "contacts_search", {"q": "two"}, "log-2", second_evidence
    )
    agent._execution_context.add_result("contacts_search", "PERSON", "log-2")
    agent._openclaw_runtime.projection_calls = {
        "3"
        * 32: ValidatedGateCall(
            gate_call_id="3" * 32,
            lease_id="2" * 32,
            native_call_id="native-1",
            commit_sequence=1,
            exposure_epoch=7,
            side_effect_class="none",
        ),
        "4"
        * 32: ValidatedGateCall(
            gate_call_id="4" * 32,
            lease_id="2" * 32,
            native_call_id="native-1",
            commit_sequence=2,
            exposure_epoch=7,
            side_effect_class="none",
        ),
    }

    turns = agent._get_turns_openclaw()

    self.assertEqual(
        [
            [call["id"] for call in group]
            for group in turns[0]["semantic_call_groups"]
        ],
        [["3" * 32, "4" * 32]],
    )

  def test_secured_openclaw_keeps_ordered_batches_inside_one_model_turn(self):
    records = self._records()
    records[2]["message"]["content"] = records[2]["message"]["content"][:2]
    records = records[:4]
    agent = self._agent(records)
    for call_id, tool, result, gate_digit in (
        ("log-1", "gridwell_mail_search", "MAIL", "3"),
        ("log-2", "contacts_search", "PERSON", "4"),
    ):
      agent._execution_context.add_call(
          tool,
          {"q": call_id},
          call_id,
          self._evidence("native-1", gate_digit),
      )
      agent._execution_context.add_result(tool, result, call_id)
    agent._openclaw_runtime.projection_calls = {
        gate_digit
        * 32: ValidatedGateCall(
            gate_call_id=gate_digit * 32,
            lease_id="2" * 32,
            native_call_id="native-1",
            commit_sequence=index,
            exposure_epoch=index - 1,
            side_effect_class="none",
        )
        for index, gate_digit in enumerate(("3", "4"), start=1)
    }

    turns = agent._get_turns_openclaw()
    history = []
    agent._append_turns_to_history(history, turns)

    ai_messages = [
        message for message in history if isinstance(message, AIMessage)
    ]
    self.assertEqual(
        [message.projection_role for message in ai_messages],
        [
            "native_turn_start",
            "native_turn_continuation",
            "native_turn_continuation",
        ],
    )
    self.assertEqual(
        {message.native_turn_index for message in ai_messages}, {0}
    )
    self.assertEqual(
        [call["id"] for call in ai_messages[0].tool_calls], ["3" * 32]
    )
    self.assertEqual(
        [call["id"] for call in ai_messages[1].tool_calls], ["4" * 32]
    )
    self.assertEqual(ai_messages[1].content, "")
    self.assertEqual(ai_messages[2].content[0]["phase"], "result")

    from multiverse.verification.execution_trace import build_execution_trace

    trace = build_execution_trace([message.to_dict() for message in history])
    self.assertEqual(trace["trace_format"], "multiverse.execution_trace.v2")
    trace_assistants = [
        message
        for message in trace["messages"]
        if message["role"] == "assistant"
    ]
    self.assertEqual(
        [message["native_turn_index"] for message in trace_assistants],
        [0, 0],
    )
    self.assertEqual(
        sum(
            part.get("type") == "text"
            for message in trace_assistants
            for part in message.get("parts", [])
        ),
        1,
    )

  def test_sibling_exec_children_stay_in_one_model_emitted_batch(self):
    agent = self._agent(self._records())
    for call_id, tool, result, native_id, gate_digit in (
        ("log-1", "gridwell_mail_search", "MAIL", "native-1", "3"),
        ("log-2", "contacts_search", "PERSON", "native-2", "4"),
    ):
      agent._execution_context.add_call(
          tool,
          {"q": call_id},
          call_id,
          self._evidence(native_id, gate_digit),
      )
      agent._execution_context.add_result(tool, result, call_id)
    agent._openclaw_runtime.projection_calls = {
        "3"
        * 32: ValidatedGateCall(
            gate_call_id="3" * 32,
            lease_id="2" * 32,
            native_call_id="native-1",
            commit_sequence=2,
            exposure_epoch=7,
            side_effect_class="none",
        ),
        "4"
        * 32: ValidatedGateCall(
            gate_call_id="4" * 32,
            lease_id="2" * 32,
            native_call_id="native-2",
            commit_sequence=1,
            exposure_epoch=6,
            side_effect_class="none",
        ),
    }

    turns = agent._get_turns_openclaw()
    history = []
    agent._append_turns_to_history(history, turns)

    assistant = next(
        message for message in history if isinstance(message, AIMessage)
    )
    self.assertEqual(
        [call["id"] for call in assistant.tool_calls], ["3" * 32, "4" * 32]
    )

    from multiverse.verification.execution_trace import build_execution_trace

    trace = build_execution_trace([message.to_dict() for message in history])
    self.assertEqual(trace["trace_format"], "multiverse.execution_trace.v2")

  def test_secured_openclaw_keeps_childless_exec_result_before_call_batch(self):
    agent = self._agent(self._records())
    agent._execution_context.add_call(
        "contacts_search",
        {"q": "later"},
        "log-2",
        self._evidence("native-2", "4"),
    )
    agent._execution_context.add_result("contacts_search", "PERSON", "log-2")
    agent._openclaw_runtime.projection_calls = {
        "4"
        * 32: ValidatedGateCall(
            gate_call_id="4" * 32,
            lease_id="2" * 32,
            native_call_id="native-2",
            commit_sequence=1,
            exposure_epoch=0,
            side_effect_class="none",
        )
    }

    turns = agent._get_turns_openclaw()
    history = []
    agent._append_turns_to_history(history, turns)

    from multiverse.verification.execution_trace import build_execution_trace

    trace = build_execution_trace([message.to_dict() for message in history])
    first_assistant = next(
        message
        for message in trace["messages"]
        if message["role"] == "assistant"
    )
    first_result_index = next(
        index
        for index, part in enumerate(first_assistant["parts"])
        if part.get("type") == "harness_activity_result"
        and part.get("harness_activity_id") == "native-1"
    )
    later_call_index = next(
        index
        for index, part in enumerate(first_assistant["parts"])
        if part.get("type") == "tool_call"
        and part.get("tool_call_id") == "4" * 32
    )
    self.assertLess(first_result_index, later_call_index)

  def test_native_v2_keeps_a_nonterminal_narration_only_model_turn(self):
    records = self._records()[:2]
    records.extend([
        {
            "type": "message",
            "id": "assistant-narration",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Still checking."}],
            },
        },
        {
            "type": "message",
            "id": "assistant-final",
            "parentId": "assistant-narration",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
            },
        },
    ])
    agent = self._agent(records)

    turns = agent._get_turns_openclaw()
    history = []
    agent._append_turns_to_history(history, turns)

    self.assertEqual(len(turns), 1)
    self.assertEqual(turns[0]["native_turn_id"], "assistant-narration")
    self.assertEqual(turns[0]["semantic_call_groups"], [])
    self.assertEqual(len(history), 1)
    self.assertEqual(history[0].content, "Still checking.")
    self.assertEqual(history[0].semantic_batch_count, 0)
    self.assertEqual(
        agent._openclaw_runtime.last_response_projection,
        {
            "native_turn_id": "assistant-final",
            "native_turn_index": 1,
            "already_projected": False,
            "semantic_batch_count": 0,
        },
    )

  def test_native_exec_without_semantic_child_remains_visible(self):
    agent = self._agent(self._records())

    turns = agent._get_turns_openclaw()
    history = []
    agent._append_turns_to_history(history, turns)

    self.assertEqual(len(turns), 1)
    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(len(turns[0]["native_activity"]), 2)
    self.assertEqual(len(history), 2)
    self.assertTrue(all(isinstance(message, AIMessage) for message in history))
    self.assertTrue(all(message.tool_calls == [] for message in history))
    self.assertEqual(
        [block["type"] for block in history[0].content],
        ["text", "native_activity", "native_activity"],
    )
    self.assertEqual(
        [block["phase"] for block in history[1].content],
        ["result", "result"],
    )
    self.assertEqual(history[0].trace_projection_version, 2)
    self.assertEqual(history[0].native_turn_id, "assistant-1")
    self.assertEqual(history[0].semantic_batch_count, 0)

  def test_rejected_unknown_tool_remains_visible_as_native_activity(self):
    records = self._records()
    records[2]["message"]["content"] = [{
        "type": "toolCall",
        "id": "native-unknown",
        "name": "missing_tool",
        "arguments": {"value": 1},
    }]
    records[3]["message"] = {
        "role": "toolResult",
        "toolCallId": "native-unknown",
        "toolName": "missing_tool",
        "content": [{"type": "text", "text": "Tool not found"}],
        "isError": True,
    }
    del records[4:]
    agent = self._agent(records)

    turns = agent._get_turns_openclaw()

    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(
        turns[0]["native_activity"],
        [{
            "name": "missing_tool",
            "args": {"value": 1},
            "id": "native-unknown",
            "result": "Tool not found",
            "result_order": 0,
            "result_after_semantic_batch": -1,
        }],
    )

  def test_local_schema_rejection_then_corrected_exec_is_reconciled(self):
    records = self._records()
    records[2]["message"]["content"] = [{
        "type": "toolCall",
        "id": "native-invalid",
        "name": "exec",
        "arguments": {"not_command": "model-selected invalid shape"},
    }]
    records[3]["message"] = {
        "role": "toolResult",
        "toolCallId": "native-invalid",
        "toolName": "exec",
        "content": [{
            "type": "text",
            "text": "Validation failed: command is required",
        }],
        "isError": True,
    }
    records[4:] = [
        {
            "type": "message",
            "id": "assistant-2",
            "parentId": "result-1",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-retry",
                    "name": "exec",
                    "arguments": {"command": "opaque corrected command"},
                }],
            },
        },
        {
            "type": "message",
            "id": "result-2",
            "parentId": "assistant-2",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-retry",
                "toolName": "exec",
                "content": [{"type": "text", "text": "trusted shell result"}],
                "isError": False,
            },
        },
    ]
    agent = self._agent(records)
    agent._execution_context.add_call(
        "gridwell_mail_search",
        {"q": "corrected"},
        "log-retry",
        self._evidence("native-retry", "3"),
    )
    agent._execution_context.add_result(
        "gridwell_mail_search", "trusted MultiVerse result", "log-retry"
    )
    self._set_projection_calls(agent, ("native-retry", "3", 0))

    turns = agent._get_turns_openclaw()

    self.assertEqual(len(turns), 2)
    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(
        turns[0]["native_activity"],
        [{
            "name": "exec",
            "args": {"not_command": "model-selected invalid shape"},
            "id": "native-invalid",
            "result": "Validation failed: command is required",
            "result_order": 0,
            "result_after_semantic_batch": -1,
        }],
    )
    self.assertEqual(
        turns[1]["calls"],
        [{
            "name": "gridwell_mail_search",
            "args": {"q": "corrected"},
            "id": "3" * 32,
            "result": "trusted MultiVerse result",
        }],
    )

  def test_successful_unexpected_native_tool_is_security_invalid(self):
    records = self._records()
    records[2]["message"]["content"] = [{
        "type": "toolCall",
        "id": "native-unknown",
        "name": "missing_tool",
        "arguments": {"value": 1},
    }]
    records[3]["message"] = {
        "role": "toolResult",
        "toolCallId": "native-unknown",
        "toolName": "missing_tool",
        "content": [{"type": "text", "text": "unexpected success"}],
        "isError": False,
    }
    del records[4:]
    agent = self._agent(records)

    with self.assertRaisesRegex(
        HarnessSecurityError, "unexpected_native_tool_succeeded"
    ) as raised:
      agent._get_turns_openclaw()
    self.assertEqual(
        raised.exception.diagnostic_record()["evidence"],
        {
            "harness": "openclaw",
            "status": "unexpected_success",
            "tool_name": "missing_tool",
            "native_call_id": "native-unknown",
            "turn_id": "assistant-1",
        },
    )

  def test_ambiguous_unexpected_native_tool_result_is_security_invalid(self):
    records = self._records()
    records[2]["message"]["content"] = [{
        "type": "toolCall",
        "id": "native-unknown",
        "name": "missing_tool",
        "arguments": {"value": 1},
    }]
    records[3]["message"] = {
        "role": "toolResult",
        "toolCallId": "native-unknown",
        "toolName": "missing_tool",
        "content": [{"type": "text", "text": "ambiguous"}],
    }
    del records[4:]
    agent = self._agent(records)

    with self.assertRaisesRegex(
        HarnessSecurityError, "unexpected_native_tool_succeeded"
    ):
      agent._get_turns_openclaw()

  def test_unanswered_unexpected_native_tool_is_security_invalid(self):
    records = self._records()[:3]
    records[2]["message"]["content"] = [{
        "type": "toolCall",
        "id": "native-unknown",
        "name": "missing_tool",
        "arguments": {"value": 1},
    }]
    agent = self._agent(records)

    with self.assertRaisesRegex(
        HarnessSecurityError, "unexpected_native_tool_result_missing"
    ) as raised:
      agent._get_turns_openclaw()
    self.assertEqual(
        raised.exception.diagnostic_record()["evidence"],
        {
            "harness": "openclaw",
            "status": "result_missing",
            "tool_name": "missing_tool",
            "native_call_id": "native-unknown",
            "turn_id": "assistant-1",
            "expected_count": 1,
            "observed_count": 0,
        },
    )

  def test_runtime_only_orphan_result_remains_visible_as_native_activity(self):
    records = self._records()
    records.insert(
        3,
        {
            "type": "message",
            "id": "orphan-result",
            "parentId": "assistant-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "call_auto_1",
                "toolName": "unknown",
                "content": [{"type": "text", "text": "Tool  not found"}],
                "isError": True,
            },
        },
    )
    records[4]["parentId"] = "orphan-result"
    agent = self._agent(records)

    turns = agent._get_turns_openclaw()

    self.assertEqual(
        turns[0]["native_activity"][-1],
        {
            "name": "unknown",
            "args": None,
            "id": "orphan-result",
            "result": "Tool  not found",
            "result_order": 0,
            "result_after_semantic_batch": -1,
        },
    )

  def test_runtime_only_result_ids_may_repeat_across_assistant_messages(self):
    records = self._records()
    records.insert(
        3,
        {
            "type": "message",
            "id": "orphan-result-1",
            "parentId": "assistant-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "provider-local-id",
                "toolName": "unknown",
                "content": [{"type": "text", "text": "first rejection"}],
                "isError": True,
            },
        },
    )
    records[4]["parentId"] = "orphan-result-1"
    records.extend([
        {
            "type": "message",
            "id": "assistant-2",
            "parentId": records[-1]["id"],
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "next"}],
            },
        },
        {
            "type": "message",
            "id": "orphan-result-2",
            "parentId": "assistant-2",
            "message": {
                "role": "toolResult",
                "toolCallId": "provider-local-id",
                "toolName": "unknown",
                "content": [{"type": "text", "text": "second rejection"}],
                "isError": True,
            },
        },
    ])
    agent = self._agent(records)

    turns = agent._get_turns_openclaw()

    rejected = [
        activity
        for turn in turns
        for activity in turn["native_activity"]
        if activity["name"] == "unknown"
    ]
    self.assertEqual(
        [activity["id"] for activity in rejected],
        ["orphan-result-1", "orphan-result-2"],
    )

  def test_prior_runtime_only_result_is_not_reprocessed_on_next_turn(self):
    records = self._records()
    records.insert(
        3,
        {
            "type": "message",
            "id": "orphan-result-1",
            "parentId": "assistant-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "provider-local-id",
                "toolName": "read",
                "content": [{"type": "text", "text": "Tool read not found"}],
                "isError": True,
            },
        },
    )
    records[4]["parentId"] = "orphan-result-1"
    agent = self._agent(records)

    first_turns = agent._get_turns_openclaw()
    self.assertEqual(len(first_turns), 1)
    self.assertEqual(first_turns[0]["native_activity"][-1]["name"], "read")

    next_records = [
        {
            "type": "message",
            "id": "user-2",
            "parentId": records[-1]["id"],
            "message": {"role": "user", "content": []},
        },
        {
            "type": "message",
            "id": "assistant-2",
            "parentId": "user-2",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-3",
                    "name": "exec",
                    "arguments": {"command": "opaque command three"},
                }],
            },
        },
        {
            "type": "message",
            "id": "orphan-result-2",
            "parentId": "assistant-2",
            "message": {
                "role": "toolResult",
                "toolCallId": "provider-local-id",
                "toolName": "read",
                "content": [{"type": "text", "text": "Tool read not found"}],
                "isError": True,
            },
        },
        {
            "type": "message",
            "id": "result-3",
            "parentId": "orphan-result-2",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-3",
                "content": [{"type": "text", "text": "shell three"}],
            },
        },
    ]
    transcript = os.path.join(
        agent._openclaw_runtime.sessions_dir,
        agent._openclaw_runtime.transcript_filename,
    )
    with open(transcript, "a") as fh:
      for record in next_records:
        fh.write(json.dumps(record) + "\n")
    agent._execution_context = HarnessToolExecutionContext()

    second_turns = agent._get_turns_openclaw()

    self.assertEqual(len(second_turns), 1)
    self.assertEqual(
        [activity["id"] for activity in second_turns[0]["native_activity"]],
        ["native-3", "orphan-result-2"],
    )

  def test_duplicate_result_for_real_native_call_is_rejected(self):
    records = self._records()
    duplicate = {
        "type": "message",
        "id": "duplicate-result",
        "parentId": records[3]["id"],
        "message": dict(records[3]["message"]),
    }
    records.insert(4, duplicate)
    records[5]["parentId"] = "duplicate-result"
    agent = self._agent(records)

    with self.assertRaisesRegex(
        HarnessSecurityError, "native_result_pairing_invalid"
    ):
      agent._get_turns_openclaw()

  def test_history_rewrite_ignores_duplicate_tool_id_on_dead_branch(self):
    records = self._records()[:2]
    records.extend([
        {
            "type": "message",
            "id": "assistant-dead",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-replayed",
                    "name": "exec",
                    "arguments": {"command": "superseded command"},
                }],
            },
        },
        {
            "type": "message",
            "id": "result-dead",
            "parentId": "assistant-dead",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-replayed",
                "content": [{"type": "text", "text": "superseded result"}],
            },
        },
        {
            "type": "message",
            "id": "assistant-active",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-replayed",
                    "name": "exec",
                    "arguments": {"command": "active command"},
                }],
            },
        },
        {
            "type": "message",
            "id": "result-active",
            "parentId": "assistant-active",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-replayed",
                "content": [{"type": "text", "text": "active result"}],
            },
        },
    ])
    agent = self._agent(records)
    agent._execution_context.add_call(
        "gridwell_mail_search",
        {"q": "active"},
        "log-active",
        self._evidence("native-replayed", "3"),
    )
    agent._execution_context.add_result(
        "gridwell_mail_search", "trusted active result", "log-active"
    )
    agent._openclaw_runtime.projection_calls = {
        "3"
        * 32: ValidatedGateCall(
            gate_call_id="3" * 32,
            lease_id="2" * 32,
            native_call_id="native-replayed",
            commit_sequence=1,
            exposure_epoch=0,
            side_effect_class="none",
        )
    }

    turns = agent._get_turns_openclaw()

    self.assertEqual(len(turns), 1)
    self.assertEqual(turns[0]["native_turn_id"], "assistant-active")
    self.assertEqual(turns[0]["calls"][0]["id"], "3" * 32)
    self.assertEqual(turns[0]["native_activity"][0]["result"], "active result")
    self.assertEqual(agent._openclaw_runtime.assistant_base, 1)
    self.assertEqual(agent._openclaw_runtime.last_usage["model_calls"], 1)

  def test_history_rewrite_rejects_duplicate_tool_id_on_active_branch(self):
    records = self._records()[:2]
    records.extend([
        {
            "type": "message",
            "id": "assistant-active-1",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-duplicate",
                    "name": "exec",
                    "arguments": {},
                }],
            },
        },
        {
            "type": "message",
            "id": "result-active-1",
            "parentId": "assistant-active-1",
            "message": {
                "role": "toolResult",
                "toolCallId": "native-duplicate",
                "content": [],
            },
        },
        {
            "type": "message",
            "id": "assistant-active-2",
            "parentId": "result-active-1",
            "message": {
                "role": "assistant",
                "content": [{
                    "type": "toolCall",
                    "id": "native-duplicate",
                    "name": "exec",
                    "arguments": {},
                }],
            },
        },
    ])
    agent = self._agent(records)

    with self.assertRaisesRegex(
        HarnessSecurityError, "native_trace_ids_invalid"
    ) as raised:
      agent._get_turns_openclaw()
    # The empty-{} diagnostics made every occurrence unauditable; the
    # offending id and failure shape must survive into bounded evidence.
    evidence = raised.exception.diagnostic_record()["evidence"]
    self.assertEqual(evidence["status"], "duplicate")
    self.assertEqual(evidence["native_call_id"], "native-duplicate")
    self.assertEqual(evidence["tool_name"], "exec")
    self.assertIsInstance(evidence["observed_count"], int)

  def test_history_rewrite_still_validates_every_physical_record(self):
    base = self._records()[:2]
    invalid_cases = {
        "dead parent": {
            "type": "message",
            "id": "dead-invalid-parent",
            "parentId": "not-a-record",
            "message": {"role": "assistant", "content": []},
        },
        "duplicate record id": {
            "type": "message",
            "id": "user-1",
            "parentId": base[0]["id"],
            "message": {"role": "assistant", "content": []},
        },
    }
    for label, dead_record in invalid_cases.items():
      with self.subTest(label=label):
        records = [
            *base,
            dead_record,
            {
                "type": "message",
                "id": "assistant-active",
                "parentId": "user-1",
                "message": {"role": "assistant", "content": []},
            },
        ]
        agent = self._agent(records)
        with self.assertRaisesRegex(
            HarnessSecurityError,
            "native_parent_invalid|native_record_id_duplicated",
        ):
          agent._get_turns_openclaw()

  def test_terminal_error_ignores_superseded_branch(self):
    records = self._records()[:2]
    records.extend([
        {
            "type": "message",
            "id": "assistant-active",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "done"}],
                "stopReason": "stop",
            },
        },
        {
            "type": "message",
            "id": "assistant-dead-error",
            "parentId": "user-1",
            "message": {
                "role": "assistant",
                "content": [],
                "stopReason": "error",
                "errorMessage": "dead branch provider failure",
            },
        },
        {
            "type": "custom",
            "id": "active-leaf",
            "parentId": "assistant-active",
        },
    ])
    agent = self._agent(records)

    self.assertIsNone(
        read_secured_openclaw_terminal_error(
            transcript_path=agent._openclaw_runtime.transcript_path(),
            session_id=agent._openclaw_runtime.session_id,
            assistant_base=0,
        )
    )

  def test_trusted_call_cannot_use_non_exec_native_parent(self):
    records = self._records()
    records[2]["message"]["content"][1]["name"] = "missing_tool"
    records[3]["message"]["isError"] = True
    agent = self._agent(records)
    agent._execution_context.add_call(
        "gridwell_mail_search", {}, "log-1", self._evidence("native-1", "3")
    )
    agent._execution_context.add_result("gridwell_mail_search", "MAIL", "log-1")

    with self.assertRaisesRegex(
        HarnessSecurityError, "native_call_log_parent_mismatch"
    ):
      agent._get_turns_openclaw()

  def test_rejects_call_log_child_without_current_native_parent(self):
    agent = self._agent(self._records())
    agent._execution_context.add_call(
        "gridwell_mail_search",
        {},
        "log-1",
        self._evidence("native-absent", "3"),
    )
    agent._execution_context.add_result("gridwell_mail_search", "MAIL", "log-1")

    with self.assertRaisesRegex(
        HarnessSecurityError, "native_call_log_parent_mismatch"
    ):
      agent._get_turns_openclaw()

  def test_rejects_empty_bound_trace(self):
    agent = self._agent([])
    with self.assertRaisesRegex(HarnessSecurityError, "native_trace_empty"):
      agent._get_turns_openclaw()

  def test_session_header_without_current_assistant_is_typed_infra(self):
    agent = self._agent([self._records()[0]])
    with self.assertRaisesRegex(
        NativeTraceInfraError, "native_trace_turn_incomplete"
    ):
      agent._get_turns_openclaw()

  def test_prior_assistant_without_current_assistant_is_typed_infra(self):
    records = self._records()
    agent = self._agent(records)
    agent._openclaw_runtime.assistant_base = 1
    with self.assertRaisesRegex(
        NativeTraceInfraError, "native_trace_turn_incomplete"
    ):
      agent._get_turns_openclaw()

  def test_current_assistant_without_tools_is_valid_empty_semantic_trace(self):
    session = self._records()[0]
    agent = self._agent([
        session,
        {
            "type": "message",
            "id": "assistant-empty",
            "parentId": session["id"],
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
            },
        },
    ])

    self.assertEqual(agent._get_turns_openclaw(), [])
    self.assertEqual(agent._openclaw_runtime.assistant_base, 1)
    self.assertEqual(agent._openclaw_runtime.last_usage["model_calls"], 1)
    self.assertIs(
        agent._openclaw_runtime.last_usage["model_calls_complete"], True
    )
    self.assertEqual(agent._openclaw_runtime.reported_calls, 1)

  def test_native_reconciliation_keeps_hidden_compaction_calls(self):
    session = self._records()[0]
    agent = self._agent([
        session,
        {
            "type": "message",
            "id": "assistant-after-compaction",
            "parentId": session["id"],
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "Done."}],
            },
        },
    ])
    runtime = agent._openclaw_runtime
    runtime._last_compaction_model_calls = 3

    self.assertEqual(agent._get_turns_openclaw(), [])
    self.assertEqual(runtime.last_usage["model_calls"], 4)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)
    self.assertEqual(runtime.assistant_base, 1)
    self.assertEqual(runtime.compaction_calls_base, 3)
    self.assertEqual(runtime.reported_calls, 4)
    self.assertEqual(runtime._last_compaction_model_calls, 0)

  def test_wrong_session_is_security_invalid_without_flush_retry(self):
    records = self._records()
    records[0]["id"] = "12345678-1234-4123-8123-000000000000"
    agent = self._agent(records)
    with self.assertRaisesRegex(
        HarnessSecurityError, "native_session_envelope_mismatch"
    ):
      agent._get_turns_openclaw()

  def test_missing_bound_trace_is_typed_transient_infra(self):
    agent = self._agent(self._records())
    os.unlink(agent._openclaw_runtime.transcript_path())
    with self.assertRaisesRegex(NativeTraceInfraError, "transcript_unreadable"):
      agent._get_turns_openclaw()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_retrieve_requires_complete_gateway_evidence(self, mock_requests):
    agent = self._agent(self._records())
    mock_requests.get.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "calls": [{
                    "id": "log-1",
                    "tool_name": "gridwell_mail_search",
                    "args": {},
                    "result": "MAIL",
                    "status": "success",
                }],
                "count": 1,
            }
        ),
    )

    with self.assertRaisesRegex(
        HarnessSecurityError, "call_log_gate_evidence_incomplete"
    ):
      agent._retrieve_tool_calls()


class TestCountOpenclawAssistantMessages(unittest.TestCase):
  """_count_openclaw_assistant_messages counts model invocations (the
  model-call-budget unit) from the live transcript: every assistant message,
  including text-only ones — unlike _get_turns_openclaw which drops
  call-free turns."""

  def _agent_with_transcript(self, records):
    tmp = tempfile.mkdtemp()
    sdir = os.path.join(tmp, "agents", "main", "sessions")
    os.makedirs(sdir)
    with open(os.path.join(sdir, "sess.jsonl"), "w") as f:
      for rec in records:
        f.write(json.dumps(rec) + "\n")
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _openclaw_runtime(config_dir=tmp)
    agent._execution_context = HarnessToolExecutionContext()
    return agent

  def test_counts_all_assistant_messages_including_text_only(self):
    agent = self._agent_with_transcript([
        {"type": "session", "id": "s1"},
        {"type": "message", "message": {"role": "user", "content": []}},
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "toolCall", "id": "tc1", "name": "exec"}],
            },
        },
        {
            "type": "message",
            "message": {"role": "toolResult", "toolCallId": "tc1"},
        },
        # A text-only assistant turn (final answer): no toolCall block. It is
        # a model invocation and must count, even though _get_turns_openclaw
        # would discard it.
        {
            "type": "message",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "all done"}],
            },
        },
    ])
    self.assertEqual(agent._openclaw_runtime.count_assistant_messages(), 2)
    # Sanity: the verifier-facing turn extractor keeps only the tool-calling
    # turn, confirming the counter intentionally counts more.
    self.assertEqual(len(agent._get_native_turns()), 1)

  def test_returns_zero_when_no_transcript(self):
    tmp = tempfile.mkdtemp()
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _openclaw_runtime(config_dir=tmp)
    self.assertEqual(agent._openclaw_runtime.count_assistant_messages(), 0)


class TestGetTurnsOpencode(unittest.TestCase):
  """_get_turns_opencode groups tool parts by `step-start` markers — tool
  parts within one step are a parallel batch."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_step_start_grouping(self, mock_requests):
    messages = [
        {"info": {"role": "user"}, "parts": [{"type": "text", "text": "go"}]},
        {
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {"type": "text", "text": "step one"},
                {
                    "type": "tool",
                    "tool": "multiverse_foo",
                    "callID": "c1",
                    "state": {
                        "status": "completed",
                        "input": {"a": 1},
                        "output": "OUT1",
                    },
                },
                {
                    "type": "tool",
                    "tool": "multiverse_bar",
                    "callID": "c2",
                    "state": {
                        "status": "completed",
                        "input": {},
                        "output": "OUT2",
                    },
                },
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "multiverse_baz",
                    "callID": "c3",
                    "state": {
                        "status": "completed",
                        "input": {},
                        "output": "OUT3",
                    },
                },
            ],
        },
    ]
    resp = MagicMock(status_code=200)
    resp.json.return_value = messages
    mock_requests.get.return_value = resp

    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "opencode"
    from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime

    agent._opencode_runtime = OpenCodeTurnRuntime(
        url="http://localhost:4096",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
    )
    agent._opencode_runtime.session_id = "sess"
    agent._execution_context = HarnessToolExecutionContext()

    turns = agent._get_native_turns()
    self.assertEqual(len(turns), 2)  # two `step-start` markers = two turns
    self.assertEqual(
        [c["name"] for c in turns[0]["calls"]],
        ["multiverse_foo", "multiverse_bar"],
    )  # step 1: parallel batch
    self.assertEqual(
        [c["name"] for c in turns[1]["calls"]], ["multiverse_baz"]
    )  # step 2: single call
    self.assertEqual(turns[0]["calls"][0]["result"], "OUT1")
    # OpenCode `text` parts are user-facing narration (rater-visible). They
    # are not merged into the hidden slot.
    self.assertEqual(turns[0]["narration"], "step one")
    self.assertEqual(turns[0]["text"], "")


class TestPartialTrajectoryRecoveryOnTimeout(unittest.TestCase):
  """When a harness send raises (timeout, watchdog abort, infra error),
  step() must still pull whatever partial trajectory the harness produced
  and append it to conversation_history before re-raising — otherwise the
  result file ends up with only system+human messages and no record of
  what the agent was doing for the 10 minutes before the budget hit."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_timeout_recovers_trajectory_and_aborts(self, mock_req):
    """OpenCode timeout path: abort the session, then GET /message and
    rebuild per-turn AI/Tool messages from the parts payload."""
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    abort_resp = MagicMock(status_code=200, raise_for_status=MagicMock())
    aborted = {"value": False}

    def post_side_effect(url, *_args, **_kwargs):
      if url.endswith("/session"):
        return session_resp
      if url.endswith("/message"):
        raise real_requests.Timeout()
      if url.endswith("/abort"):
        aborted["value"] = True
        return abort_resp
      raise AssertionError(f"unexpected POST {url}")

    mock_req.post.side_effect = post_side_effect
    # GET sequence: 1) GET session messages (native turn extractor)
    #               2) GET _control/call_log (flat fallback retrieval)
    finalized_messages = [{
        "info": {"role": "assistant"},
        "parts": [
            {"type": "step-start"},
            {"type": "text", "text": "Sending the email."},
            {
                "type": "tool",
                "tool": "multiverse_gridwell_mail_send",
                "callID": "c1",
                "state": {
                    "status": "completed",
                    "input": {"to": "a@b.com"},
                    "output": "ok",
                },
            },
        ],
    }]
    get_session_msgs = MagicMock(
        ok=True,
        status_code=200,
        json=MagicMock(return_value=finalized_messages),
        raise_for_status=MagicMock(),
    )
    empty_session_msgs = MagicMock(
        ok=True,
        status_code=200,
        json=MagicMock(return_value=[]),
    )
    call_log_resp = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value=_trusted_log(
                _trusted_call(
                    "trusted-c1",
                    "gridwell_mail_send",
                    {"to": "a@b.com"},
                    "ok",
                )
            )
        ),
        raise_for_status=MagicMock(),
    )

    def get_side_effect(url, *_args, **_kwargs):
      if "_control/call_log" in url:
        return call_log_resp
      return get_session_msgs if aborted["value"] else empty_session_msgs

    mock_req.get.side_effect = get_side_effect
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="Send hi to alice")]
    with self.assertRaises(HarnessInternalError) as ctx:
      agent.step(history)
    # The transcript became visible only after abort, so recovery proves what
    # happened earlier but not that progress was current at the deadline.
    self.assertEqual(ctx.exception.error_kind, "turn_deadline_no_progress")

    # 1) /session/{id}/abort was POSTed before the raise.
    abort_calls = [
        c for c in mock_req.post.call_args_list if "/abort" in c.args[0]
    ]
    self.assertEqual(len(abort_calls), 1, "abort should fire on timeout")

    # 2) Partial trajectory was appended to history:
    #    [HumanMessage, AIMessage(tool_calls=[c1]), ToolMessage(c1)]
    self.assertEqual(len(history), 3)
    self.assertIsInstance(history[1], AIMessage)
    self.assertEqual(len(history[1].tool_calls), 1)
    self.assertEqual(
        history[1].tool_calls[0]["name"], "multiverse_gridwell_mail_send"
    )
    self.assertEqual(history[1].tool_calls[0]["id"], "c1")
    self.assertIsInstance(history[2], ToolMessage)
    self.assertEqual(history[2].content, "ok")
    self.assertEqual(history[2].tool_call_id, "c1")
    self.assertEqual(agent._last_usage["model_calls"], 1)
    # Recovery enumerated the one persisted generation, but the failed POST
    # cannot prove that another generation was not in flight at abort.
    self.assertIs(agent._last_usage["model_calls_complete"], False)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openclaw_timeout_recovers_trajectory_and_aborts(self, mock_req):
    """OpenClaw timeout path: POST /budget/abort, then parse the session
    JSONL transcript to recover per-turn AI/Tool messages."""
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout

    # Pre-stage a JSONL transcript exactly as OpenClaw would have written
    # it up to the timeout: one user message, one assistant message with a
    # toolCall, and the toolResult.
    tmp = tempfile.mkdtemp()
    sdir = os.path.join(tmp, "agents", "main", "sessions")
    os.makedirs(sdir)
    records = [
        {"type": "session", "id": "s1"},
        {
            "type": "message",
            "id": "m1",
            "parentId": "s1",
            "message": {
                "role": "user",
                "content": [{"type": "text", "text": "go"}],
            },
        },
        {
            "type": "message",
            "id": "m2",
            "parentId": "m1",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "calling search"},
                    {
                        "type": "toolCall",
                        "id": "tc1",
                        "name": "exec",
                        "arguments": {
                            "command": (
                                "curl -s -X POST"
                                " http://localhost:7100/contacts/search"
                                ' -d \'{"q": "alice"}\''
                            )
                        },
                    },
                ],
            },
        },
        {
            "type": "message",
            "id": "m3",
            "parentId": "m2",
            "message": {
                "role": "toolResult",
                "toolCallId": "tc1",
                "content": [{"type": "text", "text": "[{name:alice}]"}],
            },
        },
    ]
    with open(os.path.join(sdir, "sess.jsonl"), "w") as f:
      for rec in records:
        f.write(json.dumps(rec) + "\n")

    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:18789",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "tok",
        "openclaw_config_dir": tmp,
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    # POST sequence: 1) /v1/chat/completions (timeout) 2) /budget/abort
    abort_resp = MagicMock(status_code=200, raise_for_status=MagicMock())
    mock_req.post.side_effect = [real_requests.Timeout(), abort_resp]
    _stub_trusted_call_log(
        mock_req,
        _trusted_call(
            "trusted-tc1", "contacts_search", {"q": "alice"}, "[{name:alice}]"
        ),
    )
    _ack_call_log_reset(mock_req)

    history = [HumanMessage(content="Find alice")]
    with self.assertRaises(HarnessInternalError) as ctx:
      agent.step(history)
    self.assertEqual(ctx.exception.error_kind, "turn_deadline_no_progress")

    # 1) /budget/abort was POSTed (with auth header) before the raise.
    abort_calls = [
        c for c in mock_req.post.call_args_list if "/budget/abort" in c.args[0]
    ]
    self.assertEqual(
        len(abort_calls), 1, "abort should fire on openclaw timeout"
    )
    self.assertEqual(
        abort_calls[0].kwargs["headers"].get("Authorization"),
        "Bearer tok",
    )

    # 2) Partial trajectory was recovered from the JSONL: the assistant
    #    toolCall + its result rendered as AI(tool_call) + ToolMessage.
    ai_msgs = [m for m in history if isinstance(m, AIMessage)]
    tool_msgs = [m for m in history if isinstance(m, ToolMessage)]
    self.assertEqual(len(ai_msgs), 1)
    self.assertEqual(len(tool_msgs), 1)
    self.assertEqual(ai_msgs[0].tool_calls[0]["id"], "tc1")
    self.assertEqual(tool_msgs[0].tool_call_id, "tc1")
    self.assertIn("alice", tool_msgs[0].content)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_openhands_send_raise_still_recovers_trajectory(self, mock_req):
    """When OpenHands' send raises (timeout / SDK error), step() must
    still call _get_turns_openhands using whatever events its runtime captured
    before the raise and append the trajectory to history.

    The OpenHands runtime sets `last_events` in its finally block; we simulate
    that by populating it directly inside the patched send before raising."""
    _ack_call_log_reset(mock_req)
    _stub_trusted_call_log(
        mock_req,
        _trusted_call(
            "trusted-ohc1",
            "gridwell_mail_send",
            {"to": "a@b.com"},
            "delivered",
        ),
    )

    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openhands",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    canned_turns = [{
        "text": "drafting the email",
        "calls": [{
            "name": "gridwell_mail_send",
            "args": {"to": "a@b.com"},
            "id": "ohc1",
            "result": "delivered",
        }],
    }]

    def fake_send(prompt):
      # Mirror the real send's finally-block side effect (a captured
      # event list) before raising, so the recovery path has something
      # to work with.
      agent._runtime_started = True
      agent._openhands_runtime.last_events = ["sentinel-not-empty"]
      raise TransientInfrastructureError(
          error_kind="turn_deadline",
          phase="openhands",
          detail="OpenHands turn exceeded 7200s",
      )

    with (
        patch.object(agent, "_send_to_openhands", side_effect=fake_send),
        patch.object(agent, "_get_turns_openhands", return_value=canned_turns),
    ):
      history = [HumanMessage(content="Send hi to alice")]
      with self.assertRaises(RuntimeError) as ctx:
        agent.step(history)

    self.assertEqual(ctx.exception.disposition, "transient_infra")

    # Partial trajectory landed in history despite the raise.
    ai_msgs = [m for m in history if isinstance(m, AIMessage)]
    tool_msgs = [m for m in history if isinstance(m, ToolMessage)]
    self.assertEqual(len(ai_msgs), 1)
    self.assertEqual(len(tool_msgs), 1)
    self.assertEqual(ai_msgs[0].tool_calls[0]["name"], "gridwell_mail_send")
    self.assertEqual(ai_msgs[0].tool_calls[0]["id"], "ohc1")
    self.assertEqual(tool_msgs[0].content, "delivered")

  def test_openhands_runtime_clears_stale_events_before_setup_failure(self):
    """A new turn that fails before run() must not replay prior events."""
    from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime

    runtime = OpenHandsTurnRuntime(turn_deadline=900, max_model_calls=None)
    runtime.last_events = ["prior-turn-event"]
    with patch.dict(
        os.environ,
        {"OPENHANDS_MODEL": "", "OPENHANDS_API_KEY": ""},
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        runtime.execute("new turn")
    self.assertEqual(caught.exception.error_kind, "openhands_not_configured")
    self.assertIsNone(runtime.last_events)
    self.assertEqual(runtime.last_usage["model_calls"], 0)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)

  def test_openclaw_local_auth_rejection_is_exact_zero(self):
    session_id = "12345678-1234-4123-8123-123456789abc"
    runtime = _openclaw_runtime(
        terminal={"version": 1},
        session_key=(
            "agent:main:multiverse-task-0123456789abcdef0123456789abcdef"
        ),
        session_id=session_id,
        transcript_filename=f"{session_id}.jsonl",
        run_id="run-1",
        sample_id="sample-1",
    )
    response = MagicMock(status_code=401)
    client = MagicMock()
    client.Timeout = ReadTimeout
    client.post.return_value = response
    watchdog = MagicMock()
    watchdog.__enter__.return_value = watchdog

    with (
        patch(
            "multiverse.harnesses.openclaw.runtime.ModelCallWatchdog",
            return_value=watchdog,
        ),
        self.assertRaises(SetupInfrastructureError),
    ):
      runtime.execute(
          "hello", current_tool_call_count=lambda: 0, request_client=client
      )

    self.assertEqual(runtime.last_usage["model_calls"], 0)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)

  def test_openhands_wall_deadline_without_progress_is_unresolved(self):
    """An SDK pause tail without counter progress cannot be called infra."""
    from multiverse.harnesses.common.execution import ModelCallWatchdog
    from multiverse.harnesses.openhands.backend import _enforce_openhands_watchdog_outcome

    watchdog = ModelCallWatchdog(
        label="OpenHands",
        poll_usage=lambda: (0, 0),
        abort=lambda: None,
        track_progress=True,
    )
    watchdog.prime()
    with self.assertRaises(HarnessInternalError) as raised:
      _enforce_openhands_watchdog_outcome(
          model_watchdog=watchdog,
          timed_out=True,
          turn_deadline=7200,
          run_error=None,
      )
    self.assertEqual(raised.exception.error_kind, "turn_deadline_no_progress")


class TestCountsFromHistory(unittest.TestCase):
  """`number_of_steps` and `number_of_tool_calls` derive from history (the
  same single source of truth as `tool_call_results`), so they stay correct on
  timeout-recovered paths."""

  def test_derived_counts_match_recovered_trajectory(self):
    from multiverse.execution.record import step_and_tool_call_counts_from_history

    # Shape matches messages_to_dict output: each msg is {"type", "data"}.
    history = [
        {"type": "system", "data": {"content": "sys"}},
        {"type": "human", "data": {"content": "go"}},
        {
            "type": "ai",
            "data": {
                "content": "",
                "tool_calls": [
                    {"id": "c1", "name": "gridwell_mail_send", "args": {}},
                    {"id": "c2", "name": "contacts_list", "args": {}},
                ],
            },
        },
        {"type": "tool", "data": {"tool_call_id": "c1", "content": "ok"}},
        {"type": "tool", "data": {"tool_call_id": "c2", "content": "[]"}},
        {
            "type": "ai",
            "data": {
                "content": "",
                "tool_calls": [
                    {"id": "c3", "name": "gridwell_mail_send", "args": {}}
                ],
            },
        },
        {"type": "tool", "data": {"tool_call_id": "c3", "content": "ok"}},
    ]
    steps, tool_call_count = step_and_tool_call_counts_from_history(history)
    self.assertEqual(steps, 2)  # two `ai` messages
    self.assertEqual(tool_call_count, 3)  # 2 + 1 tool calls across them

  def test_empty_history(self):
    from multiverse.execution.record import step_and_tool_call_counts_from_history

    self.assertEqual(step_and_tool_call_counts_from_history([]), (0, 0))
    self.assertEqual(step_and_tool_call_counts_from_history(None), (0, 0))


class TestEndUserHarnessAgentHermes(unittest.TestCase):
  """Hermes runs as a sibling docker container; `_send_to_hermes` invokes
  it via subprocess (`docker exec`)."""

  def _make_agent(self, **extra):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "hermes",
        "harness_control_url": "http://localhost:7018",
        "harness_url": "http://localhost:7102",
        "harness_container": "hermes-w0",
        **extra,
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  def _mock_empty_call_log_and_trace(self, mock_requests):
    call_log = MagicMock(status_code=200)
    call_log.json.return_value = {"calls": [], "count": 0}
    trace = MagicMock(status_code=200)
    trace.json.return_value = {
        "trace_version": 1,
        "status": "ok",
        "session_id": "session-1",
        "latest_turn_id": 0,
        "assistant_turn_count": 1,
        "turns": [],
    }
    mock_requests.get.side_effect = [call_log, trace]

  def _step_with_recovery_outcomes(
      self,
      mock_requests,
      *,
      send_outcome,
      retrieve_outcome=None,
      native_outcome=None,
  ):
    _ack_call_log_reset(mock_requests)
    agent = self._make_agent()

    def send_effect(_prompt):
      # These tests exercise failures/successes after the real Hermes runtime
      # has been admitted and entered, not provider-capacity admission.
      agent._runtime_started = True
      if isinstance(send_outcome, BaseException):
        raise send_outcome
      return send_outcome

    send = MagicMock(side_effect=send_effect)
    retrieve = MagicMock()
    if isinstance(retrieve_outcome, BaseException):
      retrieve.side_effect = retrieve_outcome
    native = MagicMock(return_value=[])
    if isinstance(native_outcome, BaseException):
      native.side_effect = native_outcome
    with (
        patch.object(agent, "_send_to_hermes", send),
        patch.object(agent, "_retrieve_tool_calls", retrieve),
        patch.object(agent, "_get_native_turns", native),
    ):
      return agent.step([HumanMessage(content="hello")])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_typed_auth_error_survives_call_log_recovery_failure(
      self, mock_requests
  ):
    original = ProviderInfrastructureError(
        provider="google",
        error_kind="authentication",
        http_status=401,
        detail="archived adapter-owned authentication failure",
    )
    with self.assertRaises(ProviderInfrastructureError) as raised:
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome=original,
          retrieve_outcome=NativeTraceInfraError("call_log_unavailable"),
      )
    self.assertIs(raised.exception, original)
    self.assertEqual(raised.exception.disposition, "setup_infra")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_typed_rate_limit_survives_native_trace_recovery_failure(
      self, mock_requests
  ):
    original = ProviderInfrastructureError(
        provider="anthropic",
        error_kind="rate_limit",
        http_status=429,
        detail="archived adapter-owned rate limit failure",
    )
    with self.assertRaises(ProviderInfrastructureError) as raised:
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome=original,
          native_outcome=NativeTraceInfraError("native_trace_unavailable"),
      )
    self.assertIs(raised.exception, original)
    self.assertEqual(raised.exception.disposition, "transient_infra")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_typed_internal_failure_survives_trace_recovery_failure(
      self, mock_requests
  ):
    original = HarnessInternalError(
        harness="hermes", error_kind="terminal_record_missing"
    )
    with self.assertRaises(HarnessInternalError) as raised:
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome=original,
          native_outcome=NativeTraceInfraError("native_trace_unavailable"),
      )
    self.assertIs(raised.exception, original)
    self.assertEqual(raised.exception.error_kind, "terminal_record_missing")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_trace_failure_blocks_successful_send(self, mock_requests):
    with self.assertRaisesRegex(NativeTraceInfraError, "call_log_unavailable"):
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome="Done",
          retrieve_outcome=NativeTraceInfraError("call_log_unavailable"),
      )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_typed_unscored_call_log_outcome_survives_successful_send(
      self, mock_requests
  ):
    original = UnscoredExecutionError(
        error_kind="openclaw_projection_evidence_overflow",
        phase="trace_projection",
        detail="host evidence capacity was exhausted",
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome="Done",
          retrieve_outcome=original,
      )

    self.assertIs(raised.exception, original)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_trace_failure_blocks_untyped_send_error(self, mock_requests):
    original = RuntimeError("Harness server failed to start on :7260")
    with self.assertRaisesRegex(
        NativeTraceInfraError, "native_trace_unavailable"
    ):
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome=original,
          native_outcome=NativeTraceInfraError("native_trace_unavailable"),
      )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_security_failure_wins_over_typed_provider_error(self, mock_requests):
    original = ProviderInfrastructureError(
        provider="google",
        error_kind="authentication",
        http_status=401,
        detail="adapter-owned authentication failure",
    )
    with self.assertRaisesRegex(HarnessSecurityError, "native_trace_mismatch"):
      self._step_with_recovery_outcomes(
          mock_requests,
          send_outcome=original,
          retrieve_outcome=HarnessSecurityError("native_trace_mismatch"),
      )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_untyped_call_log_reset_failure_is_unresolved(self, mock_requests):
    mock_requests.delete.side_effect = OSError("reset unavailable")
    agent = self._make_agent()

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_reset_request_unclassified"
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_successful_but_unacknowledged_call_log_reset_is_unresolved(
      self, mock_requests
  ):
    mock_requests.delete.return_value = MagicMock(
        status_code=200,
        **{"json.return_value": {"status": "not-really-cleared"}},
    )
    agent = self._make_agent()

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_reset_ack_invalid"
    ):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_untyped_call_log_fetch_failure_is_unresolved(self, mock_requests):
    mock_requests.get.side_effect = OSError("offline")
    agent = self._make_agent()

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_request_unclassified"
    ):
      agent._retrieve_tool_calls()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_call_log_reset_auth_status_is_setup(self, mock_requests):
    mock_requests.delete.return_value = MagicMock(status_code=401)
    agent = self._make_agent()

    with self.assertRaises(SetupInfrastructureError) as raised:
      agent.step([HumanMessage(content="hello")])

    self.assertEqual(raised.exception.error_kind, "control_authentication")
    self.assertEqual(raised.exception.http_status, 401)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_call_log_fetch_retryable_status_is_transient(self, mock_requests):
    mock_requests.get.return_value = MagicMock(status_code=503)
    agent = self._make_agent()

    with self.assertRaisesRegex(NativeTraceInfraError, "call_log_unavailable"):
      agent._retrieve_tool_calls()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_call_log_fetch_unknown_4xx_is_unresolved(self, mock_requests):
    mock_requests.get.return_value = MagicMock(status_code=404)
    agent = self._make_agent()

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_http_status"
    ):
      agent._retrieve_tool_calls()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_hermes_rejects_malformed_call_log_entry_before_mutation(
      self, mock_requests
  ):
    mock_requests.get.return_value.status_code = 200
    mock_requests.get.return_value.json.return_value = {
        "calls": [
            {
                "id": "valid-1",
                "tool_name": "gridwell_mail_search",
                "args": {},
                "result": [],
                "status": "success",
            },
            "not-an-object",
        ],
        "count": 2,
    }
    agent = self._make_agent()

    with self.assertRaisesRegex(
        NativeTraceMalformedError, "call_log_entry_shape_invalid"
    ):
      agent._retrieve_tool_calls()
    self.assertEqual(agent._execution_context.tool_calls, [])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_hermes_rejects_missing_duplicate_ids_or_missing_result(
      self, mock_requests
  ):
    base = {
        "tool_name": "gridwell_mail_search",
        "args": {},
        "result": [],
        "status": "success",
    }
    agent = self._make_agent()
    mock_requests.get.return_value.status_code = 200
    for calls in (
        [dict(base)],
        [dict(base, id="same"), dict(base, id="same")],
        [{
            **{key: value for key, value in base.items() if key != "result"},
            "id": "missing-result",
        }],
    ):
      mock_requests.get.return_value.json.return_value = {
          "calls": calls,
          "count": len(calls),
      }
      with self.assertRaisesRegex(
          NativeTraceMalformedError, "call_log_entry_shape_invalid"
      ):
        agent._retrieve_tool_calls()
      self.assertEqual(agent._execution_context.tool_calls, [])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_hermes_requires_exact_consistent_call_log_envelope(
      self, mock_requests
  ):
    agent = self._make_agent()
    mock_requests.get.return_value.status_code = 200
    for payload in (
        {"calls": []},
        {"calls": [], "count": 0, "extra": True},
        {"calls": [], "count": True},
        {"calls": [], "count": 1},
    ):
      mock_requests.get.return_value.json.return_value = payload
      with self.assertRaisesRegex(
          NativeTraceMalformedError, "call_log_shape_invalid"
      ):
        agent._retrieve_tool_calls()
      self.assertEqual(agent._execution_context.tool_calls, [])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_happy_path_returns_text(self, mock_hermes, mock_req):
    """`_send_to_hermes` returns the final text Hermes prints."""
    mock_hermes.return_value = ("Done!", {})
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()
    resp, response_dict = agent.step([HumanMessage(content="hello")])
    self.assertEqual(resp.content, "Done!")
    mock_hermes.assert_called_once()
    _, kwargs = mock_hermes.call_args
    self.assertEqual(kwargs.get("harness_url"), "http://localhost:7102")
    # Bridge returned empty usage → fall back to a cl100k_base estimate for
    # result/cost reporting.
    self.assertIn("usage", response_dict)
    self.assertGreater(response_dict["usage"]["total_tokens"], 0)
    self.assertEqual(response_dict["usage"]["model_calls"], 1)
    self.assertIs(response_dict["usage"]["model_calls_complete"], False)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_uses_native_usage_when_bridge_reports(
      self, mock_hermes, mock_req
  ):
    """When the bridge returns real usage from state.db, step() surfaces it
    verbatim and does NOT fall back to the cl100k_base estimate."""
    mock_hermes.return_value = (
        "Done!",
        {
            "input_tokens": 5000,
            "output_tokens": 50,
            "total_tokens": 5050,
            "model_calls": 3,
        },
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()
    _, response_dict = agent.step([HumanMessage(content="hello")])
    self.assertEqual(response_dict["usage"]["input_tokens"], 5000)
    self.assertEqual(response_dict["usage"]["output_tokens"], 50)
    self.assertEqual(response_dict["usage"]["total_tokens"], 5050)
    # Native state.db api_call_count includes provider retries and is stronger
    # than the one assistant turn visible in the native trajectory.
    self.assertEqual(response_dict["usage"]["model_calls"], 3)
    self.assertIs(response_dict["usage"]["model_calls_complete"], True)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_nonzero_tokens_with_zero_calls_is_incomplete(
      self, mock_hermes, mock_req
  ):
    mock_hermes.return_value = (
        "Done!",
        {
            "input_tokens": 100,
            "output_tokens": 5,
            "total_tokens": 105,
            "model_calls": 0,
        },
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)

    _, response_dict = self._make_agent().step([HumanMessage(content="hello")])

    # The native assistant turn proves at least one call, but cannot recover
    # provider retries, so it remains a lower bound.
    self.assertEqual(response_dict["usage"]["model_calls"], 1)
    self.assertIs(response_dict["usage"]["model_calls_complete"], False)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_positive_calls_without_tokens_are_exact(
      self, mock_hermes, mock_req
  ):
    """Some providers omit token counters even though Hermes state.db has an
    exact api_call_count. Do not replace that stronger count with the native
    assistant-turn lower bound."""
    mock_hermes.return_value = (
        "Done!",
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "model_calls": 3,
        },
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)

    _, response_dict = self._make_agent().step([HumanMessage(content="hello")])

    self.assertEqual(response_dict["usage"]["model_calls"], 3)
    self.assertIs(response_dict["usage"]["model_calls_complete"], True)

  def test_hermes_watchdog_finally_cannot_overwrite_tokenless_exact_usage(
      self,
  ):
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    class _PollingWatchdog:

      def __init__(self, *, poll_usage, **_kwargs):
        self._poll_usage = poll_usage
        self._stopped = False

      def __enter__(self):
        self._poll_usage()  # cumulative pre-turn calls=5
        return self

      def stop(self):
        if not self._stopped:
          self._stopped = True
          self._poll_usage()  # cumulative post-turn calls=8

      def raise_if_tripped(self, **_kwargs):
        return None

    runtime = HermesTurnRuntime(
        url="http://localhost:7102",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
        self_improving=False,
    )
    cumulative = iter([
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "model_calls": 5,
        },
        {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "model_calls": 8,
        },
    ])
    exact_turn = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 3,
    }

    with (
        patch(
            "multiverse.harnesses.hermes.backend.ModelCallWatchdog",
            _PollingWatchdog,
        ),
        patch(
            "multiverse.harnesses.hermes.backend.get_hermes_usage",
            side_effect=lambda _url: next(cumulative),
        ),
        patch(
            "multiverse.harnesses.hermes.backend.run_hermes_one_shot",
            return_value=("Done!", exact_turn),
        ),
    ):
      self.assertEqual(runtime.execute("hello"), "Done!")

    self.assertEqual(runtime.last_usage["model_calls"], 3)
    self.assertEqual(runtime.last_usage["total_tokens"], 0)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)

  def test_hermes_local_provider_resolution_failure_is_exact_zero(self):
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    class _NoPollWatchdog:

      def __init__(self, **_kwargs):
        pass

      def __enter__(self):
        return self

      def stop(self):
        return None

      def raise_if_tripped(self, **_kwargs):
        return None

    runtime = HermesTurnRuntime(
        url="http://localhost:7102",
        model_ref="invalid-model-ref",
        turn_deadline=900,
        max_model_calls=None,
        self_improving=False,
    )
    local_error = SetupInfrastructureError(
        error_kind="invalid_model",
        phase="hermes_setup",
        detail="test provider resolution failed",
    )

    with (
        patch(
            "multiverse.harnesses.hermes.backend.ModelCallWatchdog",
            _NoPollWatchdog,
        ),
        patch(
            "multiverse.harnesses.hermes.backend.get_provider_for_model_ref",
            side_effect=local_error,
        ),
        self.assertRaises(SetupInfrastructureError) as raised,
    ):
      runtime.execute("hello")

    self.assertIs(raised.exception, local_error)
    self.assertEqual(runtime.last_usage["model_calls"], 0)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_persists_safe_terminal_response_diagnostics(
      self, mock_hermes, mock_req
  ):
    diagnostics = {
        "terminal_source": "state_db",
        "acp_stop_reason": "end_turn",
        "acp_chunk_count": 4,
    }
    mock_hermes.return_value = (
        "Done!",
        {
            "input_tokens": 10,
            "output_tokens": 2,
            "total_tokens": 12,
            "model_calls": 1,
            "_response_diagnostics": diagnostics,
        },
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()

    message, _ = agent.step([HumanMessage(content="hello")])

    self.assertEqual(message.response_diagnostics, diagnostics)
    self.assertEqual(
        message.to_dict()["data"]["response_diagnostics"], diagnostics
    )

  @patch(
      "multiverse.harnesses.hermes.backend.get_hermes_usage",
      return_value={},
  )
  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_timeout_without_usage_is_unresolved(
      self, mock_hermes, mock_req, _mock_usage
  ):
    """Elapsed wall time alone cannot manufacture an infra disposition."""
    mock_hermes.side_effect = TransientInfrastructureError(
        error_kind="turn_deadline",
        phase="hermes",
        detail="Hermes turn exceeded 7200s",
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()
    with self.assertRaises(HarnessInternalError) as ctx:
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        ctx.exception.error_kind, "turn_deadline_usage_unavailable"
    )

  @patch("multiverse.harnesses.hermes.backend.get_hermes_usage")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_active_hermes_deadline_is_unscored_and_stashes_real_watchdog_usage(
      self, mock_hermes, mock_usage
  ):
    """After a timeout, recover usage from the watchdog state.db snapshot.
    The recorded call and token totals must reflect the completed model work
    rather than a one-call estimate."""
    import time

    real = {
        "input_tokens": 210932,
        "output_tokens": 281,
        "total_tokens": 1547855,
        "model_calls": 11,
    }
    zero = {key: 0 for key in real}
    mock_usage.side_effect = [zero] + [real] * 5

    def _slow_timeout(*_a, **_k):
      time.sleep(1.4)  # let the 1s-interval watchdog poll at least once
      raise TransientInfrastructureError(
          error_kind="turn_deadline",
          phase="hermes",
          detail="Hermes turn exceeded 7200s",
      )

    mock_hermes.side_effect = _slow_timeout
    # The model-call cap starts the usage watchdog.
    agent = self._make_agent(max_model_calls_allowed=120)
    with self.assertRaises(UnscoredExecutionError) as raised:
      agent._send_to_hermes("hi")
    self.assertEqual(raised.exception.error_kind, "turn_deadline")
    # finally surfaced the watchdog's last real reading onto _last_usage,
    # which evaluate.execute_model_call then reports on the timeout path.
    self.assertEqual(agent._last_usage.get("model_calls"), 11)
    self.assertEqual(agent._last_usage.get("total_tokens"), 1547855)
    self.assertIs(agent._last_usage.get("model_calls_complete"), False)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_non_zero_exit_raises(self, mock_hermes, mock_req):
    """`docker exec` returning non-zero → RuntimeError surfaces to evaluate.py."""
    mock_hermes.side_effect = RuntimeError(
        "Hermes exited 1: stderr='401 Unauthorized'"
    )
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()
    with self.assertRaises(RuntimeError):
      agent.step([HumanMessage(content="hello")])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_hermes_model_authored_503_prose_passes_through(
      self, mock_hermes, mock_req
  ):
    """Body-level failure prose has no terminal-outcome authority."""
    mock_hermes.return_value = (
        "Some confusing body the gate flags as 503.",
        {},
    )
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()
    response, _ = agent.step([HumanMessage(content="hello")])
    self.assertEqual(
        response.content, "Some confusing body the gate flags as 503."
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_self_improving_does_not_prepend_nudge_to_prompt(
      self, mock_hermes, mock_req
  ):
    """The SELF_IMPROVING_NUDGE is injected ONCE into SOUL.md (the system
    prompt) by build_soul_md at container setup — the single injection point —
    NOT prepended to every user turn. So even in self-improving mode the prompt
    sent to the bridge is the user turn unchanged; prepending per-turn would
    double-inject."""
    from multiverse.harnesses.hermes import SELF_IMPROVING_NUDGE

    mock_hermes.return_value = ("ok", {})
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent(hermes_self_improving=True)
    agent.step([HumanMessage(content="send an email")])
    _, kwargs = mock_hermes.call_args
    self.assertNotIn(SELF_IMPROVING_NUDGE, kwargs["prompt"])
    self.assertIn("send an email", kwargs["prompt"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch("multiverse.harnesses.hermes.backend.run_hermes_one_shot")
  def test_vanilla_prompt_is_not_nudged(self, mock_hermes, mock_req):
    """Vanilla path MUST NOT see the nudge — otherwise the apples-to-apples
    comparison vs opencode/openclaw/openhands is broken."""
    from multiverse.harnesses.hermes import SELF_IMPROVING_NUDGE

    mock_hermes.return_value = ("ok", {})
    self._mock_empty_call_log_and_trace(mock_req)
    _ack_call_log_reset(mock_req)
    agent = self._make_agent()  # hermes_self_improving defaults to False
    agent.step([HumanMessage(content="send an email")])
    _, kwargs = mock_hermes.call_args
    self.assertNotIn(SELF_IMPROVING_NUDGE, kwargs["prompt"])


if __name__ == "__main__":
  unittest.main()


class TestModelCallWatchdog(unittest.TestCase):
  """Shared mid-turn model-call enforcement."""

  def _wd(self, **kw):
    from multiverse.harnesses.common.execution import ModelCallWatchdog

    return ModelCallWatchdog(**kw)

  def test_model_call_budget_message(self):
    aborts = []
    wd = self._wd(
        label="OpenClaw",
        poll_usage=lambda: (5, 50),
        abort=lambda: aborts.append(1),
        max_model_calls=10,
        poll_interval=0.01,
    )
    with wd:
      import time

      time.sleep(0.2)
    self.assertEqual(aborts, [1])
    with self.assertRaises(RuntimeError) as ctx:
      wd.raise_if_tripped()
    self.assertEqual(
        str(ctx.exception),
        "OpenClaw model-call budget exceeded (budget: 10, used: 50)",
    )

  def test_retains_last_poll_monotonically(self):
    """last_tokens/last_calls keep the freshest poll (even without tripping),
    and a transient 0-read can't clobber a good value — so the abort stashes
    have a robust source captured during the turn."""
    seq = iter([(100, 2), (250, 5), (0, 0), (400, 9)])  # third is a hiccup
    wd = self._wd(
        label="OpenCode",
        poll_usage=lambda: next(seq, (400, 9)),
        abort=lambda: None,
        max_model_calls=10_000,
        poll_interval=0.01,
    )
    with wd:
      import time

      time.sleep(0.2)
    self.assertEqual(wd.last_tokens, 400)
    self.assertEqual(wd.last_calls, 9)

  def test_no_model_call_limit_no_thread_no_raise(self):
    wd = self._wd(label="X", poll_usage=lambda: (1e9, 1e9), abort=lambda: None)
    with wd:
      pass
    self.assertIsNone(wd._thread)
    wd.raise_if_tripped()  # no-op

  def test_poll_and_abort_failures_tolerated(self):
    def bad_poll():
      raise ConnectionError("server gone")

    wd = self._wd(
        label="X",
        poll_usage=bad_poll,
        abort=lambda: None,
        max_model_calls=10,
        poll_interval=0.01,
    )
    with wd:
      import time

      time.sleep(0.05)
    wd.raise_if_tripped()  # unavailable polls never trip the budget

  def test_primes_baseline_and_accepts_only_recent_progress(self):
    now = [100.0]
    readings = iter([(100, 4), (160, 5)])
    wd = self._wd(
        label="Hermes",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        poll_interval=1.0,
        track_progress=True,
        clock=lambda: now[0],
    )
    self.assertTrue(wd.prime())
    self.assertEqual(wd.deadline_progress_state(), "no_progress")
    now[0] = 101.0
    wd.poll_once()
    self.assertEqual(wd.progress_calls, 1)
    self.assertEqual(wd.progress_tokens, 60)
    self.assertEqual(wd.deadline_progress_state(), "recent_progress")
    with self.assertRaises(UnscoredExecutionError) as raised:
      wd.raise_for_turn_deadline(seconds=7200)
    self.assertEqual(raised.exception.error_kind, "turn_deadline")

  def test_stale_progress_with_prior_activity_is_scored_turn_deadline(self):
    """A deadline landing mid-call (counters only move on call completion)
    must not flip an active 2-hour task to unresolved."""
    now = [10.0]
    readings = iter([(0, 0), (10, 1)])
    wd = self._wd(
        label="OpenCode",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        poll_interval=1.0,
        track_progress=True,
        clock=lambda: now[0],
    )
    wd.prime()
    now[0] = 11.0
    wd.poll_once()
    now[0] = 15.0
    self.assertEqual(wd.deadline_progress_state(), "stale_progress")
    with self.assertRaises(UnscoredExecutionError) as raised:
      wd.raise_for_turn_deadline(seconds=7200)
    self.assertEqual(raised.exception.error_kind, "turn_deadline")
    self.assertIn("mid-call", str(raised.exception))

  def test_counter_restart_folds_into_offsets_and_keeps_recency(self):
    """A hermes session rollover restarts state.db counters mid-turn; the
    watchdog folds the pre-restart totals into offsets instead of declaring
    recency unknowable for the rest of the turn."""
    now = [100.0]
    readings = iter([(100, 4), (160, 5), (30, 1)])
    wd = self._wd(
        label="Hermes",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        poll_interval=1.0,
        track_progress=True,
        clock=lambda: now[0],
    )
    wd.prime()
    now[0] = 101.0
    wd.poll_once()
    now[0] = 102.0
    reading = wd.poll_once()
    self.assertEqual(reading, (190, 6))  # 160+30, 5+1: monotonic effective
    self.assertEqual(wd.deadline_progress_state(), "recent_progress")
    with self.assertRaises(UnscoredExecutionError) as raised:
      wd.raise_for_turn_deadline(seconds=7200)
    self.assertEqual(raised.exception.error_kind, "turn_deadline")

  def test_zero_hiccup_read_is_ignored_not_a_counter_restart(self):
    now = [100.0]
    readings = iter([(100, 4), (0, 0), (160, 5)])
    wd = self._wd(
        label="Hermes",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        poll_interval=1.0,
        track_progress=True,
        clock=lambda: now[0],
    )
    wd.prime()
    now[0] = 101.0
    self.assertIsNone(wd.poll_once())  # zero-shaped fallback carries no info
    now[0] = 102.0
    self.assertEqual(wd.poll_once(), (160, 5))  # no offset inflation
    self.assertEqual(wd.progress_tokens, 60)

  def test_progress_after_polling_gap_has_no_recency_authority(self):
    now = [10.0]
    readings = iter([(0, 0), (100, 1)])
    wd = self._wd(
        label="Hermes",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        poll_interval=1.0,
        track_progress=True,
        clock=lambda: now[0],
    )
    wd.prime()
    now[0] = 20.0
    wd.poll_once()
    self.assertEqual(
        wd.deadline_progress_state(), "progress_timing_unavailable"
    )
    with self.assertRaises(HarnessInternalError) as raised:
      wd.raise_for_turn_deadline(seconds=7200)
    self.assertEqual(
        raised.exception.error_kind,
        "turn_deadline_progress_timing_unavailable",
    )

  def test_unreadable_baseline_is_unresolved_not_fake_zero(self):
    wd = self._wd(
        label="OpenHands",
        poll_usage=lambda: (_ for _ in ()).throw(ConnectionError("gone")),
        abort=lambda: None,
        track_progress=True,
    )
    self.assertFalse(wd.prime())
    self.assertEqual(wd.deadline_progress_state(), "usage_unavailable")
    with self.assertRaises(HarnessInternalError) as raised:
      wd.raise_for_turn_deadline(seconds=7200)
    self.assertEqual(
        raised.exception.error_kind, "turn_deadline_usage_unavailable"
    )

  def test_post_stop_poll_cannot_retroactively_create_progress(self):
    readings = iter([(0, 0), (100, 1)])
    wd = self._wd(
        label="OpenClaw",
        poll_usage=lambda: next(readings),
        abort=lambda: None,
        track_progress=True,
    )
    wd.prime()
    wd.stop()
    self.assertIsNone(wd.poll_once())
    self.assertEqual(wd.deadline_progress_state(), "no_progress")


def _wd(last_tokens, last_calls):
  """Minimal watchdog stub exposing the retained-poll attributes the
  abort stashes read."""
  from types import SimpleNamespace

  return SimpleNamespace(last_tokens=last_tokens, last_calls=last_calls)


class TestOpenclawUsageStashOnAbort(unittest.TestCase):
  """Aborted OpenClaw turns report their real number of model calls.

  The success path that builds _last_usage does not run on an abort, so the
  abort paths stash transcript-derived counts. Without the stash a killed
  turn with 36 real generations would record the default of 1. The Hermes
  path stashes its counts the same way."""

  def _agent(self):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "openclaw",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "",
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  def test_stash_records_transcript_count_and_tokens(self):
    agent = self._agent()
    runtime = agent._openclaw_runtime
    runtime.assistant_base = 2
    with unittest.mock.patch.object(
        runtime, "count_assistant_messages", return_value=38
    ):
      resp = MagicMock(ok=True)
      resp.json.return_value = {
          "total": 123456,
          "compactionModelCalls": 3,
      }
      runtime.stash_usage_on_abort(
          {"Content-Type": "application/json"},
          _wd(0, 0),
          request_get=MagicMock(return_value=resp),
      )
    self.assertEqual(runtime.last_usage["model_calls"], 39)
    self.assertEqual(runtime.last_usage["total_tokens"], 123456)
    self.assertIs(runtime.last_usage["model_calls_complete"], False)

  def test_stash_subtracts_prior_compaction_cursor(self):
    runtime = self._agent()._openclaw_runtime
    runtime.assistant_base = 10
    runtime.compaction_calls_base = 2
    with unittest.mock.patch.object(
        runtime, "count_assistant_messages", return_value=12
    ):
      response = MagicMock(ok=True)
      response.json.return_value = {
          "total": 500,
          "compactionModelCalls": 5,
      }
      runtime.stash_usage_on_abort(
          {}, _wd(0, 0), request_get=MagicMock(return_value=response)
      )

    self.assertEqual(runtime.last_usage["model_calls"], 5)
    self.assertIs(runtime.last_usage["model_calls_complete"], False)

  def test_stash_tolerates_unreadable_usage_endpoint(self):
    agent = self._agent()
    runtime = agent._openclaw_runtime
    runtime.assistant_base = 0
    with unittest.mock.patch.object(
        runtime, "count_assistant_messages", return_value=5
    ):
      runtime.stash_usage_on_abort(
          {},
          _wd(0, 0),
          request_get=MagicMock(side_effect=ConnectionError("gateway gone")),
      )
    self.assertEqual(runtime.last_usage["model_calls"], 5)
    self.assertIs(runtime.last_usage["model_calls_complete"], False)

  def test_stash_falls_back_to_watchdog_when_fresh_read_empty(self):
    """When the abort tore the session down so the fresh read is empty
    (transcript missing + /budget/usage dead), the stash uses the
    watchdog's retained last in-turn poll (cumulative; base-adjusted)."""
    agent = self._agent()
    runtime = agent._openclaw_runtime
    runtime.assistant_base = 4
    with unittest.mock.patch.object(
        runtime, "count_assistant_messages", return_value=0
    ):
      runtime.stash_usage_on_abort(
          {},
          _wd(900000, 40),
          request_get=MagicMock(side_effect=ConnectionError("gateway gone")),
      )
    self.assertEqual(runtime.last_usage["total_tokens"], 900000)
    self.assertEqual(runtime.last_usage["model_calls"], 36)  # 40 - base 4
    self.assertIs(runtime.last_usage["model_calls_complete"], False)

  def test_unsecured_stale_native_cursor_keeps_fallback_incomplete(self):
    runtime = self._agent()._openclaw_runtime
    runtime.assistant_base = 5
    runtime.reported_calls = 9
    runtime.last_usage.update({
        "model_calls": 4,
        "model_calls_complete": False,
    })

    with (
        unittest.mock.patch.object(
            runtime, "transcript_path", return_value="/tmp/transcript.jsonl"
        ),
        patch(
            "multiverse.harnesses.openclaw.runtime."
            "read_unsecured_openclaw_native_turns",
            return_value=([], 5),
        ),
    ):
      self.assertEqual(
          runtime.read_native_turns(
              tool_calls=[], tool_results=[], tool_call_evidence=[]
          ),
          [],
      )

    self.assertEqual(runtime.last_usage["model_calls"], 4)
    self.assertIs(runtime.last_usage["model_calls_complete"], False)
    self.assertEqual(runtime.reported_calls, 9)


class TestOpenHandsUsageProvenance(unittest.TestCase):

  def _runtime(self):
    from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime

    return OpenHandsTurnRuntime(turn_deadline=900, max_model_calls=None)

  @patch(
      "multiverse.harnesses.openhands.backend.read_openhands_native_turns",
      return_value=[],
  )
  def test_native_event_ids_are_diagnostic_only(self, _read):
    runtime = self._runtime()
    runtime.last_usage.update({
        "model_calls": 3,
        "model_calls_complete": True,
    })
    runtime.last_events = [
        MagicMock(llm_response_id="response-1"),
        MagicMock(llm_response_id="response-1"),
        MagicMock(llm_response_id="response-2"),
        MagicMock(llm_response_id=""),
        MagicMock(llm_response_id=None),
    ]

    runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    # Duplicate/blank response IDs cannot replace the entry counter.
    self.assertEqual(runtime.last_usage["model_calls"], 3)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)
    self.assertEqual(
        runtime.last_response_diagnostics[
            "native_event_model_calls_lower_bound"
        ],
        2,
    )

  @patch(
      "multiverse.harnesses.openhands.backend.read_openhands_native_turns",
      return_value=[],
  )
  def test_empty_event_window_does_not_overwrite_entry_count(self, _read):
    runtime = self._runtime()
    runtime.last_usage.update({
        "model_calls": 2,
        "model_calls_complete": True,
    })
    runtime.last_events = []

    runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    self.assertEqual(runtime.last_usage["model_calls"], 2)
    self.assertIs(runtime.last_usage["model_calls_complete"], True)
    self.assertEqual(
        runtime.last_response_diagnostics[
            "native_event_model_calls_lower_bound"
        ],
        0,
    )

  @patch(
      "multiverse.harnesses.openhands.backend.read_openhands_native_turns",
      return_value=[],
  )
  def test_native_event_lower_bound_cannot_exceed_certified_entry_count(
      self, _read
  ):
    runtime = self._runtime()
    runtime.last_usage.update({
        "model_calls": 2,
        "model_calls_complete": True,
    })
    runtime.last_events = [
        MagicMock(llm_response_id="response-1"),
        MagicMock(llm_response_id="response-2"),
        MagicMock(llm_response_id="response-3"),
    ]

    runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    self.assertEqual(runtime.last_usage["model_calls"], 3)
    self.assertIs(runtime.last_usage["model_calls_complete"], False)

  def test_entry_counter_supports_mt_turn_baselines(self):
    runtime = self._runtime()
    first_base = runtime._model_call_count()
    runtime._record_model_call_start()
    runtime._record_model_call_start()
    first_turn = runtime._model_call_count() - first_base

    second_base = runtime._model_call_count()
    runtime._record_model_call_start()
    second_turn = runtime._model_call_count() - second_base

    self.assertEqual(first_turn, 2)
    self.assertEqual(second_turn, 1)
    self.assertEqual(runtime._model_call_count(), 3)


class TestOpencodeUsageStashOnAbort(unittest.TestCase):
  """Budget-killed / timed-out OpenCode turns report their real model calls.

  The precise usage stash on the success path does not run on an abort, so
  the abort paths pre-stash the session-derived count. Without it such a turn
  would report the default model_calls=1 (or 0) against its real
  generations."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_timeout_path_stashes_session_counts(self, mock_req):
    import requests as real_requests

    mock_req.Timeout = real_requests.Timeout
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])

    session_resp = MagicMock(
        status_code=200,
        json=MagicMock(return_value={"id": "sess-1"}),
        raise_for_status=MagicMock(),
    )
    # message POST times out; the recovery GETs (stash poll + trajectory)
    # return a transcript with 3 assistant generations.
    messages = [{
        "info": {"role": "assistant", "tokens": {"total": 111}},
        "parts": [{"type": "step-start"}],
    }] * 3
    get_resp = MagicMock(ok=True, status_code=200)
    get_resp.json.return_value = messages
    mock_req.post.side_effect = [session_resp, real_requests.Timeout()]
    mock_req.get.return_value = get_resp
    _ack_call_log_reset(mock_req)

    with self.assertRaises(RuntimeError):
      agent.step([HumanMessage(content="hello")])
    self.assertEqual(agent._last_usage.get("model_calls"), 3)
    self.assertEqual(agent._last_usage.get("total_tokens"), 333)


class TestHarnessToolResultCannotSelfSkip(unittest.TestCase):
  """Call-log error prose is model-influenceable and never skip authority."""

  def _make_agent(self):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "gemini_3_1_pro_high",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
        "harness_token": "",
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_echoed_service_unavailable_error_does_not_raise(self, mock_requests):
    agent = self._make_agent()
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "id": "sess-1",
                "info": _opencode_assistant_info(),
                "parts": [{"type": "text", "text": "Done"}],
            }
        ),
        raise_for_status=MagicMock(),
    )
    trusted_call = _trusted_call(
        "c1",
        "status_update",
        {"target_state": "service unavailable"},
        None,
        status="error",
        error="target_state must not be 'service unavailable'",
    )
    _stub_trusted_call_log(mock_requests, trusted_call)
    _ack_call_log_reset(mock_requests)

    with _valid_native_trace(agent, trusted_call):
      response, _ = agent.step([HumanMessage(content="Update the status")])
    self.assertEqual(response.content, "Done")
    self.assertFalse(hasattr(agent, "_find_transient_infra_in_call_log"))


if __name__ == "__main__":
  unittest.main()


class TestTraceVisibilityTyping(unittest.TestCase):
  """User-facing harness narration reaches verifier logs as plain content.
  Model reasoning remains a thinking block, which the verifiers' trace
  leaves out."""

  def _agent(self):
    return EndUserHarnessAgent.__new__(EndUserHarnessAgent)

  def test_narration_only_becomes_plain_content(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "",
            "narration": "Searching your inbox now.",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    self.assertEqual(ch[0].content, "Searching your inbox now.")

  def test_narration_and_reasoning_split_into_text_and_thinking_blocks(self):
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "private chain of thought",
            "narration": "I'll check both calendars.",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    self.assertEqual(
        ch[0].content,
        [
            {"type": "text", "text": "I'll check both calendars."},
            {"type": "thinking", "thinking": "private chain of thought"},
        ],
    )

  def test_reasoning_only_stays_hidden_thinking_block(self):
    """OpenHands/OpenCode turn text is reasoning-derived and must NOT be
    promoted to visible content (exposing CoT would over-credit them)."""
    ch = []
    self._agent()._append_turns_to_history(
        ch,
        [{
            "text": "thought summary",
            "calls": [{"name": "f", "args": {}, "id": "c1", "result": "r"}],
        }],
    )
    self.assertEqual(
        ch[0].content, [{"type": "thinking", "thinking": "thought summary"}]
    )

  def test_openclaw_split_blocks_by_provenance(self):
    narration, reasoning = split_openclaw_blocks([
        {"type": "thinking", "thinking": "let me plan"},
        {"type": "text", "text": "Checking your files now."},
        {"type": "toolCall", "id": "t1", "name": "exec", "arguments": {}},
        {"type": "text", "text": " One moment."},
    ])
    self.assertEqual(narration, "Checking your files now. One moment.")
    self.assertEqual(reasoning, "let me plan")

  def test_openclaw_turn_carries_narration_and_reasoning_separately(self):
    tmp = tempfile.mkdtemp()
    sdir = os.path.join(tmp, "agents", "main", "sessions")
    os.makedirs(sdir)
    records = [
        {"type": "session", "id": "s1"},
        {
            "type": "message",
            "id": "m2",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "reason here"},
                    {"type": "text", "text": "Fetching the doc."},
                    {
                        "type": "toolCall",
                        "id": "tc1",
                        "name": "exec",
                        "arguments": {
                            "command": (
                                "curl -s -X POST"
                                " http://localhost:7100/gridwell_drive/get_file"
                                ' -d \'{"id": "x"}\''
                            )
                        },
                    },
                ],
            },
        },
    ]
    with open(os.path.join(sdir, "sess.jsonl"), "w") as f:
      for rec in records:
        f.write(json.dumps(rec) + "\n")
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _openclaw_runtime(config_dir=tmp)
    agent._execution_context = HarnessToolExecutionContext()
    turns = agent._get_native_turns()
    self.assertEqual(turns[0]["narration"], "Fetching the doc.")
    self.assertEqual(turns[0]["text"], "reason here")

  def test_hermes_turn_log_text_becomes_narration(self):
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "hermes"
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    agent._hermes_runtime = HermesTurnRuntime(
        url="http://localhost:7102",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
        self_improving=False,
    )
    agent._hermes_runtime.turn_base = None
    agent._execution_context = HarnessToolExecutionContext()
    agent._execution_context.add_call("a", {}, "id_a")
    agent._execution_context.add_result("a", "RES_A", "id_a")
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "trace_version": 1,
        "status": "ok",
        "session_id": "session-1",
        "latest_turn_id": 0,
        "assistant_turn_count": 1,
        "turns": [{
            "turn_id": 0,
            "kind": "multiverse",
            "name": "a",
            "args": {},
            "text": "On it — searching.",
            "native_call_id": "native-a",
            "native_result_present": True,
            "native_result": "RES_A",
        }],
    }
    with patch(
        "multiverse.agents.end_user_harness_agent.requests.get",
        return_value=resp,
    ):
      turns = agent._get_native_turns()
    self.assertEqual(turns[0]["narration"], "On it — searching.")
    # hermes state.db `content` is user-facing; reasoning_content is never
    # queried, so the hidden-thinking slot stays empty.
    self.assertEqual(turns[0]["text"], "")

  def test_old_unversioned_bridge_trace_is_typed_non_scored_infra(self):
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "hermes"
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    agent._hermes_runtime = HermesTurnRuntime(
        url="http://localhost:7102",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
        self_improving=False,
    )
    agent._hermes_runtime.turn_base = None
    agent._execution_context = HarnessToolExecutionContext()
    agent._execution_context.add_call("a", {}, "id_a")
    agent._execution_context.add_result("a", "RES_A", "id_a")
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {
        "turns": [{"turn_id": 0, "name": "a", "args": {}}]
    }
    with patch(
        "multiverse.agents.end_user_harness_agent.requests.get",
        return_value=resp,
    ):
      with self.assertRaisesRegex(
          HarnessSecurityError, "native_trace_envelope_malformed"
      ):
        agent._get_native_turns()


class TestOpencodeOpenhandsProvenanceSplit(unittest.TestCase):
  """OpenCode text parts and OpenHands msg.content are visible narration.
  Reasoning parts and reasoning_content remain hidden from the verifier."""

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_opencode_text_and_reasoning_parts_split(self, mock_requests):
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = [{
        "info": {"role": "assistant"},
        "parts": [
            {"type": "step-start"},
            {"type": "reasoning", "text": "let me think"},
            {"type": "text", "text": "Checking your calendar now."},
            {
                "type": "tool",
                "tool": "multiverse_cal_list",
                "callID": "c1",
                "state": {"status": "completed", "input": {}, "output": "OK"},
            },
        ],
    }]
    mock_requests.get.return_value = resp
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "opencode"
    from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime

    agent._opencode_runtime = OpenCodeTurnRuntime(
        url="http://localhost:7104",
        model_ref="gemini_3_1_pro_high",
        turn_deadline=900,
        max_model_calls=None,
    )
    agent._opencode_runtime.session_id = "s1"
    agent._execution_context = HarnessToolExecutionContext()
    turns = agent._get_native_turns()
    self.assertEqual(turns[0]["narration"], "Checking your calendar now.")
    self.assertEqual(turns[0]["text"], "let me think")

  def test_openhands_reasoning_is_not_surfaced_as_narration(self):
    """Empty content + present reasoning_content must yield narration=''
    (silent turn stays silent) with the reasoning hidden. Reasoning is never
    surfaced in the text slot as a fallback."""

    class _Msg:
      role = "assistant"
      content = []
      reasoning_content = "chain of thought"

    narration = openhands_content_text(_Msg.content)
    self.assertEqual(narration, "")


class TestVerifierTransportNeverScores(unittest.TestCase):
  """Failure to obtain an assertion verdict or state is infrastructure failure.
  Only a completed, well-formed verdict may become a Boolean task outcome."""

  def _agent(self):
    config = {
        "agent_type": "end_user_harness_agent",
        "model": "test",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    return _end_user_harness_agent(config, tools=["gridwell_mail"])

  # --- the two outcomes that MAY score ---

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_completed_pass_still_scores(self, mock_requests):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": True,
                "message": "ok",
                "failing_line": None,
            }
        ),
    )
    self.assertEqual(
        self._agent().run_final_assertions(["assert True"]),
        (True, "ok", None),
    )
    self.assertEqual(mock_requests.post.call_args.kwargs["timeout"], 300)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_completed_failure_still_scores_false(self, mock_requests):
    """A REAL assertion failure must remain a scored False — the infra
    handling must not convert genuine model failures into skips."""
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": False,
                "message": "AssertionError: expected 3 got 2",
                "failing_line": 7,
            }
        ),
    )
    success, message, line = self._agent().run_final_assertions(["assert x"])
    self.assertFalse(success)
    self.assertIn("AssertionError", message)
    self.assertEqual(line, 7)
    self.assertEqual(mock_requests.post.call_count, 1)

  # --- everything below must NOT score ---

  @staticmethod
  def _fake_clock(mock_requests):
    """Advance a fake clock by each request's read window."""
    now = [0.0]

    def clock():
      return now[0]

    def post(*_args, **kwargs):
      now[0] += kwargs["timeout"]
      raise ReadTimeout("Read timed out.")

    mock_requests.post.side_effect = post
    return clock

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_read_timeout_repolls_until_shared_budget_then_infra(
      self, mock_requests, mock_sleep
  ):
    """A still-running verifier is re-polled, never scored, for one budget."""
    clock = self._fake_clock(mock_requests)
    with patch("multiverse.agents.end_user_harness_agent.real_clock", clock):
      with self.assertRaises(TransientInfrastructureError) as ctx:
        self._agent().run_final_assertions(["assert True"])
    self.assertEqual(
        ctx.exception.disposition_record(),
        {
            "disposition": "transient_infra",
            "error_kind": "assertion_budget_exceeded",
            "phase": "assertion",
        },
    )
    timeouts = [c.kwargs["timeout"] for c in mock_requests.post.call_args_list]
    self.assertEqual(sum(timeouts), FINAL_ASSERTION_BUDGET_SECONDS)
    self.assertTrue(all(0 < t <= 300 for t in timeouts))
    execution_ids = {
        c.kwargs["json"]["assertion_execution_id"]
        for c in mock_requests.post.call_args_list
    }
    self.assertEqual(len(execution_ids), 1)
    mock_sleep.assert_not_called()

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_verdict_after_1034s_scores(self, mock_requests, _mock_sleep):
    """A slow assertion run is scored: its cached verdict arrives on a later
    poll, here after about 1034 seconds."""
    clock = self._fake_clock(mock_requests)
    posts = mock_requests.post.side_effect
    verdict = MagicMock(
        status_code=200,
        json=MagicMock(
            return_value={
                "success": True,
                "message": "ok",
                "failing_line": None,
            }
        ),
    )

    def post(*args, **kwargs):
      if clock() >= 1034:
        return verdict
      return posts(*args, **kwargs)

    mock_requests.post.side_effect = post
    with patch("multiverse.agents.end_user_harness_agent.real_clock", clock):
      self.assertEqual(
          self._agent().run_final_assertions(["assert True"]),
          (True, "ok", None),
      )
    self.assertEqual(mock_requests.post.call_count, 5)

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_connection_failures_stay_attempt_bounded(
      self, mock_requests, mock_sleep
  ):
    """A dead control server is not polled for the whole budget."""
    mock_requests.post.side_effect = RequestsConnectionError("refused")
    with self.assertRaises(TransientInfrastructureError) as ctx:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(ctx.exception.error_kind, "assertion_control_transport")
    self.assertEqual(mock_requests.post.call_count, 3)
    self.assertEqual([c.args[0] for c in mock_sleep.call_args_list], [5, 10])

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_non_2xx_raises(self, mock_requests, _mock_sleep):
    resp = MagicMock(status_code=503)
    resp.raise_for_status.side_effect = HTTPError("503 Server Error")
    mock_requests.post.return_value = resp
    with self.assertRaises(TransientInfrastructureError):
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(mock_requests.post.call_count, 3)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_control_auth_rejection_is_setup_not_transient(self, mock_requests):
    mock_requests.post.return_value = MagicMock(status_code=401)

    with self.assertRaises(SetupInfrastructureError) as raised:
      self._agent().run_final_assertions(["assert True"])

    self.assertEqual(raised.exception.error_kind, "control_authentication")
    self.assertEqual(raised.exception.http_status, 401)
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_unknown_control_4xx_is_unresolved(self, mock_requests):
    mock_requests.post.return_value = MagicMock(status_code=404)

    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert True"])

    self.assertEqual(
        raised.exception.error_kind, "assertion_control_http_status"
    )
    self.assertEqual(raised.exception.http_status, 404)
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_unparseable_body_raises(self, mock_requests, _mock_sleep):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(side_effect=ValueError("Expecting value: line 1")),
    )
    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(
        raised.exception.error_kind, "assertion_control_json_invalid"
    )
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_missing_success_key_raises(self, mock_requests, _mock_sleep):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value={"message": "no verdict here"}),
    )
    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(
        raised.exception.error_kind, "assertion_control_success_invalid"
    )
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_string_false_is_not_coerced_to_pass(
      self, mock_requests, _mock_sleep
  ):
    """bool("false") is True — coercion would invent a pass from a malformed
    payload, so a non-boolean success must raise instead."""
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value={"success": "false", "message": ""}),
    )
    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(
        raised.exception.error_kind, "assertion_control_success_invalid"
    )
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.watchdog.heartbeat")
  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_transport_retry_reuses_execution_id_then_succeeds(
      self, mock_requests, mock_sleep, mock_heartbeat
  ):
    response = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": True,
                "message": "ok",
                "failing_line": None,
            }
        ),
    )
    mock_requests.post.side_effect = [
        RequestsConnectionError("transient"),
        response,
    ]

    self.assertEqual(
        self._agent().run_final_assertions(["assert True"]),
        (True, "ok", None),
    )
    self.assertEqual(mock_requests.post.call_count, 2)
    payloads = [
        call.kwargs["json"] for call in mock_requests.post.call_args_list
    ]
    self.assertEqual(
        payloads[0]["assertion_execution_id"],
        payloads[1]["assertion_execution_id"],
    )
    self.assertEqual(payloads[0]["code_blocks"], ["assert True"])
    mock_sleep.assert_called_once_with(5)
    mock_heartbeat.assert_called_once_with()

  @patch("multiverse.agents.end_user_harness_agent.time.sleep")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_corrupt_payload_is_unresolved_without_retry(
      self, mock_requests, mock_sleep
  ):
    corrupt = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(return_value=["truncated"]),
    )
    completed = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": False,
                "message": "expected record missing",
                "failing_line": 9,
            }
        ),
    )
    mock_requests.post.side_effect = [corrupt, completed]

    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert record"])
    self.assertEqual(
        raised.exception.error_kind, "assertion_control_shape_invalid"
    )
    self.assertEqual(mock_requests.post.call_count, 1)
    mock_sleep.assert_not_called()

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_inband_assertion_infra_does_not_retry(self, mock_requests):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": None,
                "error_kind": "infra",
                "message": "embedding backend timed out",
                "failing_line": 4,
            }
        ),
    )
    with self.assertRaises(UnscoredExecutionError) as ctx:
      self._agent().run_final_assertions(["assert record"])
    self.assertEqual(
        ctx.exception.error_kind, "assertion_infra_evidence_invalid"
    )
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_structured_assertion_setup_infra_preserves_disposition(
      self, mock_requests
  ):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": None,
                "error_kind": "infra",
                "message": "final assertion hit infrastructure",
                "failing_line": 4,
                "failure_disposition": {
                    "disposition": "setup_infra",
                    "error_kind": "authentication",
                    "provider": "google",
                    "http_status": 400,
                    "phase": "assertion",
                    "failure_scope": "final.embedding",
                    "failure_subtype": "clienterror",
                    "provider_reason": "api_key_invalid",
                },
            }
        ),
    )

    with self.assertRaises(EvaluationDispositionError) as raised:
      self._agent().run_final_assertions(["assert record"])

    self.assertEqual(raised.exception.disposition, "setup_infra")
    self.assertEqual(raised.exception.error_kind, "authentication")
    self.assertEqual(raised.exception.provider, "google")
    self.assertEqual(raised.exception.http_status, 400)
    self.assertEqual(raised.exception.phase, "assertion")
    self.assertEqual(raised.exception.failure_scope, "final.embedding")
    self.assertEqual(raised.exception.failure_subtype, "clienterror")
    self.assertEqual(raised.exception.provider_reason, "api_key_invalid")
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_structured_assertion_unresolved_failure_does_not_score(
      self, mock_requests
  ):
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": None,
                "error_kind": "unresolved",
                "message": "unclassified provider failure",
                "failing_line": 4,
                "unresolved_failure": {
                    "error_kind": "assertion_provider_unclassified",
                    "phase": "assertion",
                },
            }
        ),
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().run_final_assertions(["assert record"])

    self.assertEqual(
        raised.exception.error_kind, "assertion_provider_unclassified"
    )
    self.assertEqual(raised.exception.phase, "assertion")
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_execution_binding_conflict_does_not_retry(self, mock_requests):
    mock_requests.post.return_value = MagicMock(status_code=409)
    with self.assertRaises(HarnessSecurityError) as ctx:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(ctx.exception.error_kind, "assertion_binding_conflict")
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.uuid.uuid4")
  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_mismatched_execution_id_does_not_retry(
      self, mock_requests, mock_uuid4
  ):
    mock_uuid4.return_value.hex = "a" * 32
    mock_requests.post.return_value = MagicMock(
        status_code=200,
        raise_for_status=MagicMock(),
        json=MagicMock(
            return_value={
                "success": True,
                "message": "ok",
                "failing_line": None,
                "assertion_execution_id": "b" * 32,
            }
        ),
    )
    with self.assertRaises(HarnessSecurityError) as ctx:
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(
        ctx.exception.error_kind, "assertion_execution_id_mismatch"
    )
    self.assertEqual(mock_requests.post.call_count, 1)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_watchdog_timeout_is_not_swallowed_by_retry(self, mock_requests):
    mock_requests.post.side_effect = WatchdogTimeout("watchdog fired")
    with self.assertRaises(WatchdogTimeout):
      self._agent().run_final_assertions(["assert True"])
    self.assertEqual(mock_requests.post.call_count, 1)

  # --- DB state capture must be all-or-nothing ---

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch(
      "multiverse.agents.end_user_harness_agent.time.sleep", return_value=None
  )
  def test_repeated_partial_db_snapshot_remains_transient_within_one_pass(
      self, _sleep, mock_requests
  ):
    """One unavailable module must invalidate the snapshot, not silently
    shrink it (a missing module reads as 'unchanged' in the diff). An
    identical bounded retry failure still gets one separate-pass retry; the
    host scheduler owns cross-pass stabilization."""
    ok = MagicMock(status_code=200, json=MagicMock(return_value={"a": 1}))
    bad = MagicMock(status_code=500)
    mock_requests.get.side_effect = [ok, bad, bad]
    with self.assertRaises(TransientInfrastructureError) as ctx:
      self._agent().get_final_db_state(
          ["gridwell_mail", "contacts"], snapshot_stage="final"
      )
    self.assertEqual(ctx.exception.phase, "state_fetch")
    self.assertEqual(
        ctx.exception.disposition_record()["disposition"], "transient_infra"
    )
    self.assertEqual(ctx.exception.error_kind, "state_fetch_transport")
    self.assertEqual(ctx.exception.failure_scope, "final.contacts")
    self.assertEqual(ctx.exception.failure_subtype, "http_response")
    self.assertIn("contacts", str(ctx.exception))

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch(
      "multiverse.agents.end_user_harness_agent.time.sleep", return_value=None
  )
  def test_repeated_snapshot_exception_preserves_transport_subtype(
      self, _sleep, mock_requests
  ):
    mock_requests.get.side_effect = [
        ReadTimeout("first slow snapshot"),
        ReadTimeout("second slow snapshot"),
    ]

    with self.assertRaises(TransientInfrastructureError) as raised:
      self._agent().get_final_db_state(["contacts"], snapshot_stage="initial")

    self.assertEqual(raised.exception.failure_scope, "initial.contacts")
    self.assertEqual(raised.exception.failure_subtype, "readtimeout")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  @patch(
      "multiverse.agents.end_user_harness_agent.time.sleep", return_value=None
  )
  def test_db_snapshot_retries_one_transient_transport_failure(
      self, _sleep, mock_requests
  ):
    recovered = MagicMock(
        status_code=200,
        content=b"{}",
        json=MagicMock(return_value={"a": 1}),
    )
    mock_requests.get.side_effect = [ReadTimeout("slow snapshot"), recovered]

    state = self._agent().get_final_db_state(["gridwell_mail"])

    self.assertEqual(state, {"gridwell_mail": {"a": 1}})
    self.assertEqual(mock_requests.get.call_count, 2)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_complete_db_snapshot_returns_all_modules(self, mock_requests):
    mock_requests.get.return_value = MagicMock(
        status_code=200, json=MagicMock(return_value={"a": 1})
    )
    state = self._agent().get_final_db_state(["gridwell_mail", "contacts"])
    self.assertEqual(sorted(state), ["contacts", "gridwell_mail"])

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_db_snapshot_control_auth_is_setup(self, mock_requests):
    mock_requests.get.return_value = MagicMock(status_code=403)

    with self.assertRaises(SetupInfrastructureError) as raised:
      self._agent().get_final_db_state(["gridwell_mail"])

    self.assertEqual(raised.exception.error_kind, "control_authentication")
    self.assertEqual(raised.exception.http_status, 403)

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_db_snapshot_invalid_shape_is_unresolved(self, mock_requests):
    mock_requests.get.return_value = MagicMock(
        status_code=200, json=MagicMock(return_value=None)
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      self._agent().get_final_db_state(["gridwell_mail"])

    self.assertEqual(raised.exception.error_kind, "state_fetch_shape_invalid")


class TestDbSnapshotTimeout(unittest.TestCase):
  """The DB-snapshot fetch must outlast serialisation of the largest module.

  A 46 MB gridwell_drive module cannot be fetched within a 10 s read timeout
  in any harness mode, although it scores fine in-process. The value is
  configurable and bounded (config.py).
  """

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_snapshot_fetch_uses_the_configured_timeout(self, mock_requests):
    from multiverse.config import DB_STATE_TIMEOUT_SECONDS

    config = {
        "agent_type": "end_user_harness_agent",
        "model": "test",
        "harness_type": "opencode",
        "harness_url": "http://localhost:4096",
        "harness_control_url": "http://localhost:7018",
    }
    agent = _end_user_harness_agent(config, tools=["gridwell_mail"])
    mock_requests.get.return_value = MagicMock(
        status_code=200,
        content=b"{}",
        json=MagicMock(return_value={"users": {}}),
    )

    agent.get_final_db_state(["gridwell_mail"])

    timeouts = {
        c.kwargs.get("timeout") for c in mock_requests.get.call_args_list
    }
    self.assertEqual(timeouts, {DB_STATE_TIMEOUT_SECONDS})
    self.assertGreaterEqual(DB_STATE_TIMEOUT_SECONDS, 60)


class TestHermesTurnLogFetchFallback(unittest.TestCase):
  """A bridge /turn_log fetch failure after a COMPLETED hermes turn scores
  from the trusted flat call log (a bridge hiccup must not cost a rerun of a
  30-45 min rollout); an incomplete trusted log fails closed."""

  def _agent(self):
    return _end_user_harness_agent(
        {
            "agent_type": "end_user_harness_agent",
            "model": "gemini_3_1_pro_high",
            "harness_type": "hermes",
            "harness_url": "http://localhost:7102",
            "harness_control_url": "http://localhost:7018",
        },
        tools=["gridwell_mail"],
    )

  @staticmethod
  def _mock_control_plane(mock_requests):
    # The hermes step clears the trusted call log first (DELETE -> 200 with an
    # exact {"status": "cleared"} ack); everything else in the fixture is
    # patched at the method level.
    mock_requests.delete.return_value = MagicMock(
        status_code=200, json=MagicMock(return_value={"status": "cleared"})
    )

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_fetch_failure_after_completed_turn_scores_from_trusted_log(
      self, mock_requests
  ):
    self._mock_control_plane(mock_requests)
    agent = self._agent()

    def retrieve_trusted_calls():
      agent._execution_context.add_call(
          "gridwell_mail_search", {"q": "a"}, "multiverse-a"
      )
      agent._execution_context.add_result(
          "gridwell_mail_search", "mail", "multiverse-a"
      )

    history = [HumanMessage(content="Find it")]
    with (
        patch.object(agent, "_send_to_hermes", return_value="Done"),
        patch.object(
            agent, "_retrieve_tool_calls", side_effect=retrieve_trusted_calls
        ),
        patch.object(
            agent,
            "_get_native_turns",
            side_effect=NativeTraceInfraError("native_trace_unavailable"),
        ),
    ):
      model_response, _ = agent.step(history)

    self.assertEqual(
        [call["id"] for call in agent._execution_context.tool_calls],
        ["multiverse-a"],
    )
    self.assertEqual(
        agent._native_trace_fallback,
        {
            "native_trace_fetch": "unavailable",
            "parallel_grouping": "unavailable",
        },
    )
    diagnostics = next(
        (
            getattr(message, "response_diagnostics", None)
            for message in [model_response, *history]
            if isinstance(getattr(message, "response_diagnostics", None), dict)
        ),
        None,
    )
    self.assertIsNotNone(diagnostics)
    self.assertEqual(diagnostics["native_trace_fetch"], "unavailable")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_fetch_failure_after_text_only_turn_scores_with_empty_log(
      self, mock_requests
  ):
    """A completed hermes turn that made no tool calls has an empty, complete
    trusted log; a /turn_log fetch failure must not void it."""
    self._mock_control_plane(mock_requests)
    agent = self._agent()

    with (
        patch.object(agent, "_send_to_hermes", return_value="Just an answer"),
        patch.object(agent, "_retrieve_tool_calls", return_value=None),
        patch.object(
            agent,
            "_get_native_turns",
            side_effect=NativeTraceInfraError("native_trace_unavailable"),
        ),
    ):
      model_response, _ = agent.step([HumanMessage(content="Hi")])

    self.assertEqual(agent._execution_context.tool_calls, [])
    self.assertEqual(
        agent._native_trace_fallback,
        {
            "native_trace_fetch": "unavailable",
            "parallel_grouping": "unavailable",
        },
    )
    self.assertEqual(model_response.content, "Just an answer")

  @patch("multiverse.agents.end_user_harness_agent.requests")
  def test_fetch_failure_with_incomplete_trusted_log_fails_closed(
      self, mock_requests
  ):
    self._mock_control_plane(mock_requests)
    agent = self._agent()

    def retrieve_trusted_calls():
      # A call without its paired result: the trusted log cannot stand alone.
      agent._execution_context.add_call(
          "gridwell_mail_search", {"q": "a"}, "multiverse-a"
      )

    with (
        patch.object(agent, "_send_to_hermes", return_value="Done"),
        patch.object(
            agent, "_retrieve_tool_calls", side_effect=retrieve_trusted_calls
        ),
        patch.object(
            agent,
            "_get_native_turns",
            side_effect=NativeTraceInfraError("native_trace_unavailable"),
        ),
    ):
      with self.assertRaises(NativeTraceInfraError):
        agent.step([HumanMessage(content="Find it")])
    self.assertIsNone(agent._native_trace_fallback)


class TestOpenHandsTurnCapture(unittest.TestCase):
  """Freeze the event window once per turn for all consumers.
  Later mutations of the SDK event list must not affect that snapshot."""

  def _runtime(self):
    from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime

    return OpenHandsTurnRuntime(turn_deadline=900, max_model_calls=None)

  def test_capture_is_an_immutable_snapshot_of_the_turn_window(self):
    import dataclasses

    runtime = self._runtime()
    live_events = ["prior-turn", "turn-2-a", "turn-2-b"]
    conversation = SimpleNamespace(state=SimpleNamespace(events=live_events))

    self.assertIsNone(runtime._capture_turn_events(conversation, 1))

    capture = runtime.turn_capture
    self.assertIsInstance(capture.events, tuple)
    self.assertEqual(capture.events, ("turn-2-a", "turn-2-b"))
    self.assertIsNone(capture.response_text)
    self.assertEqual(capture.state, "captured")
    # The SDK appending to its live list after the run settles cannot change
    # what this turn's answer/trace/diagnostics read.
    live_events.append("late-sdk-event")
    self.assertEqual(runtime.last_events, ["turn-2-a", "turn-2-b"])
    # Nor can a consumer mutate the window through the compatibility view.
    runtime.last_events.append("consumer-mutation")
    self.assertEqual(runtime.last_events, ["turn-2-a", "turn-2-b"])
    with self.assertRaises(dataclasses.FrozenInstanceError):
      capture.events = ()
    with self.assertRaises(dataclasses.FrozenInstanceError):
      capture.response_text = "changed"

  def test_capture_failure_is_recorded_not_raised_and_surfaces_in_diagnostics(
      self,
  ):
    class _BrokenEvents:

      def __getitem__(self, _slice):
        raise ConnectionResetError("sdk state gone")

    runtime = self._runtime()
    runtime.last_events = ["prior-turn-event"]
    conversation = SimpleNamespace(
        state=SimpleNamespace(events=_BrokenEvents())
    )

    error = runtime._capture_turn_events(conversation, 0)

    self.assertIsInstance(error, ConnectionResetError)
    # The stale prior window is cleared: a failed capture never replays it.
    self.assertIsNone(runtime.last_events)
    self.assertEqual(runtime.turn_capture.state, "failed")
    with patch(
        "multiverse.harnesses.openhands.backend.read_openhands_native_turns",
        return_value=[],
    ):
      runtime.read_native_turns(trusted_calls=[], request_args_by_id={})
    self.assertEqual(
        runtime.last_response_diagnostics["turn_event_capture"], "failed"
    )
    self.assertEqual(
        runtime.last_response_diagnostics["turn_event_capture_error"],
        "ConnectionResetError",
    )

  def test_read_before_any_capture_reports_not_attempted(self):
    runtime = self._runtime()
    with patch(
        "multiverse.harnesses.openhands.backend.read_openhands_native_turns",
        return_value=[],
    ) as read:
      runtime.read_native_turns(trusted_calls=[], request_args_by_id={})
    read.assert_called_once()
    self.assertIsNone(read.call_args.args[0])
    self.assertEqual(
        runtime.last_response_diagnostics["turn_event_capture"],
        "not_attempted",
    )
    self.assertNotIn(
        "turn_event_capture_error", runtime.last_response_diagnostics
    )

  def test_empty_window_is_distinguished_from_failed_capture(self):
    runtime = self._runtime()
    conversation = SimpleNamespace(state=SimpleNamespace(events=["a", "b"]))
    self.assertIsNone(runtime._capture_turn_events(conversation, 2))
    self.assertEqual(runtime.turn_capture.state, "empty")
    self.assertEqual(runtime.last_events, [])

  def test_no_convertible_events_are_reported(self):
    class _ConvertibleEvent:

      @staticmethod
      def events_to_messages(_events):
        raise AssertionError("empty conversion must not be attempted")

    sdk = ModuleType("openhands.sdk")
    sdk.LLMConvertibleEvent = _ConvertibleEvent
    package = ModuleType("openhands")
    package.sdk = sdk
    runtime = self._runtime()
    runtime.last_events = [object()]

    with patch.dict(sys.modules, {"openhands": package, "openhands.sdk": sdk}):
      turns = runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    self.assertEqual(turns, [])
    self.assertEqual(
        runtime.last_response_diagnostics["native_convertible_events"], 0
    )
    self.assertEqual(
        runtime.last_response_diagnostics["native_message_conversion"],
        "no_convertible_events",
    )

  def test_message_conversion_failure_is_reported_before_reraising(self):
    class _ConvertibleEvent:

      @staticmethod
      def events_to_messages(_events):
        raise ValueError("opaque SDK conversion failure")

    sdk = ModuleType("openhands.sdk")
    sdk.LLMConvertibleEvent = _ConvertibleEvent
    package = ModuleType("openhands")
    package.sdk = sdk
    runtime = self._runtime()
    runtime.last_events = [_ConvertibleEvent()]

    with (
        patch.dict(sys.modules, {"openhands": package, "openhands.sdk": sdk}),
        self.assertRaises(ValueError),
    ):
      runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    self.assertEqual(
        runtime.last_response_diagnostics["native_convertible_events"], 1
    )
    self.assertEqual(
        runtime.last_response_diagnostics["native_message_conversion"],
        "failed",
    )
    self.assertEqual(
        runtime.last_response_diagnostics["native_message_conversion_error"],
        "ValueError",
    )

  def test_native_message_decode_failure_has_its_own_diagnostic_stage(self):
    class _ConvertibleEvent:

      @staticmethod
      def events_to_messages(_events):
        return [
            SimpleNamespace(role="assistant", tool_calls=[object()], content=[])
        ]

    sdk = ModuleType("openhands.sdk")
    sdk.LLMConvertibleEvent = _ConvertibleEvent
    package = ModuleType("openhands")
    package.sdk = sdk
    runtime = self._runtime()
    runtime.last_events = [_ConvertibleEvent()]

    with (
        patch.dict(sys.modules, {"openhands": package, "openhands.sdk": sdk}),
        self.assertRaises(AttributeError),
    ):
      runtime.read_native_turns(trusted_calls=[], request_args_by_id={})

    self.assertEqual(
        runtime.last_response_diagnostics["native_message_conversion"],
        "succeeded",
    )
    self.assertEqual(
        runtime.last_response_diagnostics["native_turn_decode"], "failed"
    )
    self.assertEqual(
        runtime.last_response_diagnostics["native_turn_decode_error"],
        "AttributeError",
    )
