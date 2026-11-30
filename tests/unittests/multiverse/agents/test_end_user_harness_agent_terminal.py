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

"""Tests for the terminal seal of multiverse.agents.end_user_harness_agent."""

import hashlib
import unittest
from unittest.mock import patch

from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.openclaw.rest_gate import LeaseRegistry
from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime

_SIDE_EFFECT_POLICY_DIGEST = "f" * 64
_SESSION_KEY = "agent:main:multiverse-task-" + "a" * 32


def _runtime(terminal):
  session_id = "12345678-1234-4123-8123-123456789abc"
  return OpenClawTurnRuntime(
      url="http://localhost:18789",
      token="",
      model_ref="gemini_3_1_pro_high",
      turn_deadline=900,
      max_model_calls=None,
      multiverse_url="http://localhost:7100",
      session_key=_SESSION_KEY if terminal else "",
      session_id=session_id if terminal else "",
      transcript_filename=f"{session_id}.jsonl" if terminal else "",
      run_id="runner-123" if terminal else "",
      sample_id="sample-456" if terminal else "",
      config_dir="",
      sessions_dir="",
      logs_dir="",
      terminal=terminal,
      side_effect_policy_digest=(
          _SIDE_EFFECT_POLICY_DIGEST if terminal else None
      ),
  )


def _sealed_state(transport_failure=None):
  registry = LeaseRegistry(
      30, side_effect_policy_digest=_SIDE_EFFECT_POLICY_DIGEST
  )
  registry._instance_id = "9" * 32
  if transport_failure is not None:
    opened = registry.open(
        run_id="runner-123",
        sample_id="sample-456",
        session_id=_SESSION_KEY,
        turn_id="native-1",
        native_call_id="native-1",
    )
    context = registry.begin_request(
        opened["lease_id"], opened["request_token"]
    )
    assert context is not None
    registry.record_transport_failure(context, **transport_failure)
    registry.end_request()
    registry.close(opened["lease_id"])
    registry.cleanup_complete(opened["lease_id"])
  state = registry.seal()
  state.update({
      "multiverse_call_count": 0,
      "multiverse_call_digest": hashlib.sha256(b"").hexdigest(),
  })
  return state


class EndUserHarnessAgentTerminalSealTest(unittest.TestCase):

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_openclaw_seal_is_mandatory_and_idempotent(self, seal):
    seal.return_value = _sealed_state()
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    terminal = {
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    }
    agent._openclaw_runtime = _runtime(terminal)
    agent._openclaw_runtime.gate_instance_id = "9" * 32

    first = agent.seal_inference()
    second = agent.seal_inference()

    self.assertIs(first, second)
    seal.assert_called_once_with(
        **terminal,
        expected_gate_instance_id="9" * 32,
    )

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_late_semantic_call_fails_terminal_audit(self, seal):
    seal.return_value = _sealed_state()
    seal.return_value.update({
        "semantic_call_count": 2,
        "semantic_call_digest": "8" * 64,
        "multiverse_call_count": 2,
        "multiverse_call_digest": "8" * 64,
    })
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    terminal = {
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    }
    agent._openclaw_runtime = _runtime(terminal)
    agent._openclaw_runtime.gate_instance_id = "9" * 32
    agent._openclaw_runtime.seen_gate_call_ids = {"a" * 32}

    with self.assertRaisesRegex(
        RuntimeError, "terminal_semantic_call_audit_mismatch"
    ):
      agent.seal_inference()

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_transient_gate_transport_failure_cannot_be_hidden_by_later_success(
      self, seal
  ):
    seal.return_value = _sealed_state({
        "stage": "upstream_timeout",
        "disposition": "transient_infra",
        "request_method": "POST",
        "request_class": "semantic",
        "discovery_route_category": "none",
        "elapsed_time_bucket": "under_1s",
    })
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _runtime({
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    })
    agent._openclaw_runtime.gate_instance_id = "9" * 32

    with self.assertRaises(TransientInfrastructureError) as raised:
      agent.seal_inference()

    self.assertEqual(
        raised.exception.error_kind, "openclaw_gate_upstream_timeout"
    )

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_unknown_gate_transport_failure_is_existing_unresolved(self, seal):
    seal.return_value = _sealed_state({
        "stage": "upstream_protocol",
        "disposition": "unresolved",
        "request_method": "POST",
        "request_class": "semantic",
        "discovery_route_category": "none",
        "elapsed_time_bucket": "under_1s",
    })
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _runtime({
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    })
    agent._openclaw_runtime.gate_instance_id = "9" * 32

    with self.assertRaises(UnscoredExecutionError) as raised:
      agent.seal_inference()

    self.assertEqual(
        raised.exception.error_kind, "openclaw_gate_upstream_protocol"
    )

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_downstream_header_failure_is_existing_unresolved(self, seal):
    seal.return_value = _sealed_state({
        "stage": "downstream_response_headers",
        "disposition": "unresolved",
        "request_method": "GET",
        "request_class": "discovery",
        "discovery_route_category": "root",
        "elapsed_time_bucket": "under_100ms",
    })
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _runtime({
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    })
    agent._openclaw_runtime.gate_instance_id = "9" * 32

    with self.assertRaises(UnscoredExecutionError) as raised:
      agent.seal_inference()

    self.assertEqual(
        raised.exception.error_kind,
        "openclaw_gate_downstream_response_headers",
    )

  @patch("multiverse.harnesses.openclaw.terminal.quiesce_and_seal")
  def test_malformed_gate_transport_failure_is_security_invalid(self, seal):
    empty_digest = hashlib.sha256(b"").hexdigest()
    seal.return_value = {
        "state": "sealed",
        "gate_instance_id": "9" * 32,
        "semantic_call_count": 0,
        "semantic_call_digest": empty_digest,
        "multiverse_call_count": 0,
        "multiverse_call_digest": empty_digest,
        "transport_failure": {
            "version": 2,
            "stage": "future_value",
            "disposition": "unresolved",
            "request_method": "GET",
            "request_class": "discovery",
            "discovery_route_category": "root",
            "elapsed_time_bucket": "under_100ms",
            "turn_id": "native-1",
            "native_call_id": "native-1",
        },
    }
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _runtime({
        "gate_control_url": "http://127.0.0.1:7105/_control",
        "gate_control_key_file": "/run/openclaw-terminal/gate-control.key",
        "cleanup_control_url": "http://127.0.0.1:7106/_control",
        "cleanup_control_key_file": "/run/openclaw-terminal/cleanup.key",
        "multiverse_control_url": "http://127.0.0.1:7103/_control",
        "multiverse_control_token": "7" * 32,
    })
    agent._openclaw_runtime.gate_instance_id = "9" * 32

    with self.assertRaises(HarnessSecurityError):
      agent.seal_inference()

  def test_missing_terminal_controller_fails_closed(self):
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "openclaw"
    agent._openclaw_runtime = _runtime({})

    with self.assertRaisesRegex(RuntimeError, "not configured"):
      agent.seal_inference()

  def test_other_harnesses_are_unchanged(self):
    agent = EndUserHarnessAgent.__new__(EndUserHarnessAgent)
    agent._harness_type = "opencode"

    self.assertIsNone(agent.seal_inference())


if __name__ == "__main__":
  unittest.main()
