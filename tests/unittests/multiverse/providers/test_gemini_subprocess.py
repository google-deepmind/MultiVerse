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

"""Tests for the Gemini worker subprocess."""

import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
import os
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from google.genai import errors
from google.genai import types

from multiverse.credentials.rotation import is_google_quota_403
from multiverse.credentials.rotation import is_rotatable_error
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
import multiverse.providers.gemini_client as gemini_client
import multiverse.providers.gemini_worker as gemini_worker
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import SystemMessage
from multiverse.utils import model_utils
from multiverse.utils.deadline import deadline_after
from multiverse.utils.deadline import scoped_deadline
from multiverse.utils.model_utils import is_retryable_transient


def _response_payload(*, with_tool=False):
  parts = [
      types.Part(
          text="private reasoning",
          thought=True,
          thought_signature=b"\xab\xcd",
      ),
      types.Part(text="done"),
  ]
  if with_tool:
    parts.append(
        types.Part(
            function_call=types.FunctionCall(
                id="provider-id",
                name="lookup",
                args={"q": "x"},
            ),
            thought_signature=b"\x01\x02",
        )
    )
  response = types.GenerateContentResponse(
      candidates=[
          types.Candidate(
              content=types.Content(role="model", parts=parts),
              finish_reason=types.FinishReason.STOP,
          )
      ],
      usage_metadata=types.GenerateContentResponseUsageMetadata(
          prompt_token_count=3,
          candidates_token_count=4,
          total_token_count=7,
      ),
  )
  return response.model_dump(
      mode="json",
      exclude_none=True,
      exclude={"sdk_http_response", "parsed"},
  )


def _success_bytes(response=None):
  return json.dumps({
      "protocol_version": gemini_client._WORKER_PROTOCOL_VERSION,
      "ok": True,
      "response": response if response is not None else {},
  }).encode()


class _FakeProcess:

  def __init__(
      self,
      *,
      output=b"",
      stderr_output=b"",
      exit_code=0,
      communicate_error=None,
      wait_timeouts=0,
  ):
    self.output = output
    self.stderr_output = stderr_output
    self.exit_code = exit_code
    self.communicate_error = communicate_error
    self.wait_timeouts = wait_timeouts
    self.returncode = None
    self.stdin = io.BytesIO()
    self.stdout = None
    self.stderr = None
    self.output_file = None
    self.events = []
    self.communicate_input = None

  def communicate(self, *, input, timeout):
    self.events.append(("communicate", timeout))
    self.communicate_input = input
    if self.communicate_error is not None:
      raise self.communicate_error
    self.output_file.write(self.output)
    self.output_file.flush()
    self.returncode = self.exit_code
    return (None, None)

  def poll(self):
    return self.returncode

  def terminate(self):
    self.events.append(("terminate", None))

  def kill(self):
    self.events.append(("kill", None))

  def wait(self, timeout=None):
    self.events.append(("wait", timeout))
    if self.wait_timeouts:
      self.wait_timeouts -= 1
      raise subprocess.TimeoutExpired(cmd="fake", timeout=timeout)
    if self.returncode is None:
      self.returncode = -9 if any(e[0] == "kill" for e in self.events) else -15
    return self.returncode


def _patch_popen(testcase, process):

  def _popen(*args, **kwargs):
    testcase.popen_args = args
    testcase.popen_kwargs = kwargs
    process.output_file = kwargs["stdout"]
    remaining = memoryview(process.stderr_output)
    while remaining:
      written = os.write(kwargs["stderr"], remaining)
      remaining = remaining[written:]
    return process

  return mock.patch.object(
      gemini_client.subprocess, "Popen", side_effect=_popen
  )


