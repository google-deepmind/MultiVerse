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

"""Tests for multiverse.model_registry.model_config."""

from dataclasses import replace
import json
import os
import tempfile
import unittest
from unittest.mock import mock_open
from unittest.mock import patch

from multiverse_cli import commands as cli_commands
from multiverse_cli.route_policy import is_vertex_provider
from multiverse_cli.route_policy import VERTEX_PROVIDER_ALIASES

from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
from multiverse.model_registry import model_config
from multiverse.model_registry.model_config import canonical_model_dir_name
from multiverse.model_registry.model_config import get_model_api_key
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import MODELS_JSON_PATH
from multiverse.model_registry.model_config import reject_vertex_model_reference
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model
from multiverse.model_registry.model_config import validate_vllm_selection
from multiverse.model_registry.model_config import VertexModelUnsupportedError


class TestModelConfig(unittest.TestCase):
  """Tests for the ModelConfig class."""

  def test_api_key_resolution_log_contains_no_secret_derived_data(self):
    secret = "credential-with-unique-tail-Z9x7"
    model_config._LOGGED_API_KEY_RESOLUTIONS.clear()
    try:
      with patch("builtins.print") as printer:
        model_config._log_api_key_resolution(
            "gemini-test", "GEMINI_API_KEY", secret
        )
    finally:
      model_config._LOGGED_API_KEY_RESOLUTIONS.clear()

    printer.assert_called_once_with(
        "[api_key] gemini-test: env_var=GEMINI_API_KEY → configured"
    )
    rendered = str(printer.call_args)
    self.assertNotIn(secret, rendered)
    self.assertNotIn(secret[-4:], rendered)
    self.assertNotIn(str(len(secret)), rendered)

  def test_get_model_info(self):
    """Test that get_model_info returns the correct ModelInfo object."""
    info = ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH)
    self.assertIsInstance(info, ModelInfo)
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")

  def test_model_info_positional_argument_order(self):
    """Endpoint metadata fields follow the leading optional arguments."""
    info = ModelInfo("model", "provider", "KEY", 0.5, True, 8000, None, "HIGH")

    self.assertEqual(info.default_temperature, 0.5)
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.max_tokens, 8000)
    self.assertEqual(info.thinking_level, "HIGH")
    self.assertIsNone(info.api_base_env)

  def test_get_model_name(self):
    """Test that get_model_name returns the correct model name string."""
    name = ModelConfig.get_model_name(Model.GEMINI_3_1_PRO_HIGH)
    self.assertEqual(name, "gemini-3.1-pro-preview")

  def test_recent_gemini_flash_refs_preserve_evaluation_policy(self):
    for alias, model in (
        ("gemini_3_8_flash", "gemini-3.8-flash"),
        ("gemini_4_argon", "gemini-4-argon"),
    ):
      for ref in (
          alias,
          f"google/{model}",
          f"gemini/{model}",
          f"litellm/gemini/{model}",
      ):
        with self.subTest(ref=ref):
          info = get_model_configuration(ref)
          self.assertEqual(info.name, model)
          self.assertEqual(info.provider, "google")
          self.assertTrue(info.supports_thinking)
          self.assertEqual(info.thinking_level, "HIGH")
          self.assertIsNone(info.default_temperature)
          self.assertEqual(info.context_window, 1048576)
          self.assertEqual(info.max_tokens, 65536)

  @patch("multiverse.credentials.environment.EnvConfig")
  def test_get_api_key_from_env_config(self, mock_env_config):
    """Test getting an API key from the EnvConfig.

    Patches `environment.EnvConfig` (the source of truth the key resolver
    consults) rather than `model_config.EnvConfig`: `get_api_key` goes
    through `resolve_api_keys` -> `_read_env` -> `environment.EnvConfig`.
    """
    # Single-key attrs on the mock; explicitly set the plural variants
    # to None so MagicMock's auto-attribute behavior doesn't make them appear
    # truthy (which would short-circuit resolve_api_keys onto a fake pool).
    mock_env_config.GEMINI_API_KEY = "test_gemini_key"
    mock_env_config.ANTHROPIC_API_KEY = "test_claude_key"
    mock_env_config.OPENAI_API_KEY = "test_openai_key"
    mock_env_config.GEMINI_API_KEYS = None
    mock_env_config.ANTHROPIC_API_KEYS = None
    mock_env_config.OPENAI_API_KEYS = None

    # Patch (not wraps) _ensure_env_loaded: the real loader would reassign
    # attrs on the mocked EnvConfig from disk, clobbering the test values.
    ModelConfig._env_loaded = False
    # Strip any real key vars from os.environ for the duration: with the
    # mocked EnvConfig plural attrs at None, _read_env falls through to
    # os.environ, and a developer .env that defines GEMINI_API_KEYS (exported
    # into the process env by an earlier test's import side effects) would
    # short-circuit resolve_api_keys onto the real pool.
    with (
        patch(
            "multiverse.credentials.views.get_active_credential_snapshot",
            return_value=None,
        ),
        patch.dict(os.environ),
    ):
      for var in (
          "GEMINI_API_KEYS",
          "ANTHROPIC_API_KEYS",
          "OPENAI_API_KEYS",
          "GEMINI_API_KEY",
          "ANTHROPIC_API_KEY",
          "OPENAI_API_KEY",
      ):
        os.environ.pop(var, None)
      with patch.object(ModelConfig, "_ensure_env_loaded") as spy:
        self.assertEqual(
            get_model_api_key(Model.GEMINI_3_1_PRO_HIGH.value),
            "test_gemini_key",
        )
        spy.assert_called()
        self.assertEqual(
            get_model_api_key(Model.CLAUDE.value), "test_claude_key"
        )
        self.assertEqual(
            get_model_api_key(Model.GPT_5_4.value), "test_openai_key"
        )

  @patch("os.getenv")
  def test_get_api_key_fallback_os_getenv(self, mock_getenv):
    """Test fallback to os.getenv for API keys."""
    ModelConfig._env_loaded = True  # Pretend it's loaded but keys are not there
    mock_getenv.return_value = "os_fallback_key"

    # Unmap a key to test fallback. ModelInfo is frozen -- the resolved record
    # is shared through an lru_cache, so a test must swap the map entry rather
    # than edit the record every other caller in the process is holding.
    unmapped = replace(
        ModelConfig.MODEL_CONFIGS[Model.GPT_5_4],
        api_key_env="UNMAPPED_OPENAI_KEY",
    )
    with patch.dict(
        ModelConfig.MODEL_CONFIGS, {Model.GPT_5_4: unmapped}, clear=False
    ):
      # The resolution cache holds records built from the real map.
      get_model_configuration.cache_clear()
      try:
        with patch(
            "multiverse.credentials.views.get_active_credential_snapshot",
            return_value=None,
        ):
          key = get_model_api_key(Model.GPT_5_4.value)
        self.assertEqual(key, "os_fallback_key")
        mock_getenv.assert_called_with("UNMAPPED_OPENAI_KEY")
      finally:
        get_model_configuration.cache_clear()

  def test_get_provider(self):
    """Test getting the provider for a model."""
    self.assertEqual(
        ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH).provider,
        "google",
    )
    self.assertEqual(
        ModelConfig.get_model_info(Model.CLAUDE).provider, "anthropic"
    )

  def test_supports_thinking(self):
    """Test checking if a model supports thinking."""
    self.assertTrue(
        ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH).supports_thinking
    )
    self.assertTrue(
        ModelConfig.get_model_info(Model.GEMINI_3_FLASH).supports_thinking
    )
    self.assertFalse(
        ModelConfig.get_model_info(
            Model.OPENROUTER_CLAUDE_HAIKU_4_5
        ).supports_thinking
    )

  def test_get_max_tokens(self):
    """Test getting max tokens for a model."""
    self.assertEqual(
        ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH).max_tokens,
        65536,
    )
    self.assertEqual(
        ModelConfig.get_model_info(Model.CLAUDE_OPUS_4_6).max_tokens, 128000
    )

  def test_get_default_temperature(self):
    """Test getting the default temperature for a model."""
    self.assertEqual(
        ModelConfig.get_model_info(
            Model.GEMINI_3_1_PRO_HIGH
        ).default_temperature,
        1.0,
    )

  def test_gemini_3_1_pro_low_model_info(self):
    """The LOW variant shares the wire model of the HIGH variant."""
    low = Model.GEMINI_3_1_PRO_LOW
    self.assertEqual(low.value, "gemini_3_1_pro_low")
    info = ModelConfig.get_model_info(low)
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.thinking_level, "LOW")
    self.assertEqual(info.thinking_efforts, ("low", "medium", "high"))
    high = ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH)
    self.assertEqual(high.name, "gemini-3.1-pro-preview")
    self.assertEqual(high.thinking_level, "HIGH")

  def test_gemini_3_1_pro_high_model_info(self):
    """Test that the HIGH variant resolves to correct model info."""
    info = ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH)
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.thinking_level, "HIGH")

  def test_thinking_models_declare_their_level(self):
    """Thinking models declare a level; non-thinking models have none."""
    self.assertEqual(
        ModelConfig.get_model_info(Model.GEMINI_3_1_PRO_HIGH).thinking_level,
        "HIGH",
    )
    self.assertIsNone(
        ModelConfig.get_model_info(
            Model.OPENROUTER_CLAUDE_HAIKU_4_5
        ).thinking_level
    )
    with self.assertRaisesRegex(ValueError, "must declare generation.thinking"):
      ModelInfo("model", "openai", "KEY", supports_thinking=True)

  def test_openai_reasoning_models_explicitly_use_high_effort(self):
    for model in (
        Model.GPT_5_NANO,
        Model.GPT_5_4,
        Model.GPT_5_6_SOL,
    ):
      with self.subTest(model=model):
        info = ModelConfig.get_model_info(model)
        self.assertTrue(info.supports_thinking)
        self.assertEqual(info.thinking_level, "HIGH")

  def test_validate_model_name(self):
    """Test validation of model names."""
    self.assertTrue(ModelConfig.validate_model_name("gemini_3_1_pro_high"))
    self.assertFalse(ModelConfig.validate_model_name("non_existent_model"))

  def test_validate_variant_model_names(self):
    """Test validation of the Gemini 3.1 Pro variant names."""
    self.assertTrue(ModelConfig.validate_model_name("gemini_3_1_pro_low"))
    self.assertTrue(ModelConfig.validate_model_name("gemini_3_1_pro_high"))


