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

"""Tests for multiverse.utils.model_utils."""

import os
import signal
import sys
import tempfile
import time
from types import ModuleType
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from unittest.mock import patch

from tenacity import RetryError

from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import RETRY_BUDGET_EXHAUSTED_ATTR
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.providers.key_rotation import RotatingKeyMixin
from multiverse.providers.messages import AIMessage
from multiverse.utils import model_utils
from multiverse.utils.deadline import deadline_after
from multiverse.utils.model_utils import invoke_with_retry
from multiverse.utils.model_utils import is_retryable_transient
from multiverse.utils.model_utils import make_litellm_reasoning_kwargs
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config
from multiverse.utils.model_utils import process_model_response

_CLAUDE_4_5 = {
    "sonnet": "anthropic/claude-sonnet-4-5-20250929",
    "haiku": "anthropic/claude-haiku-4-5-20251001",
    "opus": "anthropic/claude-opus-4-5-20251101",
}


def _claude_4_5_record(family):
  """The record to pass with a `_CLAUDE_4_5` reference, or None.

  Haiku 4.5 has a built-in configuration, so its reference is resolved from
  the registry and no record is passed. Sonnet 4.5 and Opus 4.5 have none.
  Their records are derived from the Haiku 4.5 one: the same manual budget,
  and for Opus 4.5 an effort alongside it.
  """
  from dataclasses import replace

  from multiverse.model_registry.model_config import get_model_configuration

  if family == "haiku":
    return None
  haiku = get_model_configuration("claude_haiku_4_5")
  name = _CLAUDE_4_5[family].split("/", 1)[1]
  if family == "sonnet":
    return replace(haiku, name=name)
  return replace(
      haiku,
      name=name,
      thinking_effort_with_manual_budget=True,
      thinking_level="HIGH",
      thinking_efforts=("low", "medium", "high"),
  )


