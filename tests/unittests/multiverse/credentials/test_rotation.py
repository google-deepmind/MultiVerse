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

"""Tests for multiverse.credentials.rotation."""

import contextlib
import io
import os
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch


def _capture_stdout(fn, *args, **kwargs):
  """Run `fn(*args, **kwargs)` while capturing print() output. Returns (result, stdout)."""
  buf = io.StringIO()
  with contextlib.redirect_stdout(buf):
    result = fn(*args, **kwargs)
  return result, buf.getvalue()


from multiverse.credentials.rotation import _parse_keys
from multiverse.credentials.rotation import is_invalid_key_error
from multiverse.credentials.rotation import is_rotatable_error
from multiverse.credentials.rotation import KeyRotator
from multiverse.credentials.rotation import resolve_api_keys


class TestParseKeys(unittest.TestCase):

  def test_empty(self):
    self.assertEqual(_parse_keys(None), [])
    self.assertEqual(_parse_keys(""), [])
    self.assertEqual(_parse_keys("   "), [])

  def test_single(self):
    self.assertEqual(_parse_keys("abc"), ["abc"])

  def test_multi_with_whitespace_and_empties(self):
    self.assertEqual(
        _parse_keys(" a, b ,, c , "),
        ["a", "b", "c"],
    )