class TestGetModelConfiguration(unittest.TestCase):
  """Tests for the get_model_configuration function."""

  def test_get_from_enum(self):
    """Test getting a model configuration from the built-in Model enum."""
    info = get_model_configuration("gemini_3_1_pro_high")
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")

  @patch("pathlib.Path.exists", return_value=True)
  def test_get_from_json(self, mock_exists):
    """Test getting a model configuration from a models.json file."""
    custom_models = {
        "my-custom-model": {
            "name": "custom-model-v1",
            "provider": "custom-provider",
            "api_key_env": "CUSTOM_API_KEY",
            "api_base_env": "CUSTOM_API_BASE",
            "default_temperature": 0.5,
            "supports_thinking": True,
            "thinking_level": "HIGH",
            "max_tokens": 8000,
            "context_window": 32768,
        }
    }
    m = mock_open(read_data=json.dumps(custom_models))
    with patch("builtins.open", m):
      info = get_model_configuration("my-custom-model")
      self.assertEqual(info.name, "custom-model-v1")
      self.assertEqual(info.provider, "custom-provider")
      self.assertEqual(info.api_key_env, "CUSTOM_API_KEY")
      self.assertEqual(info.api_base_env, "CUSTOM_API_BASE")
      self.assertEqual(info.default_temperature, 0.5)
      self.assertTrue(info.supports_thinking)
      self.assertEqual(info.max_tokens, 8000)
      self.assertEqual(info.context_window, 32768)
      self.assertEqual(info.transport, "litellm")
      self.assertEqual(
          info.litellm_model_name, "custom-provider/custom-model-v1"
      )

  @patch("pathlib.Path.exists", return_value=True)
  def test_get_from_json_with_error(self, mock_exists):
    """Test handling of malformed models.json."""
    for data in ("not a valid json", "[]", '{"some-other-model": []}'):
      with patch("builtins.open", mock_open(read_data=data)):
        with self.assertRaisesRegex(ValueError, "models.json"):
          get_model_configuration("some-other-model")

  def test_fallback_unknown_model(self):
    """Test the fallback for a completely unknown model."""
    info = get_model_configuration("unknown-model")
    self.assertEqual(info.name, "unknown-model")
    self.assertEqual(info.provider, "unknown")
    self.assertEqual(info.api_key_env, "not_needed")
    self.assertFalse(info.supports_thinking)
    # 1.0 matches the enum-defined models (and keeps verifier majority
    # voting meaningful — temp-0 raters return near-identical votes).
    self.assertEqual(info.default_temperature, 1.0)

  def test_get_gemini_3_1_pro_low_from_enum(self):
    """Test get_model_configuration for the LOW variant."""
    info = get_model_configuration("gemini_3_1_pro_low")
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.thinking_level, "LOW")

  def test_get_gemini_3_1_pro_high_from_enum(self):
    """Test get_model_configuration for the HIGH variant."""
    info = get_model_configuration("gemini_3_1_pro_high")
    self.assertEqual(info.name, "gemini-3.1-pro-preview")
    self.assertEqual(info.provider, "google")
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.thinking_level, "HIGH")

  def test_unknown_provider_prefix_must_opt_into_litellm(self):
    with self.assertRaisesRegex(ValueError, "Unsupported model prefix"):
      get_model_configuration("some_provider/some_model")

    info = get_model_configuration("litellm/some_provider/some_model")
    self.assertEqual(info.name, "some_model")
    self.assertEqual(info.provider, "some_provider")
    self.assertEqual(info.transport, "litellm")
    self.assertEqual(info.litellm_model_name, "some_provider/some_model")
    self.assertEqual(info.default_temperature, 1.0)

  def test_known_provider_reference_selects_its_provider_key(self):
    info = get_model_configuration("openai/gpt-5.4-mini")

    self.assertEqual(info.name, "gpt-5.4-mini")
    self.assertEqual(info.provider, "openai")
    self.assertEqual(info.api_key_env, "OPENAI_API_KEY")
    self.assertEqual(info.transport, "native")

  def test_explicit_litellm_reference_does_not_select_native_openai(self):
    info = get_model_configuration("litellm/openai/gpt-5.4-mini")

    self.assertEqual(info.name, "gpt-5.4-mini")
    self.assertEqual(info.provider, "openai")
    self.assertEqual(info.api_key_env, "OPENAI_API_KEY")
    self.assertEqual(info.transport, "litellm")
    self.assertEqual(info.litellm_model_name, "openai/gpt-5.4-mini")

  def test_litellm_wrapper_reuses_underlying_model_capabilities(self):
    native = get_model_configuration("openai/gpt-5.4")
    wrapped = get_model_configuration("litellm/openai/gpt-5.4")

    self.assertEqual(native.transport, "native")
    self.assertEqual(wrapped.transport, "litellm")
    self.assertEqual(wrapped.litellm_model_name, "openai/gpt-5.4")
    self.assertEqual(wrapped.default_temperature, native.default_temperature)
    self.assertEqual(wrapped.supports_thinking, native.supports_thinking)
    self.assertEqual(wrapped.max_tokens, native.max_tokens)

  def test_explicit_litellm_inherits_matching_provider_model_configuration(
      self,
  ):
    native = get_model_configuration("openai/gpt-5.4")
    explicit_litellm = get_model_configuration("litellm/openai/gpt-5.4")

    self.assertEqual(native.transport, "native")
    self.assertEqual(explicit_litellm.transport, "litellm")
    self.assertEqual(explicit_litellm.litellm_model_name, "openai/gpt-5.4")
    for attribute in (
        "name",
        "provider",
        "api_key_env",
        "default_temperature",
        "supports_thinking",
        "max_tokens",
    ):
      with self.subTest(attribute=attribute):
        self.assertEqual(
            getattr(explicit_litellm, attribute), getattr(native, attribute)
        )

  def test_explicit_gpt_oss_reference_preserves_builtin_reasoning_policy(self):
    alias = get_model_configuration("gpt_oss_120b")
    native = get_model_configuration("openrouter/openai/gpt-oss-120b")
    wrapped = get_model_configuration("litellm/openrouter/openai/gpt-oss-120b")

    self.assertTrue(alias.supports_thinking)
    self.assertTrue(native.supports_thinking)
    self.assertTrue(wrapped.supports_thinking)
    self.assertEqual(alias.context_window, 131072)
    self.assertEqual(native.context_window, 131072)
    self.assertEqual(wrapped.context_window, 131072)
    self.assertEqual(native.name, alias.name)
    self.assertEqual(native.provider, alias.provider)
    self.assertEqual(native.transport, "native")
    self.assertEqual(wrapped.transport, "litellm")
    self.assertEqual(
        wrapped.litellm_model_name, "openrouter/openai/gpt-oss-120b"
    )

  def test_wire_id_uses_primary_declaration_not_a_variant_policy(self):
    flash = get_model_configuration("google/gemini-3-flash-preview")
    self.assertEqual(flash, get_model_configuration("gemini_3_flash"))
    self.assertTrue(flash.supports_thinking)
    self.assertEqual(flash.thinking_level, "HIGH")

    # gemini-3.1-pro-preview also has a LOW variant; the wire id never
    # borrows it.
    pro = get_model_configuration("google/gemini-3.1-pro-preview")
    self.assertEqual(pro, get_model_configuration("gemini_3_1_pro_high"))
    self.assertEqual(pro.thinking_level, "HIGH")

  def test_native_and_litellm_references_preserve_served_model_case(self):
    native = get_model_configuration("OPENAI/Org/CaseSensitive-ID")
    explicit_litellm = get_model_configuration(
        "LITELLM/OpenAI/Org/CaseSensitive-ID"
    )

    self.assertEqual(native.name, "Org/CaseSensitive-ID")
    self.assertEqual(explicit_litellm.name, "Org/CaseSensitive-ID")
    self.assertEqual(
        explicit_litellm.litellm_model_name,
        "openai/Org/CaseSensitive-ID",
    )

  def test_every_supported_provider_prefix_is_native(self):
    cases = {
        "anthropic/Claude/New": "anthropic",
        "gemini/Gemini/New": "google",
        "google/Gemini/New": "google",
        "openai/GPT/New": "openai",
        "openrouter/Org/New": "openrouter",
    }
    for reference, provider in cases.items():
      with self.subTest(reference=reference):
        info = get_model_configuration(reference)
        self.assertEqual(info.provider, provider)
        self.assertEqual(info.transport, "native")

  def test_vertex_provider_and_resource_model_references_are_rejected(self):
    references = (
        "vertex_ai",
        "anthropic-vertex",
        # Bare `vertex_ai_beta` is only reachable through the canonical alias
        # set; the Vertex alias set is the sole reason it fails closed.
        "vertex_ai_beta",
        "vertex/model",
        "vertex_ai/gemini-3.1-pro",
        "vertex_ai_beta/gemini-3.1-pro",
        "vertex-ai-beta/gemini-3.1-pro",
        "vertex-ai/gemini-3.1-pro",
        "VertexAI/gemini-3.1-pro",
        "vertexai/gemini-3.1-pro",
        "  Google-Vertex-AI  /gemini-3.1-pro",
        "google-vertex/gemini-3.1-pro",
        "google-vertex-ai/gemini-3.1-pro",
        "google-vertex-anthropic/claude-opus-4-6",
        "anthropic-vertex/claude-opus-4-6",
        "litellm/vertex_ai/gemini-3.1-pro",
        "litellm/vertex-ai-beta/gemini-3.1-pro",
        "litellm/vertex_ai_beta/gemini-3.1-pro",
        "litellm/google-vertex/gemini-3.1-pro",
        "litellm/anthropic-vertex/claude-opus-4-6",
        "projects/example/locations/us-central1/publishers/google/models/gemini",
        "google/projects/example/locations/us-central1/models/gemini",
        "gemini/projects/example/locations/us-central1/models/gemini",
        "litellm/google/projects/example/locations/us-central1/models/gemini",
    )

    for reference in references:
      with self.subTest(reference=reference):
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          reject_vertex_model_reference(reference)
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          get_model_configuration(reference)

  def test_vertex_word_in_ordinary_served_model_name_is_allowed(self):
    references = (
        "my-vertex-research-model",
        "google/gemini-vertex-preview",
        "litellm/openai/vertex-ai-research-model",
    )

    for reference in references:
      with self.subTest(reference=reference):
        reject_vertex_model_reference(reference)
        info = get_model_configuration(reference)
        self.assertIn("vertex", info.name)

  def test_vertex_lookalike_custom_providers_are_not_vertex_aliases(self):
    """A provider id containing "vertex" is an ordinary custom provider.

    Only an exact match against the canonical Vertex alias set names a
    first-class Vertex route. Substring matching would reject these, and would
    also contradict the OpenClaw TypeScript patch that rejects Vertex
    providers, which asserts the `-compatible` ids remain usable.
    """
    references = (
        "google-vertex-compatible",
        "custom-vertex-proxy",
        "google-vertex-compatible/gemini-3.1-pro",
        "anthropic-vertex-compatible/claude-opus-4-6",
        "custom-vertex-proxy/model",
        "litellm/google-vertex-compatible/gemini-3.1-pro",
        "litellm/custom-vertex-proxy/model",
    )

    for reference in references:
      with self.subTest(reference=reference):
        reject_vertex_model_reference(reference)

  def test_vertex_lookalike_provider_resolves_as_an_ordinary_litellm_route(
      self,
  ):
    info = get_model_configuration("litellm/custom-vertex-proxy/model")
    self.assertEqual(info.provider, "custom-vertex-proxy")
    self.assertEqual(info.transport, "litellm")
    self.assertEqual(info.litellm_model_name, "custom-vertex-proxy/model")

  def test_vertex_lookalike_prefix_fails_as_unknown_not_as_vertex(self):
    """No first-party client claims the prefix, so it is an ordinary error.

    The distinction matters: the route must be refused, but refused as an
    unsupported prefix rather than mislabelled as Vertex AI routing.
    """
    with self.assertRaises(ValueError) as raised:
      get_model_configuration("custom-vertex-proxy/model")
    self.assertNotIsInstance(raised.exception, VertexRoutingUnsupportedError)
    self.assertIn("Unsupported model prefix", str(raised.exception))

  def test_canonical_vertex_alias_set_is_exact(self):
    """Pin the set literally: a missing alias silently opens a live route."""
    self.assertEqual(
        VERTEX_PROVIDER_ALIASES,
        frozenset({
            "vertex",
            "vertex_ai",
            "vertex_ai_beta",
            "vertexai",
            "google_vertex",
            "google_vertex_ai",
            "google_vertex_anthropic",
            "anthropic_vertex",
        }),
    )
    # One definition, not two that can drift: the CLI imports this same object.
    self.assertIs(cli_commands.is_vertex_provider, is_vertex_provider)

  def test_slash_shaped_configured_provider_fails_closed(self):
    """`provider` is not guaranteed to be a single token.

    Exact matching does not classify `litellm/vertex_ai` in the provider
    position, so the resolved-configuration gate must catch it through
    the composed LiteLLM wire name.
    """
    custom_models = {
        "slippy": {"name": "gemini-3.1-pro", "provider": "litellm/vertex_ai"}
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          get_model_configuration("slippy")
    finally:
      get_model_configuration.cache_clear()

  def test_models_json_cannot_hide_vertex_provider_or_resource_route(self):
    custom_models = {
        "hidden-vertex-provider": {
            "name": "gemini-3.1-pro",
            "provider": "google-vertex",
        },
        "hidden-anthropic-vertex-provider": {
            "name": "claude-opus-4-6",
            "provider": "anthropic-vertex",
        },
        "hidden-vertex-resource": {
            "name": (
                "projects/example/locations/us-central1/publishers/google/"
                "models/gemini-3.1-pro"
            ),
            "provider": "google",
        },
        "hidden-vertex-wire-name": {
            "name": "gemini-3.1-pro",
            "provider": "google",
            "transport": "litellm",
            "litellm_model_name": "vertex_ai/gemini-3.1-pro",
        },
        "hidden-vertex-key-setting": {
            "name": "custom-model",
            "provider": "openai",
            "api_key_env": "GOOGLE_APPLICATION_CREDENTIALS",
        },
        "hidden-vertex-base-setting": {
            "name": "custom-model",
            "provider": "openai",
            "api_base_env": "GOOGLE_CLOUD_PROJECT",
        },
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        for alias in custom_models:
          with self.subTest(alias=alias):
            with self.assertRaisesRegex(
                VertexModelUnsupportedError, "Vertex AI routing is unsupported"
            ):
              get_model_configuration(alias)
    finally:
      get_model_configuration.cache_clear()

  def test_vertex_boundary_validator_resolves_aliases_but_ignores_other_errors(
      self,
  ):
    custom_models = {
        "hidden-vertex-boundary": {
            "name": "gemini-3.1-pro",
            "provider": "vertex_ai_beta",
        }
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          validate_vertex_disabled_for_model("hidden-vertex-boundary")

      validate_vertex_disabled_for_model("ordinary_unknown/model")
      validate_vertex_disabled_for_model("vllm/model")
    finally:
      get_model_configuration.cache_clear()

  def test_vertex_boundary_validator_propagates_selector_error(self):
    with patch.dict(
        os.environ, {"GOOGLE_GENAI_USE_VERTEXAI": "true"}, clear=True
    ):
      with self.assertRaisesRegex(
          VertexRoutingUnsupportedError, "Vertex AI routing is unsupported"
      ):
        validate_vertex_disabled_for_model("ordinary_unknown/model")
      # Validation is pure: rejecting a route does not delete the selector.
      self.assertEqual(os.environ["GOOGLE_GENAI_USE_VERTEXAI"], "true")

  def test_litellm_cannot_bypass_vllm_profile_or_unsupported_prefixes(self):
    for reference in (
        "litellm/vllm/model",
        "litellm/local_vllm/model",
        "litellm/hosted_vllm/model",
    ):
      with self.subTest(reference=reference):
        with self.assertRaisesRegex(ValueError, "vLLM"):
          get_model_configuration(reference)

  def test_empty_provider_qualified_model_ids_are_rejected(self):
    cases = {
        "vllm///": "vLLM model references",
        "openai///": "Native model references",
        "litellm/openai///": "LiteLLM model references",
    }
    for reference, message in cases.items():
      with self.subTest(reference=reference):
        with self.assertRaisesRegex(ValueError, message):
          get_model_configuration(reference, vllm_profile="local")

  def test_hosted_vllm_profile_selects_scoped_key_and_base(self):
    info = get_model_configuration(
        "vllm/qwen3.6-35b-a3b", vllm_profile="hosted"
    )

    self.assertEqual(info.name, "qwen3.6-35b-a3b")
    self.assertEqual(info.provider, "vllm")
    self.assertEqual(info.api_key_env, "HOSTED_VLLM_API_KEY")
    self.assertEqual(info.api_base_env, "HOSTED_VLLM_API_BASE")
    self.assertEqual(info.default_temperature, 1.0)
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.max_tokens, 81920)
    self.assertEqual(info.transport, "vllm")
    self.assertEqual(info.vllm_profile, "hosted")

  def test_vllm_fp8_reference_preserves_qwen_thinking_policy(self):
    info = get_model_configuration(
        "vllm/qwen3.6-35b-a3b-fp8", vllm_profile="local"
    )

    self.assertEqual(info.name, "qwen3.6-35b-a3b-fp8")
    self.assertEqual(info.provider, "vllm")
    self.assertEqual(info.default_temperature, 1.0)
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.max_tokens, 81920)

  def test_local_vllm_profile_preserves_arbitrary_served_model_case(self):
    info = get_model_configuration(
        "vllm/Qwen/CaseSensitive-ID", vllm_profile="local"
    )

    self.assertEqual(info.name, "Qwen/CaseSensitive-ID")
    self.assertEqual(info.provider, "vllm")
    self.assertEqual(info.api_key_env, "LOCAL_VLLM_API_KEY")
    self.assertEqual(info.api_base_env, LOCAL_VLLM_BASE_SETTING)
    self.assertEqual(info.default_temperature, 1.0)
    self.assertFalse(info.supports_thinking)
    self.assertIsNone(info.max_tokens)
    self.assertEqual(info.transport, "vllm")

  def test_vllm_without_a_profile_is_local(self):
    with patch.dict(os.environ):
      os.environ.pop("MULTIVERSE_VLLM_PROFILE", None)
      for reference in ("vllm/qwen3.6-35b-a3b-fp8", "vllm/arbitrary-model"):
        with self.subTest(reference=reference):
          info = get_model_configuration(reference)
          self.assertEqual(info.transport, "vllm")
          self.assertEqual(info.vllm_profile, "local")
          self.assertEqual(info.api_key_env, "LOCAL_VLLM_API_KEY")
          self.assertEqual(info.api_base_env, LOCAL_VLLM_BASE_SETTING)
          self.assertEqual(
              info, get_model_configuration(reference, vllm_profile="local")
          )

  def test_vllm_profile_from_the_environment_wins_over_the_default(self):
    with patch.dict(os.environ, {"MULTIVERSE_VLLM_PROFILE": "hosted"}):
      info = get_model_configuration("vllm/qwen3.6-35b-a3b-fp8")
      explicit = get_model_configuration(
          "vllm/qwen3.6-35b-a3b-fp8", vllm_profile="local"
      )

    self.assertEqual(info.vllm_profile, "hosted")
    self.assertEqual(info.api_base_env, "HOSTED_VLLM_API_BASE")
    self.assertEqual(explicit.vllm_profile, "local")

  def test_profile_default_does_not_bind_other_transports(self):
    with patch.dict(os.environ):
      os.environ.pop("MULTIVERSE_VLLM_PROFILE", None)
      info = get_model_configuration("openai/gpt-new")

    self.assertEqual(info.transport, "native")
    self.assertIsNone(info.vllm_profile)

  def test_unsupported_vllm_prefixes_are_rejected_not_aliased(self):
    for prefix in ("local_vllm", "hosted_vllm", "LOCAL_VLLM"):
      with self.subTest(prefix=prefix):
        with self.assertRaisesRegex(ValueError, "unsupported vLLM prefix"):
          get_model_configuration(f"{prefix}/qwen3.6-35b-a3b-fp8")

  def test_vllm_provider_case_does_not_change_known_policy(self):
    info = get_model_configuration(
        "VLLM/qwen3.6-35b-a3b-fp8", vllm_profile="LOCAL"
    )

    self.assertEqual(info.name, "qwen3.6-35b-a3b-fp8")
    self.assertEqual(info.provider, "vllm")
    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.max_tokens, 81920)
    self.assertEqual(info.vllm_profile, "local")

  def test_self_hosted_registration_outranks_models_json_override(self):
    """A committed self-hosted model keeps its JSON contract over models.json."""
    custom_models = {
        "vllm/qwen3.6-35b-a3b": {
            "name": "qwen3.6-35b-a3b",
            "provider": "vllm",
            "transport": "vllm",
            "supports_thinking": False,
            "max_tokens": 16,
        }
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        info = get_model_configuration(
            "vllm/qwen3.6-35b-a3b", vllm_profile="hosted"
        )
    finally:
      get_model_configuration.cache_clear()

    self.assertTrue(info.supports_thinking)
    self.assertEqual(info.max_tokens, 81920)
    self.assertEqual(info.transport, "vllm")
    self.assertEqual(info.vllm_profile, "hosted")

  def test_self_hosted_lookup_is_by_served_name_not_profile_id(self):
    info = get_model_configuration(
        "vllm/qwen3.6-35b-a3b-fp8-a40", vllm_profile="local"
    )

    self.assertEqual(info.name, "qwen3.6-35b-a3b-fp8-a40")
    self.assertFalse(info.supports_thinking)
    self.assertIsNone(info.max_tokens)

  def test_models_json_cannot_override_explicit_openai_transport(self):
    custom_models = {
        "openai/custom": {
            "provider": "openai",
            "transport": "litellm",
        }
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        with self.assertRaisesRegex(ValueError, "conflicts"):
          get_model_configuration("openai/custom")
    finally:
      get_model_configuration.cache_clear()

  def test_transport_aware_result_directory_names_do_not_collide(self):
    native = canonical_model_dir_name("openai/gpt-new")
    litellm = canonical_model_dir_name("litellm/openai/gpt-new")
    local = canonical_model_dir_name(
        "vllm/gpt-new", vllm_profile="local", vllm_routing_fingerprint="a" * 64
    )
    hosted = canonical_model_dir_name(
        "vllm/gpt-new", vllm_profile="hosted", vllm_routing_fingerprint="b" * 64
    )

    self.assertEqual(native, "openai_gpt-new")
    self.assertEqual(litellm, "litellm_openai_gpt-new")
    self.assertEqual(local, "vllm_local_gpt-new__aaaaaaaaaaaa")
    self.assertEqual(hosted, "vllm_hosted_gpt-new__bbbbbbbbbbbb")
    self.assertEqual(len({native, litellm, local, hosted}), 4)

  def test_vllm_framework_route_binds_native_action_result_directory(self):
    without_route = canonical_model_dir_name("openai/gpt-new")
    profile_without_fingerprint = canonical_model_dir_name(
        "openai/gpt-new", vllm_profile="hosted"
    )
    with_route = canonical_model_dir_name(
        "openai/gpt-new",
        vllm_profile="hosted",
        vllm_routing_fingerprint="c" * 64,
    )

    self.assertEqual(without_route, "openai_gpt-new")
    self.assertEqual(profile_without_fingerprint, without_route)
    self.assertEqual(with_route, "openai_gpt-new__vllm_hosted__cccccccccccc")

  def test_result_directory_without_vllm_route_keeps_canonical_identity(self):
    self.assertEqual(
        canonical_model_dir_name("openai/gpt-new"), "openai_gpt-new"
    )
    self.assertEqual(
        canonical_model_dir_name("litellm/openai/gpt-new"),
        "litellm_openai_gpt-new",
    )

  def test_result_directory_rejects_invalid_vllm_route_identity(self):
    with self.assertRaisesRegex(ValueError, "requires a vLLM profile"):
      canonical_model_dir_name(
          "openai/gpt-new", vllm_routing_fingerprint="a" * 64
      )
    with self.assertRaisesRegex(ValueError, "profile must be one of"):
      canonical_model_dir_name(
          "openai/gpt-new",
          vllm_profile="remote",
          vllm_routing_fingerprint="a" * 64,
      )
    with self.assertRaisesRegex(ValueError, "SHA-256"):
      canonical_model_dir_name(
          "openai/gpt-new",
          vllm_profile="local",
          vllm_routing_fingerprint="not-a-digest",
      )

  def test_invalid_vllm_references_never_become_result_directories(self):
    with self.assertRaisesRegex(ValueError, "unsupported vLLM prefix"):
      canonical_model_dir_name("local_vllm/model", vllm_profile="local")
    with self.assertRaisesRegex(ValueError, "must be 'vllm/<model>'"):
      canonical_model_dir_name("vllm/")

  def test_vllm_result_directory_without_a_profile_is_the_local_one(self):
    with patch.dict(os.environ):
      os.environ.pop("MULTIVERSE_VLLM_PROFILE", None)
      self.assertEqual(
          canonical_model_dir_name("vllm/model"),
          canonical_model_dir_name("vllm/model", vllm_profile="local"),
      )
      self.assertEqual(
          canonical_model_dir_name("vllm/model"), "vllm_local_model"
      )

  def test_validate_vllm_selection_defaults_to_local(self):
    self.assertEqual(validate_vllm_selection(["vllm/model"], None), "local")
    self.assertEqual(
        validate_vllm_selection(["vllm_qwen3_6_35b_a3b"], None), "local"
    )
    self.assertEqual(
        validate_vllm_selection(
            ["openai/model", "gemini_3_flash", "vllm/model"], None
        ),
        "local",
    )
    self.assertEqual(
        validate_vllm_selection(["vllm/model"], "hosted"), "hosted"
    )
    self.assertIsNone(validate_vllm_selection(["openai/model"], None))

  def test_validate_vllm_selection_is_fail_closed(self):
    self.assertEqual(validate_vllm_selection(["vllm/model"], "LOCAL"), "local")
    with self.assertRaisesRegex(ValueError, "requires at least one"):
      validate_vllm_selection(["openai/model"], "local")
    with self.assertRaisesRegex(ValueError, "unsupported vLLM prefix"):
      validate_vllm_selection(["hosted_vllm/model"], "hosted")

  def test_vllm_selection_rejects_vertex_before_profile_validation(self):
    with self.assertRaisesRegex(
        VertexModelUnsupportedError, "Vertex AI routing is unsupported"
    ):
      validate_vllm_selection(["google-vertex/model"], "invalid-profile")

  def test_vllm_selection_resolves_every_model_for_hidden_vertex_alias(self):
    custom_models = {
        "hidden-vertex-selection": {
            "name": "gemini-3.1-pro",
            "provider": "vertex_ai",
        }
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          validate_vllm_selection(
              ["openai/ordinary-model", "hidden-vertex-selection"], None
          )
    finally:
      get_model_configuration.cache_clear()

  def test_provider_resolution_never_swallows_vertex_routing_error(self):
    with self.assertRaisesRegex(
        VertexModelUnsupportedError, "Vertex AI routing is unsupported"
    ):
      get_provider_for_model_ref("litellm/vertex_ai/model")

    custom_models = {
        "hidden-vertex-provider-lookup": {
            "name": "gemini-3.1-pro",
            "provider": "google-vertex",
        }
    }
    get_model_configuration.cache_clear()
    try:
      with (
          patch("pathlib.Path.exists", return_value=True),
          patch(
              "builtins.open", mock_open(read_data=json.dumps(custom_models))
          ),
      ):
        with self.assertRaisesRegex(
            VertexModelUnsupportedError, "Vertex AI routing is unsupported"
        ):
          get_provider_for_model_ref("hidden-vertex-provider-lookup")
    finally:
      get_model_configuration.cache_clear()

    self.assertEqual(
        get_provider_for_model_ref("ordinary_unknown/model"), "unknown"
    )


class TestGetModelApiKey(unittest.TestCase):

  @patch.object(ModelConfig, "_ensure_env_loaded")
  @patch(
      "multiverse.model_registry.model_config.resolve_api_keys",
      return_value=["selected-openai-key", "backup-openai-key"],
  )
  def test_provider_reference_resolves_primary_key(
      self, mock_resolve, mock_ensure_env_loaded
  ):
    key = get_model_api_key("openai/gpt-5.4-mini")

    self.assertEqual(key, "selected-openai-key")
    mock_resolve.assert_called_once_with("OPENAI_API_KEY")
    mock_ensure_env_loaded.assert_called_once()

  @patch.object(ModelConfig, "_ensure_env_loaded")
  @patch(
      "multiverse.model_registry.model_config.resolve_api_keys",
      return_value=[],
  )
  def test_explicit_litellm_unknown_provider_remains_explicitly_keyless(
      self, mock_resolve, _mock_ensure_env_loaded
  ):
    key = get_model_api_key("litellm/local_provider/local-model")

    self.assertIsNone(key)
    mock_resolve.assert_called_once_with("not_needed")


class TestWireModelNames(unittest.TestCase):
  """Aliases that share one wire model."""

  def test_gemini_aliases_resolve_to_the_same_wire_model(self):
    self.assertEqual(
        ModelConfig.get_model_name(Model.GEMINI_3_1_PRO_LOW),
        "gemini-3.1-pro-preview",
    )
    self.assertEqual(
        ModelConfig.get_model_name(Model.GEMINI_3_1_PRO_HIGH),
        "gemini-3.1-pro-preview",
    )


if __name__ == "__main__":
  unittest.main()
