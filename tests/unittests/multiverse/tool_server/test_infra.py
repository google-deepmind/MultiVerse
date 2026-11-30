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

"""The classifier that must work INSIDE the harness image."""

import socket
import ssl
import unittest

from multiverse.tool_server.infra import classify_infra_exception
from multiverse.tool_server.infra import has_provider_exception

READ_TIMEOUT_MESSAGE = (
    "HTTPConnectionPool(host='localhost', port=7143): Read timed out."
    " (read timeout=120)"
)


# The image ships two interpreters: /usr/local/bin/python (stdlib only) and
# /content/.venv/bin/python (serves the app). The classifier works under
# both, which is why it matches by type NAME instead of importing requests.


class ImportContractTest(unittest.TestCase):

  def test_module_imports_nothing_outside_the_stdlib(self):
    """The slim harness image needs a stdlib-only error classifier."""
    from multiverse.tool_server import infra as mod

    with open(mod.__file__, "r", encoding="utf-8") as handle:
      source = handle.read()
    for line in source.splitlines():
      stripped = line.strip()
      if stripped.startswith(("import ", "from ")):
        self.assertNotIn("multiverse", stripped)
        self.assertNotIn("requests", stripped)
        self.assertNotIn("fastapi", stripped)


class NetworkExceptionClassificationTest(unittest.TestCase):
  """Network exception types classify as infra; their wording does not."""

  def test_requests_read_timeout_by_type(self):
    import requests.exceptions as rx

    self.assertEqual(
        classify_infra_exception(rx.ReadTimeout(READ_TIMEOUT_MESSAGE)),
        "ReadTimeout",
    )

  def test_a_same_named_class_from_another_module_is_not_infra(self):
    """Name matching is scoped to network modules.

    Bare-name matching would classify the simulators' own exceptions as
    infrastructure, which removes genuine model failures from the
    denominator. A class merely CALLED ReadTimeout, defined somewhere else,
    must not be enough.
    """

    class ReadTimeout(Exception):  # module: this test file
      pass

    self.assertIsNone(classify_infra_exception(ReadTimeout("boom")))
    self.assertIsNone(
        classify_infra_exception(ReadTimeout(READ_TIMEOUT_MESSAGE))
    )

  def test_stdlib_network_types(self):
    for exc in (
        TimeoutError("x"),
        socket.timeout("x"),
        ConnectionResetError("x"),
        ConnectionRefusedError("x"),
        BrokenPipeError("x"),
        socket.gaierror("x"),
        ssl.SSLError("x"),
    ):
      with self.subTest(exc=type(exc).__name__):
        self.assertIsNotNone(classify_infra_exception(exc))

  def test_generic_exception_carrying_transport_prose_is_not_trusted(self):
    self.assertIsNone(
        classify_infra_exception(RuntimeError(READ_TIMEOUT_MESSAGE))
    )
    self.assertIsNone(
        classify_infra_exception(RuntimeError("503 service unavailable"))
    )
    self.assertIsNone(
        classify_infra_exception(RuntimeError("too many requests"))
    )
    self.assertIsNone(classify_infra_exception(RuntimeError("transient_infra")))

  def test_wrapped_transport_failure_is_found_through_the_chain(self):
    try:
      try:
        raise ConnectionResetError("peer reset")
      except ConnectionResetError as inner:
        raise RuntimeError("call failed") from inner
    except RuntimeError as outer:
      self.assertIsNotNone(classify_infra_exception(outer))

  def test_unrelated_implicit_context_does_not_veto_outer_timeout(self):
    import requests.exceptions as rx

    try:
      try:
        raise ValueError("unrelated assertion helper error")
      except ValueError:
        raise rx.ReadTimeout("independent transport timeout")
    except rx.ReadTimeout as outer:
      self.assertIsInstance(outer.__context__, ValueError)
      self.assertIsNone(outer.__cause__)
      self.assertEqual(classify_infra_exception(outer), "ReadTimeout")


