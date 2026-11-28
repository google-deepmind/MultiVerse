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

"""Every JSON model registration resolves to its pinned runtime contract.

Two contracts are covered here.

1. **Characterization.** Every shipped alias resolves to the record pinned
   in ``_SHIPPED_ALIASES`` below. Aliases appear in result directory names,
   resume identity and serialized records, so a changed alias silently splits
   the results of one model.

2. **Acceptance.** A novel, never-shipped model id registered for each
   supported provider is admitted by every adapter with no production source
   edit. Using a plausible real model name would only re-encode the shipped
   allowlists, so the ids below are deliberately synthetic.
"""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import patch

import pytest

from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_wire_model_info
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.model_config import registered_models_where
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.utils.model_utils import make_litellm_reasoning_kwargs
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config

# alias -> (name, provider, temperature, thinking, max_tokens)
_SHIPPED_ALIASES = {
    "gemini_3_flash": ("gemini-3-flash-preview", "google", 1.0, True, 65536),
    "gemini_3_5_flash": (
        "gemini-3.5-flash",
        "google",
        1.0,
        True,
        65536,
    ),
    "gemini_3_6_flash": (
        "gemini-3.6-flash",
        "google",
        None,
        True,
        65536,
    ),
    "gemini_3_7_flash": (
        "gemini-3.7-flash",
        "google",
        None,
        True,
        65536,
    ),
    "gemini_3_8_flash": (
        "gemini-3.8-flash",
        "google",
        None,
        True,
        65536,
    ),
    "gemini_3_1_pro_low": (
        "gemini-3.1-pro-preview",
        "google",
        1.0,
        True,
        65536,
    ),
    "gemini_3_1_pro_high": (
        "gemini-3.1-pro-preview",
        "google",
        1.0,
        True,
        65536,
    ),
    "claude": ("claude-opus-4-6", "anthropic", 1.0, True, 128000),
    "claude_fable_5": ("claude-fable-5", "anthropic", None, True, 128000),
    "claude_sonnet_5": ("claude-sonnet-5", "anthropic", None, True, 128000),
    "claude_opus_4_6": ("claude-opus-4-6", "anthropic", 1.0, True, 128000),
    "claude_sonnet_4_6": ("claude-sonnet-4-6", "anthropic", 1.0, True, 128000),
    "claude_sonnet_4_5": (
        "claude-sonnet-4-5-20250929",
        "anthropic",
        1.0,
        True,
        64000,
    ),
    "claude_haiku_4_5": (
        "claude-haiku-4-5-20251001",
        "anthropic",
        1.0,
        True,
        64000,
    ),
    "claude_opus_4_5": (
        "claude-opus-4-5-20251101",
        "anthropic",
        1.0,
        True,
        64000,
    ),
    "claude_sonnet_4_5_1m": (
        "claude-sonnet-4-5-20250929",
        "anthropic",
        1.0,
        True,
        64000,
    ),
    "open_ai": ("gpt-4.1", "openai", 1.0, False, 32768),
    "open_ai_o3": ("o3-2025-04-16", "openai", None, True, 100000),
    "gpt_5": ("gpt-5-2025-08-07", "openai", None, True, 128000),
    "gpt_5_2": ("gpt-5.2", "openai", None, True, 128000),
    "gpt_5_4": ("gpt-5.4", "openai", None, True, 128000),
    "gpt_5_5": ("gpt-5.5", "openai", None, True, 128000),
    "gpt_5_6_sol": ("gpt-5.6-sol", "openai", None, True, 128000),
    "gpt_6_astra": ("gpt-6-astra", "openai", None, True, 128000),
    "gpt_oss_120b": ("openai/gpt-oss-120b", "openrouter", 1.0, True, 16384),
    "glm_5_2": ("z-ai/glm-5.2", "openrouter", 1.0, True, 131072),
    "kimi_k3": ("moonshotai/kimi-k3", "openrouter", 1.0, True, 65535),
    "qwen_3_6_35b": ("qwen/qwen3.6-35b-a3b", "openrouter", 1.0, True, 65536),
    "deepseek_v4_flash": (
        "deepseek/deepseek-v4-flash",
        "openrouter",
        1.0,
        True,
        65536,
    ),
    "nemotron_3_super": (
        "nvidia/nemotron-3-super-120b-a12b",
        "openrouter",
        1.0,
        True,
        16384,
    ),
}


def test_every_shipped_alias_is_registered():
  # A deletion guard, not a model list: new registrations must not need an
  # edit here, but removing or renaming a shipped alias must fail.
  current = {model.value for model in Model}
  for alias in _SHIPPED_ALIASES:
    assert alias in current, alias
    assert Model(alias) in Model


@pytest.mark.parametrize("alias", sorted(_SHIPPED_ALIASES))
def test_alias_resolves_to_its_record(alias):
  name, provider, temperature, thinking, max_tokens = _SHIPPED_ALIASES[alias]
  info = get_model_configuration(alias)
  assert info.name == name
  assert info.provider == provider
  # `None` means omit the parameter; it must never collapse to a number.
  assert info.default_temperature == temperature
  assert info.supports_thinking is thinking
  assert info.max_tokens == max_tokens
  assert info.transport == "native"
  assert get_wire_model_info(f"{info.provider}/{info.name}") is not None