class TestKeyRotator(unittest.TestCase):

  def test_empty_pool_returns_none(self):
    r = KeyRotator(keys=[])
    self.assertIsNone(r.get_key())
    self.assertEqual(len(r), 0)

  def test_single_key_always_returned(self):
    r = KeyRotator(keys=["only"], cooldown_seconds=60)
    self.assertEqual(r.get_key(), "only")
    # Even after marking rate-limited, the least-cooled fallback returns it.
    r.mark_rate_limited("only")
    self.assertEqual(r.get_key(), "only")
    self.assertEqual(len(r), 1)

  def test_primary_preference(self):
    r = KeyRotator(keys=["A", "B", "C"], cooldown_seconds=60)
    self.assertEqual(r.get_key(), "A")
    # Marking A cooled rotates to B.
    r.mark_rate_limited("A")
    self.assertEqual(r.get_key(), "B")
    # Marking B cooled rotates to C.
    r.mark_rate_limited("B")
    self.assertEqual(r.get_key(), "C")

  def test_all_cooled_returns_least_cooled(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_rate_limited("A")
    # Make B's cooldown expire later than A's so A is "least cooled".
    time.sleep(0.01)
    r.mark_rate_limited("B")
    # A was cooled first => has shorter remaining cooldown => preferred.
    self.assertEqual(r.get_key(), "A")

  def test_cooldown_expiry_returns_to_primary(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=0)
    r.mark_rate_limited("A")
    # cooldown_seconds=0 => already expired
    self.assertEqual(r.get_key(), "A")

  def test_unknown_key_mark_is_noop(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_rate_limited("DOES_NOT_EXIST")
    # Pool is unaffected.
    self.assertEqual(r.get_key(), "A")

  def test_position_of(self):
    r = KeyRotator(keys=["alpha", "beta", "gamma"], cooldown_seconds=60)
    self.assertEqual(r.position_of("alpha"), 1)
    self.assertEqual(r.position_of("beta"), 2)
    self.assertEqual(r.position_of("gamma"), 3)
    self.assertEqual(r.position_of("not_in_pool"), 0)
    self.assertEqual(r.position_of(""), 0)

  def test_mark_invalid_excludes_key_permanently(self):
    r = KeyRotator(keys=["A", "B", "C"], cooldown_seconds=60)
    r.mark_invalid("A")
    # A is excluded even though no cooldowns have been set.
    self.assertEqual(r.get_key(), "B")
    # Time-based recovery does not bring A back.
    time.sleep(0.01)
    self.assertEqual(r.get_key(), "B")

  def test_mark_invalid_unknown_key_is_noop(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_invalid("DOES_NOT_EXIST")
    self.assertEqual(r.get_key(), "A")

  def test_mark_invalid_idempotent(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_invalid("A")
    r.mark_invalid("A")  # second call is a no-op (no extra log noise)
    self.assertEqual(r.get_key(), "B")

  def test_get_key_returns_none_when_all_invalid(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_invalid("A")
    r.mark_invalid("B")
    self.assertIsNone(r.get_key())

  def test_mark_invalid_log_does_not_leak_key_material(self):
    sentinel = "SENTINEL-INVALID-KEY-MATERIAL"
    r = KeyRotator(keys=["other-1", sentinel, "other-3"], cooldown_seconds=60)
    _, output = _capture_stdout(r.mark_invalid, sentinel)
    # No fragment of the sentinel may appear in output.
    self.assertNotIn(sentinel, output)
    self.assertNotIn(sentinel[-6:], output)
    # Position-based label is what we expect.
    self.assertIn("#2/3", output)
    self.assertIn("permanently disabled", output)

  def test_mark_invalid_logs_error_when_pool_exhausted(self):
    r = KeyRotator(keys=["A", "B"], cooldown_seconds=60)
    r.mark_invalid("A")  # pool not yet exhausted
    _, output = _capture_stdout(r.mark_invalid, "B")
    # last viable key flips → "All N API keys ..." line fires
    self.assertIn("All 2 API keys", output)

  def test_mark_rate_limited_log_does_not_leak_key_material(self):
    sentinel = "SENTINEL-KEY-MATERIAL-XYZZY"
    r = KeyRotator(keys=["other-1", sentinel, "other-3"], cooldown_seconds=60)
    _, output = _capture_stdout(r.mark_rate_limited, sentinel)
    # The sentinel key (and any 6+ char suffix of it) must not appear in output.
    self.assertNotIn(sentinel, output)
    self.assertNotIn(sentinel[-6:], output)
    self.assertNotIn(sentinel[-10:], output)
    # The position-based label is what we expect to see.
    self.assertIn("#2/3", output)

  def test_concurrent_access_is_safe(self):
    r = KeyRotator(keys=["A", "B", "C"], cooldown_seconds=1)
    errors = []

    def hammer():
      try:
        for _ in range(200):
          r.get_key()
          r.mark_rate_limited("A")
          r.get_key()
      except Exception as e:
        errors.append(e)

    threads = [threading.Thread(target=hammer) for _ in range(8)]
    for t in threads:
      t.start()
    for t in threads:
      t.join()
    self.assertEqual(errors, [])


class TestResolveApiKeys(unittest.TestCase):

  def setUp(self):
    # These tests exercise the pre-run fallback resolver. A runner test may
    # have installed the process-wide immutable snapshot earlier in the same
    # pytest process; production correctly gives that snapshot precedence.
    # Isolate this class explicitly instead of depending on collection order.
    snapshot_patcher = patch(
        "multiverse.credentials.views._ACTIVE_SNAPSHOT", None
    )
    snapshot_patcher.start()
    self.addCleanup(snapshot_patcher.stop)

    # Ensure no leakage from previous tests / dev env.
    for k in (
        "RESOLVE_TEST_KEY",
        "RESOLVE_TEST_KEYS",
    ):
      os.environ.pop(k, None)

  def tearDown(self):
    for k in (
        "RESOLVE_TEST_KEY",
        "RESOLVE_TEST_KEYS",
    ):
      os.environ.pop(k, None)

  def test_empty_for_blank_or_not_needed(self):
    self.assertEqual(resolve_api_keys(""), [])
    self.assertEqual(resolve_api_keys("not_needed"), [])

  def test_empty_when_neither_var_set(self):
    self.assertEqual(resolve_api_keys("RESOLVE_TEST_KEY"), [])

  def test_single_key_returns_single_element_list(self):
    os.environ["RESOLVE_TEST_KEY"] = "only"
    self.assertEqual(resolve_api_keys("RESOLVE_TEST_KEY"), ["only"])

  def test_plural_takes_precedence(self):
    os.environ["RESOLVE_TEST_KEY"] = "single_only"
    os.environ["RESOLVE_TEST_KEYS"] = "p1, p2 , p3"
    self.assertEqual(resolve_api_keys("RESOLVE_TEST_KEY"), ["p1", "p2", "p3"])

  def test_warning_when_both_set(self):
    os.environ["RESOLVE_TEST_KEY"] = "single"
    os.environ["RESOLVE_TEST_KEYS"] = "a,b"
    _, output = _capture_stdout(resolve_api_keys, "RESOLVE_TEST_KEY")
    self.assertIn("RESOLVE_TEST_KEYS takes precedence", output)

  def test_plural_lookup_uses_appended_S(self):
    # The plural is the single-key name with `S` appended:
    # GEMINI_API_KEY -> GEMINI_API_KEYS, CLAUDE_API_KEY -> CLAUDE_API_KEYS, etc.
    #
    # Pin the EnvConfig attrs to None for the duration: _read_env consults
    # EnvConfig BEFORE os.environ, and on a machine whose real .env defines
    # GEMINI_API_KEYS (loaded into EnvConfig class state by an earlier
    # test's module import of task_runtime/evaluate), the real pool would
    # otherwise shadow the values this test plants in os.environ.
    from multiverse.credentials import environment

    os.environ["GEMINI_API_KEYS"] = "g1,g2"
    try:
      with (
          patch.object(environment.EnvConfig, "GEMINI_API_KEYS", None),
          patch.object(environment.EnvConfig, "GEMINI_API_KEY", None),
      ):
        self.assertEqual(resolve_api_keys("GEMINI_API_KEY"), ["g1", "g2"])
    finally:
      os.environ.pop("GEMINI_API_KEYS", None)

  def test_reads_from_envconfig_when_present(self):
    # Patch EnvConfig so a value lives there but not in os.environ.
    from multiverse.credentials import environment

    with patch.object(
        environment.EnvConfig,
        "RESOLVE_TEST_KEY",
        "from_envconfig",
        create=True,
    ):
      self.assertEqual(resolve_api_keys("RESOLVE_TEST_KEY"), ["from_envconfig"])


class TestIsRotatableError(unittest.TestCase):

  def test_status_code_429(self):
    exc = SimpleNamespace(status_code=429)
    self.assertTrue(is_rotatable_error(exc))

  def test_status_code_503(self):
    exc = SimpleNamespace(status_code=503)
    self.assertTrue(is_rotatable_error(exc))

  def test_status_code_529(self):
    exc = SimpleNamespace(status_code=529)
    self.assertTrue(is_rotatable_error(exc))

  def test_code_attribute(self):
    exc = SimpleNamespace(code=429)
    self.assertTrue(is_rotatable_error(exc))

  def test_resource_exhausted_string(self):
    exc = Exception("got 429 RESOURCE_EXHAUSTED from upstream")
    self.assertTrue(is_rotatable_error(exc))

  def test_overloaded_string(self):
    exc = Exception("Overloaded: please try again later")
    self.assertTrue(is_rotatable_error(exc))

  def test_service_unavailable_string(self):
    exc = Exception("503 Service Unavailable")
    self.assertTrue(is_rotatable_error(exc))

  def test_auth_error_not_rotatable(self):
    exc = SimpleNamespace(status_code=401)
    self.assertFalse(is_rotatable_error(exc))

  def test_generic_500_not_rotatable(self):
    exc = SimpleNamespace(status_code=500)
    exc_with_msg = Exception("internal server error")
    self.assertFalse(is_rotatable_error(exc))
    self.assertFalse(is_rotatable_error(exc_with_msg))

  def test_none_safe(self):
    self.assertFalse(is_rotatable_error(None))

  def test_timeout_error_is_not_rotatable(self):
    """A timeout is retryable but says nothing about credential health."""
    self.assertFalse(
        is_rotatable_error(TimeoutError("Gemini API call timed out after 240s"))
    )

  def test_concurrent_futures_timeout_is_not_rotatable(self):
    """concurrent.futures.TimeoutError aliases TimeoutError on Py3.11+."""
    import concurrent.futures

    self.assertFalse(
        is_rotatable_error(concurrent.futures.TimeoutError("future timed out"))
    )


class TestIsInvalidKeyError(unittest.TestCase):
  """Strict invalid-key detector — generic 400s must NOT match."""

  def test_status_code_401(self):
    # Universal "not authenticated" — Anthropic, OpenAI, xAI, OpenRouter all return 401.
    exc = SimpleNamespace(status_code=401)
    self.assertTrue(is_invalid_key_error(exc))

  def test_code_attribute_401(self):
    # Google-style: 401 on the `code` attribute.
    exc = SimpleNamespace(code=401)
    self.assertTrue(is_invalid_key_error(exc))

  def test_google_400_with_api_key_invalid_reason(self):
    # The exact failure shape the user reported.
    exc = Exception(
        "400 INVALID_ARGUMENT. {'error': {'code': 400, 'status':"
        " 'INVALID_ARGUMENT', 'details': [{'reason': 'API_KEY_INVALID',"
        " 'domain': 'googleapis.com'}]}}"
    )
    self.assertTrue(is_invalid_key_error(exc))

  def test_google_400_with_api_key_not_valid_message(self):
    exc = Exception("400: API key not valid. Please pass a valid API key.")
    self.assertTrue(is_invalid_key_error(exc))

  def test_openai_invalid_api_key_string(self):
    exc = Exception(
        "Error code: 401 - {'error': {'code': 'invalid_api_key', 'message': "
        "'Incorrect API key provided: sk-...'}}"
    )
    self.assertTrue(is_invalid_key_error(exc))

  def test_anthropic_invalid_x_api_key_string(self):
    exc = Exception("authentication_error: invalid x-api-key")
    self.assertTrue(is_invalid_key_error(exc))

  def test_incorrect_api_key_message(self):
    exc = Exception("Incorrect API key provided: ****")
    self.assertTrue(is_invalid_key_error(exc))

  def test_generic_400_not_invalid_key(self):
    # User's explicit constraint: a malformed-request 400 must NOT trigger rotation.
    exc = SimpleNamespace(status_code=400)
    self.assertFalse(is_invalid_key_error(exc))
    exc_with_msg = Exception("400 Bad Request: malformed JSON body")
    self.assertFalse(is_invalid_key_error(exc_with_msg))
    # Bad tool schema is the kind of 400 we explicitly do NOT want to rotate on.
    exc_schema = SimpleNamespace(
        status_code=400,
        args=("Invalid value for tool schema: 'parameters' must be an object",),
    )
    self.assertFalse(is_invalid_key_error(exc_schema))

  def test_generic_500_not_invalid_key(self):
    self.assertFalse(is_invalid_key_error(SimpleNamespace(status_code=500)))

  def test_429_not_invalid_key(self):
    # Rate-limit is a different category, handled by is_rotatable_error.
    self.assertFalse(is_invalid_key_error(SimpleNamespace(status_code=429)))

  def test_403_not_invalid_key(self):
    # 403 could be quota/permission; intentionally excluded from invalid-key.
    self.assertFalse(is_invalid_key_error(SimpleNamespace(status_code=403)))

  def test_none_safe(self):
    self.assertFalse(is_invalid_key_error(None))

  def test_disjoint_from_rotatable(self):
    # Rate-limit shouldn't trip the invalid-key detector and vice-versa.
    rl = SimpleNamespace(status_code=429)
    ik = SimpleNamespace(status_code=401)
    self.assertTrue(is_rotatable_error(rl) and not is_invalid_key_error(rl))
    self.assertTrue(is_invalid_key_error(ik) and not is_rotatable_error(ik))


class TestSwapKeyIntegration(unittest.TestCase):
  """A fake client built on RotatingKeyMixin actually rotates through its keys."""

  def _make_fake_client_class(self):
    from multiverse.providers.key_rotation import RotatingKeyMixin

    class FakeClient(RotatingKeyMixin):

      def __init__(self, api_keys: list[str]):
        self.rebuilt_with: list[str] = []
        self._init_rotation(api_keys)
        if self._current_key:
          self._rebuild_client(self._current_key)

      def _rebuild_client(self, api_key: str) -> None:
        self.rebuilt_with.append(api_key)

    return FakeClient

  def test_swap_key_rebuilds_with_next_key(self):
    FakeClient = self._make_fake_client_class()
    client = FakeClient(api_keys=["k1", "k2", "k3"])
    self.assertEqual(client._current_key, "k1")
    self.assertEqual(client.rebuilt_with, ["k1"])

    self.assertTrue(client.swap_key())
    self.assertEqual(client._current_key, "k2")
    self.assertEqual(client.rebuilt_with, ["k1", "k2"])

    self.assertTrue(client.swap_key())
    self.assertEqual(client._current_key, "k3")

  def test_swap_key_noop_with_single_key(self):
    FakeClient = self._make_fake_client_class()
    client = FakeClient(api_keys=["only"])
    self.assertEqual(client.rebuilt_with, ["only"])
    self.assertFalse(client.swap_key())
    # _rebuild_client not called again.
    self.assertEqual(client.rebuilt_with, ["only"])

  def test_swap_key_noop_with_empty_list(self):
    FakeClient = self._make_fake_client_class()
    client = FakeClient(api_keys=[])
    self.assertEqual(client.rebuilt_with, [])
    self.assertIsNone(client._current_key)
    self.assertFalse(client.swap_key())

  def test_swap_key_log_does_not_leak_key_material(self):
    FakeClient = self._make_fake_client_class()
    sentinel_a = "SENTINEL-AAA-LONG-ENOUGH-FOR-SUFFIX"
    sentinel_b = "SENTINEL-BBB-LONG-ENOUGH-FOR-SUFFIX"
    client = FakeClient(api_keys=[sentinel_a, sentinel_b])

    result, output = _capture_stdout(client.swap_key)
    self.assertTrue(result)

    # Neither key (full or any meaningful suffix) may appear in output.
    for sentinel in (sentinel_a, sentinel_b):
      self.assertNotIn(sentinel, output)
      self.assertNotIn(sentinel[-6:], output)
      self.assertNotIn(sentinel[-10:], output)
    # The position-based "Rotated #1 -> #2" label is what we expect.
    self.assertIn("#1 -> #2", output)
    self.assertIn("pool size 2", output)
    # Default reason is rate-limit.
    self.assertIn("rate-limit", output)

  def test_swap_key_invalid_reason_permanently_disables_key(self):
    FakeClient = self._make_fake_client_class()
    client = FakeClient(api_keys=["k1", "k2", "k3"])
    self.assertEqual(client._current_key, "k1")

    # Permanently disable k1.
    self.assertTrue(client.swap_key(reason="invalid"))
    self.assertEqual(client._current_key, "k2")

    # Now disable k2 too.
    self.assertTrue(client.swap_key(reason="invalid"))
    self.assertEqual(client._current_key, "k3")

    # Both bad keys never re-enter the pool — confirmed by checking get_key.
    self.assertEqual(client._rotator.get_key(), "k3")

    # Disable k3 → no alternative remains, swap returns False.
    self.assertFalse(client.swap_key(reason="invalid"))
    self.assertIsNone(client._rotator.get_key())

  def test_swap_key_invalid_log_uses_invalid_label(self):
    FakeClient = self._make_fake_client_class()
    client = FakeClient(api_keys=["k1", "k2"])
    result, output = _capture_stdout(client.swap_key, reason="invalid")
    self.assertTrue(result)
    self.assertIn("reason: invalid", output)
    self.assertNotIn("rate-limit", output)


class TestMaybeSwapKey(unittest.TestCase):
  """`_maybe_swap_key` is the dispatch helper invoke_with_retry uses.

  Tested directly (not via invoke_with_retry) because tenacity's exponential
  backoff for rate-limit errors would make the test wait for many seconds.
  """

  def _make_llm(self, swap_result=False):
    class FakeLLM:
      swap_calls: list = []

      def swap_key(self, reason: str = "rate_limit") -> bool:
        FakeLLM.swap_calls.append(reason)
        return swap_result

    FakeLLM.swap_calls = []
    return FakeLLM()

  def test_dispatch_invalid_key_calls_swap_with_invalid_reason(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    llm = self._make_llm()
    _maybe_swap_key(llm, Exception("400: API key not valid"))
    self.assertEqual(llm.swap_calls, ["invalid"])

  def test_successful_swap_marks_a_replacement_for_retry(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    llm = self._make_llm(swap_result=True)
    error = Exception("400: API key not valid")

    _maybe_swap_key(llm, error)

    self.assertTrue(error._multiverse_key_rotation_handled)
    self.assertTrue(error._multiverse_key_replacement_available)

  def test_unsuccessful_swap_is_handled_without_claiming_a_replacement(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    llm = self._make_llm(swap_result=False)
    error = Exception("400: API key not valid")

    _maybe_swap_key(llm, error)

    self.assertTrue(error._multiverse_key_rotation_handled)
    self.assertFalse(hasattr(error, "_multiverse_key_replacement_available"))

  def test_dispatch_rate_limit_calls_swap_with_default_reason(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    class RateLimit(Exception):
      status_code = 429

    llm = self._make_llm()
    _maybe_swap_key(llm, RateLimit("429 rate limit"))
    self.assertEqual(llm.swap_calls, ["rate_limit"])

  def test_dispatch_unrelated_error_does_not_swap(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    class BadRequest(Exception):
      status_code = 400

    llm = self._make_llm()
    # Plain 400 (malformed request) — must NOT trigger rotation.
    _maybe_swap_key(llm, BadRequest("Invalid tool schema"))
    self.assertEqual(llm.swap_calls, [])

  def test_dispatch_timeout_error_does_not_swap_keys(self):
    """Retrying a timeout must preserve the healthy credential."""
    from multiverse.utils.model_utils import _maybe_swap_key

    llm = self._make_llm()
    _maybe_swap_key(llm, TimeoutError("Gemini API call timed out after 240s"))
    self.assertEqual(llm.swap_calls, [])

  def test_dispatch_does_not_rotate_an_error_gemini_already_handled(self):
    """The generic retry hook must not cool Gemini's replacement key."""
    from multiverse.utils.model_utils import _maybe_swap_key

    class RateLimit(Exception):
      status_code = 429

    llm = self._make_llm()
    exc = RateLimit("429 rate limit")
    exc._multiverse_key_rotation_handled = True
    _maybe_swap_key(llm, exc)
    self.assertEqual(llm.swap_calls, [])

  def test_dispatch_no_swap_method_is_noop(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    # Object with no swap_key — silently does nothing.
    _maybe_swap_key(object(), Exception("400: API key not valid"))

  def test_dispatch_swap_exception_is_swallowed(self):
    from multiverse.utils.model_utils import _maybe_swap_key

    class BrokenLLM:

      def swap_key(self, reason: str = "rate_limit") -> bool:
        raise RuntimeError("rotation broke")

    # Should not raise — original-error preservation invariant.
    _maybe_swap_key(BrokenLLM(), Exception("400: API key not valid"))


if __name__ == "__main__":
  unittest.main()


def test_google_quota_403_rotates_but_bad_key_and_foreign_403s_do_not():
  """A Google 403 without an invalid-key marker allows bounded key rotation.
  A marked-bad key or a non-Google 403 does not."""
  from multiverse.credentials.rotation import is_google_quota_403

  class ClientError(RuntimeError):
    pass

  ClientError.__module__ = "google.genai.errors"

  quota = ClientError("PERMISSION_DENIED: quota exceeded for project")
  quota.status_code = 403
  assert is_google_quota_403(quota) is True

  bad_key = ClientError("API_KEY_INVALID: API key not valid")
  bad_key.status_code = 403
  assert is_google_quota_403(bad_key) is False

  not_403 = ClientError("RESOURCE_EXHAUSTED")
  not_403.status_code = 429
  assert is_google_quota_403(not_403) is False

  foreign = RuntimeError("forbidden")
  foreign.status_code = 403
  assert is_google_quota_403(foreign) is False