class TestExecuteFuncFilesystemBoundary(unittest.TestCase):

  def setUp(self):
    self.tempdir = tempfile.TemporaryDirectory()
    self.scratch = os.path.join(self.tempdir.name, "scratch")
    os.mkdir(self.scratch)
    self.env = patch.dict(
        os.environ, {"MULTIVERSE_AGENT_FILE_ROOT": self.scratch}
    )
    self.env.start()

  def tearDown(self):
    self.env.stop()
    self.tempdir.cleanup()

  def test_direct_upload_rejects_files_outside_sample_scratch(self):
    outside = os.path.join(self.tempdir.name, "tool_use_metadata.json")
    with open(outside, "w", encoding="utf-8") as file:
      file.write("gold answer")
    upload = Mock(return_value="should not execute")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"slick": SimpleNamespace(upload_file=upload)},
        clear=True,
    ):
      result = model_utils.execute_func(
          "slick", "upload_file", {"file_path": outside}
      )

    self.assertIn("filesystem arguments must stay inside", result)
    upload.assert_not_called()

  def test_direct_debranded_upload_rejects_files_outside_sample_scratch(self):
    outside = os.path.join(self.tempdir.name, "tool_use_metadata.json")
    with open(outside, "w", encoding="utf-8") as file:
      file.write("gold answer")
    upload = Mock(return_value="should not execute")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"slick": SimpleNamespace(upload_file=upload)},
        clear=True,
    ):
      result = model_utils.execute_func(
          "slick", "upload_file", {"file_path": outside}
      )

    self.assertIn("filesystem arguments must stay inside", result)
    upload.assert_not_called()

  def test_direct_upload_uses_and_cleans_immutable_broker_copy(self):
    original = os.path.join(self.scratch, "report.txt")
    with open(original, "w", encoding="utf-8") as file:
      file.write("approved report")
    observed = {}

    def upload_file(file_path):
      observed["path"] = file_path
      observed["mode"] = os.stat(file_path).st_mode & 0o777
      with open(file_path, encoding="utf-8") as file:
        return file.read()

    caller_args = {"file_path": original}
    with patch.dict(
        model_utils.loaded_connector_modules,
        {"slick": SimpleNamespace(upload_file=upload_file)},
        clear=True,
    ):
      result = model_utils.execute_func("slick", "upload_file", caller_args)

    self.assertEqual(result, "approved report")
    self.assertEqual(caller_args, {"file_path": original})
    self.assertNotEqual(observed["path"], original)
    self.assertEqual(observed["mode"], 0o400)
    self.assertFalse(os.path.exists(observed["path"]))

  def test_direct_absolute_producer_output_is_rehomed_before_upload(self):
    from multiverse.tool_server import filesystem as filesystem_policy

    producer_root = os.path.join(self.tempdir.name, "whatsup-cache")
    os.mkdir(producer_root)
    source = os.path.join(producer_root, "invoice.pdf")
    with open(source, "wb") as file:
      file.write(b"invoice")
    observed = {}

    def download_media():
      return {"success": True, "file_path": source}

    def upload_file(file_path=None, **_kwargs):
      observed["execution_path"] = file_path
      with open(file_path, "rb") as file:
        observed["content"] = file.read()
      return {"uploaded": True}

    policy = {"/whatsup/download_media": (("/file_path", producer_root),)}
    with (
        patch.object(filesystem_policy, "APPROVED_FILESYSTEM_RESULTS", policy),
        patch.dict(
            model_utils.loaded_connector_modules,
            {
                "whatsup": SimpleNamespace(download_media=download_media),
                "slick": SimpleNamespace(upload_file=upload_file),
            },
            clear=True,
        ),
    ):
      downloaded = model_utils.execute_func("whatsup", "download_media", {})
      returned_path = downloaded["file_path"]
      uploaded = model_utils.execute_func(
          "slick", "upload_file", {"file_path": returned_path}
      )

    self.assertTrue(
        returned_path.startswith(
            self.scratch + os.sep + ".multiverse-download-"
        )
    )
    self.assertTrue(returned_path.endswith(".pdf"))
    self.assertTrue(os.path.isfile(returned_path))
    self.assertEqual(uploaded, {"uploaded": True})
    self.assertEqual(observed["content"], b"invoice")
    self.assertNotEqual(observed["execution_path"], returned_path)
    self.assertFalse(os.path.exists(observed["execution_path"]))

  def test_direct_unsafe_producer_output_is_unscored(self):
    from multiverse.tool_server import filesystem as filesystem_policy

    producer_root = os.path.join(self.tempdir.name, "whatsup-cache")
    os.mkdir(producer_root)

    def download_media():
      return {"success": True, "file_path": "/proc/1/environ"}

    policy = {"/whatsup/download_media": (("/file_path", producer_root),)}
    with (
        patch.object(filesystem_policy, "APPROVED_FILESYSTEM_RESULTS", policy),
        patch.dict(
            model_utils.loaded_connector_modules,
            {"whatsup": SimpleNamespace(download_media=download_media)},
            clear=True,
        ),
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("whatsup", "download_media", {})

    self.assertEqual(raised.exception.error_kind, "tool_postprocessing_failed")
    self.assertEqual(raised.exception.phase, "tool_call")

  def test_direct_media_send_persists_semantic_not_broker_path(self):
    original = os.path.join(self.scratch, "recording.ogg")
    with open(original, "wb") as file:
      file.write(b"recording")
    namespace = {"DB": {"messages": []}}
    exec(
        "def send_file(media_path):\n"
        "  DB['messages'].append({'simulated_local_path': media_path})\n"
        "  return {'success': True}\n",
        namespace,
    )
    observed = {}

    def send_file(media_path):
      observed["execution_path"] = media_path
      return namespace["send_file"](media_path)

    send_file.__wrapped__ = namespace["send_file"]
    with patch.dict(
        model_utils.loaded_connector_modules,
        {"whatsup": SimpleNamespace(send_file=send_file)},
        clear=True,
    ):
      result = model_utils.execute_func(
          "whatsup", "send_file", {"media_path": original}
      )

    self.assertEqual(result, {"success": True})
    self.assertNotEqual(observed["execution_path"], original)
    self.assertFalse(os.path.exists(observed["execution_path"]))
    self.assertEqual(
        namespace["DB"]["messages"],
        [{"simulated_local_path": original}],
    )

  def test_direct_upload_rejects_symlink_even_when_target_is_in_scratch(self):
    target = os.path.join(self.scratch, "target.txt")
    link = os.path.join(self.scratch, "link.txt")
    with open(target, "w", encoding="utf-8") as file:
      file.write("data")
    os.symlink(target, link)
    upload = Mock(return_value="should not execute")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"slick": SimpleNamespace(upload_file=upload)},
        clear=True,
    ):
      result = model_utils.execute_func(
          "slick", "upload_file", {"file_path": link}
      )

    self.assertIn("could not be opened safely", result)
    upload.assert_not_called()

  def test_non_file_route_does_not_treat_path_like_text_as_a_capability(self):
    search = Mock(return_value="ordinary text")
    with patch.dict(
        model_utils.loaded_connector_modules,
        {"slick": SimpleNamespace(search=search)},
        clear=True,
    ):
      result = model_utils.execute_func(
          "slick", "search", {"query": "/content/tool_use_metadata.json"}
      )

    self.assertEqual(result, "ordinary text")
    search.assert_called_once_with(query="/content/tool_use_metadata.json")

  def test_provider_auth_failure_is_not_converted_to_tool_result_text(self):
    AuthenticationError = type(
        "AuthenticationError",
        (Exception,),
        {"__module__": "google.genai.errors"},
    )
    provider_error = AuthenticationError("do not expose provider prose")
    provider_error.status_code = 401

    def provider_backed_tool():
      raise provider_error

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=provider_backed_tool)},
        clear=True,
    ):
      with self.assertRaises(EvaluationDispositionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.disposition, "setup_infra")
    self.assertEqual(raised.exception.error_kind, "authentication")
    self.assertEqual(raised.exception.http_status, 401)
    self.assertNotIn("do not expose", str(raised.exception))

  def test_typed_provider_failure_from_connector_escapes_by_identity(self):
    error = ProviderInfrastructureError(
        provider="gemini",
        error_kind="rate_limit",
        http_status=429,
        phase="tool_call",
        disposition="transient_infra",
        detail="provider request failed",
    )

    def provider_backed_tool():
      raise error

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=provider_backed_tool)},
        clear=True,
    ):
      with self.assertRaises(ProviderInfrastructureError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertIs(raised.exception, error)

  def test_typed_unresolved_failure_from_connector_escapes_by_identity(self):
    error = HarnessInternalError(
        harness="direct_tool", error_kind="connector_protocol"
    )

    def broken_tool():
      raise error

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=broken_tool)},
        clear=True,
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertIs(raised.exception, error)

  def test_ordinary_connector_error_remains_model_visible(self):

    def invalid_tool():
      raise ValueError("invalid tool argument")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=invalid_tool)},
        clear=True,
    ):
      result = model_utils.execute_func("device_actions", "open_app", {})

    self.assertIn("invalid tool argument", result)

  def test_builtin_connector_runtime_error_is_unresolved(self):

    def broken_tool():
      raise RuntimeError("internal state save failed")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=broken_tool)},
        clear=True,
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.error_kind, "tool_connector_internal")

  def test_documented_connector_runtime_error_is_model_visible(self):

    def get_server_info():
      """Get server information.

      Raises:
        RuntimeError: Raised if server_info is missing in the database.
      """
      raise RuntimeError("server information is not configured")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"zira": SimpleNamespace(get_server_info=get_server_info)},
        clear=True,
    ):
      result = model_utils.execute_func("zira", "get_server_info", {})

    self.assertIn("server information is not configured", result)

  def test_runtime_error_mentioned_outside_raises_stays_unresolved(self):

    def broken_tool():
      """Returns a RuntimeError: never, by design.

      Returns:
        RuntimeError: documented as a return value, not a raise.

      Raises:
        ValueError: Raised on invalid input.
      """
      raise RuntimeError("internal state save failed")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=broken_tool)},
        clear=True,
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.error_kind, "tool_connector_internal")

  def test_custom_connector_domain_exception_remains_model_visible(self):
    class SeatsUnavailableError(RuntimeError):
      pass

    def unavailable_tool():
      raise SeatsUnavailableError("no seats remain")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"travel": SimpleNamespace(book=unavailable_tool)},
        clear=True,
    ):
      result = model_utils.execute_func("travel", "book", {})

    self.assertIn("no seats remain", result)

  def test_unclassified_provider_connector_error_is_unresolved(self):
    ProviderError = type(
        "ProviderError", (RuntimeError,), {"__module__": "google.genai.errors"}
    )
    provider_error = ProviderError(
        "SECRET_SENTINEL must not cross the boundary"
    )
    provider_error.status_code = 400

    def provider_backed_tool():
      raise provider_error

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=provider_backed_tool)},
        clear=True,
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.error_kind, "tool_provider_unclassified")
    self.assertEqual(raised.exception.provider, "google")
    self.assertEqual(raised.exception.http_status, 400)
    self.assertNotIn("SECRET_SENTINEL", str(raised.exception))

  def test_generic_connector_timeout_is_transient_without_provider(self):
    import requests

    def provider_backed_tool():
      raise requests.ReadTimeout("tool transport timed out")

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=provider_backed_tool)},
        clear=True,
    ):
      with self.assertRaises(EvaluationDispositionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.disposition, "transient_infra")
    self.assertEqual(raised.exception.error_kind, "tool_transport")
    self.assertIsNone(raised.exception.provider)

  def test_generic_connector_http_auth_is_unresolved_without_provider(self):
    import httpx

    response = httpx.Response(
        401, request=httpx.Request("GET", "http://localhost/tool")
    )
    error = httpx.HTTPStatusError(
        "local auth rejected", request=response.request, response=response
    )

    def provider_backed_tool():
      raise error

    with patch.dict(
        model_utils.loaded_connector_modules,
        {"device_actions": SimpleNamespace(open_app=provider_backed_tool)},
        clear=True,
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(
        raised.exception.error_kind, "tool_http_status_unclassified"
    )
    self.assertEqual(raised.exception.http_status, 401)
    self.assertIsNone(raised.exception.provider)

  def test_local_preparation_failure_is_unresolved_not_provider_infra(self):
    tool = Mock(return_value="should not execute")
    local_error = RuntimeError("local deepcopy failed")
    with (
        patch.dict(
            model_utils.loaded_connector_modules,
            {"device_actions": SimpleNamespace(open_app=tool)},
            clear=True,
        ),
        patch.object(model_utils.copy, "deepcopy", side_effect=local_error),
    ):
      with self.assertRaises(UnscoredExecutionError) as raised:
        model_utils.execute_func("device_actions", "open_app", {})

    self.assertEqual(raised.exception.error_kind, "tool_preparation_failed")
    self.assertIs(raised.exception.__cause__, local_error)
    tool.assert_not_called()


class TestProcessModelResponse(unittest.TestCase):
  """Tests for the module name parsing logic in process_model_response."""

  @patch("multiverse.utils.model_utils.execute_func")
  def test_basic_module_resolution(self, mock_execute_func):
    mock_execute_func.return_value = "ok"
    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "gridwell_mail_send_email", "args": {}}]
    )

    result = process_model_response(
        model_response, ["gridwell_mail", "calendar"]
    )

    self.assertTrue(result["function_call"])
    mock_execute_func.assert_called_once_with("gridwell_mail", "send_email", {})

  @patch("multiverse.utils.model_utils.execute_func")
  def test_substring_module_does_not_match(self, mock_execute_func):
    """'messages' should not match 'whatsup_list_messages' — only 'whatsup' should."""
    mock_execute_func.return_value = "ok"
    model_response = SimpleNamespace(
        tool_calls=[{
            "id": "1",
            "name": "whatsup_list_messages",
            "args": {"chat_jid": "x"},
        }]
    )

    result = process_model_response(model_response, ["messages", "whatsup"])

    self.assertTrue(result["function_call"])
    self.assertEqual(result["function_responses"][0]["status"], "success")
    mock_execute_func.assert_called_once_with(
        "whatsup", "list_messages", {"chat_jid": "x"}
    )

  @patch("multiverse.utils.model_utils.execute_func")
  def test_prefix_sharing_modules(self, mock_execute_func):
    """Longer module name should match before a shorter prefix-sharing one."""
    mock_execute_func.return_value = "ok"
    model_response = SimpleNamespace(
        tool_calls=[{
            "id": "1",
            "name": "google_maps_live_get_directions",
            "args": {"origin": "A"},
        }]
    )

    result = process_model_response(
        model_response, ["google_maps", "google_maps_live"]
    )

    self.assertTrue(result["function_call"])
    mock_execute_func.assert_called_once_with(
        "google_maps_live", "get_directions", {"origin": "A"}
    )

  def test_tool_call_past_timeout_ends_attempt_as_transient(self):
    def slow_search(query):
      try:
        time.sleep(5)
      except Exception:
        pass
      return "late result"

    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "slick_search", "args": {"query": "q"}}]
    )
    started = time.monotonic()
    with (
        patch.object(model_utils, "TOOL_CALL_TIMEOUT_SECONDS", 0.2),
        patch.dict(
            model_utils.loaded_connector_modules,
            {"slick": SimpleNamespace(search=slow_search)},
            clear=True,
        ),
        self.assertRaises(TransientInfrastructureError) as raised,
    ):
      process_model_response(model_response, ["slick"])

    self.assertLess(time.monotonic() - started, 2)
    self.assertEqual(raised.exception.error_kind, "tool_call_timeout")
    self.assertEqual(raised.exception.phase, "tool_call")
    self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))

  def test_no_matching_module_returns_error(self):
    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "unknown_do_something", "args": {}}]
    )

    result = process_model_response(
        model_response, ["gridwell_mail", "calendar"]
    )

    self.assertTrue(result["function_call"])
    self.assertEqual(result["function_responses"][0]["status"], "error")
    self.assertIn(
        "Invalid function name format",
        result["function_responses"][0]["response"],
    )

  def test_no_tool_calls(self):
    model_response = SimpleNamespace(tool_calls=None)

    result = process_model_response(model_response, ["gridwell_mail"])

    self.assertFalse(result["function_call"])

  @patch("multiverse.utils.model_utils.execute_func")
  def test_provider_infrastructure_error_escapes_by_identity(
      self, mock_execute_func
  ):
    error = ProviderInfrastructureError(
        provider="gemini",
        error_kind="rate_limit",
        http_status=429,
        phase="tool_call",
        disposition="transient_infra",
        detail="provider request failed",
    )
    mock_execute_func.side_effect = error
    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "gridwell_mail_search", "args": {}}]
    )

    with self.assertRaises(ProviderInfrastructureError) as raised:
      process_model_response(model_response, ["gridwell_mail"])

    self.assertIs(raised.exception, error)

  @patch("multiverse.utils.model_utils.execute_func")
  def test_unresolved_tool_execution_error_escapes_by_identity(
      self, mock_execute_func
  ):
    error = HarnessInternalError(
        harness="direct_tool", error_kind="connector_protocol"
    )
    mock_execute_func.side_effect = error
    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "gridwell_mail_search", "args": {}}]
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      process_model_response(model_response, ["gridwell_mail"])

    self.assertIs(raised.exception, error)

  @patch("multiverse.utils.model_utils.execute_func")
  def test_untyped_error_escaping_execute_func_is_unresolved(
      self, mock_execute_func
  ):
    mock_execute_func.side_effect = ValueError("invalid tool argument")
    model_response = SimpleNamespace(
        tool_calls=[{"id": "1", "name": "gridwell_mail_search", "args": {}}]
    )

    with self.assertRaises(UnscoredExecutionError) as raised:
      process_model_response(model_response, ["gridwell_mail"])

    self.assertEqual(
        raised.exception.error_kind, "tool_execution_boundary_failed"
    )
    self.assertIsInstance(raised.exception.__cause__, ValueError)


