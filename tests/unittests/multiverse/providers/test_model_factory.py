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

"""Tests for providers.model_factory.ModelFactory."""

import logging
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.environment import VERTEX_SELECTOR_NAMES
from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
from multiverse.credentials.views import install_credential_snapshot
from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
from multiverse.exceptions import SetupInfrastructureError
from multiverse.model_registry.exceptions import APIKeyMissingError
from multiverse.model_registry.exceptions import ModelNotSupportedError
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelInfo
from multiverse.providers.litellm_runtime import litellm
from multiverse.providers.messages import HumanMessage
from multiverse.providers.model_factory import ModelFactory


def _info(**kw):
  defaults = dict(
      name="some-model",
      provider="google",
      api_key_env="GEMINI_API_KEY",
      supports_thinking=False,
      default_temperature=0.0,
      transport="native",
      litellm_model_name=None,
      vllm_profile=None,
  )
  defaults.update(kw)
  return ModelInfo(**defaults)


def test_anthropic_factory_forwards_selected_thinking_level():
  info = _info(
      name="claude-registration-test",
      provider="anthropic",
      api_key_env="ANTHROPIC_API_KEY",
      supports_thinking=True,
      thinking_level="LOW",
  )
  with (
      patch(
          "multiverse.providers.model_factory.get_model_configuration",
          return_value=info,
      ),
      patch(
          "multiverse.providers.model_factory.resolve_api_keys",
          return_value=["test-only"],
      ),
      patch(
          "multiverse.providers.model_factory._resolve_native_anthropic_base",
          return_value="https://api.anthropic.com",
      ),
      patch("multiverse.providers.model_factory.AnthropicClient") as client,
  ):
    ModelFactory.get_llm("anthropic/claude-registration-test")

  assert client.call_args.kwargs["thinking_level"] == "LOW"


def test_openrouter_factory_forwards_selected_thinking_level():
  info = _info(
      name="vendor/model-registration-test",
      provider="openrouter",
      api_key_env="OPENROUTER_API_KEY",
      supports_thinking=True,
      thinking_level="LOW",
  )
  with (
      patch(
          "multiverse.providers.model_factory.get_model_configuration",
          return_value=info,
      ),
      patch(
          "multiverse.providers.model_factory.resolve_api_keys",
          return_value=["test-only"],
      ),
      patch("multiverse.providers.model_factory.OpenRouterClient") as client,
  ):
    ModelFactory.get_llm("openrouter/vendor/model-registration-test")

  assert client.call_args.kwargs["thinking_level"] == "LOW"


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_model_factory_diagnostics_are_debug_only(log_level, caplog, capsys):
  with (
      caplog.at_level(log_level, logger="multiverse.providers.model_factory"),
      patch(
          "multiverse.providers.model_factory.get_model_configuration",
          return_value=_info(provider="unknown"),
      ),
      pytest.raises(ModelNotSupportedError),
  ):
    ModelFactory.get_llm("unknown-test-model")

  assert capsys.readouterr().out == ""
  assert ("Creating LLM for model: unknown-test-model" in caplog.text) == (
      log_level == logging.DEBUG
  )


