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

"""Security-contract tests for the OpenClaw MultiVerse REST gate."""

from __future__ import annotations

import hashlib
import http.client
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import socket
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import ANY
from unittest.mock import patch

from multiverse_cli.release import APPROVED_TOOL_VERSION

from multiverse.harnesses.openclaw import rest_gate as openclaw_rest_gate
from multiverse.harnesses.openclaw.policy import OPENCLAW_TOOL_RESULT_MAX_CHARS
from multiverse.harnesses.openclaw.projection import GATE_POLICY_VERSION
from multiverse.harnesses.openclaw.projection import side_effect_policy_for_routes
from multiverse.harnesses.openclaw.projection import validate_projection_snapshot
from multiverse.harnesses.openclaw.rest_gate import LeaseRegistry
from multiverse.harnesses.openclaw.rest_gate import LeaseStateError
from multiverse.harnesses.openclaw.rest_gate import load_policy
from multiverse.harnesses.openclaw.rest_gate import MultiVerseGateHandler
from multiverse.harnesses.openclaw.rest_gate import MultiVerseGateServer


class _RecordingUpstreamHandler(BaseHTTPRequestHandler):
  calls = []
  request_started = threading.Event()
  release_request = threading.Event()
  delay_requests = False
  multiverse_admission = None
  mutation_finished = threading.Event()
  admission_header = "recorded"
  response_status = 200
  response_body_override = None
  response_length_override = None

  def log_message(self, format, *args):
    del format, args

  def _reply(self):
    length = int(self.headers.get("Content-Length", "0"))
    body = self.rfile.read(length)
    self.__class__.calls.append({
        "method": self.command,
        "path": self.path,
        "body": body,
        "headers": dict(self.headers),
    })
    self.__class__.request_started.set()
    admitted_call_id = None
    gate_call_id = self.headers.get("X-MultiVerse-Gate-Call-Id")
    if self.__class__.multiverse_admission is not None and gate_call_id:
      admitted_call_id = self.__class__.multiverse_admission.begin(
          {"gate_call_id": gate_call_id}
      )
    try:
      if self.__class__.delay_requests:
        self.__class__.release_request.wait(timeout=3)
      if admitted_call_id is not None:
        # Represents the MultiVerse function's DB mutation, deliberately after
        # the reverse proxy has had enough time to abandon its HTTP wait.
        self.__class__.mutation_finished.set()
    finally:
      if admitted_call_id is not None:
        self.__class__.multiverse_admission.complete(admitted_call_id)
    response = self.__class__.response_body_override
    if response is None:
      response = json.dumps({
          "method": self.command,
          "path": self.path,
      }).encode()
    self.send_response(self.__class__.response_status)
    self.send_header("Content-Type", "application/json")
    if gate_call_id and self.__class__.admission_header is not None:
      self.send_header(
          "X-MultiVerse-Call-Admission", self.__class__.admission_header
      )
    response_length = self.__class__.response_length_override
    self.send_header(
        "Content-Length",
        str(len(response) if response_length is None else response_length),
    )
    self.end_headers()
    self.wfile.write(response)

  do_GET = _reply
  do_POST = _reply


class _FaultInjectingGateHandler(MultiVerseGateHandler):
  """Inject deterministic failures at exact downstream delivery stages."""

  fail_end_headers = False
  fail_write_number = None
  failure_type = ConnectionResetError
  write_count = 0
  pause_after_write_number = None
  completed_write = threading.Event()
  continue_writes = threading.Event()

  @classmethod
  def configure(
      cls,
      *,
      fail_end_headers=False,
      fail_write_number=None,
      failure_type=ConnectionResetError,
      pause_after_write_number=None,
  ):
    cls.fail_end_headers = fail_end_headers
    cls.fail_write_number = fail_write_number
    cls.failure_type = failure_type
    cls.write_count = 0
    cls.pause_after_write_number = pause_after_write_number
    cls.completed_write = threading.Event()
    cls.continue_writes = threading.Event()

  def end_headers(self):
    if self.__class__.fail_end_headers:
      self.__class__.fail_end_headers = False
      raise self.__class__.failure_type("injected downstream header failure")
    return super().end_headers()

  def _write_downstream_chunk(self, chunk):
    self.__class__.write_count += 1
    if self.__class__.write_count == self.__class__.fail_write_number:
      raise self.__class__.failure_type("injected downstream body failure")
    result = super()._write_downstream_chunk(chunk)
    if self.__class__.write_count == self.__class__.pause_after_write_number:
      self.__class__.completed_write.set()
      if not self.__class__.continue_writes.wait(timeout=3):
        raise TimeoutError("timed out waiting to continue downstream writes")
    return result


class TestLeaseRegistry(unittest.TestCase):

  def test_rejection_snapshot_is_atomic_with_failed_transition(self):
    leases = LeaseRegistry(30)
    opened = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="turn-1",
        native_call_id="native-1",
    )
    with self.assertRaises(LeaseStateError) as raised:
      leases.open(
          run_id="run",
          sample_id="sample",
          session_id="session",
          turn_id="turn-2",
          native_call_id="native-2",
      )

    leases.close(opened["lease_id"])
    leases.cleanup_complete(opened["lease_id"])
    self.assertEqual(leases.snapshot()["state"], "idle")
    self.assertEqual(raised.exception.reason_code, "gate_not_idle")
    self.assertEqual(raised.exception.snapshot["state"], "open")
    self.assertEqual(
        raised.exception.snapshot["gate_instance_id"],
        opened["gate_instance_id"],
    )

  def test_expiry_revokes_but_does_not_unlock_next_lease(self):
    with patch(
        "multiverse.harnesses.openclaw.rest_gate.time.monotonic",
        side_effect=[10.0, 12.0, 12.0],
    ):
      leases = LeaseRegistry(1.0)
      opened = leases.open(
          run_id="run",
          sample_id="sample",
          session_id="session",
          turn_id="1",
          native_call_id="native-old",
      )
      self.assertIsNone(
          leases.begin_request(opened["lease_id"], opened["request_token"])
      )
      self.assertEqual(leases.snapshot()["state"], "cleanup_pending")
      with self.assertRaisesRegex(RuntimeError, "cleanup_pending"):
        leases.open(
            run_id="run",
            sample_id="sample",
            session_id="session",
            turn_id="2",
            native_call_id="native-new",
        )
      self.assertRegex(opened["lease_id"], r"^[0-9a-f]{32}$")

  def test_drain_status_is_read_only_and_tracks_attributed_activity(self):
    leases = LeaseRegistry(30)
    opened = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="turn-1",
        native_call_id="native-1",
    )
    context = leases.begin_request(opened["lease_id"], opened["request_token"])
    self.assertIsNotNone(context)
    leases.close(opened["lease_id"])

    self.assertFalse(leases.drain_status(opened["lease_id"])["drained"])
    self.assertEqual(leases.snapshot()["state"], "cleanup_pending")

    leases.end_request()
    self.assertTrue(leases.drain_status(opened["lease_id"])["drained"])
    self.assertEqual(leases.snapshot()["state"], "cleanup_pending")
    leases.cleanup_complete(opened["lease_id"])

  def test_first_transport_failure_survives_cleanup_and_later_turns(self):
    leases = LeaseRegistry(30)
    first = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="native-1",
        native_call_id="native-1",
    )
    first_context = leases.begin_request(
        first["lease_id"], first["request_token"]
    )
    self.assertIsNotNone(first_context)
    leases.record_transport_failure(
        first_context,
        stage="upstream_timeout",
        disposition="transient_infra",
        request_method="GET",
        request_class="discovery",
        discovery_route_category="root",
        elapsed_time_bucket="under_100ms",
    )
    leases.end_request()
    leases.close(first["lease_id"])
    leases.cleanup_complete(first["lease_id"])

    second = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="native-2",
        native_call_id="native-2",
    )
    second_context = leases.begin_request(
        second["lease_id"], second["request_token"]
    )
    self.assertIsNotNone(second_context)
    leases.record_transport_failure(
        second_context,
        stage="upstream_protocol",
        disposition="unresolved",
        request_method="POST",
        request_class="semantic",
        discovery_route_category="none",
        elapsed_time_bucket="under_1s",
    )

    self.assertEqual(
        leases.snapshot()["transport_failure"],
        {
            "version": 2,
            "stage": "upstream_timeout",
            "disposition": "transient_infra",
            "request_method": "GET",
            "request_class": "discovery",
            "discovery_route_category": "root",
            "elapsed_time_bucket": "under_100ms",
            "turn_id": "native-1",
            "native_call_id": "native-1",
        },
    )