class TestIsRetryableTransient(unittest.TestCase):
  """Transient-error classification drives custom_stop: misclassification
  either fails a sample on attempt 1 (false negative) or burns 10 retries
  on a permanent error (false positive)."""

  def test_timeout_message_is_retryable(self):
    # Real message from gemini_client's per-call timeout: carries the
    # signal in the words "timed out", not in any class-name token.
    exc = TimeoutError(
        "Gemini API call timed out after 240s for model gemini-3-flash-preview"
    )
    self.assertTrue(is_retryable_transient(exc))

  def test_class_name_carries_the_signal(self):
    # SDK timeout types often have terse messages ("Request timed out.")
    # or none at all — the class name must count.
    class ReadTimeout(Exception):
      pass

    self.assertTrue(is_retryable_transient(ReadTimeout("")))
    self.assertTrue(is_retryable_transient(ConnectionError("peer reset")))

  def test_status_code_attribute_is_retryable(self):
    exc = Exception("opaque provider error")
    exc.status_code = 503
    self.assertTrue(is_retryable_transient(exc))

  def test_provider_overload_variants_are_retryable(self):
    status_error = Exception("opaque provider overload")
    status_error.status_code = 529
    self.assertTrue(is_retryable_transient(status_error))
    self.assertTrue(
        is_retryable_transient(Exception("Provider is OVERLOADED; try again"))
    )

  def test_gemini_499_cancelled_is_retryable(self):
    # Verifier wrappers must retain the underlying provider failure shape.
    from multiverse.providers.gemini_client import GeminiWorkerRemoteError

    cancelled = GeminiWorkerRemoteError(
        "google.genai.errors.ClientError (code=499): 499 CANCELLED.",
        remote_module="google.genai.errors",
        remote_type="ClientError",
        code=499,
    )
    self.assertTrue(is_retryable_transient(cancelled))
    self.assertTrue(
        is_retryable_transient(Exception("ClientError 499 CANCELLED"))
    )

  def test_task_cancellation_is_not_retryable(self):
    import asyncio

    self.assertFalse(is_retryable_transient(asyncio.CancelledError()))

  def test_plain_errors_not_retryable(self):
    self.assertFalse(is_retryable_transient(ValueError("bad argument")))
    self.assertFalse(
        is_retryable_transient(KeyError("missing field in response"))
    )