class GeminiStructuredAuthWireTest(unittest.TestCase):

  @staticmethod
  def _permission_denied(*, reason=None):
    details = []
    if reason is not None:
      details.append({
          "@type": "type.googleapis.com/google.rpc.ErrorInfo",
          "reason": reason,
      })
    return errors.ClientError(
        403,
        {
            "error": {
                "code": 403,
                "status": "PERMISSION_DENIED",
                "message": "rejected",
                "details": details,
            }
        },
    )

  def test_worker_emits_only_allowlisted_structured_auth_code(self):
    provider_error = errors.ClientError(
        400,
        {
            "error": {
                "code": 400,
                "status": "API_KEY_INVALID",
                "message": "rejected",
            }
        },
    )

    envelope = gemini_worker._error_envelope(provider_error)

    self.assertEqual(envelope["error"]["auth_code"], "API_KEY_INVALID")

  def test_invalid_key_survives_worker_round_trip_as_setup_infra(self):
    provider_error = errors.ClientError(
        400,
        {
            "error": {
                "code": 400,
                "status": "API_KEY_INVALID",
                "message": "rejected",
            }
        },
    )
    dto = gemini_worker._error_envelope(provider_error)["error"]

    remote_error = gemini_client._remote_error_from_dto(dto)
    disposition = provider_infra_disposition_from_exception(
        remote_error, provider="gemini"
    )

    self.assertEqual(
        disposition,
        {
            "disposition": "setup_infra",
            "error_kind": "authentication",
            "provider": "gemini",
            "http_status": 400,
            "phase": "model_call",
            "provider_reason": "api_key_invalid",
        },
    )

  def test_terminal_permission_reason_survives_worker_round_trip(self):
    dto = gemini_worker._error_envelope(
        self._permission_denied(reason="SERVICE_DISABLED")
    )["error"]

    self.assertEqual(dto["auth_code"], "SERVICE_DISABLED")
    remote_error = gemini_client._remote_error_from_dto(dto)

    self.assertFalse(is_google_quota_403(remote_error))
    self.assertEqual(
        provider_infra_disposition_from_exception(
            remote_error, provider="gemini"
        ),
        {
            "disposition": "setup_infra",
            "error_kind": "authentication",
            "provider": "gemini",
            "http_status": 403,
            "phase": "model_call",
            "provider_reason": "service_disabled",
        },
    )

  def test_generic_permission_403_is_retryable_after_worker_round_trip(self):
    dto = gemini_worker._error_envelope(self._permission_denied())["error"]

    remote_error = gemini_client._remote_error_from_dto(dto)

    self.assertTrue(is_google_quota_403(remote_error))
    outcome = SimpleNamespace(exception=lambda: remote_error)
    self.assertFalse(
        model_utils.custom_stop()(
            SimpleNamespace(outcome=outcome, attempt_number=1)
        )
    )
    self.assertTrue(
        model_utils.custom_stop()(
            SimpleNamespace(
                outcome=outcome,
                attempt_number=model_utils.RETRY_POLICY_ATTEMPTS,
            )
        )
    )
    self.assertEqual(
        provider_infra_disposition_from_exception(
            remote_error, provider="gemini"
        ),
        {
            "disposition": "setup_infra",
            "error_kind": "quota_permission_exhausted",
            "provider": "gemini",
            "http_status": 403,
            "phase": "model_call",
            "provider_reason": "permission_denied",
        },
    )

  def test_message_only_auth_phrase_has_no_classification_authority(self):
    provider_error = errors.ClientError(
        400,
        {"error": {"code": 400, "message": "API_KEY_INVALID"}},
    )
    dto = gemini_worker._error_envelope(provider_error)["error"]

    self.assertIsNone(dto["auth_code"])
    remote_error = gemini_client._remote_error_from_dto(dto)
    self.assertIsNone(
        provider_infra_disposition_from_exception(
            remote_error, provider="gemini"
        )
    )

  def test_unknown_auth_code_is_rejected_as_worker_protocol_infra(self):
    remote_error = gemini_client._remote_error_from_dto({
        "module": "google.genai.errors",
        "type": "ClientError",
        "message": "rejected",
        "status_code": None,
        "code": 400,
        "auth_code": "MODEL_SUPPLIED_AUTHISH_TEXT",
        "infra": False,
    })

    self.assertIsInstance(
        remote_error, gemini_client.GeminiWorkerConnectionError
    )
    self.assertIn("malformed remote auth_code", str(remote_error))


