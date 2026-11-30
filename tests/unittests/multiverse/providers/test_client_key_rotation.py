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

"""Tests for API-key rotation wiring across provider clients and model_factory.

Covers two guarantees:
  1. Single key -- a single key (one-element list OR bare string) disables
     rotation and builds the SDK client once with that key.
  2. Rotation -- with multiple keys, swap_key() advances the key and rebuilds
     the underlying SDK client with the new credential.
"""

import os
from types import SimpleNamespace
import unittest
from unittest import mock

from multiverse.providers.key_rotation import RotatingKeyMixin

_OPENAI = "multiverse.providers.openai_client.OpenAI"
_ANTHROPIC = "multiverse.providers.anthropic_client.Anthropic"
_ROUTER_OPENAI = "multiverse.providers.openrouter_client.OpenAI"


class TestSingleKeyDisablesRotation(unittest.TestCase):
  """One key => rotation disabled, SDK built once with that key."""

  @mock.patch(_OPENAI)
  def test_openai_single_element_list(self, mock_openai):
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient(api_keys=["only-key"], model_name="gpt-x")
    self.assertIsInstance(client, RotatingKeyMixin)
    self.assertEqual(client._current_key, "only-key")
    # Rotation is a no-op with a single key.
    self.assertFalse(client.swap_key())
    mock_openai.assert_called_once()
    self.assertEqual(mock_openai.call_args.kwargs["api_key"], "only-key")

  @mock.patch(_OPENAI)
  def test_openai_bare_string_is_a_one_element_pool(self, mock_openai):
    # A bare string is normalized to a one-element pool.
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient(api_keys="only-key", model_name="gpt-x")
    self.assertEqual(client._current_key, "only-key")
    self.assertFalse(client.swap_key())

  @mock.patch(_ANTHROPIC)
  def test_anthropic_single_key(self, mock_anthropic):
    from multiverse.providers.anthropic_client import AnthropicClient

    client = AnthropicClient(api_keys=["a-key"], model_name="claude-x")
    self.assertEqual(client._current_key, "a-key")
    self.assertFalse(client.swap_key())
    self.assertEqual(mock_anthropic.call_args.kwargs["api_key"], "a-key")
    self.assertEqual(
        mock_anthropic.call_args.kwargs["base_url"],
        "https://api.anthropic.com",
    )

  @mock.patch(_ROUTER_OPENAI)
  def test_openrouter_single_key(self, mock_openai):
    from multiverse.providers.openrouter_client import OpenRouterClient

    client = OpenRouterClient(api_keys=["r-key"], model_name="prov/model")
    self.assertEqual(client._current_key, "r-key")
    self.assertFalse(client.swap_key())
    self.assertEqual(mock_openai.call_args.kwargs["api_key"], "r-key")
    self.assertEqual(mock_openai.call_args.kwargs["max_retries"], 0)

  def test_litellm_single_key(self):
    from multiverse.providers.litellm_client import LiteLLMClient

    client = LiteLLMClient(api_keys=["l-key"], model_name="gpt-4")
    self.assertEqual(client._current_key, "l-key")
    self.assertEqual(client.api_key, "l-key")
    self.assertFalse(client.swap_key())

  def test_gemini_single_key(self):
    from multiverse.providers.gemini_client import GeminiClient

    client = GeminiClient(api_keys=["g-key"], model_name="gemini-x")
    self.assertEqual(client._current_key, "g-key")
    self.assertFalse(client.swap_key())
    # The native SDK client lives only in the killable per-call worker.
    self.assertIsNone(client.client)
    self.assertFalse(hasattr(client, "_use_vertex"))