class TestOpenRouterProviderRouting(unittest.TestCase):

  def test_kimi_k3_uses_its_native_provider(self):
    self.assertEqual(
        model_utils.make_openrouter_provider_routing(
            "openrouter/moonshotai/kimi-k3"
        ),
        {"only": ["moonshotai"], "ignore": ["DekaLLM"]},
    )

  def test_glm_uses_its_native_provider(self):
    self.assertEqual(
        model_utils.make_openrouter_provider_routing("openrouter/z-ai/glm-5.2"),
        {"only": ["z-ai"], "ignore": ["DekaLLM"]},
    )


class TestReplacementKeyRetry(unittest.TestCase):

  def _rotating_llm(self, bad_keys):
    class FakeLLM(RotatingKeyMixin):

      model_name = "fake"

      def __init__(self):
        self.calls = []
        self._bad_keys = set(bad_keys)
        self._init_rotation(["k1", "k2"])
        self._rebuild_client(self._current_key)

      def _rebuild_client(self, api_key):
        self.client = api_key

      def invoke(self, _input):
        _, failed_key = self._snapshot_client_and_key()
        self.calls.append(failed_key)
        if failed_key in self._bad_keys:
          error = Exception("400 API_KEY_INVALID")
          self._handle_key_failure(error, failed_key)
          raise error
        return f"success:{failed_key}"

    return FakeLLM()

  def test_invalid_primary_retries_with_healthy_replacement(self):
    llm = self._rotating_llm({"k1"})
    with (
        patch.object(model_utils, "RETRY_POLICY_INITIAL", 0),
        patch.object(model_utils, "RETRY_POLICY_CAP", 0),
    ):
      result = invoke_with_retry(llm, "input")

    self.assertEqual(result, "success:k2")
    self.assertEqual(llm.calls, ["k1", "k2"])

  def test_all_invalid_keys_stop_after_each_key_is_tried_once(self):
    llm = self._rotating_llm({"k1", "k2"})
    with (
        patch.object(model_utils, "RETRY_POLICY_INITIAL", 0),
        patch.object(model_utils, "RETRY_POLICY_CAP", 0),
        self.assertRaises(RetryError),
    ):
      invoke_with_retry(llm, "input")

    self.assertEqual(llm.calls, ["k1", "k2"])

  def test_529_retries_even_without_a_replacement_key(self):
    class OverloadedLLM:

      model_name = "fake"

      def __init__(self):
        self.calls = 0

      def invoke(self, _input):
        self.calls += 1
        if self.calls == 1:
          error = Exception("opaque provider overload")
          error.status_code = 529
          raise error
        return "success"

    llm = OverloadedLLM()
    with (
        patch.object(model_utils, "RETRY_POLICY_INITIAL", 0),
        patch.object(model_utils, "RETRY_POLICY_CAP", 0),
    ):
      self.assertEqual(invoke_with_retry(llm, "input"), "success")
    self.assertEqual(llm.calls, 2)

  def test_collect_usage_records_each_completed_call_in_its_block(self):
    usage = {"input_tokens": 7, "output_tokens": 2, "total_tokens": 9}

    class FlakyLLM:

      model_name = "fake"

      def __init__(self):
        self.calls = 0

      def invoke(self, _input):
        self.calls += 1
        if self.calls == 1:
          error = Exception("opaque provider overload")
          error.status_code = 529
          raise error
        return SimpleNamespace(content="ok", usage_metadata=dict(usage))

    llm = FlakyLLM()
    usages = []
    with (
        patch.object(model_utils, "RETRY_POLICY_INITIAL", 0),
        patch.object(model_utils, "RETRY_POLICY_CAP", 0),
    ):
      with model_utils.collect_usage(usages):
        invoke_with_retry(llm, "input")
        invoke_with_retry(llm, "input")
      invoke_with_retry(llm, "input")

    # The failed first attempt adds nothing; the call after the block is not
    # collected.
    self.assertEqual(llm.calls, 4)
    self.assertEqual(usages, [usage, usage])

  def test_collect_usage_counts_a_reply_that_is_rejected_and_asked_again(self):
    usage = {"input_tokens": 7, "output_tokens": 2, "total_tokens": 9}

    class LLM:

      model_name = "fake"

      def invoke(self, _input):
        return SimpleNamespace(content="ok", usage_metadata=dict(usage))

    usages = []
    with (
        patch.object(model_utils, "RETRY_POLICY_INITIAL", 0),
        patch.object(model_utils, "RETRY_POLICY_CAP", 0),
        patch.object(
            model_utils,
            "enforce_message_terminal_outcome",
            side_effect=[Exception("blocked by a safety filter"), None],
        ),
    ):
      with model_utils.collect_usage(usages):
        # The blocked reply ends the first call; the caller asks again.
        with self.assertRaises(RetryError):
          invoke_with_retry(LLM(), "input")
        invoke_with_retry(LLM(), "input")

    # The provider returned twice, so both replies are counted.
    self.assertEqual(usages, [usage, usage])