class GeminiProcessLifecycleTest(unittest.TestCase):

  def _request(self):
    return {"api_key": "secret-key", "payload": "x"}

  def test_credentials_are_stdin_only_and_no_shell_is_used(self):
    process = _FakeProcess(output=_success_bytes())
    with _patch_popen(self, process):
      self.assertEqual(
          gemini_client._run_worker_process(
              self._request(), deadline_seconds=2
          ),
          {},
      )

    command = self.popen_args[0]
    self.assertEqual(
        command,
        [
            gemini_client.sys.executable,
            "-m",
            gemini_client._WORKER_MODULE,
        ],
    )
    self.assertNotIn("secret-key", " ".join(command))
    self.assertNotIn("shell", self.popen_kwargs)
    self.assertIs(self.popen_kwargs["stdin"], subprocess.PIPE)
    # Child stderr goes to a raw OS pipe drained into a fixed-size tail. It is
    # neither discarded nor handed to communicate() as an unbounded PIPE.
    self.assertIsNot(self.popen_kwargs["stderr"], subprocess.PIPE)
    self.assertIsNot(self.popen_kwargs["stderr"], None)
    self.assertIsInstance(self.popen_kwargs["stderr"], int)
    self.assertTrue(self.popen_kwargs["start_new_session"])
    self.assertEqual(
        self.popen_kwargs["cwd"], gemini_client._WORKER_IMPORT_ROOT
    )
    self.assertEqual(
        json.loads(process.communicate_input)["api_key"], "secret-key"
    )

  def test_worker_import_does_not_depend_on_parent_cwd(self):
    fixture_module = (
        "tests.unittests.multiverse.providers.gemini_hanging_worker_fixture"
    )
    previous_cwd = os.getcwd()
    try:
      with tempfile.TemporaryDirectory() as scratch:
        os.chdir(scratch)
        with mock.patch.object(gemini_client, "_WORKER_MODULE", fixture_module):
          response = gemini_client._run_worker_process(
              {"return_success": True}, deadline_seconds=5
          )
    finally:
      os.chdir(previous_cwd)
    self.assertEqual(response, {})

  def test_deadline_terminates_then_kills_and_reaps_before_timeout(self):
    process = _FakeProcess(
        stderr_output=b"worker reached generate_content",
        communicate_error=subprocess.TimeoutExpired(cmd="worker", timeout=0.1),
        wait_timeouts=1,
    )
    with _patch_popen(self, process):
      with self.assertRaises(gemini_client.GeminiWorkerDeadlineError) as ctx:
        gemini_client._run_worker_process(self._request(), deadline_seconds=0.1)

    event_names = [event[0] for event in process.events]
    self.assertLess(event_names.index("terminate"), event_names.index("kill"))
    self.assertEqual(process.returncode, -9)
    self.assertGreaterEqual(event_names.count("wait"), 2)
    self.assertIn("worker reached generate_content", str(ctx.exception))
    self.assertTrue(is_retryable_transient(ctx.exception))
    self.assertFalse(is_rotatable_error(ctx.exception))

  def test_stderr_capture_is_storage_bounded_and_keeps_only_tail(self):
    capture = gemini_client._BoundedStderrCapture(1024)
    payload = b"discard-me:" + (b"x" * (2 * 1024 * 1024)) + b":kept-end"
    try:
      remaining = memoryview(payload)
      while remaining:
        written = os.write(capture.child_fd, remaining)
        remaining = remaining[written:]
      capture.close_parent_writer()
      capture.finish()
    finally:
      capture.finish()

    self.assertLessEqual(len(capture._tail), 1024)
    self.assertFalse(capture._thread.is_alive())
    tail = capture.tail_text(2000)
    self.assertNotIn("discard-me", tail)
    self.assertTrue(tail.endswith(":kept-end"))

  def test_nonzero_exit_reports_redacted_stderr_tail(self):
    process = _FakeProcess(
        exit_code=1,
        stderr_output=b"worker import failed with secret-key",
    )
    with _patch_popen(self, process):
      with self.assertRaises(gemini_client.GeminiWorkerConnectionError) as ctx:
        gemini_client._run_worker_process(self._request(), deadline_seconds=1)

    message = str(ctx.exception)
    self.assertIn("worker import failed", message)
    self.assertIn("[REDACTED_CREDENTIAL]", message)
    self.assertNotIn("secret-key", message)

  def test_stderr_capture_stops_if_descendant_keeps_writer_open(self):
    with mock.patch.object(
        gemini_client, "_WORKER_STDERR_DRAIN_JOIN_SECONDS", 0.05
    ):
      capture = gemini_client._BoundedStderrCapture(1024)
      inherited_writer = os.dup(capture.child_fd)
      try:
        capture.close_parent_writer()
        started = time.monotonic()
        capture.finish()
        elapsed = time.monotonic() - started
      finally:
        os.close(inherited_writer)
        capture.finish()
    self.assertLess(elapsed, 0.5)
    self.assertFalse(capture._thread.is_alive())

  def test_base_exception_also_terminates_and_reaps(self):
    process = _FakeProcess(communicate_error=KeyboardInterrupt("stop"))
    with _patch_popen(self, process):
      with self.assertRaises(KeyboardInterrupt):
        gemini_client._run_worker_process(self._request(), deadline_seconds=1)
    self.assertIn(("terminate", None), process.events)
    self.assertIsNotNone(process.returncode)

  def test_real_hung_process_is_killed_reaped_and_returns_promptly(self):
    fixture_module = (
        "tests.unittests.multiverse.providers.gemini_hanging_worker_fixture"
    )
    with tempfile.TemporaryDirectory() as tmp:
      pid_path = os.path.join(tmp, "worker.pid")
      started = time.monotonic()
      with (
          mock.patch.object(gemini_client, "_WORKER_MODULE", fixture_module),
          mock.patch.object(
              gemini_client, "_PROCESS_TERMINATE_GRACE_SECONDS", 0.2
          ),
          mock.patch.object(gemini_client, "_PROCESS_KILL_GRACE_SECONDS", 0.2),
      ):
        with self.assertRaises(gemini_client.GeminiWorkerDeadlineError) as ctx:
          gemini_client._run_worker_process(
              {
                  "pid_path": pid_path,
                  "stderr_bytes": 2 * 1024 * 1024,
                  "stderr_marker": "REAL-TAIL-MARKER",
              },
              deadline_seconds=0.3,
          )
      elapsed = time.monotonic() - started
      self.assertLess(elapsed, 2.0)
      with open(pid_path, encoding="utf-8") as handle:
        pid = int(handle.read())
      with self.assertRaises(ProcessLookupError):
        os.kill(pid, 0)
      self.assertIn("REAL-TAIL-MARKER", str(ctx.exception))

  def test_real_chatty_process_cannot_deadlock_stderr_pipe(self):
    fixture_module = (
        "tests.unittests.multiverse.providers.gemini_hanging_worker_fixture"
    )
    with mock.patch.object(gemini_client, "_WORKER_MODULE", fixture_module):
      response = gemini_client._run_worker_process(
          {
              "stderr_bytes": 2 * 1024 * 1024,
              "stderr_marker": "REAL-SUCCESS-MARKER",
              "return_success": True,
          },
          deadline_seconds=5,
      )
    self.assertEqual(response, {})

  def test_unreaped_after_kill_is_bounded_and_non_retryable(self):
    process = _FakeProcess(
        communicate_error=subprocess.TimeoutExpired(cmd="worker", timeout=0.1),
        wait_timeouts=2,
    )
    with (
        _patch_popen(self, process),
        mock.patch.object(
            gemini_client, "_PROCESS_TERMINATE_GRACE_SECONDS", 0.1
        ),
        mock.patch.object(gemini_client, "_PROCESS_KILL_GRACE_SECONDS", 0.1),
    ):
      with self.assertRaises(gemini_client.GeminiWorkerUnreapedError) as ctx:
        gemini_client._run_worker_process(self._request(), deadline_seconds=0.1)
    self.assertIn("refusing a retry", str(ctx.exception))
    self.assertFalse(is_retryable_transient(ctx.exception))

  def test_process_start_failure_is_retryable_infra(self):
    with mock.patch.object(
        gemini_client.subprocess,
        "Popen",
        side_effect=OSError("cannot exec"),
    ):
      with self.assertRaises(gemini_client.GeminiWorkerConnectionError) as ctx:
        gemini_client._run_worker_process(self._request(), deadline_seconds=1)
    self.assertIn("transient_infra", str(ctx.exception))
    self.assertTrue(is_retryable_transient(ctx.exception))

  def test_malformed_and_oversized_outputs_are_retryable_infra(self):
    for output, limit in ((b"not-json", None), (_success_bytes(), 2)):
      process = _FakeProcess(output=output)
      limit_patch = (
          mock.patch.object(gemini_client, "_MAX_WORKER_OUTPUT_BYTES", limit)
          if limit is not None
          else mock.patch.object(
              gemini_client,
              "_MAX_WORKER_OUTPUT_BYTES",
              gemini_client._MAX_WORKER_OUTPUT_BYTES,
          )
      )
      with (
          self.subTest(output=output[:20]),
          _patch_popen(self, process),
          limit_patch,
      ):
        with self.assertRaises(
            gemini_client.GeminiWorkerConnectionError
        ) as ctx:
          gemini_client._run_worker_process(self._request(), deadline_seconds=1)
        self.assertTrue(is_retryable_transient(ctx.exception))

  def test_malformed_error_envelope_is_retryable_infra(self):
    raw = json.dumps({
        "protocol_version": gemini_client._WORKER_PROTOCOL_VERSION,
        "ok": False,
        "error": {
            "module": "google.genai.errors",
            "type": "ClientError",
            "message": "provider-looking text",
            "status_code": 400,
            "code": 400,
            # A real worker always emits a Boolean. Missing/mistyped protocol
            # metadata must never become a non-retryable provider verdict.
            "infra": "false",
        },
    }).encode()
    with self.assertRaises(gemini_client.GeminiWorkerConnectionError) as ctx:
      gemini_client._decode_worker_response(raw, 0)
    self.assertTrue(is_retryable_transient(ctx.exception))