def test_registration_is_the_only_authoring_surface():
  """MODEL_CONFIGS is derived, so no member can miss an entry."""
  assert set(ModelConfig.MODEL_CONFIGS) == set(Model)
  for model in Model:
    assert (
        ModelConfig.MODEL_CONFIGS[model] == model.registration.to_model_info()
    )


def test_resolved_records_are_frozen_against_cache_poisoning():
  info = get_model_configuration("gpt_6_astra")
  with pytest.raises(Exception):
    info.max_tokens = 1
  assert get_model_configuration("gpt_6_astra").max_tokens == 128000


def test_registration_rejects_declarations_nothing_reads():
  """A dropped declaration is the failure mode this registry removes."""
  with pytest.raises(ValueError, match="thinking_budget_tokens"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="anthropic",
        generation=ModelGeneration(thinking_budget_tokens=10),
    )
  with pytest.raises(ValueError, match="requires thinking_budget_tokens"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="anthropic",
        generation=ModelGeneration(),
        capabilities=ModelCapabilities(thinking_contract="manual_budget"),
    )
  with pytest.raises(ValueError, match="unsupported provider"):
    ModelRegistration(alias="x", name="x", provider="nonesuch")
  with pytest.raises(
      ValueError, match="max_input_tokens: exceeds context_window"
  ):
    ModelRegistration(
        alias="x",
        name="x",
        provider="openai",
        capabilities=ModelCapabilities(context_window=10, max_input_tokens=11),
        generation=ModelGeneration(),
    )


def test_selected_and_default_efforts_must_fit_the_declared_ladder():
  with pytest.raises(ValueError, match="selected thinking_level 'high'"):
    ModelRegistration(
        alias="too_high",
        name="future-gemini",
        provider="google",
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_efforts=("low", "medium")
        ),
    )
  # There is no default effort: a thinking model without a level is rejected
  # outright, whatever its ladder. No harness or provider default is checked
  # against the ladder in its place.
  for provider, ladder in (
      ("anthropic", ("low", "medium")),
      ("openai", ("low", "medium")),
      ("openai", ("high",)),
  ):
    with pytest.raises(ValueError, match="must declare generation.thinking"):
      ModelRegistration(
          alias="no_level",
          name="future-model",
          provider=provider,
          generation=ModelGeneration(),
          capabilities=ModelCapabilities(
              supports_thinking=True, thinking_efforts=ladder
          ),
      )
  assert (
      ModelRegistration(
          alias="narrow_ladder",
          name="future-gpt",
          provider="openai",
          generation=ModelGeneration(
              thinking_level="HIGH",
          ),
          capabilities=ModelCapabilities(
              supports_thinking=True, thinking_efforts=("high",)
          ),
      )
      .to_model_info()
      .thinking_level
      == "HIGH"
  )
  openai = ModelRegistration(
      alias="provider_defaults",
      name="future-gpt",
      provider="openai",
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      capabilities=ModelCapabilities(
          supports_thinking=True, thinking_efforts=("low", "medium", "high")
      ),
  )
  assert (
      make_litellm_reasoning_kwargs(
          "openai/future-gpt", model_info=openai.to_model_info()
      )["reasoning_effort"]
      == "high"
  )


def test_selected_effort_is_checked_when_a_ladder_is_declared():
  # Without a declared ladder an unknown level is refused at selection, like
  # an out-of-ladder one. It never passes through to the provider.
  with pytest.raises(ValueError, match="'SUPER' is not an effort level"):
    ModelRegistration(
        alias="custom_effort",
        name="future-model",
        provider="openrouter",
        generation=ModelGeneration(
            thinking_level="SUPER",
        ),
        capabilities=ModelCapabilities(supports_thinking=True),
    )
  with pytest.raises(ValueError, match="'NONE' is not an effort level"):
    ModelInfo(
        name="custom-gpt",
        provider="openai",
        api_key_env="OPENAI_API_KEY",
        supports_thinking=True,
        thinking_level="none",
    )
  for provider in ("anthropic", "google", "openai", "openrouter"):
    for level in ("minimal", "xhigh", "max"):
      with pytest.raises(ValueError, match="outside the default effort ladder"):
        ModelInfo(
            name="custom",
            provider=provider,
            api_key_env="not_needed",
            supports_thinking=True,
            thinking_level=level,
        )

  with pytest.raises(ValueError, match="outside the thinking_efforts ladder"):
    ModelRegistration(
        alias="outside_ladder",
        name="future-model",
        provider="openrouter",
        generation=ModelGeneration(
            thinking_level="MAX",
        ),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_efforts=("low", "medium", "high")
        ),
    )
  with pytest.raises(ValueError, match="thinking_level requires"):
    ModelRegistration(
        alias="unexpected_effort",
        name="future-model",
        provider="openai",
        generation=ModelGeneration(thinking_level="HIGH"),
    )


# ── Acceptance: one declaration per provider, zero production edits ──────