class TestRetryPolicy(unittest.TestCase):
  """Retryable transients use the shared attempt cap and backoff policy."""

  def _state(self, exc, attempt=1):
    outcome = SimpleNamespace(exception=lambda: exc)
    return SimpleNamespace(outcome=outcome, attempt_number=attempt)

  def test_transient_retries_before_attempt_cap(self):
    from multiverse.utils.model_utils import custom_stop

    exc = TimeoutError("Gemini API call timed out after 240s")
    self.assertFalse(custom_stop()(self._state(exc, attempt=1)))

  def test_transient_stops_at_attempt_cap(self):
    from multiverse.utils import model_utils

    exc = TimeoutError("Gemini API call timed out after 240s")
    self.assertTrue(
        model_utils.custom_stop()(
            self._state(exc, attempt=model_utils.RETRY_POLICY_ATTEMPTS)
        )
    )

  def test_google_quota_403_gets_the_rate_limit_backoff_schedule(self):
    """A retryable Google 403 uses the retry budget even without a spare key.
    Pool exhaustion is judged after retries, not on the first failure."""
    error_type = type("ClientError", (Exception,), {})
    error_type.__module__ = "google.genai.errors"
    exc = error_type("opaque provider prose")
    exc.status_code = 403
    exc.body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}

    self.assertFalse(model_utils.custom_stop()(self._state(exc, attempt=1)))
    self.assertTrue(
        model_utils.custom_stop()(
            self._state(exc, attempt=model_utils.RETRY_POLICY_ATTEMPTS)
        )
    )
    self.assertTrue(getattr(exc, RETRY_BUDGET_EXHAUSTED_ATTR, False))
    self.assertEqual(
        provider_infra_disposition_from_exception(exc),
        {
            "disposition": "setup_infra",
            "error_kind": "quota_permission_exhausted",
            "provider": "google",
            "http_status": 403,
            "phase": "model_call",
            "provider_reason": "permission_denied",
        },
    )
    self.assertGreater(
        model_utils.custom_wait()(self._state(exc, attempt=1)), 0.0
    )

  def test_terminal_google_403_does_not_retry(self):
    error_type = type("ClientError", (Exception,), {})
    error_type.__module__ = "google.genai.errors"
    exc = error_type("opaque provider prose")
    exc.status_code = 403
    exc.body = {
        "error": {
            "code": 403,
            "status": "PERMISSION_DENIED",
            "details": [{"reason": "SERVICE_DISABLED"}],
        }
    }

    self.assertTrue(model_utils.custom_stop()(self._state(exc, attempt=1)))

  def test_absolute_deadline_prevents_another_provider_attempt(self):
    class FailingLLM:
      model_name = "fake"

      def __init__(self):
        self.calls = 0

      def invoke(self, _input):
        self.calls += 1
        raise TimeoutError("provider request timed out")

    llm = FailingLLM()
    started = time.monotonic()
    with (
        tempfile.TemporaryDirectory() as capacity_dir,
        patch.dict(
            os.environ,
            {"MULTIVERSE_PROVIDER_CAPACITY_DIR": capacity_dir},
        ),
        self.assertRaises(RetryError) as raised,
    ):
      invoke_with_retry(llm, "input", deadline=deadline_after(0.05))

    self.assertEqual(llm.calls, 1)
    self.assertIsInstance(
        raised.exception.last_attempt.exception(), UnscoredExecutionError
    )
    self.assertLess(time.monotonic() - started, 0.5)