class GeminiWorkerDtoTest(unittest.TestCase):

  def _request(self):
    content = types.Content(
        role="user",
        parts=[
            types.Part(text="hello", thought_signature=b"\xab\xcd"),
        ],
    )
    config = types.GenerateContentConfig(
        temperature=0.7,
        system_instruction="system",
        tools=[
            types.Tool(
                function_declarations=[
                    types.FunctionDeclaration(
                        name="lookup",
                        parameters_json_schema={"type": "object"},
                    )
                ]
            )
        ],
    )
    return {
        "protocol_version": gemini_worker.PROTOCOL_VERSION,
        "api_key": "key",
        "timeout_ms": 1234,
        "model_name": "gemini-x",
        "contents": [content.model_dump(mode="json", exclude_none=True)],
        "config": config.model_dump(mode="json", exclude_none=True),
    }

  def test_ai_studio_dto_round_trip_preserves_signatures_and_response(self):
    sdk_client = mock.MagicMock()
    sdk_client.models.generate_content.return_value = (
        types.GenerateContentResponse.model_validate(
            _response_payload(with_tool=True)
        )
    )
    with (
        mock.patch.dict(os.environ, {"GOOGLE_GENAI_USE_VERTEXAI": "true"}),
        mock.patch.object(
            gemini_worker.genai, "Client", return_value=sdk_client
        ) as constructor,
    ):
      envelope = gemini_worker.execute_request(self._request())
      self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", os.environ)

    self.assertTrue(envelope["ok"])
    options = constructor.call_args.kwargs["http_options"]
    self.assertEqual(options.timeout, 1234)
    self.assertIs(constructor.call_args.kwargs["vertexai"], False)
    self.assertEqual(constructor.call_args.kwargs["api_key"], "key")
    sent_content = sdk_client.models.generate_content.call_args.kwargs[
        "contents"
    ][0]
    self.assertEqual(sent_content.parts[0].thought_signature, b"\xab\xcd")
    restored = types.GenerateContentResponse.model_validate(
        envelope["response"]
    )
    self.assertEqual(
        restored.candidates[0].content.parts[2].thought_signature,
        b"\x01\x02",
    )
    self.assertEqual(restored.usage_metadata.total_token_count, 7)
    self.assertEqual(restored.candidates[0].finish_reason.name, "STOP")
    sdk_client.close.assert_called_once_with()

  def test_vertex_request_fields_are_rejected(self):
    for field, value in (
        ("use_vertex", True),
        ("vertex_project", "project"),
        ("vertex_location", "global"),
    ):
      with self.subTest(field=field):
        request = self._request()
        request[field] = value
        with self.assertRaisesRegex(ValueError, "unsupported Vertex fields"):
          gemini_worker.execute_request(request)

  def test_other_protocol_version_is_rejected(self):
    request = self._request()
    request["protocol_version"] = 1
    with self.assertRaisesRegex(ValueError, "unsupported.*protocol"):
      gemini_worker.execute_request(request)

  def test_blank_ai_studio_key_is_rejected(self):
    request = self._request()
    request["api_key"] = ""
    with self.assertRaisesRegex(ValueError, "no API key"):
      gemini_worker.execute_request(request)