class TestMultiVerseRestGate(unittest.TestCase):

  def setUp(self):
    _FaultInjectingGateHandler.configure()
    _RecordingUpstreamHandler.calls = []
    _RecordingUpstreamHandler.request_started = threading.Event()
    _RecordingUpstreamHandler.release_request = threading.Event()
    _RecordingUpstreamHandler.delay_requests = False
    _RecordingUpstreamHandler.multiverse_admission = None
    _RecordingUpstreamHandler.mutation_finished = threading.Event()
    _RecordingUpstreamHandler.admission_header = "recorded"
    _RecordingUpstreamHandler.response_status = 200
    _RecordingUpstreamHandler.response_body_override = None
    _RecordingUpstreamHandler.response_length_override = None
    self.upstream = ThreadingHTTPServer(
        ("127.0.0.1", 0), _RecordingUpstreamHandler
    )
    self.upstream_thread = threading.Thread(
        target=self.upstream.serve_forever, daemon=True
    )
    self.upstream_thread.start()

    self.tempdir = tempfile.TemporaryDirectory()
    self.control_key = bytes(range(32, 64))
    self.native_call_id = "call_test-123|fc_test-123"
    allowlist = Path(self.tempdir.name) / "allowlist.json"
    post_paths = [
        "/contacts/get_contact",
        "/contacts/list_contacts",
    ]
    allowlist.write_text(
        json.dumps({
            "version": GATE_POLICY_VERSION,
            "tool_version": APPROVED_TOOL_VERSION,
            "get": [
                "/discover",
                "/discover/contacts",
                "/discover/contacts/get_contact",
                "/discover/contacts/list_contacts",
            ],
            "post": post_paths,
            "filesystem_arguments": {
                "/contacts/get_contact": [],
                "/contacts/list_contacts": [
                    "/file_path",
                    "/items/source_path",
                ],
            },
            "side_effect_policy": side_effect_policy_for_routes(
                post_paths, filesystem_producer_routes=()
            ),
        }),
        encoding="utf-8",
    )
    self.allowlist = allowlist
    policy = load_policy(
        str(allowlist),
        upstream_host="127.0.0.1",
        upstream_port=self.upstream.server_port,
        control_key=self.control_key,
        request_read_timeout_seconds=0.2,
    )
    self.gate = MultiVerseGateServer(("127.0.0.1", 0), policy)
    self.gate_thread = threading.Thread(
        target=self.gate.serve_forever, daemon=True
    )
    self.gate_thread.start()

  def tearDown(self):
    _FaultInjectingGateHandler.configure()
    _RecordingUpstreamHandler.release_request.set()
    self.gate.shutdown()
    self.gate.server_close()
    self.upstream.shutdown()
    self.upstream.server_close()
    self.tempdir.cleanup()

  def _request(
      self,
      method,
      path,
      *,
      body=None,
      lease_id=None,
      request_token=None,
      headers=None,
  ):
    request_headers = {
        "X-MultiVerse-OpenClaw-Lease-Id": (
            lease_id or getattr(self, "lease_id", "0" * 32)
        ),
        "X-MultiVerse-OpenClaw-Lease-Token": (
            request_token or getattr(self, "request_token", "0" * 64)
        ),
    }
    request_headers.update(headers or {})
    conn = http.client.HTTPConnection(
        "127.0.0.1", self.gate.server_port, timeout=4
    )
    conn.request(method, path, body=body, headers=request_headers)
    response = conn.getresponse()
    data = response.read()
    status = response.status
    conn.close()
    return status, json.loads(data)

  def _request_allowing_disconnect(
      self,
      method,
      path,
      *,
      body=None,
      headers=None,
  ):
    request_headers = {
        "X-MultiVerse-OpenClaw-Lease-Id": self.lease_id,
        "X-MultiVerse-OpenClaw-Lease-Token": self.request_token,
    }
    request_headers.update(headers or {})
    conn = http.client.HTTPConnection(
        "127.0.0.1", self.gate.server_port, timeout=4
    )
    try:
      conn.request(method, path, body=body, headers=request_headers)
      try:
        response = conn.getresponse()
      except (ConnectionResetError, http.client.RemoteDisconnected):
        return None, b""
      try:
        try:
          data = response.read()
        except http.client.IncompleteRead as error:
          data = error.partial
        return response.status, data
      finally:
        response.close()
    finally:
      conn.close()

  def _control(self, path, payload, *, secret=None):
    headers = {
        "Content-Type": "application/json",
        "X-MultiVerse-Gate-Control-Secret": (
            secret if secret is not None else self.control_key.hex()
        ),
    }
    conn = http.client.HTTPConnection(
        "127.0.0.1", self.gate.server_port, timeout=4
    )
    conn.request("POST", path, body=json.dumps(payload), headers=headers)
    response = conn.getresponse()
    data = response.read()
    status = response.status
    conn.close()
    return status, json.loads(data)

  def _control_get(self, path, *, secret=None):
    headers = {
        "X-MultiVerse-Gate-Control-Secret": (
            secret if secret is not None else self.control_key.hex()
        )
    }
    conn = http.client.HTTPConnection(
        "127.0.0.1", self.gate.server_port, timeout=4
    )
    conn.request("GET", path, headers=headers)
    response = conn.getresponse()
    data = response.read()
    status = response.status
    conn.close()
    return status, json.loads(data)

  def _open(self, *, turn_id="turn-1", native_call_id=None):
    status, body = self._control(
        "/_control/lease/open",
        {
            "run_id": "run-1",
            "sample_id": "sample-1",
            "session_id": "session-1",
            "turn_id": turn_id,
            "native_call_id": native_call_id or self.native_call_id,
        },
    )
    self.assertEqual(status, 200, body)
    self.lease_id = body["lease_id"]
    self.request_token = body["request_token"]
    self.gate_instance_id = body["gate_instance_id"]
    self.assertRegex(self.gate_instance_id, r"^[0-9a-f]{32}$")
    return self.lease_id

  def _reset_gate_lease(self, *, native_call_id):
    _FaultInjectingGateHandler.configure()
    self.gate.RequestHandlerClass = _FaultInjectingGateHandler
    self.gate.leases = LeaseRegistry(30)
    self._open(turn_id=native_call_id, native_call_id=native_call_id)

  def _wait_for_request_end(self):
    deadline = time.monotonic() + 2
    while self.gate.leases.snapshot().get("in_flight", 0):
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.001)

  def _assert_failure_context(
      self,
      failure,
      *,
      method,
      request_class,
      discovery_route_category,
  ):
    self.assertEqual(failure["version"], 2)
    self.assertEqual(failure["request_method"], method)
    self.assertEqual(failure["request_class"], request_class)
    self.assertEqual(
        failure["discovery_route_category"], discovery_route_category
    )
    self.assertIn(
        failure["elapsed_time_bucket"],
        {
            "under_100ms",
            "under_1s",
            "under_10s",
            "under_60s",
            "60s_or_more",
        },
    )

  def _close_and_clean(self, lease_id):
    self.assertEqual(
        self._control("/_control/lease/close", {"lease_id": lease_id})[0],
        200,
    )
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        200,
    )

  def test_rejects_a_well_formed_token_without_an_active_lease(self):
    status, _ = self._request("GET", "/discover")
    self.assertEqual(status, 403)
    self.assertEqual(_RecordingUpstreamHandler.calls, [])

  def test_multiverse_owned_seal_waits_past_proxy_timeout(self):
    """An HTTP timeout must not be taken as the end of the function."""
    from fastapi import HTTPException

    from multiverse.tool_server.trust import ToolCallAdmission

    self.gate.shutdown()
    self.gate.server_close()
    policy = load_policy(
        str(self.allowlist),
        upstream_host="127.0.0.1",
        upstream_port=self.upstream.server_port,
        control_key=self.control_key,
        upstream_timeout_seconds=0.05,
        request_read_timeout_seconds=0.2,
    )
    self.gate = MultiVerseGateServer(("127.0.0.1", 0), policy)
    self.gate_thread = threading.Thread(
        target=self.gate.serve_forever, daemon=True
    )
    self.gate_thread.start()

    admission = ToolCallAdmission(enabled=True)
    _RecordingUpstreamHandler.multiverse_admission = admission
    _RecordingUpstreamHandler.delay_requests = True
    self._open()
    response = {}

    def request():
      response["value"] = self._request(
          "POST",
          "/contacts/list_contacts",
          body=b"{}",
          headers={"Content-Type": "application/json"},
      )

    request_thread = threading.Thread(target=request)
    request_thread.start()
    self.assertTrue(_RecordingUpstreamHandler.request_started.wait(timeout=1))
    request_thread.join(timeout=1)
    self.assertFalse(request_thread.is_alive())
    self.assertEqual(response["value"][0], 502)
    self.assertFalse(_RecordingUpstreamHandler.mutation_finished.is_set())

    sealed = {}

    def seal():
      sealed.update(admission.seal(timeout_seconds=1))

    seal_thread = threading.Thread(target=seal)
    seal_thread.start()
    deadline = time.monotonic() + 1
    while admission.snapshot()["state"] != "sealing":
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.001)
    self.assertTrue(seal_thread.is_alive())
    with self.assertRaises(HTTPException):
      admission.begin({"gate_call_id": "f" * 32})

    _RecordingUpstreamHandler.release_request.set()
    seal_thread.join(timeout=1)
    self.assertFalse(seal_thread.is_alive())
    self.assertTrue(_RecordingUpstreamHandler.mutation_finished.is_set())
    self.assertEqual(sealed["state"], "sealed")
    self.assertEqual(sealed["completed_call_count"], 1)

    # A proxy timeout cannot be reconciled as a clean terminal trace: the
    # gate never confirmed a semantic response, while MultiVerse did execute.
    gate_state = self.gate.leases.snapshot()
    self.assertEqual(gate_state["semantic_call_count"], 0)
    self.assertEqual(
        gate_state["transport_failure"],
        {
            "version": 2,
            "stage": "upstream_timeout",
            "disposition": "transient_infra",
            "request_method": "POST",
            "request_class": "semantic",
            "discovery_route_category": "none",
            "elapsed_time_bucket": ANY,
            "turn_id": "turn-1",
            "native_call_id": self.native_call_id,
        },
    )
    self.assertNotEqual(
        gate_state["semantic_call_digest"], sealed["completed_call_digest"]
    )

  def test_active_lease_forwards_multiple_calls_for_one_native_parent(self):
    self._open()
    first_status, _ = self._request("GET", "/discover")
    second_status, response = self._request(
        "POST",
        "/contacts/list_contacts",
        body=b'{"page_size":10}',
        headers={
            "Content-Type": "application/json",
            "Authorization": "must-be-stripped",
            "X-MultiVerse-Gate-Call-Id": "attacker-controlled",
        },
    )
    self.assertEqual((first_status, second_status), (200, 200))
    call = _RecordingUpstreamHandler.calls[1]
    self.assertEqual(json.loads(call["body"]), {"page_size": 10})
    self.assertNotIn("Authorization", call["headers"])
    gate_call_id = call["headers"]["X-MultiVerse-Gate-Call-Id"]
    self.assertRegex(gate_call_id, r"^[0-9a-f]{32}$")
    self.assertNotIn("_multiverse_gate_call_id", response)
    self.assertEqual(
        call["headers"]["X-MultiVerse-OpenClaw-Native-Call-Id"],
        self.native_call_id,
    )
    self.assertEqual(
        call["headers"]["X-MultiVerse-Gate-Instance-Id"],
        self.gate_instance_id,
    )
    self.assertEqual(call["headers"]["X-MultiVerse-Run-Id"], "run-1")
    self.assertEqual(call["headers"]["X-MultiVerse-Sample-Id"], "sample-1")
    self.assertEqual(call["headers"]["X-MultiVerse-Session-Id"], "session-1")
    self.assertEqual(call["headers"]["X-MultiVerse-Turn-Id"], "turn-1")
    state = self.gate.leases.snapshot()
    self.assertEqual(state["semantic_call_count"], 1)
    self.assertEqual(
        state["semantic_call_digest"],
        hashlib.sha256(gate_call_id.encode()).hexdigest(),
    )

  def test_concurrent_commits_share_one_response_epoch(self):
    lease_id = self._open()
    _RecordingUpstreamHandler.delay_requests = True
    responses = []

    def request(path):
      responses.append(
          self._request(
              "POST",
              path,
              body=b"{}",
              headers={"Content-Type": "application/json"},
          )
      )

    threads = [
        threading.Thread(target=request, args=(path,))
        for path in (
            "/contacts/get_contact",
            "/contacts/list_contacts",
        )
    ]
    for thread in threads:
      thread.start()
    deadline = time.monotonic() + 2
    while len(_RecordingUpstreamHandler.calls) != 2:
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.005)
    _RecordingUpstreamHandler.release_request.set()
    for thread in threads:
      thread.join(timeout=2)
      self.assertFalse(thread.is_alive())
    self.assertEqual(sorted(status for status, _ in responses), [200, 200])
    self._close_and_clean(lease_id)

    status, snapshot = self._control_get("/_control/projection-ledger")
    self.assertEqual(status, 200)
    ledger = validate_projection_snapshot(
        snapshot,
        expected_gate_instance_id=self.gate_instance_id,
        expected_run_id="run-1",
        expected_sample_id="sample-1",
        expected_session_id="session-1",
    )
    call_ids = [
        call["headers"]["X-MultiVerse-Gate-Call-Id"]
        for call in _RecordingUpstreamHandler.calls
    ]
    self.assertEqual(
        {ledger.calls[call_id].exposure_epoch for call_id in call_ids}, {0}
    )

  def test_sequential_commit_crosses_the_first_response_epoch(self):
    lease_id = self._open()
    self.assertEqual(
        self._request(
            "POST",
            "/contacts/get_contact",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )[0],
        200,
    )
    self.assertEqual(
        self._request(
            "POST",
            "/contacts/list_contacts",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )[0],
        200,
    )
    self._close_and_clean(lease_id)

    _, snapshot = self._control_get("/_control/projection-ledger")
    ledger = validate_projection_snapshot(snapshot)
    call_ids = [
        call["headers"]["X-MultiVerse-Gate-Call-Id"]
        for call in _RecordingUpstreamHandler.calls
    ]
    self.assertLess(
        ledger.calls[call_ids[0]].exposure_epoch,
        ledger.calls[call_ids[1]].exposure_epoch,
    )

  def test_caller_cannot_replace_the_trusted_native_call_id(self):
    self._open()
    self.assertEqual(
        self._request(
            "GET",
            "/discover",
            headers={"X-MultiVerse-OpenClaw-Native-Call-Id": "attacker-call"},
        )[0],
        200,
    )
    self.assertEqual(
        _RecordingUpstreamHandler.calls[0]["headers"][
            "X-MultiVerse-OpenClaw-Native-Call-Id"
        ],
        self.native_call_id,
    )

  def test_closed_token_and_native_call_id_are_never_reused(self):
    first_lease = self._open()
    first_token = self.request_token
    self.assertEqual(self._request("GET", "/discover")[0], 200)
    self._close_and_clean(first_lease)
    status, rejection = self._control(
        "/_control/lease/open",
        {
            "run_id": "run-1",
            "sample_id": "sample-1",
            "session_id": "session-1",
            "turn_id": "turn-2",
            "native_call_id": self.native_call_id,
        },
    )
    self.assertEqual(status, 409)
    self.assertEqual(rejection["reason_code"], "native_call_id_reused")
    self.assertEqual(rejection["state"], "idle")
    self.assertEqual(rejection["gate_instance_id"], self.gate_instance_id)
    self._open(turn_id="turn-2", native_call_id="fresh-call")
    self.assertEqual(
        self._request(
            "GET",
            "/discover",
            lease_id=first_lease,
            request_token=first_token,
        )[0],
        403,
    )
    self.assertEqual(self._request("GET", "/discover")[0], 200)
    self.assertEqual(len(_RecordingUpstreamHandler.calls), 2)

  def test_close_revokes_immediately_and_cleanup_gates_next_open(self):
    lease_id = self._open()
    self.assertEqual(
        self._control("/_control/lease/close", {"lease_id": lease_id})[0],
        200,
    )
    self.assertEqual(self._request("GET", "/discover")[0], 403)
    status, rejection = self._control(
        "/_control/lease/open",
        {
            "run_id": "run-1",
            "sample_id": "sample-1",
            "session_id": "session-1",
            "turn_id": "turn-2",
            "native_call_id": "fresh-call",
        },
    )
    self.assertEqual(status, 409)
    self.assertEqual(rejection["reason_code"], "gate_not_idle")
    self.assertEqual(rejection["state"], "cleanup_pending")
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        200,
    )
    self._open(turn_id="turn-2", native_call_id="fresh-call")

  def test_cleanup_rejects_the_wrong_lease_id(self):
    lease_id = self._open()
    self._control("/_control/lease/close", {"lease_id": lease_id})
    status, _ = self._control(
        "/_control/lease/cleanup-complete", {"lease_id": "0" * 32}
    )
    self.assertEqual(status, 409)

  def test_cleanup_waits_for_an_already_admitted_upstream_request(self):
    lease_id = self._open()
    _RecordingUpstreamHandler.delay_requests = True
    result = {}

    def request_in_thread():
      result["response"] = self._request("GET", "/discover")

    thread = threading.Thread(target=request_in_thread)
    thread.start()
    self.assertTrue(_RecordingUpstreamHandler.request_started.wait(timeout=2))
    self.assertEqual(
        self._control("/_control/lease/close", {"lease_id": lease_id})[0],
        200,
    )
    self.assertEqual(self._request("GET", "/discover")[0], 403)
    drain_status, drain_state = self._control(
        "/_control/lease/cleanup-complete", {"lease_id": lease_id}
    )
    self.assertEqual(drain_status, 409)
    self.assertEqual(drain_state["reason_code"], "cleanup_in_flight")
    self.assertEqual(drain_state["gate_instance_id"], self.gate_instance_id)
    self.assertEqual(drain_state["state"], "cleanup_pending")
    self.assertEqual(drain_state["in_flight"], 1)
    status, drain_state = self._control(
        "/_control/lease/drain-status", {"lease_id": lease_id}
    )
    self.assertEqual(status, 200)
    self.assertFalse(drain_state["drained"])
    self.assertEqual(drain_state["in_flight"], 1)
    _RecordingUpstreamHandler.release_request.set()
    thread.join(timeout=3)
    self.assertFalse(thread.is_alive())
    self.assertEqual(result["response"][0], 200)
    status, drain_state = self._control(
        "/_control/lease/drain-status", {"lease_id": lease_id}
    )
    self.assertEqual(status, 200)
    self.assertTrue(drain_state["drained"])
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        200,
    )

  def test_partial_body_is_in_flight_until_the_bounded_read_ends(self):
    lease_id = self._open()
    connection = socket.create_connection(
        ("127.0.0.1", self.gate.server_port), timeout=2
    )
    connection.sendall(
        (
            "POST /contacts/list_contacts HTTP/1.1\r\n"
            "Host: gate\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: 100\r\n"
            f"X-MultiVerse-OpenClaw-Lease-Id: {lease_id}\r\n"
            "X-MultiVerse-OpenClaw-Lease-Token: "
            f"{self.request_token}\r\n\r\n"
            '{"page_size":'
        ).encode()
    )
    deadline = time.monotonic() + 2
    while self.gate.leases.snapshot().get("in_flight") != 1:
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.01)

    self.assertEqual(
        self._control("/_control/lease/close", {"lease_id": lease_id})[0],
        200,
    )
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        409,
    )
    deadline = time.monotonic() + 2
    while self.gate.leases.snapshot().get("in_flight") != 0:
      self.assertLess(time.monotonic(), deadline)
      time.sleep(0.01)
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        200,
    )
    connection.close()

  def test_terminal_revoke_is_fail_closed(self):
    lease_id = self._open()
    status, body = self._control("/_control/lease/revoke-active", {})
    self.assertEqual(status, 200)
    self.assertEqual(body["state"], "cleanup_pending")
    self.assertEqual(self._request("GET", "/discover")[0], 403)
    self.assertEqual(
        self._control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )[0],
        200,
    )

  def test_seal_requires_idle_and_is_terminal(self):
    lease_id = self._open()
    self.assertEqual(self._control("/_control/seal", {})[0], 409)
    self._close_and_clean(lease_id)
    self.assertEqual(self._control("/_control/seal", {})[0], 200)
    self.assertEqual(self._request("GET", "/discover")[0], 403)
    self.assertEqual(
        self._control(
            "/_control/lease/open",
            {
                "run_id": "run-1",
                "sample_id": "sample-1",
                "session_id": "session-1",
                "turn_id": "turn-2",
                "native_call_id": "fresh-call",
            },
        )[0],
        409,
    )

  def test_lease_token_cannot_authenticate_the_control_plane(self):
    self._open()
    status, _ = self._control(
        "/_control/lease/open",
        {
            "run_id": "run-1",
            "sample_id": "sample-1",
            "session_id": "session-1",
            "turn_id": "turn-1",
            "native_call_id": "fresh-call",
        },
        secret=self.request_token,
    )
    self.assertEqual(status, 403)

  def test_forwards_arguments_unchanged_to_authoritative_multiverse_broker(
      self,
  ):
    self._open()
    status, _ = self._request(
        "POST",
        "/contacts/list_contacts",
        body=json.dumps({
            "file_path": "upload.txt",
            "items": [{"source_path": "nested.txt"}],
            "ordinary_path": "/etc/passwd",
        }).encode(),
        headers={"Content-Type": "application/json"},
    )
    self.assertEqual(status, 200)
    forwarded = json.loads(_RecordingUpstreamHandler.calls[0]["body"])
    self.assertEqual(forwarded["file_path"], "upload.txt")
    self.assertEqual(forwarded["items"][0]["source_path"], "nested.txt")
    self.assertEqual(forwarded["ordinary_path"], "/etc/passwd")

  def test_file_policy_is_not_duplicated_in_the_transport_gate(self):
    self._open()
    status, _ = self._request(
        "POST",
        "/contacts/list_contacts",
        body=b'{"file_path":"../etc/passwd"}',
        headers={"Content-Type": "application/json"},
    )
    self.assertEqual(status, 200)
    self.assertEqual(
        json.loads(_RecordingUpstreamHandler.calls[0]["body"]),
        {"file_path": "../etc/passwd"},
    )

  def test_blocks_unknown_path_query_and_method(self):
    self._open()
    self.assertEqual(self._request("GET", "/openapi.json")[0], 403)
    self.assertEqual(self._request("GET", "/discover/not_allowed")[0], 403)
    self.assertEqual(self._request("GET", "/discover?next=evil")[0], 403)
    self.assertEqual(
        self._request("GET", "/discover/contacts/list_contacts?view=compact")[
            0
        ],
        403,
    )
    self.assertEqual(self._request("PUT", "/discover")[0], 405)
    self.assertEqual(_RecordingUpstreamHandler.calls, [])

  def test_forwards_the_exact_allowlisted_per_tool_discovery_path(self):
    self._open()

    status, response = self._request("GET", "/discover/contacts/list_contacts")

    self.assertEqual(status, 200)
    self.assertEqual(
        response,
        {"method": "GET", "path": "/discover/contacts/list_contacts"},
    )
    self.assertEqual(
        _RecordingUpstreamHandler.calls[0]["path"],
        "/discover/contacts/list_contacts",
    )

  def test_rejects_oversized_non_manifest_max_exact_discovery_response(self):
    self._open()
    # This route need not be the path named by the startup manifest.  Runtime
    # enforcement covers every exact discovery response from an override or
    # otherwise non-certified server, not only the path probed at startup.
    _RecordingUpstreamHandler.response_body_override = (
        b" " * (OPENCLAW_TOOL_RESULT_MAX_CHARS + 1) + b"{}"
    )

    status, response = self._request("GET", "/discover/contacts/get_contact")

    self.assertEqual(status, 502)
    self.assertIn("OpenClaw's limit", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"],
        {
            "version": 2,
            "stage": "discovery_response_oversized",
            "disposition": "unresolved",
            "request_method": "GET",
            "request_class": "discovery",
            "discovery_route_category": "tool",
            "elapsed_time_bucket": ANY,
            "turn_id": "turn-1",
            "native_call_id": self.native_call_id,
        },
    )

  def test_rejects_oversized_root_discovery_response(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = (
        b" " * (OPENCLAW_TOOL_RESULT_MAX_CHARS + 1) + b"{}"
    )

    status, response = self._request("GET", "/discover")

    self.assertEqual(status, 502)
    self.assertIn("OpenClaw's limit", response["detail"])

  def test_rejects_invalid_non_max_exact_discovery_response(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = b""

    status, response = self._request("GET", "/discover/contacts/get_contact")

    self.assertEqual(status, 502)
    self.assertIn("invalid", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["stage"],
        "discovery_response_invalid",
    )

  def test_rejects_non_utf8_exact_discovery_response(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = b'{"value":"\xff"}'

    status, response = self._request("GET", "/discover/contacts/get_contact")

    self.assertEqual(status, 502)
    self.assertIn("invalid", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["stage"],
        "discovery_response_invalid",
    )

  def test_rejects_nonstandard_json_constant_in_exact_discovery(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = b'{"value":NaN}'

    status, response = self._request("GET", "/discover/contacts/get_contact")

    self.assertEqual(status, 502)
    self.assertIn("invalid", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["stage"],
        "discovery_response_invalid",
    )

  def test_short_bounded_discovery_response_is_unresolved_framing_failure(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = b"{}"
    _RecordingUpstreamHandler.response_length_override = 3

    status, response = self._request("GET", "/discover/contacts/get_contact")

    self.assertEqual(status, 502)
    self.assertIn("unavailable", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"],
        {
            "version": 2,
            "stage": "upstream_response_incomplete",
            "disposition": "unresolved",
            "request_method": "GET",
            "request_class": "discovery",
            "discovery_route_category": "tool",
            "elapsed_time_bucket": ANY,
            "turn_id": "turn-1",
            "native_call_id": self.native_call_id,
        },
    )

  def test_forwards_whole_toolset_discovery_within_the_cap(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = b" " * 40_000 + b"{}"

    status, response = self._request("GET", "/discover/contacts")

    self.assertEqual(status, 200)
    self.assertEqual(response, {})
    self.assertEqual(
        _RecordingUpstreamHandler.calls[0]["path"], "/discover/contacts"
    )
    self.assertNotIn("transport_failure", self.gate.leases.snapshot())

  def test_accepts_discovery_response_exactly_at_the_cap(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = (
        b" " * (OPENCLAW_TOOL_RESULT_MAX_CHARS - 2) + b"{}"
    )

    status, response = self._request("GET", "/discover/contacts")

    self.assertEqual(status, 200)
    self.assertEqual(response, {})
    self.assertNotIn("transport_failure", self.gate.leases.snapshot())

  def test_rejects_oversized_whole_toolset_discovery(self):
    self._open()
    _RecordingUpstreamHandler.response_body_override = (
        b" " * (OPENCLAW_TOOL_RESULT_MAX_CHARS + 1) + b"{}"
    )

    status, response = self._request("GET", "/discover/contacts")

    self.assertEqual(status, 502)
    self.assertIn("OpenClaw's limit", response["detail"])
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["stage"],
        "discovery_response_oversized",
    )

  def test_every_discovery_get_shape_is_bounded_defensively(self):
    self.assertTrue(
        MultiVerseGateHandler._bounded_discovery_path("GET", "/discover")
    )
    self.assertTrue(
        MultiVerseGateHandler._bounded_discovery_path(
            "GET", "/discover/contacts"
        )
    )
    self.assertTrue(
        MultiVerseGateHandler._bounded_discovery_path(
            "GET", "/discover/contacts/list_contacts"
        )
    )
    self.assertFalse(
        MultiVerseGateHandler._bounded_discovery_path(
            "POST", "/discover/contacts"
        )
    )
    self.assertFalse(
        MultiVerseGateHandler._bounded_discovery_path(
            "GET", "/discover/contacts/list_contacts/extra"
        )
    )
    self.assertFalse(
        MultiVerseGateHandler._bounded_discovery_path("GET", "/discover/")
    )
    self.assertFalse(
        MultiVerseGateHandler._bounded_discovery_path("GET", "discover")
    )
    self.assertFalse(
        MultiVerseGateHandler._bounded_discovery_path(
            "GET", "/discover//list_contacts"
        )
    )

  def test_late_discovery_disconnect_after_complete_chunk_is_ignored(self):
    chunk_size = openclaw_rest_gate._DOWNSTREAM_DISCOVERY_CHUNK_BYTES
    _RecordingUpstreamHandler.response_body_override = (
        b'{"value":"' + (b"x" * (chunk_size * 2)) + b'"}'
    )
    paths = (
        ("/discover", "root"),
        ("/discover/contacts", "toolset"),
        ("/discover/contacts/list_contacts", "tool"),
    )

    for index, (path, _category) in enumerate(paths):
      for failure_type in (BrokenPipeError, ConnectionResetError):
        with self.subTest(path=path, failure_type=failure_type.__name__):
          native_call_id = f"late-{index}-{failure_type.__name__}"
          self._reset_gate_lease(native_call_id=native_call_id)
          _FaultInjectingGateHandler.configure(
              fail_write_number=2, failure_type=failure_type
          )

          status, data = self._request_allowing_disconnect("GET", path)
          self._wait_for_request_end()

          self.assertEqual(status, 200)
          self.assertEqual(len(data), chunk_size)
          self.assertNotIn("transport_failure", self.gate.leases.snapshot())

  def test_discovery_header_and_first_body_failures_remain_fail_closed(self):
    chunk_size = openclaw_rest_gate._DOWNSTREAM_DISCOVERY_CHUNK_BYTES
    _RecordingUpstreamHandler.response_body_override = (
        b'{"value":"' + (b"x" * (chunk_size * 2)) + b'"}'
    )
    paths = (
        ("/discover", "root"),
        ("/discover/contacts", "toolset"),
        ("/discover/contacts/list_contacts", "tool"),
    )

    for index, (path, category) in enumerate(paths):
      with self.subTest(path=path, stage="headers"):
        self._reset_gate_lease(native_call_id=f"headers-{index}")
        _FaultInjectingGateHandler.configure(
            fail_end_headers=True, failure_type=ConnectionResetError
        )

        status, _ = self._request_allowing_disconnect("GET", path)
        self._wait_for_request_end()

        self.assertIsNone(status)
        failure = self.gate.leases.snapshot()["transport_failure"]
        self.assertEqual(failure["stage"], "downstream_response_headers")
        self._assert_failure_context(
            failure,
            method="GET",
            request_class="discovery",
            discovery_route_category=category,
        )

      with self.subTest(path=path, stage="first_body_write"):
        self._reset_gate_lease(native_call_id=f"first-body-{index}")
        _FaultInjectingGateHandler.configure(
            fail_write_number=1, failure_type=ConnectionResetError
        )

        status, data = self._request_allowing_disconnect("GET", path)
        self._wait_for_request_end()

        self.assertEqual(status, 200)
        self.assertEqual(data, b"")
        failure = self.gate.leases.snapshot()["transport_failure"]
        self.assertEqual(failure["stage"], "downstream_response_body")
        self._assert_failure_context(
            failure,
            method="GET",
            request_class="discovery",
            discovery_route_category=category,
        )

  def test_late_discovery_disconnect_ignores_only_pipe_or_reset(self):
    chunk_size = openclaw_rest_gate._DOWNSTREAM_DISCOVERY_CHUNK_BYTES
    _RecordingUpstreamHandler.response_body_override = (
        b'{"value":"' + (b"x" * (chunk_size * 2)) + b'"}'
    )
    self._reset_gate_lease(native_call_id="late-other-oserror")
    _FaultInjectingGateHandler.configure(
        fail_write_number=2, failure_type=OSError
    )

    status, data = self._request_allowing_disconnect("GET", "/discover")
    self._wait_for_request_end()

    self.assertEqual(status, 200)
    self.assertEqual(len(data), chunk_size)
    failure = self.gate.leases.snapshot()["transport_failure"]
    self.assertEqual(failure["stage"], "downstream_response_body")
    self._assert_failure_context(
        failure,
        method="GET",
        request_class="discovery",
        discovery_route_category="root",
    )

  def test_real_client_reset_after_one_discovery_chunk_is_safe(self):
    chunk_size = openclaw_rest_gate._DOWNSTREAM_DISCOVERY_CHUNK_BYTES
    _RecordingUpstreamHandler.response_body_override = (
        b'{"apis":[{"name":"contacts","tools":["list_contacts"]}],"padding":"'
        + (b"x" * (chunk_size * 3))
        + b'"}'
    )
    self._reset_gate_lease(native_call_id="real-reset")
    _FaultInjectingGateHandler.configure(pause_after_write_number=1)

    client = socket.create_connection(
        ("127.0.0.1", self.gate.server_port), timeout=4
    )
    try:
      request = (
          "GET /discover HTTP/1.1\r\n"
          "Host: 127.0.0.1\r\n"
          f"X-MultiVerse-OpenClaw-Lease-Id: {self.lease_id}\r\n"
          f"X-MultiVerse-OpenClaw-Lease-Token: {self.request_token}\r\n"
          "Connection: close\r\n\r\n"
      ).encode("ascii")
      client.sendall(request)
      self.assertTrue(
          _FaultInjectingGateHandler.completed_write.wait(timeout=2)
      )

      received = bytearray()
      body = b""
      while len(body) < chunk_size:
        response_chunk = client.recv(4096)
        self.assertTrue(response_chunk)
        received.extend(response_chunk)
        header_end = received.find(b"\r\n\r\n")
        if header_end >= 0:
          body = bytes(received[header_end + 4 :])

      status_line = bytes(received).split(b"\r\n", 1)[0]
      self.assertIn(b" 200 ", status_line)
      self.assertIn(b"contacts", body)
      self.assertIn(b"list_contacts", body)

      client.setsockopt(
          socket.SOL_SOCKET,
          socket.SO_LINGER,
          struct.pack("ii", 1, 0),
      )
    finally:
      client.close()
      _FaultInjectingGateHandler.continue_writes.set()

    self._wait_for_request_end()
    self.assertNotIn("transport_failure", self.gate.leases.snapshot())

  def test_post_disconnects_classify_by_delivery_stage(self):
    """A header-stage disconnect stays fail-closed because nothing was delivered.
    A body-stage disconnect after complete headers is a retryable client abort
    of an admitted call and must not block later leases."""
    _RecordingUpstreamHandler.response_body_override = (
        b'{"value":"' + (b"x" * (1024 * 1024 + 32)) + b'"}'
    )
    scenarios = (
        # Admission was recorded before the header write failed: the call
        # executed in MultiVerse, so even a header-stage disconnect is a
        # delivery-only client abort.
        ("headers", True, None, "downstream_client_abort", "transient_infra"),
        (
            "first_body_write",
            False,
            1,
            "downstream_client_abort",
            "transient_infra",
        ),
        (
            "later_body_write",
            False,
            2,
            "downstream_client_abort",
            "transient_infra",
        ),
    )

    for (
        name,
        fail_headers,
        fail_write,
        expected_stage,
        expected_disposition,
    ) in scenarios:
      with self.subTest(stage=name):
        self._reset_gate_lease(native_call_id=f"post-{name}")
        _FaultInjectingGateHandler.configure(
            fail_end_headers=fail_headers,
            fail_write_number=fail_write,
            failure_type=ConnectionResetError,
        )

        self._request_allowing_disconnect(
            "POST",
            "/contacts/list_contacts",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
        self._wait_for_request_end()

        failure = self.gate.leases.snapshot()["transport_failure"]
        self.assertEqual(failure["stage"], expected_stage)
        self.assertEqual(failure["disposition"], expected_disposition)
        self._assert_failure_context(
            failure,
            method="POST",
            request_class="semantic",
            discovery_route_category="none",
        )

  def test_server_rejection_is_forwarded_without_semantic_admission(self):
    self._open()
    _RecordingUpstreamHandler.admission_header = "rejected"
    _RecordingUpstreamHandler.response_status = 422

    status, response = self._request(
        "POST",
        "/contacts/list_contacts",
        body=b"[]",
        headers={"Content-Type": "application/json"},
    )

    self.assertEqual(status, 422)
    self.assertEqual(response["method"], "POST")
    self.assertEqual(self.gate.leases.snapshot()["semantic_call_count"], 0)
    self.assertNotIn("transport_failure", self.gate.leases.snapshot())

  def test_response_header_disconnect_is_a_client_abort_and_preserves_admission(
      self,
  ):
    self._open()

    end_headers_patch = patch.object(
        MultiVerseGateHandler,
        "end_headers",
        side_effect=BrokenPipeError("client closed during response headers"),
    )
    end_headers_patch.start()
    try:
      with self.assertRaises((ConnectionError, http.client.HTTPException)):
        self._request(
            "POST",
            "/contacts/list_contacts",
            body=b"{}",
            headers={"Content-Type": "application/json"},
        )
      deadline = time.monotonic() + 1
      while True:
        if (
            self.gate.leases.snapshot().get("in_flight") == 0
            or time.monotonic() >= deadline
        ):
          break
        time.sleep(0.001)
    finally:
      end_headers_patch.stop()

    snapshot = self.gate.leases.snapshot()
    # Admission survives (the call executed in MultiVerse) and the disconnect
    # after admission is a delivery-only client abort, not an unresolved fault.
    self.assertEqual(snapshot["semantic_call_count"], 1)
    self.assertEqual(
        snapshot["transport_failure"],
        {
            "version": 2,
            "stage": "downstream_client_abort",
            "disposition": "transient_infra",
            "request_method": "POST",
            "request_class": "semantic",
            "discovery_route_category": "none",
            "elapsed_time_bucket": "under_100ms",
            "turn_id": "turn-1",
            "native_call_id": self.native_call_id,
        },
    )
    self._close_and_clean(self.lease_id)
    projection_snapshot = self.gate.leases.projection_snapshot()
    delivery_events = [
        event
        for event in projection_snapshot["events"]
        if event["kind"] == "delivery"
    ]
    self.assertEqual(len(delivery_events), 1, projection_snapshot)
    self.assertEqual(delivery_events[0]["outcome"], "client_aborted")

  def test_missing_server_admission_evidence_fails_closed(self):
    self._open()
    _RecordingUpstreamHandler.admission_header = None

    status, response = self._request(
        "POST",
        "/contacts/list_contacts",
        body=b"{}",
        headers={"Content-Type": "application/json"},
    )

    self.assertEqual(status, 502)
    self.assertIn("admission evidence", response["detail"])
    self.assertEqual(self.gate.leases.snapshot()["semantic_call_count"], 0)
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["stage"],
        "call_admission_invalid",
    )
    self.assertEqual(
        self.gate.leases.snapshot()["transport_failure"]["disposition"],
        "unresolved",
    )

  def test_streams_bodies_beyond_the_removed_data_plane_caps(self):
    self._open()
    request_blob = "r" * (2 * 1024 * 1024)
    response_blob = "s" * (17 * 1024 * 1024)
    request_body = json.dumps({"blob": request_blob}).encode()
    _RecordingUpstreamHandler.response_body_override = json.dumps(
        {"blob": response_blob}
    ).encode()

    status, response = self._request(
        "POST",
        "/contacts/list_contacts",
        body=request_body,
        headers={"Content-Type": "application/json"},
    )

    self.assertEqual(status, 200)
    self.assertEqual(len(response["blob"]), len(response_blob))
    self.assertEqual(
        len(json.loads(_RecordingUpstreamHandler.calls[0]["body"])["blob"]),
        len(request_blob),
    )
    self.assertEqual(self.gate.leases.snapshot()["semantic_call_count"], 1)

  def test_policy_shape_and_versions_are_exact(self):
    raw = json.loads(self.allowlist.read_text(encoding="utf-8"))
    raw["nextCursor"] = "unexpected-library-drift"
    self.allowlist.write_text(json.dumps(raw), encoding="utf-8")
    with self.assertRaisesRegex(ValueError, "unsupported shape"):
      load_policy(
          str(self.allowlist),
          upstream_host="127.0.0.1",
          upstream_port=1,
          control_key=self.control_key,
      )

  def test_policy_rejects_paths_deeper_than_exact_tool_discovery(self):
    raw = json.loads(self.allowlist.read_text(encoding="utf-8"))
    raw["get"].append("/discover/contacts/list_contacts/extra")
    self.allowlist.write_text(json.dumps(raw), encoding="utf-8")

    with self.assertRaisesRegex(ValueError, "unsafe allowlist path"):
      load_policy(
          str(self.allowlist),
          upstream_host="127.0.0.1",
          upstream_port=1,
          control_key=self.control_key,
      )

  def test_policy_accepts_whole_toolset_discovery_get(self):
    policy = load_policy(
        str(self.allowlist),
        upstream_host="127.0.0.1",
        upstream_port=1,
        control_key=self.control_key,
    )

    self.assertIn("/discover/contacts", policy.get_paths)

  def test_policy_rejects_partial_whole_mode_and_extra_route(self):
    original = json.loads(self.allowlist.read_text(encoding="utf-8"))
    partial_whole = json.loads(json.dumps(original))
    partial_whole["get"].extend([
        "/discover/calendar",
        "/discover/calendar/list_events",
    ])
    partial_whole["post"].append("/calendar/list_events")
    partial_whole["filesystem_arguments"]["/calendar/list_events"] = []
    partial_whole["get"].remove("/discover/calendar")

    extra_route = json.loads(json.dumps(original))
    extra_route["get"].append("/discover/unknown")

    for label, raw in (
        ("missing-one-whole-toolset-route", partial_whole),
        ("extra-unknown-route", extra_route),
    ):
      with self.subTest(label=label):
        self.allowlist.write_text(json.dumps(raw), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "exactly match"):
          load_policy(
              str(self.allowlist),
              upstream_host="127.0.0.1",
              upstream_port=1,
              control_key=self.control_key,
          )

  def test_exact_mode_policy_blocks_whole_toolset_discovery(self):
    self.gate.shutdown()
    self.gate.server_close()
    raw = json.loads(self.allowlist.read_text(encoding="utf-8"))
    raw["get"].remove("/discover/contacts")
    self.allowlist.write_text(json.dumps(raw), encoding="utf-8")
    policy = load_policy(
        str(self.allowlist),
        upstream_host="127.0.0.1",
        upstream_port=self.upstream.server_port,
        control_key=self.control_key,
        request_read_timeout_seconds=0.2,
    )
    self.gate = MultiVerseGateServer(("127.0.0.1", 0), policy)
    self.gate_thread = threading.Thread(
        target=self.gate.serve_forever, daemon=True
    )
    self.gate_thread.start()

    self._open()
    self.assertEqual(self._request("GET", "/discover/contacts")[0], 403)
    self.assertEqual(
        self._request("GET", "/discover/contacts/list_contacts")[0], 200
    )

  def test_policy_rejects_three_segment_non_discovery_paths(self):
    raw = json.loads(self.allowlist.read_text(encoding="utf-8"))
    raw["get"].append("/contacts/list_contacts/extra")
    self.allowlist.write_text(json.dumps(raw), encoding="utf-8")

    with self.assertRaisesRegex(ValueError, "only exact discovery"):
      load_policy(
          str(self.allowlist),
          upstream_host="127.0.0.1",
          upstream_port=1,
          control_key=self.control_key,
      )


if __name__ == "__main__":
  unittest.main()


class TestClientAbortedDeliveryEvidence(unittest.TestCase):
  """A disconnect while streaming an admitted semantic response must not
  latch attempt_incomplete or block later leases."""

  def _admitted_attempt(self, delivery):
    from multiverse.harnesses.openclaw.projection import SIDE_EFFECT_NONE

    leases = LeaseRegistry(30)
    first = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="native-1",
        native_call_id="native-1",
    )
    handler_id = leases.start_handler()
    self.assertTrue(leases.classify_handler(handler_id, data_plane=True))
    context = leases.begin_request(first["lease_id"], first["request_token"])
    self.assertIsNotNone(context)
    gate_call_id = "c" * 32
    leases.record_request_commit(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        side_effect_class=SIDE_EFFECT_NONE,
    )
    leases.record_admission(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome="recorded",
    )
    leases.response_barrier(handler_id, reason="final_response")
    leases.record_delivery(
        context,
        handler_id=handler_id,
        gate_call_id=gate_call_id,
        outcome=delivery,
    )
    leases.end_request()
    leases.finish_handler(handler_id)
    leases.close(first["lease_id"])
    leases.cleanup_complete(first["lease_id"])
    return leases

  def test_client_aborted_delivery_keeps_later_leases_admissible(self):
    leases = self._admitted_attempt("client_aborted")

    second = leases.open(
        run_id="run",
        sample_id="sample",
        session_id="session",
        turn_id="native-2",
        native_call_id="native-2",
    )

    self.assertIn("lease_id", second)

  def test_reset_delivery_still_latches_incomplete_evidence(self):
    from multiverse.harnesses.openclaw.rest_gate import LeaseStateError

    leases = self._admitted_attempt("reset")

    with self.assertRaises(LeaseStateError) as raised:
      leases.open(
          run_id="run",
          sample_id="sample",
          session_id="session",
          turn_id="native-2",
          native_call_id="native-2",
      )

    self.assertEqual(raised.exception.reason_code, "evidence_not_admissible")