class TestRequiredTerminalMetadata(unittest.TestCase):

  def test_builtin_capability_cannot_silently_omit_terminal_record(self):
    class BrokenBuiltinClient:
      model_name = "broken-builtin"
      requires_terminal_outcome = True

      def invoke(self, _input):
        return AIMessage(content="ordinary-looking response")

    with self.assertRaises(RetryError) as raised:
      invoke_with_retry(BrokenBuiltinClient(), "input")

    terminal_error = raised.exception.last_attempt.exception()
    self.assertIsInstance(terminal_error, UnscoredExecutionError)
    self.assertEqual(terminal_error.error_kind, "terminal_metadata_missing")

  def test_custom_client_without_terminal_outcome_is_accepted(self):
    class CustomClient:
      model_name = "custom"

      def invoke(self, _input):
        return AIMessage(content="custom response")

    response = invoke_with_retry(CustomClient(), "input")

    self.assertEqual(response.content, "custom response")


class TestCoerceToolArgs(unittest.TestCase):
  """In-process tool-arg coercion must match the harness: feed args through the
  tool schema (json_schema_to_pydantic + params_to_kwargs) before func(**args),
  so float-valued integer args (gemini emits 50.0) coerce to int instead of
  being rejected by the API — the divergence the differential-execution probe
  found (harness succeeds, in-process fails)."""

  def _set(self, mod, fn, params):
    from multiverse.utils import model_utils

    model_utils._TOOL_PARAM_CACHE[(mod, fn)] = params

  def test_float_valued_integer_is_coerced_to_int(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "svc",
        "list_things",
        {"type": "object", "properties": {"maxResults": {"type": "integer"}}},
    )
    out = coerce_tool_args("svc", "list_things", {"maxResults": 50.0})
    self.assertEqual(out["maxResults"], 50)
    self.assertIsInstance(out["maxResults"], int)

  def test_unknown_extra_field_is_preserved_for_connector_validation(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "svc",
        "get",
        {"type": "object", "properties": {"id": {"type": "string"}}},
    )
    out = coerce_tool_args("svc", "get", {"id": "x", "__hallucinated__": 1})
    self.assertEqual(out, {"id": "x", "__hallucinated__": 1})

  def test_unknown_nested_filter_is_not_silently_broadened(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "salespower",
        "query_tasks",
        {
            "type": "object",
            "properties": {
                "criteria": {
                    "type": "object",
                    "properties": {"Subject": {"type": "string"}},
                }
            },
        },
    )
    args = {"criteria": {"TaskSubtype": "Call"}}
    self.assertEqual(coerce_tool_args("salespower", "query_tasks", args), args)

  def test_explicit_additional_properties_false_is_enforced(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "svc",
        "closed_tool",
        {
            "type": "object",
            "additionalProperties": False,
            "properties": {"id": {"type": "string"}},
        },
    )
    with self.assertRaisesRegex(ValueError, "extra_forbidden"):
      coerce_tool_args("svc", "closed_tool", {"id": "x", "__hallucinated__": 1})

  def test_underscore_param_is_preserved(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "workday",
        "get_thing",
        {"type": "object", "properties": {"_include": {"type": "string"}}},
    )
    out = coerce_tool_args("workday", "get_thing", {"_include": "contacts"})
    self.assertEqual(out, {"_include": "contacts"})

  def test_missing_schema_passes_args_through(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set("svc", "no_schema", None)
    args = {"a": 1.0, "b": "x"}
    self.assertEqual(coerce_tool_args("svc", "no_schema", args), args)

  def test_uncoercible_value_falls_through_to_raw_args(self):
    from multiverse.utils.model_utils import coerce_tool_args

    self._set(
        "svc",
        "count",
        {"type": "object", "properties": {"n": {"type": "integer"}}},
    )
    # "abc" can't become an int -> coercion raises -> raw args returned so the
    # function raises its own error (which execute_func catches).
    args = {"n": "abc"}
    self.assertEqual(coerce_tool_args("svc", "count", args), args)


# Fable 5 and Sonnet 5 declare adaptive thinking and no sampling: OpenHands
# keeps LiteLLM's effort inference off and drops every sampling parameter.
_NO_SAMPLING_ADAPTIVE_CLAUDE = {
    "reasoning_effort": None,
    "extended_thinking_budget": 0,
    "max_input_tokens": 1000000,
    "max_output_tokens": 128000,
    "temperature": None,
    "top_p": None,
    "top_k": None,
}


class TestMakeOpenhandsReasoningConfig(unittest.TestCase):
  """OpenHands 1.40.1 gets a generation-valid high-thinking request shape."""

  def test_new_gemini_flash_has_explicit_limits_and_no_sampling(self):
    for name in ("gemini-3.8-flash", "gemini-4-argon"):
      for prefix in ("", "gemini/"):
        model = f"{prefix}{name}"
        with self.subTest(model=model):
          self.assertEqual(
              make_openhands_reasoning_config(model),
              {
                  "reasoning_effort": "high",
                  "max_input_tokens": 1048576,
                  "max_output_tokens": 65536,
                  "temperature": None,
                  "top_p": None,
                  "top_k": None,
              },
          )
          self.assertEqual(
              make_openhands_chat_reasoning_overrides(model),
              {
                  "reasoning_effort": "high",
                  "temperature": None,
                  "top_p": None,
                  "top_k": None,
              },
          )
    self.assertEqual(
        make_openhands_reasoning_config("gemini/gemini-3.5-flash"),
        {
            "reasoning_effort": "high",
            "temperature": 1.0,
            "capability_overrides": {"supports_sampling_params": True},
        },
    )
    self.assertEqual(
        make_openhands_chat_reasoning_overrides("gemini/gemini-3.5-flash"),
        {},
    )

  def test_fable_gets_explicit_high(self):
    cfg = make_openhands_reasoning_config("anthropic/claude-fable-5")
    self.assertEqual(cfg, _NO_SAMPLING_ADAPTIVE_CLAUDE)

  def test_no_sampling_claude_keeps_explicit_adaptive_contract(self):
    from multiverse.model_registry.model_config import ModelRegistration
    from multiverse.model_registry.shared_settings import ModelCapabilities
    from multiverse.model_registry.shared_settings import ModelGeneration

    info = ModelRegistration(
        alias="example_adaptive_no_sampling",
        name="example-anthropic-adaptive-no-sampling",
        provider="anthropic",
        capabilities=ModelCapabilities(
            context_window=200000,
            max_output_tokens=128000,
            supports_sampling=False,
            supports_thinking=True,
            thinking_contract="adaptive",
        ),
        generation=ModelGeneration(
            thinking_level="MEDIUM",
        ),
    ).to_model_info()
    model = f"anthropic/{info.name}"
    constructor = make_openhands_reasoning_config(model, model_info=info)
    completion = make_openhands_chat_reasoning_overrides(model, model_info=info)
    # A sampling restriction must not enable LiteLLM's effort-to-budget
    # inference for a model declaring the adaptive thinking contract.
    self.assertIsNone(constructor["reasoning_effort"])
    self.assertEqual(constructor["extended_thinking_budget"], 0)
    self.assertEqual(constructor["max_output_tokens"], 128000)
    self.assertEqual(completion["thinking"], {"type": "adaptive"})
    self.assertEqual(completion["output_config"], {"effort": "medium"})
    self.assertNotIn("reasoning_effort", completion)
    for key in ("temperature", "top_p", "top_k"):
      self.assertIsNone(constructor[key])
      self.assertIsNone(completion[key])

  def test_bare_model_name_also_matches(self):
    cfg = make_openhands_reasoning_config("claude-fable-5")
    self.assertEqual(cfg, _NO_SAMPLING_ADAPTIVE_CLAUDE)

  def test_other_adaptive_only_models(self):
    self.assertEqual(
        make_openhands_reasoning_config("anthropic/claude-sonnet-5"),
        _NO_SAMPLING_ADAPTIVE_CLAUDE,
    )

  def test_claude_ids_without_a_configuration_get_the_default_reasoning(self):
    # A model that no configuration describes runs with the default
    # settings, under a harness as under the bare harness: for Anthropic,
    # adaptive thinking at high effort. The format comes from the default
    # settings file, never from a guess on the model name.
    adaptive_high = {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": "high"},
        "allowed_openai_params": ["output_config"],
    }
    for model in ("anthropic/claude-opus-4-7", "anthropic/claude-opus-4-8"):
      self.assertEqual(
          make_openhands_reasoning_config(model),
          {"reasoning_effort": None, "extended_thinking_budget": 0},
      )
      self.assertEqual(make_litellm_reasoning_kwargs(model), adaptive_high)
      self.assertEqual(
          make_opencode_reasoning_options(model),
          {
              "thinking": {"type": "adaptive", "display": "summarized"},
              "effort": "high",
          },
      )

  def test_budgeted_thinking_claude_pinned_high(self):
    # The thinking policy explicitly selects high effort.
    # The registry output cap replaces the cap that the SDK derives from the
    # model name.
    self.assertEqual(
        make_openhands_reasoning_config("anthropic/claude-opus-4-6"),
        {
            "reasoning_effort": None,
            "extended_thinking_budget": 0,
            "max_output_tokens": 128000,
        },
    )

  def test_non_claude_models_pinned_high(self):
    # OpenAI models use the Responses API; GPT-5.4 declares no sampling, so
    # sampling parameters are dropped too.
    self.assertEqual(
        make_openhands_reasoning_config("openai/gpt-5.4"),
        {
            "api_mode": "responses",
            "reasoning_effort": "high",
            "max_input_tokens": 1050000,
            "max_output_tokens": 128000,
            "temperature": None,
            "top_p": None,
            "top_k": None,
            "capability_overrides": {
                "supports_responses_api": True,
                "supports_reasoning_effort": True,
                "supports_sampling_params": False,
                "supports_prompt_cache_retention": False,
                "supports_vision": True,
            },
        },
    )

  def test_claude_4_5_disables_litellm_effort_inference(self):
    expected = {
        "reasoning_effort": None,
        "extended_thinking_budget": 48000,
        "max_output_tokens": 64000,
    }
    for family in ("sonnet", "haiku", "opus"):
      with self.subTest(family=family):
        self.assertEqual(
            make_openhands_reasoning_config(
                _CLAUDE_4_5[family], model_info=_claude_4_5_record(family)
            ),
            expected,
        )

  def test_claude_4_5_chat_overrides_are_generation_specific(self):
    manual = {
        "thinking": {"type": "enabled", "budget_tokens": 48000},
        "max_tokens": 64000,
    }
    for family in ("sonnet", "haiku"):
      with self.subTest(family=family):
        self.assertEqual(
            make_openhands_chat_reasoning_overrides(
                _CLAUDE_4_5[family], model_info=_claude_4_5_record(family)
            ),
            manual,
        )
    self.assertEqual(
        make_openhands_chat_reasoning_overrides(
            _CLAUDE_4_5["opus"], model_info=_claude_4_5_record("opus")
        ),
        {
            **manual,
            "output_config": {"effort": "high"},
            "allowed_openai_params": ["output_config"],
        },
    )
    self.assertEqual(
        make_openhands_chat_reasoning_overrides("anthropic/claude-opus-4-6"),
        {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
            "allowed_openai_params": ["output_config"],
        },
    )
    self.assertEqual(
        make_openhands_reasoning_config("google/gemini-3-flash-preview"),
        {
            "reasoning_effort": "high",
            "temperature": 1.0,
            "capability_overrides": {"supports_sampling_params": True},
        },
    )


class TestPerHarnessReasoningOptions(unittest.TestCase):

  def test_opencode_claude_requests_readable_adaptive_thinking_summary(self):
    self.assertEqual(
        make_opencode_reasoning_options("anthropic/claude-sonnet-5"),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "effort": "high",
        },
    )

  def test_litellm_claude_4_5_uses_manual_thinking(self):
    manual = {
        "thinking": {"type": "enabled", "budget_tokens": 48000},
        "max_tokens": 64000,
    }
    for family in ("sonnet", "haiku"):
      with self.subTest(family=family):
        self.assertEqual(
            make_litellm_reasoning_kwargs(
                _CLAUDE_4_5[family], model_info=_claude_4_5_record(family)
            ),
            manual,
        )
    self.assertEqual(
        make_litellm_reasoning_kwargs(
            _CLAUDE_4_5["opus"], model_info=_claude_4_5_record("opus")
        ),
        {
            **manual,
            "output_config": {"effort": "high"},
            "allowed_openai_params": ["output_config"],
        },
    )

  def test_claude_4_5_matching_requires_a_version_boundary(self):
    for model in (
        "anthropic/claude-sonnet-4-50",
        "anthropic/claude-haiku-4-5x",
        "anthropic/claude-opus-4-50",
    ):
      with self.subTest(model=model):
        with self.assertRaisesRegex(ValueError, "ambiguous Claude 4.5-like"):
          make_litellm_reasoning_kwargs(model)
        with self.assertRaisesRegex(ValueError, "ambiguous Claude 4.5-like"):
          make_openhands_reasoning_config(model)
        with self.assertRaisesRegex(ValueError, "ambiguous Claude 4.5-like"):
          make_opencode_reasoning_options(model)

  def test_litellm_claude_4_6_remains_adaptive(self):
    self.assertEqual(
        make_litellm_reasoning_kwargs("anthropic/claude-opus-4-6"),
        {
            "thinking": {"type": "adaptive", "display": "summarized"},
            "output_config": {"effort": "high"},
            "allowed_openai_params": ["output_config"],
        },
    )

  def test_opencode_claude_4_5_uses_ai_sdk_manual_shape(self):
    manual = {"thinking": {"type": "enabled", "budgetTokens": 48000}}
    for family in ("sonnet", "haiku"):
      with self.subTest(family=family):
        self.assertEqual(
            make_opencode_reasoning_options(
                _CLAUDE_4_5[family], model_info=_claude_4_5_record(family)
            ),
            manual,
        )
    self.assertEqual(
        make_opencode_reasoning_options(
            _CLAUDE_4_5["opus"], model_info=_claude_4_5_record("opus")
        ),
        {**manual, "effort": "high"},
    )