class GeminiParentContractTest(unittest.TestCase):

  def test_recent_gemini_flash_worker_reasoning_and_sampling(
      self,
  ):
    for minor in (6, 7, 8):
      with self.subTest(model=f"gemini-3.{minor}-flash"):
        client = gemini_client.GeminiClient(
            api_keys=["key"],
            model_name=f"gemini-3.{minor}-flash",
            temperature=None,
            supports_thinking=True,
            thinking_level="HIGH",
            max_tokens=65536,
        )
        with mock.patch.object(
            gemini_client,
            "_run_worker_process",
            return_value=_response_payload(),
        ) as run:
          client.invoke([HumanMessage(content="hello")])

        config = run.call_args.args[0]["config"]
        self.assertTrue({"temperature", "top_p", "top_k"}.isdisjoint(config))
        self.assertEqual(config["max_output_tokens"], 65536)
        self.assertEqual(
            config["thinking_config"],
            {"include_thoughts": True, "thinking_level": "HIGH"},
        )

  def test_gemini_default_sampling_and_no_output_cap(self):
    client = gemini_client.GeminiClient(
        api_keys=["key"], model_name="gemini-3.5-flash"
    )
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        return_value=_response_payload(),
    ) as run:
      client.invoke([HumanMessage(content="hello")])
    config = run.call_args.args[0]["config"]
    self.assertEqual(config["temperature"], 1.0)
    self.assertNotIn("max_output_tokens", config)

  def test_parent_caps_transport_and_killable_worker_by_owner_deadline(self):
    client = gemini_client.GeminiClient(
        api_keys=["key"],
        model_name="gemini-x",
    )
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        return_value=_response_payload(),
    ) as run:
      with scoped_deadline(deadline_after(0.2)):
        client.invoke([HumanMessage(content="hello")])

    request = run.call_args.args[0]
    outer_timeout = run.call_args.kwargs["deadline_seconds"]
    self.assertGreater(request["timeout_ms"], 0)
    self.assertLessEqual(request["timeout_ms"], 200)
    self.assertGreater(outer_timeout, 0)
    self.assertLessEqual(outer_timeout, 0.2)

  def test_parent_preserves_parse_contract_across_json_boundary(self):
    client = gemini_client.GeminiClient(
        api_keys=["key"],
        model_name="gemini-x",
    )
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        return_value=_response_payload(with_tool=True),
    ) as run:
      result = client.invoke([
          SystemMessage(content="system"),
          HumanMessage(content="hello"),
      ])

    request = run.call_args.args[0]
    self.assertEqual(
        request["protocol_version"], gemini_client._WORKER_PROTOCOL_VERSION
    )
    self.assertEqual(request["api_key"], "key")
    self.assertTrue(
        {"use_vertex", "vertex_project", "vertex_location"}.isdisjoint(request)
    )
    self.assertEqual(request["config"]["system_instruction"], "system")
    self.assertEqual(result.content[0]["type"], "thinking")
    self.assertEqual(
        result.content[0]["signature"],
        base64.b64encode(b"\xab\xcd").decode(),
    )
    self.assertEqual(result.content[1]["text"], "done")
    self.assertEqual(result.tool_calls[0]["name"], "lookup")
    self.assertEqual(
        result.tool_calls[0]["signature"],
        base64.b64encode(b"\x01\x02").decode(),
    )
    self.assertEqual(result.usage_metadata["total_tokens"], 7)
    self.assertEqual(result.finish_reason, "STOP")

  def test_concurrent_parses_get_unique_tool_call_ids(self):
    """The thread-safe call-counter fallback must still mint distinct ids
    for responses that carry no provider-issued id -- an id present on the
    canned response would otherwise be reused verbatim by both concurrent
    parses of this same fixture, which is correct once a provider id
    exists but defeats this test's actual target (counter thread-safety)."""
    client = gemini_client.GeminiClient(
        api_keys=["key"],
        model_name="gemini-x",
    )
    payload = _response_payload(with_tool=True)
    del payload["candidates"][0]["content"]["parts"][2]["function_call"]["id"]
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        return_value=payload,
    ):
      with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                lambda _: client.invoke([HumanMessage(content="hello")]),
                range(2),
            )
        )
    ids = [result.tool_calls[0]["id"] for result in results]
    self.assertEqual(len(set(ids)), 2)

  def test_concurrent_explicit_system_instructions_do_not_cross_contaminate(
      self,
  ):
    client = gemini_client.GeminiClient(
        api_keys=["key"],
        model_name="gemini-x",
    )
    barrier = threading.Barrier(2)
    seen = []
    seen_lock = threading.Lock()

    def _run(request, **kwargs):
      del kwargs
      with seen_lock:
        seen.append(request["config"]["system_instruction"])
      barrier.wait(timeout=2)
      return _response_payload()

    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        side_effect=_run,
    ):
      with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                client.invoke,
                [
                    SystemMessage(content=instruction),
                    HumanMessage(content="hello"),
                ],
            )
            for instruction in ("system-a", "system-b")
        ]
        for future in futures:
          future.result(timeout=3)
    self.assertCountEqual(seen, ["system-a", "system-b"])

  def test_provider_error_rotates_exact_key_before_generic_retry(self):
    client = gemini_client.GeminiClient(
        api_keys=["k1", "k2"],
        model_name="gemini-x",
    )
    error = gemini_client._remote_error_from_dto({
        "module": "google.genai.errors",
        "type": "ClientError",
        "message": "quota exhausted",
        "status_code": 429,
        "code": "RESOURCE_EXHAUSTED",
        "infra": False,
    })
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        side_effect=error,
    ):
      with self.assertRaises(gemini_client.GeminiWorkerRemoteError):
        client.invoke([HumanMessage(content="hello")])
    self.assertEqual(client._current_key, "k2")
    self.assertTrue(error._multiverse_key_rotation_handled)
    self.assertIn("RESOURCE_EXHAUSTED", str(error))

  def test_remote_context_overflow_retains_scoreable_terminal_type(self):
    error = gemini_client._remote_error_from_dto({
        "module": "google.genai.errors",
        "type": "ClientError",
        "message": (
            "400 INVALID_ARGUMENT. The input token count exceeds the maximum"
            " number of tokens allowed 1048576."
        ),
        "status_code": None,
        "code": 400,
        "infra": False,
    })

    self.assertIsInstance(error, ScoreableModelError)
    self.assertEqual(error.error_kind, "context_window")

  def test_other_remote_invalid_argument_remains_unclassified(self):
    error = gemini_client._remote_error_from_dto({
        "module": "google.genai.errors",
        "type": "ClientError",
        "message": "400 INVALID_ARGUMENT. Tool schema is invalid.",
        "status_code": None,
        "code": 400,
        "infra": False,
    })

    self.assertIsInstance(error, gemini_client.GeminiWorkerRemoteError)

  def test_local_deadline_never_rotates_even_if_stderr_mentions_quota(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    client = gemini_client.GeminiClient(
        api_keys=["k1", "k2"],
        model_name="gemini-x",
    )
    error = gemini_client.GeminiWorkerDeadlineError(
        "worker timed out; stderr tail: 429 RESOURCE_EXHAUSTED"
    )
    with mock.patch.object(
        gemini_client,
        "_run_worker_process",
        side_effect=error,
    ):
      with self.assertRaises(gemini_client.GeminiWorkerDeadlineError):
        client.invoke([HumanMessage(content="hello")])

    self.assertEqual(client._current_key, "k1")
    self.assertFalse(hasattr(error, "_multiverse_key_rotation_handled"))
    _maybe_swap_key(client, error)
    self.assertEqual(client._current_key, "k1")
    self.assertTrue(is_retryable_transient(error))
    self.assertFalse(is_rotatable_error(error))

  def test_remote_transport_types_keep_retry_semantics(self):
    cases = (
        ("httpx", "ConnectError"),
        ("httpx", "RemoteProtocolError"),
        ("httpx", "ReadError"),
    )
    for remote_module, remote_type in cases:
      with self.subTest(
          remote_module=remote_module,
          remote_type=remote_type,
      ):
        error = gemini_client._remote_error_from_dto({
            "module": remote_module,
            "type": remote_type,
            "message": "transport failed",
            "status_code": None,
            "code": None,
            "infra": False,
        })
        self.assertIsInstance(
            error,
            gemini_client.GeminiWorkerRemoteConnectionError,
        )
        self.assertTrue(is_retryable_transient(error))

  def test_remote_transport_timeout_retries_without_rotating_key(self):
    error = gemini_client._remote_error_from_dto({
        "module": "httpx",
        "type": "ReadTimeout",
        "message": "request timed out",
        "status_code": None,
        "code": None,
        "infra": False,
    })
    self.assertIsInstance(error, gemini_client.GeminiWorkerRemoteTimeout)
    self.assertTrue(is_retryable_transient(error))
    self.assertFalse(is_rotatable_error(error))

  def test_string_provider_code_remains_rotation_classifiable(self):
    error = gemini_client._remote_error_from_dto({
        "module": "google.genai.errors",
        "type": "ServerError",
        "message": "try again",
        "status_code": None,
        "code": "RESOURCE_EXHAUSTED",
        "infra": False,
    })
    self.assertTrue(is_rotatable_error(error))

  def test_no_uncancellable_thread_registry_or_global_gate_remains(self):
    self.assertFalse(hasattr(gemini_client, "_STALLED_WORKERS"))
    self.assertFalse(hasattr(gemini_client, "_CALL_LIFECYCLE_GATE"))


if __name__ == "__main__":
  unittest.main()