class HttpStatusTest(unittest.TestCase):
  """A carried HTTP status decides, in both directions."""

  def _raise_for(self, status):
    import requests

    resp = requests.Response()
    resp.status_code = status
    resp.url = "http://harness/x"
    resp.reason = "reason"
    try:
      resp.raise_for_status()
    except Exception as e:  # noqa: BLE001
      return e
    return None

  def test_request_timeout_whole_5xx_range_and_rate_limits_are_infra(self):
    """Enumerating selected codes left 501/505/508/529 read as model
    failures. Any 5xx means the server could not serve the request."""
    for status in (
        408,
        429,
        500,
        501,
        502,
        503,
        504,
        505,
        507,
        508,
        509,
        529,
        599,
    ):
      with self.subTest(status=status):
        evidence = classify_infra_exception(self._raise_for(status))
        self.assertIsNotNone(evidence, f"HTTP {status} was not infra")
        self.assertIn(str(status), evidence)

  def test_provider_quota_prose_on_4xx_has_no_infra_authority(self):
    """Free-form provider text cannot choose a skip disposition."""
    provider_error = type(
        "BadRequestError", (RuntimeError,), {"__module__": "anthropic"}
    )
    for message in (
        (
            "400 Client Error: You have reached your specified workspace API"
            " usage limits"
        ),
        "429-style quota exhausted: insufficient_quota",
        "402 Client Error: PAYMENT_REQUIRED",
        "400: Your credit balance is too low",
        "400: You exceeded your current quota, please check your plan",
        "401 authentication_error: invalid x-api-key",
        "400 API key not valid. Please pass a valid API key.",
    ):
      with self.subTest(message=message[:40]):
        exc = provider_error(message)
        exc.status_code = 400
        self.assertIsNone(classify_infra_exception(exc))
        self.assertTrue(has_provider_exception(exc))

  def test_provider_wrapper_is_detected_without_classifying_its_prose(self):
    provider_error = type(
        "BadRequestError", (RuntimeError,), {"__module__": "anthropic"}
    )
    try:
      outer = provider_error(
          "400 Client Error: You have reached your specified workspace API"
          " usage limits"
      )
      raise outer from self._raise_for(400)
    except Exception as outer:  # noqa: BLE001
      self.assertIsNone(classify_infra_exception(outer))
      self.assertTrue(has_provider_exception(outer))

  def test_auth_prose_without_provider_type_is_not_infra(self):
    inner = self._raise_for(401)
    try:
      raise RuntimeError("authentication_error: invalid x-api-key") from inner
    except RuntimeError as outer:
      self.assertIsNone(classify_infra_exception(outer))

  def test_openai_typed_401_is_infra_without_generic_phrase_matching(self):
    """OpenAI says "Incorrect API key", which is unsafe as a global phrase."""
    openai_auth_error = type(
        "AuthenticationError",
        (Exception,),
        {"__module__": "openai"},
    )("Incorrect API key provided")
    openai_auth_error.status_code = 401
    self.assertEqual(
        classify_infra_exception(openai_auth_error),
        "AuthenticationError HTTP 401",
    )

  def test_openai_auth_type_and_status_can_be_split_across_the_chain(self):
    """Wrappers routinely retain the type while an inner error has the status."""
    openai_auth_error = type(
        "AuthenticationError",
        (Exception,),
        {"__module__": "openai.resources"},
    )("Incorrect API key provided")
    try:
      raise openai_auth_error from self._raise_for(401)
    except Exception as outer:  # noqa: BLE001
      self.assertEqual(
          classify_infra_exception(outer),
          "AuthenticationError HTTP 401",
      )

  def test_typed_google_credential_failures_are_infra(self):
    from google.api_core import exceptions as api_exceptions
    from google.auth import exceptions as auth_exceptions

    for exc in (
        api_exceptions.Unauthenticated(
            "Request is missing required authentication credential."
        ),
        api_exceptions.Unauthorized(
            "Request has invalid authentication credentials."
        ),
        api_exceptions.Forbidden(
            "Request had invalid authentication credentials."
        ),
        api_exceptions.PermissionDenied(
            "The configured principal cannot invoke this API."
        ),
        auth_exceptions.RefreshError("Could not refresh access token."),
        auth_exceptions.DefaultCredentialsError(
            "Application default credentials are unavailable."
        ),
    ):
      with self.subTest(exc=type(exc).__name__):
        self.assertIsNotNone(classify_infra_exception(exc))

  def test_same_named_non_google_credential_type_is_not_infra(self):
    class RefreshError(Exception):
      pass

    self.assertIsNone(
        classify_infra_exception(RefreshError("credential refresh failed"))
    )

  def test_same_named_non_provider_401_is_not_infra(self):
    class AuthenticationError(Exception):
      pass

    exc = AuthenticationError("account is not authenticated")
    exc.status_code = 401
    self.assertIsNone(classify_infra_exception(exc))

  def test_business_quota_and_billing_text_stays_a_model_failure(self):
    """Generic business nouns in a message or URL are not provider errors."""
    cases = (
        (404, "http://harness/ces_billing/get_invoice/missing"),
        (404, "http://harness/shopster/orders/billing_address/missing"),
        (403, "http://harness/admin/quota/setting"),
    )
    for status, url in cases:
      with self.subTest(status=status, url=url):
        import requests

        resp = requests.Response()
        resp.status_code = status
        resp.url = url
        resp.reason = (
            "quota setting forbidden"
            if status == 403
            else "business record not found"
        )
        try:
          resp.raise_for_status()
        except Exception as exc:  # noqa: BLE001
          self.assertIsNone(classify_infra_exception(exc))

  def test_a_wrapped_plain_client_error_stays_a_model_failure(self):
    import requests

    for status in (403, 404):
      with self.subTest(status=status):
        resp = requests.Response()
        resp.status_code = status
        resp.url = "http://x"
        resp.reason = "x"
        try:
          try:
            resp.raise_for_status()
          except Exception as inner:  # noqa: BLE001
            raise type(inner)(f"{status} Client Error: x for url: http://x")
        except Exception as outer:  # noqa: BLE001
          self.assertIsNone(classify_infra_exception(outer))

  def test_other_client_errors_are_model_failures(self):
    """A 404 for a record the model never created is a model failure."""
    for status in (400, 403, 404, 409, 422):
      with self.subTest(status=status):
        exc = self._raise_for(status)
        exc.args = (f"{status} Client Error: reason for url: http://x",)
        self.assertIsNone(classify_infra_exception(exc))

  def test_a_status_stops_looser_matching(self):
    """A 404 must not then be rescued by a network-ish type or phrase."""
    exc = self._raise_for(404)
    self.assertIsNone(classify_infra_exception(exc))