if __name__ == "__main__":
  unittest.main()


class TestOpenhandsReasoningReplayRegistration(unittest.TestCase):
  """Extend the SDK's reasoning replay list for supported model families.
  The stock OpenHands 1.40.1 list covers only kimi-k2 and deepseek-v4
  variants. Registration must be a no-op when the SDK is unavailable."""

  def test_noop_without_sdk_or_extends_list_with_it(self):
    from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

    try:
      from openhands.sdk.llm.utils import model_features
    except ImportError:
      # SDK absent (every path except the openhands eval image): no-raise.
      register_openhands_reasoning_replay_models()
      return

    register_openhands_reasoning_replay_models()
    register_openhands_reasoning_replay_models()  # idempotent
    for model in (
        "openrouter/moonshotai/kimi-k3",
        "openrouter/z-ai/glm-5.2",
        "openrouter/qwen/qwen3.6-35b-a3b",
        "openrouter/openai/gpt-oss-120b",
    ):
      self.assertTrue(
          model_features.get_features(model).send_reasoning_content, model
      )
    self.assertEqual(
        model_features.SEND_REASONING_CONTENT_MODELS.count("kimi-k3"), 1
    )

  def test_gemini_registration_is_exact_and_idempotent(self):
    from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

    model_features = ModuleType("openhands.sdk.llm.utils.model_features")
    model_features.SEND_REASONING_CONTENT_MODELS = []
    utils = ModuleType("openhands.sdk.llm.utils")
    utils.model_features = model_features
    llm = ModuleType("openhands.sdk.llm")
    llm.utils = utils
    sdk = ModuleType("openhands.sdk")
    sdk.llm = llm
    openhands = ModuleType("openhands")
    openhands.sdk = sdk
    # New Flash releases register LiteLLM metadata; keep the real package (and
    # its remote cost-map fetch) out of this unit test.
    litellm = ModuleType("litellm")
    litellm.model_cost = {}
    litellm.register_model = litellm.model_cost.update

    modules = {
        "litellm": litellm,
        "openhands": openhands,
        "openhands.sdk": sdk,
        "openhands.sdk.llm": llm,
        "openhands.sdk.llm.utils": utils,
        "openhands.sdk.llm.utils.model_features": model_features,
    }
    with patch.dict(sys.modules, modules):
      model = "gemini/gemini-3.5-flash"
      register_openhands_reasoning_replay_models(model)
      register_openhands_reasoning_replay_models(model)
      for name in ("gemini-3.8-flash", "gemini-4-argon"):
        register_openhands_reasoning_replay_models(f"gemini/{name}")
      # A Gemini model without a configuration reasons by default, so it
      # replays its thought signatures like the configured ones.
      register_openhands_reasoning_replay_models("gemini/gemini-without-a-file")

    self.assertEqual(
        model_features.SEND_REASONING_CONTENT_MODELS.count(model), 1
    )
    self.assertIn(
        "gemini/gemini-without-a-file",
        model_features.SEND_REASONING_CONTENT_MODELS,
    )
    self.assertNotIn("gemini", model_features.SEND_REASONING_CONTENT_MODELS)
    for name in ("gemini-3.8-flash", "gemini-4-argon"):
      model = f"gemini/{name}"
      self.assertIn(model, model_features.SEND_REASONING_CONTENT_MODELS)
      # Subset, not equality: the declared-capability fallback may already
      # have added fields (e.g. supports_function_calling), depending on
      # whether an earlier test imported the real LiteLLM runtime first.
      self.assertLessEqual(
          {
              "litellm_provider": "gemini",
              "mode": "chat",
              "supports_reasoning": True,
              "supports_system_messages": True,
          }.items(),
          litellm.model_cost[model].items(),
      )