class TestMultiKeyRotation(unittest.TestCase):
  """Multiple keys => swap_key advances the key and rebuilds the SDK client."""

  @mock.patch(_OPENAI)
  def test_openai_rotates_and_rebuilds(self, mock_openai):
    from multiverse.providers.openai_client import OpenAIClient

    client = OpenAIClient(api_keys=["k1", "k2"], model_name="gpt-x")
    self.assertEqual(client._current_key, "k1")
    self.assertEqual(mock_openai.call_args.kwargs["api_key"], "k1")

    self.assertTrue(client.swap_key())  # rate-limit rotation
    self.assertEqual(client._current_key, "k2")
    # SDK client rebuilt with the new key.
    self.assertEqual(mock_openai.call_args.kwargs["api_key"], "k2")

  @mock.patch(_ANTHROPIC)
  def test_anthropic_rotates_on_invalid(self, mock_anthropic):
    from multiverse.providers.anthropic_client import AnthropicClient

    client = AnthropicClient(api_keys=["k1", "k2"], model_name="claude-x")
    self.assertTrue(client.swap_key(reason="invalid"))
    self.assertEqual(client._current_key, "k2")
    self.assertEqual(mock_anthropic.call_args.kwargs["api_key"], "k2")

  @mock.patch(_ANTHROPIC)
  def test_anthropic_explicit_base_is_frozen_across_key_rotation(
      self, mock_anthropic
  ):
    from multiverse.providers.anthropic_client import AnthropicClient

    with mock.patch.dict(
        os.environ,
        {"ANTHROPIC_BASE_URL": "https://environment.example/v1"},
    ):
      client = AnthropicClient(
          api_keys=["k1", "k2"],
          model_name="claude-x",
          base_url="https://frozen.example/v1//",
      )
      os.environ["ANTHROPIC_BASE_URL"] = "https://changed.example/v1"
      self.assertTrue(client.swap_key(reason="invalid"))

    self.assertEqual(mock_anthropic.call_count, 2)
    self.assertEqual(
        [call.kwargs["base_url"] for call in mock_anthropic.call_args_list],
        ["https://frozen.example/v1", "https://frozen.example/v1"],
    )

  @mock.patch(_ANTHROPIC)
  def test_anthropic_blank_base_uses_explicit_official_default(
      self, mock_anthropic
  ):
    from multiverse.providers.anthropic_client import AnthropicClient

    for raw_base in ("", "   "):
      with self.subTest(raw_base=raw_base):
        mock_anthropic.reset_mock()
        AnthropicClient(
            api_keys=["k1"],
            model_name="claude-x",
            base_url=raw_base,
        )
        self.assertEqual(
            mock_anthropic.call_args.kwargs["base_url"],
            "https://api.anthropic.com",
        )

  @mock.patch(_ANTHROPIC)
  def test_anthropic_environment_base_is_captured_across_key_rotation(
      self, mock_anthropic
  ):
    from multiverse.providers.anthropic_client import AnthropicClient

    with mock.patch.dict(
        os.environ,
        {"ANTHROPIC_BASE_URL": "https://frozen.example/v1"},
    ):
      client = AnthropicClient(api_keys=["k1", "k2"], model_name="claude-x")
      os.environ["ANTHROPIC_BASE_URL"] = "https://changed.example/v1"
      self.assertTrue(client.swap_key(reason="invalid"))

    self.assertEqual(
        [call.kwargs["base_url"] for call in mock_anthropic.call_args_list],
        ["https://frozen.example/v1", "https://frozen.example/v1"],
    )

  def test_litellm_rotates_updates_api_key_field(self):
    from multiverse.providers.litellm_client import LiteLLMClient

    client = LiteLLMClient(api_keys=["k1", "k2"], model_name="gpt-4")
    self.assertEqual(client.api_key, "k1")
    self.assertTrue(client.swap_key())
    self.assertEqual(client.api_key, "k2")

  def test_gemini_rotates_parent_credential_state(self):
    from multiverse.providers.gemini_client import GeminiClient

    client = GeminiClient(api_keys=["k1", "k2"], model_name="gemini-x")
    self.assertTrue(client.swap_key())
    self.assertEqual(client._current_key, "k2")
    # The next subprocess request snapshots k2; no in-process SDK transport
    # exists to rebuild.
    self.assertIsNone(client.client)

  def test_late_failure_marks_the_key_that_made_the_call(self):
    """A delayed k1 failure must never cool the replacement k2."""

    class Client(RotatingKeyMixin):

      def _rebuild_client(self, api_key):
        self.client = f"client-for-{api_key}"

    client = Client()
    client._init_rotation(["k1", "k2"])
    client._rebuild_client("k1")
    _, first_failed_key = client._snapshot_client_and_key()
    _, second_failed_key = client._snapshot_client_and_key()

    first = type("RateLimit", (Exception,), {"status_code": 429})("first")
    client._handle_key_failure(first, first_failed_key)
    self.assertEqual(client._current_key, "k2")
    self.assertTrue(first._multiverse_key_rotation_handled)
    self.assertTrue(first._multiverse_key_replacement_available)

    second = type("RateLimit", (Exception,), {"status_code": 429})("second")
    client._handle_key_failure(second, second_failed_key)
    self.assertEqual(client._current_key, "k2")
    self.assertEqual(client.client, "client-for-k2")
    self.assertNotIn("k2", client._rotator._cooldowns)
    self.assertTrue(second._multiverse_key_rotation_handled)
    self.assertTrue(second._multiverse_key_replacement_available)

  def test_handled_failure_without_an_alternative_does_not_claim_replacement(
      self,
  ):
    class Client(RotatingKeyMixin):

      def _rebuild_client(self, api_key):
        self.client = f"client-for-{api_key}"

    client = Client()
    client._init_rotation(["only-key"])
    client._rebuild_client("only-key")
    error = Exception("400 API_KEY_INVALID")

    client._handle_key_failure(error, "only-key")

    self.assertTrue(error._multiverse_key_rotation_handled)
    self.assertFalse(hasattr(error, "_multiverse_key_replacement_available"))

  def test_google_quota_403_rotates_then_escalates_only_when_pool_is_exhausted(
      self,
  ):
    """A Google 403/PERMISSION_DENIED rotates keys while healthy keys remain.
    If the whole pool is cooling, retries use the soonest available key.
    An exhausted retry budget with this pool-wide failure becomes setup_infra
    rather than being re-queued indefinitely."""
    from multiverse.exceptions import provider_infra_disposition_from_exception

    class Client(RotatingKeyMixin):

      def _rebuild_client(self, api_key):
        self.client = f"client-for-{api_key}"

    def google_quota_403():
      error_type = type("ClientError", (Exception,), {})
      error_type.__module__ = "google.genai.errors"
      error = error_type("opaque provider prose")
      error.status_code = 403
      error.body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}
      return error

    client = Client()
    client._init_rotation(["k1", "k2"])
    client._rebuild_client("k1")

    first = google_quota_403()
    client._handle_key_failure(first, "k1")
    self.assertEqual(client._current_key, "k2")
    self.assertTrue(first._multiverse_key_replacement_available)
    self.assertFalse(hasattr(first, "_multiverse_key_pool_exhausted"))
    self.assertEqual(
        provider_infra_disposition_from_exception(first, provider="gemini")[
            "disposition"
        ],
        "transient_infra",
    )

    second = google_quota_403()
    client._handle_key_failure(second, "k2")
    # Both keys are cooling: the retry still gets the soonest key (k1)...
    self.assertEqual(client._current_key, "k1")
    self.assertTrue(second._multiverse_key_replacement_available)
    # ...but the failure is marked as whole-pool, which changes its verdict.
    self.assertTrue(second._multiverse_key_pool_exhausted)
    record = provider_infra_disposition_from_exception(
        second, provider="gemini"
    )
    self.assertEqual(record["disposition"], "setup_infra")
    self.assertEqual(record["error_kind"], "quota_permission_exhausted")
    self.assertEqual(record["provider_reason"], "permission_denied")

  def test_single_key_google_quota_403_is_never_a_pool_exhaustion(self):
    """With one key there is no pool to exhaust: the 403 stays a retryable
    transient exactly like a single-key 429."""
    from multiverse.exceptions import provider_infra_disposition_from_exception

    class Client(RotatingKeyMixin):

      def _rebuild_client(self, api_key):
        self.client = f"client-for-{api_key}"

    client = Client()
    client._init_rotation(["only-key"])
    client._rebuild_client("only-key")
    error_type = type("ClientError", (Exception,), {})
    error_type.__module__ = "google.genai.errors"
    error = error_type("opaque provider prose")
    error.status_code = 403
    error.body = {"error": {"code": 403, "status": "PERMISSION_DENIED"}}

    client._handle_key_failure(error, "only-key")

    self.assertTrue(error._multiverse_key_rotation_handled)
    self.assertFalse(hasattr(error, "_multiverse_key_pool_exhausted"))
    self.assertEqual(
        provider_infra_disposition_from_exception(error, provider="gemini")[
            "disposition"
        ],
        "transient_infra",
    )