class TestModelFactoryGetLLM(unittest.TestCase):
  """get_llm: lookup config → ensure API key → dispatch to a client class."""

  def test_recent_gemini_flash_native_generation_policy(self):
    for model in ("gemini-3.8-flash", "gemini-4-argon"):
      with (
          self.subTest(model=model),
          patch(
              "multiverse.providers.model_factory.resolve_api_keys",
              return_value=["selected-google-key"],
          ),
          patch("multiverse.providers.model_factory.GeminiClient") as client,
      ):
        ModelFactory.get_llm(f"google/{model}")
        client.assert_called_once_with(
            model_name=model,
            temperature=None,
            api_keys=["selected-google-key"],
            supports_thinking=True,
            thinking_level="HIGH",
            max_tokens=65536,
        )

  def test_unknown_provider_raises_not_supported(self):
    info = _info(provider="unknown")
    with patch(
        "multiverse.providers.model_factory.get_model_configuration",
        return_value=info,
    ):
      with self.assertRaises(ModelNotSupportedError):
        ModelFactory.get_llm("not-a-known-model")

  def test_missing_api_key_raises(self):
    info = _info(api_key_env="ENV_THAT_IS_NOT_SET_XYZ")
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch("os.getenv", return_value=None),
    ):
      with self.assertRaises(APIKeyMissingError):
        ModelFactory.get_llm("some-arbitrary-model")

  def test_public_gemini_cannot_be_marked_keyless(self):
    info = _info(provider="google", api_key_env="not_needed")
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch("multiverse.providers.model_factory.GeminiClient") as mock_gemini,
        self.assertRaises(APIKeyMissingError),
    ):
      ModelFactory.get_llm("some-arbitrary-model")
    mock_gemini.assert_not_called()

  def test_openai_provider_reference_uses_native_client(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["selected-openai-key"],
        ) as resolve_keys,
        patch(
            "multiverse.providers.model_factory.OpenAIClient"
        ) as openai_client,
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
        patch.dict("os.environ", {}, clear=True),
    ):
      ModelFactory.get_llm("openai/gpt-5.4-mini")

    resolve_keys.assert_called_once_with("OPENAI_API_KEY")
    openai_client.assert_called_once_with(
        model_name="gpt-5.4-mini",
        temperature=1.0,
        api_keys=["selected-openai-key"],
        base_url="https://api.openai.com/v1",
        # No configuration describes this model, so the client is built from
        # the default settings: reasoning at high effort, carried over
        # between calls, and temperature 1.0.
        supports_thinking=True,
        strict_enabled=False,
        thinking_level="HIGH",
        responses_reasoning_replay=True,
        supports_sampling=True,
    )
    litellm_client.assert_not_called()

  def test_explicit_litellm_openai_reference_uses_litellm(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["selected-openai-key"],
        ),
        patch(
            "multiverse.providers.model_factory.OpenAIClient"
        ) as openai_client,
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("litellm/openai/gpt-5.4-mini")

    litellm_client.assert_called_once_with(
        model_name="openai/gpt-5.4-mini",
        temperature=1.0,
        api_keys=["selected-openai-key"],
        supports_thinking=False,
        model_info=get_model_configuration("litellm/openai/gpt-5.4-mini"),
        logical_provider="openai",
        responses_api=True,
        api_base="https://api.openai.com/v1",
    )
    openai_client.assert_not_called()

  def test_explicit_litellm_route_inherits_models_json_policy(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["selected-openai-key"],
        ),
        patch(
            "multiverse.providers.model_factory.OpenAIClient"
        ) as openai_client,
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("litellm/openai/gpt-5.4")

    # The configuration of gpt-5.4 states no sampling and an output limit.
    # A LiteLLM reference without a configuration gets neither (see above).
    litellm_client.assert_called_once_with(
        model_name="openai/gpt-5.4",
        temperature=None,
        api_keys=["selected-openai-key"],
        supports_thinking=True,
        model_info=get_model_configuration("litellm/openai/gpt-5.4"),
        logical_provider="openai",
        responses_api=True,
        api_base="https://api.openai.com/v1",
        max_tokens=128000,
    )
    openai_client.assert_not_called()

  def test_explicit_litellm_google_requires_public_api_key(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=[],
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
        self.assertRaises(APIKeyMissingError),
    ):
      ModelFactory.get_llm("litellm/google/Gemini/CaseSensitive")

    litellm_client.assert_not_called()

  def test_litellm_gemini_uses_google_capacity_namespace(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["gemini-key"],
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("litellm/gemini/Gemini/CaseSensitive")

    litellm_client.assert_called_once_with(
        model_name="gemini/Gemini/CaseSensitive",
        temperature=1.0,
        api_keys=["gemini-key"],
        supports_thinking=False,
        model_info=get_model_configuration(
            "litellm/gemini/Gemini/CaseSensitive"
        ),
        logical_provider="google",
        responses_api=False,
    )

  def test_truthy_vertex_selector_fails_before_model_resolution(self):
    for selector in VERTEX_SELECTOR_NAMES:
      with self.subTest(selector=selector):
        with (
            patch.dict(os.environ, {selector: "true"}, clear=True),
            patch(
                "multiverse.providers.model_factory.get_model_configuration"
            ) as resolve_model,
        ):
          with self.assertRaisesRegex(ValueError, selector):
            ModelFactory.get_llm("google/gemini-3.1-pro-preview")
          resolve_model.assert_not_called()
          # Failing closed must not mutate the host environment.
          self.assertEqual(os.environ[selector], "true")

  def test_false_vertex_state_leaves_host_environment_intact(self):
    """A false selector reaches the public client, and the Vertex AI setting
    names survive in this process.

    They are excluded from child environments by
    `sanitized_child_environment()` and each client pins `vertexai=False`, so
    correctness does not depend on deleting host configuration.
    """
    ambient_environment = {
        name: "false" if name in VERTEX_SELECTOR_NAMES else "host-value"
        for name in VERTEX_RUNTIME_SETTING_NAMES
    }
    with (
        patch.dict(os.environ, ambient_environment, clear=True),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["gemini-key"],
        ),
        patch(
            "multiverse.providers.model_factory.GeminiClient"
        ) as gemini_client,
    ):
      ModelFactory.get_llm("google/gemini-3.1-pro-preview")
      self.assertEqual(
          {name: os.environ.get(name) for name in ambient_environment},
          ambient_environment,
      )

    gemini_client.assert_called_once_with(
        model_name="gemini-3.1-pro-preview",
        temperature=1.0,
        max_tokens=65536,
        api_keys=["gemini-key"],
        supports_thinking=True,
        # The native client sends the same explicit HIGH level that every
        # harness sends.
        thinking_level="HIGH",
    )

  def test_vllm_hosted_profile_passes_scoped_base_and_token_limit(self):
    info = _info(
        name="qwen3.6-35b-a3b",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env="HOSTED_VLLM_API_BASE",
        max_tokens=16000,
        transport="vllm",
        vllm_profile="hosted",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
        patch.dict(
            "os.environ",
            {"HOSTED_VLLM_API_BASE": "http://127.0.0.1:8777/v1"},
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("vllm/qwen3.6-35b-a3b", vllm_profile="hosted")

    litellm_client.assert_called_once_with(
        model_name="openai/qwen3.6-35b-a3b",
        temperature=0.0,
        api_keys=["scoped-inference-key"],
        supports_thinking=False,
        model_info=info,
        api_base="http://127.0.0.1:8777/v1",
        logical_provider="vllm",
        responses_api=False,
        allowed_openai_params=["reasoning_effort"],
        replay_reasoning=False,
        max_tokens=16000,
    )

  def test_vllm_hosted_profile_missing_base_fails_closed(self):
    info = _info(
        name="qwen3.6-35b-a3b",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env="HOSTED_VLLM_API_BASE",
        transport="vllm",
        vllm_profile="hosted",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
        patch.dict("os.environ", {}, clear=True),
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        ModelFactory.get_llm("vllm/qwen3.6-35b-a3b", vllm_profile="hosted")
    self.assertEqual(caught.exception.error_kind, "missing_endpoint")

  def test_vllm_hosted_profile_missing_key_fails_closed(self):
    info = _info(
        name="qwen3.6-35b-a3b",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env="HOSTED_VLLM_API_BASE",
        transport="vllm",
        vllm_profile="hosted",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=[],
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        ModelFactory.get_llm("vllm/qwen3.6-35b-a3b", vllm_profile="hosted")

    self.assertEqual(caught.exception.error_kind, "missing_credential")
    self.assertEqual(caught.exception.phase, "vllm_hosted_client")
    litellm_client.assert_not_called()

  def test_vllm_hosted_profile_missing_base_configuration_fails_closed(self):
    info = _info(
        name="qwen3.6-35b-a3b",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env=None,
        transport="vllm",
        vllm_profile="hosted",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        ModelFactory.get_llm("vllm/qwen3.6-35b-a3b", vllm_profile="hosted")
    self.assertEqual(
        caught.exception.error_kind, "missing_endpoint_configuration"
    )
    litellm_client.assert_not_called()

  def test_vllm_hosted_profile_non_loopback_base_fails_closed(self):
    info = _info(
        name="qwen3.6-35b-a3b",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env="HOSTED_VLLM_API_BASE",
        transport="vllm",
        vllm_profile="hosted",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
        patch.dict(
            "os.environ",
            {"HOSTED_VLLM_API_BASE": "http://example.com:8777/v1"},
            clear=True,
        ),
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        ModelFactory.get_llm("vllm/qwen3.6-35b-a3b", vllm_profile="hosted")
    self.assertEqual(caught.exception.error_kind, "invalid_endpoint")

  def test_vllm_local_profile_preserves_case_and_scoped_route(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["optional-local-key"],
        ) as resolve_keys,
        patch.dict(
            "os.environ",
            {LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"},
            clear=True,
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("VLLM/Qwen/CaseSensitive-ID", vllm_profile="local")

    resolve_keys.assert_called_once_with("LOCAL_VLLM_API_KEY")
    litellm_client.assert_called_once_with(
        model_name="openai/Qwen/CaseSensitive-ID",
        temperature=1.0,
        api_keys=["optional-local-key"],
        supports_thinking=False,
        model_info=get_model_configuration(
            "VLLM/Qwen/CaseSensitive-ID", vllm_profile="local"
        ),
        api_base="http://127.0.0.1:8777/v1",
        logical_provider="vllm",
        responses_api=False,
        allowed_openai_params=["reasoning_effort"],
        replay_reasoning=False,
    )

  def test_vllm_local_profile_uses_keyless_non_secret_sdk_placeholder(self):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=[],
        ) as resolve_keys,
        patch.dict(
            "os.environ",
            {LOCAL_VLLM_BASE_SETTING: "http://[::1]:8777/v1"},
            clear=True,
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
        self.assertLogs(
            "multiverse.providers.model_factory", level="INFO"
        ) as logged,
    ):
      ModelFactory.get_llm("vllm/locally-served-model", vllm_profile="local")

    # The server may be on any host: the message names no loopback endpoint.
    self.assertIn(
        "INFO:multiverse.providers.model_factory:No LOCAL_VLLM_API_KEY"
        " configured; calling the vLLM server without a key",
        logged.output,
    )
    self.assertNotIn("loopback", "\n".join(logged.output))
    resolve_keys.assert_called_once_with("LOCAL_VLLM_API_KEY")
    litellm_client.assert_called_once_with(
        model_name="openai/locally-served-model",
        temperature=1.0,
        api_keys=["not-needed"],
        credential_pool_id="",
        supports_thinking=False,
        model_info=get_model_configuration(
            "vllm/locally-served-model", vllm_profile="local"
        ),
        api_base="http://[::1]:8777/v1",
        logical_provider="vllm",
        responses_api=False,
        allowed_openai_params=["reasoning_effort"],
        replay_reasoning=False,
    )

  def test_vllm_local_known_qwen_replays_reasoning_with_uppercase_provider(
      self,
  ):
    with (
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["optional-local-key"],
        ),
        patch.dict(
            "os.environ",
            {LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"},
            clear=True,
        ),
        patch(
            "multiverse.providers.model_factory.LiteLLMClient"
        ) as litellm_client,
    ):
      ModelFactory.get_llm("VLLM/qwen3.6-35b-a3b-fp8", vllm_profile="local")

    kwargs = litellm_client.call_args.kwargs
    self.assertEqual(kwargs["model_name"], "openai/qwen3.6-35b-a3b-fp8")
    self.assertTrue(kwargs["supports_thinking"])
    self.assertTrue(kwargs["replay_reasoning"])
    self.assertEqual(kwargs["max_tokens"], 81920)

  def test_vllm_local_accepts_another_host_and_hosted_refuses_it(self):
    """A host that is no numeric loopback address is the user's own server
    for the local profile, and no address of the hosted deployment."""
    hosted_info = _info(
        name="locally-served-model",
        provider="vllm",
        api_key_env="HOSTED_VLLM_API_KEY",
        api_base_env="HOSTED_VLLM_API_BASE",
        transport="vllm",
        vllm_profile="hosted",
    )
    for api_base in (
        "http://0.0.0.0:8777/v1",
        "http://localhost:8777/v1",
        "http://203.0.113.5:31255/v1",
        "http://gpu.example:8777/v1",
        "http://[2001:db8::5]:8777/v1",
    ):
      with (
          self.subTest(api_base=api_base, profile="local"),
          patch(
              "multiverse.providers.model_factory.resolve_api_keys",
              return_value=[],
          ),
          # The process environment of a worker of a run with this address.
          patch.dict(
              "os.environ", {LOCAL_VLLM_BASE_SETTING: api_base}, clear=True
          ),
          patch(
              "multiverse.providers.model_factory.LiteLLMClient"
          ) as litellm_client,
      ):
        ModelFactory.get_llm("vllm/locally-served-model", vllm_profile="local")
        litellm_client.assert_called_once()
        kwargs = litellm_client.call_args.kwargs
        self.assertEqual(kwargs["api_base"], api_base)
        self.assertEqual(kwargs["model_info"].vllm_profile, "local")
        self.assertEqual(kwargs["api_keys"], ["not-needed"])

      with (
          self.subTest(api_base=api_base, profile="hosted"),
          patch(
              "multiverse.providers.model_factory.get_model_configuration",
              return_value=hosted_info,
          ),
          patch(
              "multiverse.providers.model_factory.resolve_api_keys",
              return_value=["scoped-inference-key"],
          ),
          patch.dict(
              "os.environ", {"HOSTED_VLLM_API_BASE": api_base}, clear=True
          ),
          patch(
              "multiverse.providers.model_factory.LiteLLMClient"
          ) as litellm_client,
      ):
        with self.assertRaises(SetupInfrastructureError) as caught:
          ModelFactory.get_llm(
              "vllm/locally-served-model", vllm_profile="hosted"
          )
        self.assertEqual(caught.exception.error_kind, "invalid_endpoint")
        self.assertEqual(caught.exception.phase, "vllm_hosted_client")
        self.assertIn("HOSTED_VLLM_API_BASE must be", str(caught.exception))
        litellm_client.assert_not_called()

  def test_vllm_local_rejects_another_address_form_before_client_creation(
      self,
  ):
    """The host of the user's own server is free; the rest of the form is
    not: plain HTTP, a port, the path /v1, and nothing else."""
    for api_base in (
        "https://127.0.0.1:8777/v1",
        "https://gpu.example:8777/v1",
        "http://gpu.example/v1",
        "http://127.0.0.1:0/v1",
        "http://user:password@gpu.example:8777/v1",
        "http://user@127.0.0.1:8777/v1",
        "http://gpu.example:8777/v1?route=other",
        "http://gpu.example:8777/v1#fragment",
        "http://gpu.example:8777/other",
        "http://gpu.example:8777",
    ):
      with (
          self.subTest(api_base=api_base),
          patch(
              "multiverse.providers.model_factory.resolve_api_keys",
              return_value=[],
          ),
          patch.dict(
              "os.environ", {LOCAL_VLLM_BASE_SETTING: api_base}, clear=True
          ),
          patch(
              "multiverse.providers.model_factory.LiteLLMClient"
          ) as litellm_client,
      ):
        with self.assertRaises(SetupInfrastructureError) as caught:
          ModelFactory.get_llm(
              "vllm/locally-served-model", vllm_profile="local"
          )

        self.assertEqual(caught.exception.error_kind, "invalid_endpoint")
        self.assertEqual(caught.exception.phase, "vllm_local_client")
        self.assertIn(
            "the vLLM server address must be http://HOST:PORT/v1",
            str(caught.exception),
        )
        litellm_client.assert_not_called()

  def test_vllm_local_endpoint_defaults_when_the_setting_is_unset_or_empty(
      self,
  ):
    for environment in ({}, {LOCAL_VLLM_BASE_SETTING: ""}):
      for profile in ("local", None):
        with (
            self.subTest(environment=environment, profile=profile),
            patch(
                "multiverse.providers.model_factory.resolve_api_keys",
                return_value=[],
            ),
            patch.dict("os.environ", environment, clear=True),
            patch(
                "multiverse.providers.model_factory.LiteLLMClient"
            ) as litellm_client,
        ):
          ModelFactory.get_llm(
              "vllm/locally-served-model", vllm_profile=profile
          )

          kwargs = litellm_client.call_args.kwargs
          self.assertEqual(kwargs["api_base"], DEFAULT_LOCAL_VLLM_BASE)
          self.assertEqual(kwargs["model_info"].vllm_profile, "local")

  def test_vllm_local_record_with_its_own_endpoint_setting_has_no_default(self):
    info = _info(
        name="locally-served-model",
        provider="vllm",
        api_key_env="LOCAL_VLLM_API_KEY",
        api_base_env="CUSTOM_VLLM_BASE",
        transport="vllm",
        vllm_profile="local",
    )
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=[],
        ),
        patch.dict("os.environ", {}, clear=True),
    ):
      with self.assertRaises(SetupInfrastructureError) as caught:
        ModelFactory.get_llm("vllm/locally-served-model", vllm_profile="local")
    self.assertEqual(caught.exception.error_kind, "missing_endpoint")


class TestModelFactoryProviderDispatch(unittest.TestCase):
  """_create_llm: choose the right client class per provider."""

  def _dispatch(self, info, expect_mock_name):
    """Call get_llm with a working api key and assert which client mock fires."""
    with (
        patch(
            "multiverse.providers.model_factory.get_model_configuration",
            return_value=info,
        ),
        patch(
            "multiverse.providers.model_factory.resolve_api_keys",
            return_value=["fake-key"],
        ),
        patch.multiple(
            "multiverse.providers.model_factory",
            GeminiClient=unittest.mock.DEFAULT,
            AnthropicClient=unittest.mock.DEFAULT,
            OpenAIClient=unittest.mock.DEFAULT,
            OpenRouterClient=unittest.mock.DEFAULT,
            LiteLLMClient=unittest.mock.DEFAULT,
        ) as mocks,
    ):
      ModelFactory.get_llm(info.name)
      mocks[expect_mock_name].assert_called_once()
      # All others must NOT be called
      for k, m in mocks.items():
        if k != expect_mock_name:
          m.assert_not_called()

  def test_google_dispatches_to_gemini(self):
    self._dispatch(_info(provider="google"), "GeminiClient")

  def test_anthropic_dispatches_to_anthropic(self):
    self._dispatch(_info(provider="anthropic"), "AnthropicClient")

  def test_openai_dispatches_to_openai(self):
    self._dispatch(_info(provider="openai"), "OpenAIClient")

  def test_openrouter_dispatches_to_openrouter(self):
    self._dispatch(_info(provider="openrouter"), "OpenRouterClient")

  def test_explicit_litellm_transport_uses_litellm(self):
    self._dispatch(
        _info(
            provider="anthropic",
            transport="litellm",
            litellm_model_name="anthropic/some-model",
        ),
        "LiteLLMClient",
    )

  def test_litellm_anthropic_dispatch_freezes_api_base_precedence(self):
    observed_policies = []

    def intercept_anthropic_request(**kwargs):
      observed_policies.append((litellm.modify_params, litellm.drop_params))
      return MagicMock()

    model_name = "litellm/anthropic/claude-shadow-test"
    with tempfile.TemporaryDirectory() as temp_dir:
      source = Path(temp_dir) / ".env"
      source.write_text(
          "GEMINI_API_KEY=framework-key\n"
          "ANTHROPIC_API_KEY=frozen-key\n"
          "ANTHROPIC_API_BASE=https://litellm.example//\n"
          "ANTHROPIC_BASE_URL=https://native.example\n",
          encoding="utf-8",
      )
      snapshot = create_credential_snapshot(
          [model_name], env_path=source, environ={}
      )
      with (
          patch.dict(
              os.environ,
              {
                  "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS": "9999",
                  "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX": "true",
                  "LITELLM_DROP_PARAMS": "true",
                  "LITELLM_MODE": "DEV",
                  "LITELLM_MODIFY_PARAMS": "true",
              },
              clear=False,
          ),
          patch(
              "multiverse.providers.litellm_client.litellm.api_base",
              "https://module-global.example",
          ),
          patch(
              "litellm.main.anthropic_chat_completions.completion",
              side_effect=intercept_anthropic_request,
          ) as anthropic_transport,
          patch(
              "multiverse.providers.litellm_client.parse_chat_response",
              return_value=MagicMock(),
          ),
      ):
        install_credential_snapshot(snapshot)
        try:
          for name in (
              "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS",
              "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX",
              "LITELLM_DROP_PARAMS",
              "LITELLM_MODE",
              "LITELLM_MODIFY_PARAMS",
          ):
            self.assertNotIn(name, os.environ)
          os.environ["ANTHROPIC_API_BASE"] = "https://changed.example/v1"
          os.environ["ANTHROPIC_BASE_URL"] = "https://also-changed.example"
          litellm.modify_params = True
          litellm.drop_params = True
          client = ModelFactory.get_llm(model_name)
          # LiteLLM reads this toggle during request construction, so mutate it
          # after both snapshot installation and client construction.
          os.environ["LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX"] = "true"
          client.invoke([HumanMessage(content="hi")])
          self.assertNotIn("LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX", os.environ)
        finally:
          snapshot.cleanup()

    self.assertEqual(client.api_base, "https://litellm.example")
    self.assertEqual(client.max_tokens, 4096)
    self.assertEqual(observed_policies, [(False, False)])
    self.assertEqual(
        anthropic_transport.call_args.kwargs["api_base"],
        "https://litellm.example/v1/messages",
    )
    self.assertEqual(
        anthropic_transport.call_args.kwargs["optional_params"]["max_tokens"],
        4096,
    )
    self.assertEqual(
        anthropic_transport.call_args.kwargs["model"], "claude-shadow-test"
    )

  def test_native_anthropic_custom_base_matches_snapshot_identity(self):
    model_name = "custom-native-anthropic"
    info = _info(
        name="claude-custom",
        provider="anthropic",
        api_key_env="ANTHROPIC_API_KEY",
        api_base_env="CUSTOM_ANTHROPIC_BASE",
        transport="native",
    )
    fingerprints = []
    with tempfile.TemporaryDirectory() as temp_dir:
      for index, base in enumerate((
          "https://custom-a.example//",
          "https://custom-b.example//",
      )):
        source = Path(temp_dir) / f"route-{index}.env"
        source.write_text(
            "GEMINI_API_KEY=framework-key\n"
            "ANTHROPIC_API_KEY=frozen-key\n"
            f"CUSTOM_ANTHROPIC_BASE={base}\n"
            "ANTHROPIC_BASE_URL=https://shadow.example\n",
            encoding="utf-8",
        )
        with patch(
            "multiverse.model_registry.model_config.get_model_configuration",
            return_value=info,
        ):
          snapshot = create_credential_snapshot(
              [model_name], env_path=source, environ={}
          )
        fingerprints.append(
            snapshot.scoring_route_fingerprint_for_model(model_name)
        )
        try:
          self.assertEqual(
              snapshot.api_base_for_model(model_name), base.rstrip("/")
          )
          if index == 0:
            with (
                patch.dict(os.environ, {}, clear=False),
                patch(
                    "multiverse.providers.model_factory.get_model_configuration",
                    return_value=info,
                ),
                patch(
                    "multiverse.providers.model_factory.AnthropicClient"
                ) as anthropic_client,
            ):
              install_credential_snapshot(snapshot)
              os.environ["CUSTOM_ANTHROPIC_BASE"] = "https://changed.example"
              ModelFactory.get_llm(model_name)
            self.assertEqual(
                anthropic_client.call_args.kwargs["base_url"],
                "https://custom-a.example",
            )
        finally:
          snapshot.cleanup()

    self.assertNotEqual(fingerprints[0], fingerprints[1])


import unittest.mock  # noqa: E402

if __name__ == "__main__":
  unittest.main()


def test_native_openai_client_keeps_a_custom_endpoint_across_rotation():
  """A custom api_base_env selects this client's endpoint, independently."""
  from dataclasses import replace

  from multiverse.model_registry.model_config import get_model_configuration

  base = get_model_configuration("openai/gpt-5.4-mini")
  first = replace(base, api_base_env="AUDIT_BASE_A")
  second = replace(base, api_base_env="AUDIT_BASE_B")
  environment = {
      "AUDIT_BASE_A": "https://a.example/v1/",
      "AUDIT_BASE_B": "https://b.example/v1",
      "OPENAI_BASE_URL": "https://standard.example/v1",
  }
  with patch.dict("os.environ", environment, clear=True):
    clients = [
        ModelFactory._create_llm(info, ["key-one", "key-two"])
        for info in (first, second, base)
    ]
  assert [str(client.client.base_url) for client in clients] == [
      "https://a.example/v1/",
      "https://b.example/v1/",
      "https://standard.example/v1/",
  ]
  clients[0]._rebuild_client("key-two")
  assert str(clients[0].client.base_url) == "https://a.example/v1/"


@pytest.mark.parametrize("alias", ["kimi_k3", "qwen_3_6_35b"])
def test_openrouter_litellm_route_sends_no_output_cap(alias):
  """A routed provider's declared ceiling can leave no room for the prompt."""
  from dataclasses import replace

  from multiverse.model_registry.model_config import get_model_configuration

  info = replace(
      get_model_configuration(alias),
      transport="litellm",
      litellm_model_name=f"openrouter/{get_model_configuration(alias).name}",
  )
  assert info.max_tokens is not None
  client = ModelFactory._create_llm(info, ["key"])
  assert client.max_tokens is None


def test_default_openai_endpoint_survives_environment_change_and_rotation():
  from multiverse.providers.openai_client import OpenAIClient

  with patch.dict("os.environ", {}, clear=True):
    client = OpenAIClient(api_keys=["key-one", "key-two"], model_name="m")
  with patch.dict(
      "os.environ", {"OPENAI_BASE_URL": "https://changed.example/v1"}
  ):
    client._rebuild_client("key-two")
  assert str(client.client.base_url) == "https://api.openai.com/v1/"


def test_snapshot_without_base_selects_the_public_endpoint():
  from multiverse.providers import model_factory

  snapshot = MagicMock(environment={})
  with (
      patch.object(
          model_factory,
          "get_active_credential_snapshot",
          return_value=snapshot,
      ),
      patch.dict(
          "os.environ", {"OPENAI_BASE_URL": "https://mutable.example/v1"}
      ),
  ):
    assert (
        model_factory._resolve_native_openai_base(None)
        == "https://api.openai.com/v1"
    )


@pytest.mark.parametrize("logical_provider", ["openai", "together_ai"])
@pytest.mark.parametrize("wire_provider", ["openai", "together_ai"])
@pytest.mark.parametrize("custom_base", [None, "https://selected.example/v1"])
def test_litellm_wire_controls_endpoint_api_and_snapshot(
    tmp_path, monkeypatch, logical_provider, wire_provider, custom_base
):
  info = _info(
      provider=logical_provider,
      transport="litellm",
      litellm_model_name=f"{wire_provider}/meta/review",
      api_key_env="SELECTED_KEY",
      api_base_env="SELECTED_BASE" if custom_base else None,
  )
  standard_base = "https://openai.example/v1"
  source = tmp_path / ".env"
  source.write_text(
      f"OPENAI_BASE_URL={standard_base}\n"
      + (f"SELECTED_BASE={custom_base}\n" if custom_base else ""),
      encoding="utf-8",
  )
  environment = {
      "SELECTED_KEY": "offline",
      "OPENAI_BASE_URL": "https://ignored-shell.example/v1",
      "SELECTED_BASE": "https://ignored-shell.example/custom",
  }
  with patch(
      "multiverse.model_registry.model_config.get_model_configuration",
      return_value=info,
  ):
    snapshot = create_credential_snapshot(
        ["review"], env_path=source, environ=environment
    )
  try:
    with (
        patch.dict(os.environ, environment, clear=True),
        patch(
            "multiverse.providers.model_factory.get_active_credential_snapshot",
            return_value=snapshot,
        ),
        patch("multiverse.providers.model_factory.LiteLLMClient") as client,
    ):
      ModelFactory._create_llm(info, ["offline"])
    expected = custom_base or (
        standard_base if wire_provider == "openai" else None
    )
    assert client.call_args.kwargs.get("api_base") == expected
    assert client.call_args.kwargs["responses_api"] == (
        wire_provider == "openai"
    )
    assert snapshot.api_base_for_model("review") == (expected or "")
    assert snapshot.model_providers["review"] == wire_provider
    assert (snapshot.route_fingerprint_for_model("review") is not None) == bool(
        expected
    )
  finally:
    snapshot.cleanup()