_SYNTHETIC = {
    "anthropic": ModelRegistration(
        alias="synthetic_anthropic",
        name="claude-zzz-9-testonly",
        provider="anthropic",
        capabilities=ModelCapabilities(
            max_output_tokens=64000,
            supports_thinking=True,
            thinking_contract="adaptive",
        ),
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
    ),
    "openai": ModelRegistration(
        alias="synthetic_openai",
        name="gpt-zzz-9-testonly",
        provider="openai",
        capabilities=ModelCapabilities(
            supports_sampling=False,
            context_window=800000,
            max_output_tokens=64000,
            max_input_tokens=700000,
            supports_thinking=True,
        ),
        generation=ModelGeneration(
            thinking_level="HIGH",
            responses_reasoning_replay=True,
        ),
    ),
    "google": ModelRegistration(
        alias="synthetic_google",
        name="gemini-zzz-9-testonly",
        provider="google",
        capabilities=ModelCapabilities(
            supports_sampling=False,
            context_window=1048576,
            max_output_tokens=65536,
            supports_thinking=True,
        ),
        generation=ModelGeneration(thinking_level="HIGH"),
    ),
    "openrouter": ModelRegistration(
        alias="synthetic_openrouter",
        name="zzz-labs/zzz-9-testonly",
        provider="openrouter",
        capabilities=ModelCapabilities(
            context_window=262144,
            supports_thinking=True,
        ),
        generation=ModelGeneration(thinking_level="HIGH"),
        advanced=ModelAdvanced(litellm={"register_reasoning": True}),
    ),
}

_WIRE_PREFIX = {
    "anthropic": "anthropic",
    "openai": "openai",
    "google": "gemini",
    "openrouter": "openrouter",
}


class _SyntheticModel:
  """Stand-in enum member carrying one registration."""

  def __init__(self, registration: ModelRegistration):
    self.registration = registration
    self.value = registration.alias
    self.name = registration.alias.upper()


def _with_synthetic(provider: str):
  registration = _SYNTHETIC[provider]
  member = _SyntheticModel(registration)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = registration.to_model_info()
  return registration, patch.object(ModelConfig, "MODEL_CONFIGS", patched)


@pytest.mark.parametrize("provider", sorted(_SYNTHETIC))
def test_synthetic_model_needs_no_second_table(provider):
  registration, patched = _with_synthetic(provider)
  with patched:
    get_wire_model_info.cache_clear()
    wire = f"{_WIRE_PREFIX[provider]}/{registration.name}"
    info = get_wire_model_info(wire)
    assert info is not None, "a registration alone must make the model known"
    assert info.name == registration.name
    assert info.supports_thinking is True
  get_wire_model_info.cache_clear()


@pytest.mark.parametrize("provider", sorted(_SYNTHETIC))
def test_synthetic_model_reaches_every_adapter(provider):
  registration, patched = _with_synthetic(provider)
  wire = f"{_WIRE_PREFIX[provider]}/{registration.name}"
  with patched:
    get_wire_model_info.cache_clear()

    openhands = make_openhands_reasoning_config(wire)
    chat = make_openhands_chat_reasoning_overrides(wire)
    opencode = make_opencode_reasoning_options(wire)
    litellm = make_litellm_reasoning_kwargs(wire)

    # Every adapter must run the new model at explicit high effort -- the
    # silent-degradation class this registry exists to prevent.
    assert openhands or chat
    assert opencode
    assert litellm

    info = registration.to_model_info()
    if info.provider == "openai":
      assert openhands["api_mode"] == "responses"
      assert openhands["max_input_tokens"] == info.max_input_tokens
      assert openhands["max_output_tokens"] == info.max_tokens
      assert chat["reasoning_effort"] == "high"
    if not info.supports_sampling:
      assert openhands["temperature"] is None
      assert openhands["top_p"] is None
      assert openhands["top_k"] is None
    if info.thinking_contract == "adaptive":
      assert chat["thinking"] == {"type": "adaptive"}
      assert litellm["output_config"] == {"effort": "high"}
  get_wire_model_info.cache_clear()


@pytest.mark.parametrize("provider", sorted(_SYNTHETIC))
def test_synthetic_model_derives_into_capability_lists(provider):
  registration, patched = _with_synthetic(provider)
  with patched:
    wire = f"{registration.provider}/{registration.name}"
    replayers = registered_models_where(lambda info: info.replay_reasoning)
    assert (wire in replayers) is registration.to_model_info().replay_reasoning
    # Whole-toolset discovery stays an explicit, audited opt-in: a brand new
    # model is never promoted into it by being registered.
    assert wire not in registered_models_where(
        lambda info: info.whole_toolset_discovery
    )


def test_synthetic_model_is_not_admitted_to_whole_toolset_by_default():
  for registration in _SYNTHETIC.values():
    assert registration.whole_toolset_discovery is False


def test_models_json_override_cannot_grant_whole_toolset_discovery():
  """An override hatch must not reach an audited capability."""
  info = ModelInfo(name="x", provider="openai", api_key_env="OPENAI_API_KEY")
  assert info.whole_toolset_discovery is False
  assert replace(info, context_window=10**9).whole_toolset_discovery is False