class SimulatorExceptionTest(unittest.TestCase):
  """The simulators' own exception classes are model failures."""

  def test_repository_exception_names_are_not_infra(self):
    class SeatsUnavailableError(Exception):
      pass

    class MediaUnavailableError(Exception):
      pass

    class AudioSystemUnavailableError(Exception):
      pass

    class ConnectionError(Exception):  # noqa: A001 - a simulator's own class
      pass

    for exc in (
        SeatsUnavailableError("no seats on that flight"),
        MediaUnavailableError("media not found"),
        AudioSystemUnavailableError("audio system off"),
        ConnectionError("simulator handle closed"),
    ):
      with self.subTest(exc=type(exc).__name__):
        self.assertIsNone(classify_infra_exception(exc))

  def test_a_task_message_mentioning_a_timeout_is_not_infra(self):
    """Bare "timed out"/"unavailable" matching swallowed real failures."""
    for message in (
        "Expected export job timed out before completion",
        "the requested seat is unavailable",
        "job unavailable for this account",
    ):
      with self.subTest(message=message):
        self.assertIsNone(classify_infra_exception(RuntimeError(message)))


class ModelFailureTest(unittest.TestCase):
  """Genuine failures must never be reclassified as infra."""

  def test_logic_errors_are_model_failures(self):
    for exc in (
        AssertionError("expected 3 issues in DEPLOY, found 1"),
        KeyError("issue-123"),
        IndexError("list index out of range"),
        AttributeError("'NoneType' object has no attribute 'id'"),
        TypeError("unsupported operand"),
        ValueError("invalid literal"),
        NameError("name 'zira' is not defined"),
    ):
      with self.subTest(exc=type(exc).__name__):
        self.assertIsNone(classify_infra_exception(exc))

  def test_a_logic_error_wrapping_a_timeout_stays_a_model_failure(self):
    """Assertion code that swallows a timeout and raises its own error is
    making a claim about the model; we must not override it."""
    try:
      try:
        raise TimeoutError("read timed out")
      except TimeoutError as inner:
        raise ValueError("record missing") from inner
    except ValueError as outer:
      self.assertIsNone(classify_infra_exception(outer))

  def test_none_and_plain_messages(self):
    self.assertIsNone(classify_infra_exception(None))
    self.assertIsNone(classify_infra_exception(Exception("nothing special")))


if __name__ == "__main__":
  unittest.main()