class TestFactoryResolvesKeyLists(unittest.TestCase):
  """model_factory._resolve_api_keys turns env config into a key list."""

  def _model_info(self, env):
    return SimpleNamespace(
        api_key_env=env,
        name="model-x",
        transport="native",
        vllm_profile=None,
    )

  def test_not_needed(self):
    from multiverse.providers.model_factory import ModelFactory

    self.assertEqual(
        ModelFactory._resolve_api_keys(self._model_info("not_needed")),
        ["not_needed"],
    )

  def test_no_env_var(self):
    from multiverse.providers.model_factory import ModelFactory

    self.assertEqual(ModelFactory._resolve_api_keys(self._model_info("")), [])

  @mock.patch("multiverse.providers.model_factory._log_api_key_resolution")
  @mock.patch(
      "multiverse.providers.model_factory.resolve_api_keys",
      return_value=["only"],
  )
  def test_single_key_is_one_element_list(self, mock_resolve, _mock_log):
    from multiverse.providers.model_factory import ModelFactory

    keys = ModelFactory._resolve_api_keys(self._model_info("ANTHROPIC_API_KEY"))
    self.assertEqual(keys, ["only"])
    mock_resolve.assert_called_once_with("ANTHROPIC_API_KEY")

  @mock.patch("multiverse.providers.model_factory._log_api_key_resolution")
  @mock.patch(
      "multiverse.providers.model_factory.resolve_api_keys",
      return_value=["k1", "k2", "k3"],
  )
  def test_multiple_keys_pass_through(self, _mock_resolve, _mock_log):
    from multiverse.providers.model_factory import ModelFactory

    keys = ModelFactory._resolve_api_keys(self._model_info("OPENAI_API_KEY"))
    self.assertEqual(keys, ["k1", "k2", "k3"])


if __name__ == "__main__":
  unittest.main()
