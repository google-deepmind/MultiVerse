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

"""Tests for multiverse.harnesses.openclaw.terminal."""

import hashlib
import os
import shutil
import tempfile
import unittest
from unittest.mock import patch

from multiverse.config import TOOL_CALL_TIMEOUT_SECONDS
from multiverse.harnesses.openclaw import rest_gate
from multiverse.harnesses.openclaw import terminal as openclaw_terminal
from multiverse.harnesses.openclaw.terminal import OpenClawTerminalSecurityError
from multiverse.harnesses.openclaw.terminal import OpenClawTimedOutToolCallError


class OpenClawTerminalControllerTest(unittest.TestCase):

  def test_gate_uses_the_shared_tool_call_timeout_and_drains_outlast_it(self):
    self.assertEqual(
        rest_gate.DEFAULT_UPSTREAM_TIMEOUT_SECONDS, TOOL_CALL_TIMEOUT_SECONDS
    )
    self.assertGreater(
        openclaw_terminal._MULTIVERSE_DRAIN_TIMEOUT_SECONDS,
        openclaw_terminal.DRAIN_DEADLINE_SECONDS,
    )

  def setUp(self):
    self.tempdir = tempfile.mkdtemp(prefix="openclaw-terminal-controller-")
    self.gate_key = os.path.join(self.tempdir, "gate.key")
    self.cleanup_key = os.path.join(self.tempdir, "cleanup.key")
    with open(self.gate_key, "wb") as file:
      file.write(b"g" * 32)
    with open(self.cleanup_key, "wb") as file:
      file.write(b"c" * 32)
    self.instance_id = "9" * 32
    self.control_token = "7" * 32

  def tearDown(self):
    shutil.rmtree(self.tempdir, ignore_errors=True)

  def _seal(self):
    return openclaw_terminal.quiesce_and_seal(
        gate_control_url="http://127.0.0.1:7105/_control",
        gate_control_key_file=self.gate_key,
        cleanup_control_url="http://127.0.0.1:7106/_control",
        cleanup_control_key_file=self.cleanup_key,
        multiverse_control_url="http://127.0.0.1:7103/_control",
        multiverse_control_token=self.control_token,
    )

  def _gate_state(self, state, *, instance_id=None, **extra):
    return {
        "state": state,
        "gate_instance_id": instance_id or self.instance_id,
        "semantic_call_count": 0,
        "semantic_call_digest": hashlib.sha256(b"").hexdigest(),
        **extra,
    }

  def _multiverse_state(self, *, call_ids=(), state="sealed", active=0):
    started_digest = hashlib.sha256(
        "\n".join(sorted(call_ids)).encode()
    ).hexdigest()
    completed_ids = call_ids[:-active] if active else call_ids
    completed_digest = hashlib.sha256(
        "\n".join(sorted(completed_ids)).encode()
    ).hexdigest()
    return {
        "state": state,
        "multiverse_instance_id": "6" * 32,
        "active_call_count": active,
        "started_call_count": len(call_ids),
        "started_call_digest": started_digest,
        "completed_call_count": len(completed_ids),
        "completed_call_digest": completed_digest,
        "integrity_error": None,
    }

  @patch.object(openclaw_terminal, "_post_json")
  def test_idle_gate_still_sweeps_then_seals(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state()),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._gate_state("sealed")),
    ]

    result = self._seal()

    self.assertEqual(result["state"], "sealed")
    self.assertEqual(
        post.call_args_list[0].kwargs["path"], "/lease/revoke-active"
    )
    self.assertEqual(post.call_args_list[1].kwargs["path"], "/tool_calls/seal")
    self.assertEqual(post.call_args_list[2].kwargs["path"], "/processes/sweep")
    self.assertEqual(
        post.call_args_list[2].kwargs["body"], {"lease_id": "0" * 32}
    )
    self.assertEqual(post.call_args_list[3].kwargs["path"], "/seal")

  @patch.object(openclaw_terminal, "_post_json")
  def test_descendant_sweep_requires_the_exact_clean_envelope(self, post):
    invalid = (
        {"status": "dirty", "remaining_user_processes": 0},
        {"status": "unknown", "remaining_user_processes": 0},
        {"status": "clean", "remaining_user_processes": 1},
        {"status": "clean", "remaining_user_processes": False},
        {"status": "clean", "remaining_user_processes": 0.0},
        {"status": "clean"},
        {"remaining_user_processes": 0},
        {
            "status": "clean",
            "remaining_user_processes": 0,
            "unexpected": True,
        },
        {},
        [],
        None,
    )
    for payload in invalid:
      with self.subTest(payload=payload):
        post.reset_mock(side_effect=True)
        post.side_effect = [
            (200, self._gate_state("idle")),
            (200, self._multiverse_state()),
            (200, payload),
        ]
        with self.assertRaisesRegex(
            OpenClawTerminalSecurityError, "did not prove clean"
        ):
          self._seal()
        self.assertEqual(post.call_count, 3)

  @patch.object(openclaw_terminal, "_post_json")
  def test_descendant_sweep_requires_a_success_status(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state()),
        (503, {"status": "clean", "remaining_user_processes": 0}),
    ]

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "did not prove clean"
    ):
      self._seal()
    self.assertEqual(post.call_count, 3)

  @patch.object(openclaw_terminal.time, "sleep")
  @patch.object(openclaw_terminal, "_post_json")
  def test_pending_request_drains_before_seal(self, post, sleep):
    lease_id = "a" * 32
    post.side_effect = [
        (
            200,
            self._gate_state("cleanup_pending", lease_id=lease_id),
        ),
        (200, self._multiverse_state()),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (
            409,
            self._gate_state("cleanup_pending", lease_id=lease_id, in_flight=1),
        ),
        (200, self._gate_state("idle")),
        (200, self._gate_state("sealed")),
    ]

    self.assertEqual(self._seal()["state"], "sealed")

    sleep.assert_called_once_with(0.05)
    self.assertEqual(
        post.call_args_list[3].kwargs["path"], "/lease/cleanup-complete"
    )
    self.assertEqual(
        post.call_args_list[3].kwargs["body"], {"lease_id": lease_id}
    )

  @patch.object(openclaw_terminal, "_post_json")
  def test_gate_restart_fails_closed(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state()),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._gate_state("sealed", instance_id="8" * 32)),
    ]

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "instance changed"
    ):
      self._seal()

  def _sealed_with_unknown_admission(self, *call_ids):
    events = [
        {"kind": "admission", "gate_call_id": call_id, "outcome": "unknown"}
        for call_id in call_ids
    ]
    return self._gate_state(
        "sealed",
        projection_ledger={
            "evidence_status": "attempt_incomplete",
            "events": events,
        },
    )

  @patch.object(openclaw_terminal, "_post_json")
  def test_timed_out_call_still_running_sweeps_then_raises_narrowly(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (
            409,
            self._multiverse_state(
                state="sealing", call_ids=("a" * 32,), active=1
            ),
        ),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._sealed_with_unknown_admission("a" * 32)),
    ]

    with self.assertRaises(OpenClawTimedOutToolCallError):
      self._seal()
    self.assertEqual(post.call_args_list[2].kwargs["path"], "/processes/sweep")
    self.assertEqual(post.call_args_list[3].kwargs["path"], "/seal")

  @patch.object(openclaw_terminal, "_post_json")
  def test_timed_out_call_that_finished_late_raises_narrowly(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state(call_ids=("a" * 32,))),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._sealed_with_unknown_admission("a" * 32)),
    ]

    with self.assertRaises(OpenClawTimedOutToolCallError):
      self._seal()

  @patch.object(openclaw_terminal, "_post_json")
  def test_extra_call_the_gate_never_saw_is_a_plain_security_error(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state(call_ids=("a" * 32,))),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._sealed_with_unknown_admission("b" * 32)),
    ]

    with self.assertRaises(OpenClawTerminalSecurityError) as raised:
      self._seal()
    self.assertNotIsInstance(raised.exception, OpenClawTimedOutToolCallError)

  @patch.object(openclaw_terminal, "_post_json")
  def test_undrained_call_with_any_other_failure_is_a_plain_security_error(
      self, post
  ):
    integrity = self._multiverse_state(
        state="sealing", call_ids=("a" * 32,), active=1
    )
    integrity["integrity_error"] = "duplicate_gate_call_id"
    for responses in (
        [(200, self._gate_state("idle")), (409, integrity)],
        [
            (200, self._gate_state("idle")),
            (
                409,
                self._multiverse_state(
                    state="sealing", call_ids=("a" * 32,), active=1
                ),
            ),
            (200, {"status": "dirty", "remaining_user_processes": 1}),
        ],
    ):
      post.reset_mock()
      post.side_effect = responses
      with self.assertRaises(OpenClawTerminalSecurityError) as raised:
        self._seal()
      self.assertNotIsInstance(raised.exception, OpenClawTimedOutToolCallError)

  @patch.object(openclaw_terminal, "_post_json")
  def test_multiverse_gate_completed_call_mismatch_fails_closed(self, post):
    post.side_effect = [
        (200, self._gate_state("idle")),
        (200, self._multiverse_state(call_ids=("a" * 32,))),
        (200, {"status": "clean", "remaining_user_processes": 0}),
        (200, self._gate_state("sealed")),
    ]

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "does not match the REST gate"
    ):
      self._seal()

  def test_malformed_key_fails_before_network_control(self):
    with open(self.gate_key, "wb") as file:
      file.write(b"short")

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "exactly 32 bytes"
    ):
      self._seal()


if __name__ == "__main__":
  unittest.main()
