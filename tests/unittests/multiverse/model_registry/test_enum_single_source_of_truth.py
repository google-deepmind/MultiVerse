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

"""Registered model capabilities reach harness catalogs and request policies.

Synthetic registrations check propagation without hardcoded model lists;
unknown models receive no registered capabilities or whole-toolset discovery.
Generated artifacts are checked once against the registry.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from multiverse.harnesses.openclaw.backend import _openclaw_discovery_mode
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.harness_artifacts import ModelArtifactError
from multiverse.model_registry.model_config import get_wire_model_info
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.model_config import registered_models_where
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.model_registry.shared_settings import ModelMetadata
from multiverse.model_registry.shared_settings import ModelPricing


def _policy_key(name: str) -> str:
  """The bare lookup key every runtime derives from a wire id."""
  return name.rsplit("/", 1)[-1].lower()


def _wire(info) -> str:
  """The ``provider/name`` id every harness addresses a model by."""
  return f"{info.provider}/{info.name}"


_ALL_MODELS = sorted(Model, key=lambda model: model.value)


# ── Propagation: every enum model reaches every harness ──────────────────


@pytest.mark.parametrize("model", _ALL_MODELS, ids=lambda m: m.value)
def test_openclaw_discovery_is_driven_only_by_the_registration(model):
  """OpenClaw never grants whole-toolset discovery a model did not declare."""
  info = ModelConfig.MODEL_CONFIGS[model]
  mode = _openclaw_discovery_mode(_wire(info), info)
  assert mode in {"exact-tool", "whole-toolset"}
  if mode == "whole-toolset":
    assert info.whole_toolset_discovery is True
  # A non-OpenRouter model that declares the audited opt-in is admitted; the
  # OpenRouter path adds its own context check, verified separately below.
  if info.whole_toolset_discovery and info.provider != "openrouter":
    assert mode == "whole-toolset"


@pytest.mark.parametrize("model", _ALL_MODELS, ids=lambda m: m.value)
def test_openhands_replay_list_matches_the_registration(model):
  """OpenHands reasoning-replay membership is derived, not hand-listed.

  Membership is compared against the merged wire record a harness actually
  reads: several aliases can share one wire id (the two ``gemini-3-flash-
  preview`` aliases differ in reasoning replay and thinking), and the derived
  list is keyed by wire id, so replay holds for the id when *any* alias
  declares it.
  """
  wire = _wire(ModelConfig.MODEL_CONFIGS[model])
  replayers = registered_models_where(lambda i: i.replay_reasoning)
  assert (wire in replayers) is get_wire_model_info(wire).replay_reasoning


def test_hermes_patch_reads_registry_policy():
  """Hermes's in-container lists come from the registry-built runtime policy."""
  from multiverse_hermes_patches import reasoning_effort

  # The patch (which cannot import multiverse) loads the same values the enum
  # declares.
  assert reasoning_effort._ADAPTIVE_ONLY_CLAUDE_PREFIXES == tuple(
      build_hermes_policy()["adaptive_only_claude_prefixes"]
  )
  enum_openrouter = {
      info.name
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "openrouter" and info.supports_thinking
  }
  assert (
      set(reasoning_effort._TRUSTED_OPENROUTER_REASONING_MODELS)
      == enum_openrouter
  )

  # The native Gemini adapter strips sampling params for exactly the models
  # that declare `supports_sampling=False`. The set comes from the generated
  # policy, not from a literal inside the container, so a new no-sampling
  # Flash release stops sending temperature/top_p/top_k once it is
  # registered.
  from multiverse_hermes_patches import gemini_parallel_fix

  enum_no_sampling = {
      info.name
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "google" and not info.supports_sampling
  }
  assert set(gemini_parallel_fix._NO_SAMPLING_GOOGLE_MODELS) == enum_no_sampling


# ── Exclusion: a non-enum model gets no enum-derived capability ───────────

# Synthetic ids: a supported provider prefix, but a served name no registration
# and no models.json entry declares. Deliberately not a real model name so the
# test cannot accidentally re-encode a shipped allowlist.
_NON_ENUM_WIRE_IDS = (
    "openai/gpt-not-in-enum-zzz9",
    "anthropic/claude-not-in-enum-zzz9",
    "google/gemini-not-in-enum-zzz9",
    "openrouter/zzz-labs/not-in-enum-zzz9",
)


def _predicate_lists():
  return (
      registered_models_where(lambda i: i.replay_reasoning),
      registered_models_where(lambda i: i.whole_toolset_discovery),
      registered_models_where(lambda i: i.litellm_reasoning_registration),
      registered_models_where(lambda i: i.responses_reasoning_replay),
  )


@pytest.mark.parametrize("wire", _NON_ENUM_WIRE_IDS)
def test_non_enum_model_has_no_registered_capabilities(wire):
  assert get_wire_model_info(wire) is None
  for capability_list in _predicate_lists():
    assert wire not in capability_list


@pytest.mark.parametrize("wire", _NON_ENUM_WIRE_IDS)
def test_non_enum_model_is_excluded_from_openclaw_discovery(wire):
  # With no registration, OpenClaw resolves no record and keeps exact-tool.
  assert (
      _openclaw_discovery_mode(wire, get_wire_model_info(wire)) == "exact-tool"
  )


# ── Adding one member propagates to all four harnesses, no other edit ─────


class _SyntheticModel:
  """A stand-in enum member carrying a single registration."""

  def __init__(self, registration: ModelRegistration):
    self.registration = registration
    self.value = registration.alias
    self.name = registration.alias.upper()


def _synthetic_openrouter_registration() -> ModelRegistration:
  return ModelRegistration(
      alias="synthetic_sst_openrouter",
      name="zzz-labs/sst-9-testonly",
      provider="openrouter",
      whole_toolset_discovery=True,
      capabilities=ModelCapabilities(
          attachment=True,
          max_output_tokens=131072,
          input_modalities=("text", "image"),
          context_window=1_000_000,
          supports_thinking=True,
      ),
      generation=ModelGeneration(thinking_level="HIGH"),
      pricing=ModelPricing(input=1, output=3, cache_read=0.1),
      metadata=ModelMetadata(display_name="SST 9 (test only)", family="zzz"),
      advanced=ModelAdvanced(
          litellm={"register_reasoning": True},
          opencode={
              "catalog": {
                  "experimental": {
                      "modes": {
                          "fast": {
                              "provider": {"body": {"service_tier": "priority"}}
                          }
                      }
                  },
                  "interleaved": {"field": "reasoning_content"},
              }
          },
      ),
  )


def test_new_enum_member_propagates_to_every_harness():
  """One ModelRegistration reaches OpenClaw, OpenCode, OpenHands and Hermes."""
  registration = _synthetic_openrouter_registration()
  member = _SyntheticModel(registration)
  info = registration.to_model_info()
  wire = _wire(info)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = info

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    get_wire_model_info.cache_clear()

    # Core: the shared resolver sees it from the registration alone.
    assert get_wire_model_info(wire) is not None

    # OpenHands: derived capability lists pick it up.
    assert wire in registered_models_where(lambda i: i.replay_reasoning)
    assert wire in registered_models_where(
        lambda i: i.litellm_reasoning_registration
    )

    # OpenClaw: audited whole-toolset discovery is granted (context is ample).
    assert _openclaw_discovery_mode(wire, info) == "whole-toolset"

    # OpenCode: the build-time overlay gains its row.
    overlay = build_opencode_catalog()
    row = overlay["openrouter"]["models"]["zzz-labs/sst-9-testonly"]
    assert row["id"] == "zzz-labs/sst-9-testonly"
    assert row["family"] == "zzz"
    assert row["attachment"] is True
    assert row["limit"] == {"context": 1_000_000, "output": 131072}
    assert row["modalities"] == {
        "input": ["text", "image"],
        "output": ["text"],
    }
    assert row["interleaved"] == {"field": "reasoning_content"}
    assert row["experimental"]["modes"]["fast"]["provider"]["body"] == {
        "service_tier": "priority"
    }
    assert row["cost"] == {"cache_read": 0.1, "input": 1, "output": 3}
    assert row["reasoning"] is True and row["temperature"] is True
    assert row["tool_call"] is True

    # Hermes: the generated policy admits the new OpenRouter reasoning model.
    policy = build_hermes_policy()
    assert (
        "zzz-labs/sst-9-testonly" in policy[
            "trusted_openrouter_reasoning_models"
        ]
    )

  get_wire_model_info.cache_clear()
  # Once removed from the enum it is excluded everywhere again.
  assert get_wire_model_info(wire) is None


# ── Derived artifacts stay a pure projection of the enum ──────────────────


def test_runtime_projections_are_deterministic_and_isolated():
  first = build_opencode_catalog()
  assert first == build_opencode_catalog()
  first["openai"]["models"].clear()
  assert build_opencode_catalog()["openai"]["models"]


def test_opencode_request_policy_is_generated_from_the_enum():
  """OpenCode's pinned transform.ts reads a policy, never a model-id list.

  docker/patches/opencode/opencode-gemini-3-8-flash.patch looks the model up
  in this projection. The Gemini Flash ids that suppress sampling parameters
  and expose a narrowed effort ladder are declared once, in the registration.
  The generated catalog overlay does NOT cover this case (transform.ts keys
  off `model.api.id`, not the catalog row), so the policy carries it and
  registering a model is the only edit.
  """
  policy = build_model_policy()
  assert policy["version"] == 1

  # vLLM records reach the policy only as the selected model (their served
  # name can collide with a provider model's bare key), never registry-wide.
  registry_wide = [
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.transport != "vllm"
  ]
  expected = {
      _policy_key(info.name)
      for info in registry_wide
      if not info.supports_sampling
      or info.thinking_efforts
      or info.openclaw_gateway_template
      or info.opencode_small_options
      or (info.provider == "anthropic" and info.thinking_contract == "adaptive")
  }
  assert set(policy["models"]) == expected

  for info in registry_wide:
    key = _policy_key(info.name)
    entry = policy["models"].get(key)
    if entry is None:
      # Absent means "nothing non-standard": the runtime keeps its own logic.
      assert info.supports_sampling and not info.thinking_efforts
      continue
    assert entry["provider"] == info.provider
    # Runtimes look models up by bare name; the full id is kept only when it
    # differs from that key (every OpenRouter vendor/model id).
    assert entry.get("wireId") == (info.name if key != info.name else None)
    assert ("supportsSampling" in entry) is (not info.supports_sampling)
    if info.thinking_efforts:
      assert entry["thinkingEfforts"] == list(info.thinking_efforts)
    if info.openclaw_gateway_template:
      # The pinned gateway clones a template family and patches the contract
      # onto it; without these it falls back to a ~200k window.
      override = info.openclaw_gateway_contract or {}
      assert entry["gatewayTemplate"] == info.openclaw_gateway_template
      assert entry["contextWindow"] == override.get(
          "contextWindow", info.context_window
      )
      assert entry["maxTokens"] == override.get("maxTokens", info.max_tokens)
      assert entry["reasoning"] is bool(info.supports_thinking)
      if info.catalog_cost:
        assert entry["cost"] == dict(info.catalog_cost)


def test_thinking_efforts_must_be_a_coherent_ladder():
  """A malformed ladder fails at import, not at request time."""
  with pytest.raises(ValueError, match="supports_thinking"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        generation=ModelGeneration(),
        capabilities=ModelCapabilities(thinking_efforts=("low",)),
    )
  with pytest.raises(ValueError, match="must not be empty"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_efforts=()
        ),
    )
  with pytest.raises(ValueError, match="unknown thinking_efforts"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_efforts=("low", "enormous")
        ),
    )
  with pytest.raises(ValueError, match="weakest-first"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_efforts=("high", "low")
        ),
    )


def test_openclaw_gateway_template_must_be_known_for_its_provider():
  """A contract the pinned gateway cannot serve fails at import.

  The template vocabulary is per provider: the gateway clones a real catalog
  row, so a Google template is meaningless for an OpenAI model and vice versa.
  """
  with pytest.raises(ValueError, match="applies only to"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="openrouter",
        capabilities=ModelCapabilities(
            context_window=1_000, max_output_tokens=1_000
        ),
        generation=ModelGeneration(),
        advanced=ModelAdvanced(openclaw={"gateway_template": "flash"}),
    )
  with pytest.raises(ValueError, match="unknown openclaw_gateway_template"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="openai",
        capabilities=ModelCapabilities(
            context_window=1_000, max_output_tokens=1_000
        ),
        generation=ModelGeneration(),
        advanced=ModelAdvanced(openclaw={"gateway_template": "flash"}),
    )
  with pytest.raises(ValueError, match="unknown openclaw_gateway_template"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        capabilities=ModelCapabilities(
            context_window=1_000, max_output_tokens=1_000
        ),
        generation=ModelGeneration(),
        advanced=ModelAdvanced(openclaw={"gateway_template": "turbo"}),
    )


def test_new_gemini_family_reaches_the_openclaw_gateway_contract():
  """Registering a Gemini family the gateway catalog predates is one edit.

  Before this, the gateway's own sources hardcoded the context window, cap and
  cost per id, so an unlisted family silently inherited the ~200k default and
  auto-compacted about five times too early.
  """
  registration = ModelRegistration(
      alias="gemini_9_testonly",
      name="gemini-9-testonly-flash",
      provider="google",
      capabilities=ModelCapabilities(
          supports_sampling=False,
          context_window=2_097_152,
          max_output_tokens=131_072,
          supports_thinking=True,
          thinking_efforts=("medium", "high"),
      ),
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      pricing=ModelPricing(
          input=1.0, output=5.0, cache_read=0.1, cache_write=0
      ),
      advanced=ModelAdvanced(openclaw={"gateway_template": "flash"}),
  )
  member = _SyntheticModel(registration)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = registration.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    entry = build_model_policy()["models"]["gemini-9-testonly-flash"]
    assert entry == {
        "provider": "google",
        "supportsSampling": False,
        "thinkingEfforts": ["medium", "high"],
        "gatewayTemplate": "flash",
        "contextWindow": 2_097_152,
        "maxTokens": 131_072,
        "reasoning": True,
        "cost": {
            "input": 1.0,
            "output": 5.0,
            "cacheRead": 0.1,
            "cacheWrite": 0,
        },
    }


def test_adaptive_claude_families_reach_the_gateway_and_the_pi_ai_bundle():
  """Both Anthropic thinking gates read the policy, not an id list.

  The OpenClaw gateway extension and the vendored pi-ai bundle each decided
  adaptive-vs-budget thinking from a hardcoded substring list. Anthropic 400s
  when a family that requires adaptive thinking is sent a manual budget, so a
  missed edit was a hard failure, not a degradation.
  """
  policy = build_model_policy()["models"]
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.provider != "anthropic":
      continue
    entry = policy.get(info.name, {})
    if info.thinking_contract == "adaptive":
      assert entry["adaptiveThinking"] == (
          "required" if info.adaptive_thinking_required else "supported"
      )
    else:
      # Manual-budget families must never be advertised as adaptive.
      assert "adaptiveThinking" not in entry


def test_new_claude_family_reaches_the_openclaw_gateway_contract():
  """A new adaptive-only Claude family is one registration, not a patch edit."""
  registration = ModelRegistration(
      alias="claude_testonly_6",
      name="claude-testonly-6",
      provider="anthropic",
      capabilities=ModelCapabilities(
          context_window=2_000_000,
          max_output_tokens=256_000,
          adaptive_thinking_required=True,
          supports_thinking=True,
          thinking_contract="adaptive",
          thinking_efforts=("low", "medium", "high", "xhigh", "max"),
      ),
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      advanced=ModelAdvanced(
          hermes={"adaptive_guard_prefix": "claude-testonly"},
          openclaw={
              "gateway_template": "claude-sonnet-4-5",
              "use_capability_context": True,
              "use_capability_output": True,
          },
      ),
  )
  member = _SyntheticModel(registration)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = registration.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    entry = build_model_policy()["models"]["claude-testonly-6"]
    assert entry == {
        "provider": "anthropic",
        "thinkingEfforts": ["low", "medium", "high", "xhigh", "max"],
        "gatewayTemplate": "claude-sonnet-4-5",
        "contextWindow": 2_000_000,
        "maxTokens": 256_000,
        "reasoning": True,
        "adaptiveThinking": "required",
    }
    # The Hermes policy picks the same family up from the same registration.
    assert (
        "claude-testonly" in build_hermes_policy()[
            "adaptive_only_claude_prefixes"
        ]
    )


def test_openclaw_policy_preserves_each_declared_gateway_contract_field():
  registration = ModelRegistration(
      alias="contract_test",
      name="contract-test-model",
      provider="google",
      capabilities=ModelCapabilities(
          context_window=92_000,
          max_output_tokens=7_000,
          input_modalities=("text", "image"),
          supports_thinking=False,
      ),
      generation=ModelGeneration(),
      pricing=ModelPricing(input=1, output=2, cache_read=3, cache_write=4),
      advanced=ModelAdvanced(
          openclaw={
              "gateway_template": "flash",
              "api": "google-generative-ai",
              "base_url": "https://gateway.example.test/v1",
              "include_input_modalities": True,
              "include_context_tokens": True,
              "use_capability_context": True,
              "use_capability_output": True,
              "include_reasoning": True,
              "include_pricing": True,
          },
      ),
  )
  member = _SyntheticModel(registration)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = registration.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    entry = build_model_policy()["models"]["contract-test-model"]

  assert entry == {
      "provider": "google",
      "gatewayTemplate": "flash",
      "api": "google-generative-ai",
      "baseUrl": "https://gateway.example.test/v1",
      "input": ["text", "image"],
      # Both are projected from capabilities.context_window.
      "contextTokens": 92_000,
      "contextWindow": 92_000,
      "maxTokens": 7_000,
      "reasoning": False,
      "cost": {
          "input": 1,
          "output": 2,
          "cacheRead": 3,
          "cacheWrite": 4,
      },
  }


def test_gateway_contract_requires_a_template_and_a_provider_api():
  with pytest.raises(ValueError, match="no effect without"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="google",
        capabilities=ModelCapabilities(context_window=1),
        advanced=ModelAdvanced(openclaw={"use_capability_context": True}),
    )
  with pytest.raises(ValueError, match="api .* not supported by provider"):
    ModelRegistration(
        alias="wrong_api",
        name="wrong-api",
        provider="google",
        capabilities=ModelCapabilities(
            context_window=1_000, max_output_tokens=100
        ),
        advanced=ModelAdvanced(
            openclaw={"gateway_template": "flash", "api": "openai-responses"}
        ),
    )
  with pytest.raises(ValueError, match="adaptive"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="anthropic",
        capabilities=ModelCapabilities(
            adaptive_thinking_required=True,
            max_output_tokens=2,
            supports_thinking=True,
            thinking_contract="manual_budget",
        ),
        generation=ModelGeneration(
            thinking_budget_tokens=1,
        ),
    )


@pytest.mark.parametrize(
    "capabilities,openclaw,message",
    [
        (
            {},
            {"base_url": "   "},
            "baseUrl must be a non-empty string",
        ),
        (
            {"input_modalities": ("pdf",)},
            {"include_input_modalities": True},
            "input must be a non-empty list",
        ),
    ],
    ids=["blank_base_url", "no_gateway_modality"],
)
def test_projected_gateway_contract_rules_sections_cannot_enforce(
    capabilities, openclaw, message
):
  with pytest.raises(ValueError, match=message):
    ModelRegistration(
        alias="gateway_contract_rule",
        name="gateway-contract-rule",
        provider="google",
        capabilities=ModelCapabilities(
            context_window=1_000, max_output_tokens=100, **capabilities
        ),
        advanced=ModelAdvanced(
            openclaw={"gateway_template": "flash", **openclaw}
        ),
    )


def test_opencode_gates_are_policy_driven():
  """OpenCode's auxiliary-model gate reads the generated policy.

  `smallOptions` drives the auxiliary-model call site, a different one from
  `opencode_options`.
  """
  policy = build_model_policy()["models"]
  for info in ModelConfig.MODEL_CONFIGS.values():
    entry = policy.get(info.name, {})
    assert "preserveFunctionCallIds" not in entry
    if info.opencode_small_options:
      assert entry["smallOptions"] == dict(info.opencode_small_options)
    else:
      assert "smallOptions" not in entry


def test_openai_gateway_contract_carries_the_full_catalog_row():
  """A registered OpenAI model the pinned gateway predates needs no patch.

  The gateway clones a template row and patches this contract onto it; the
  resolver consults the policy before its hardcoded upstream-backport branches.
  """
  policy = build_model_policy()["models"]
  described = {
      name: entry
      for name, entry in policy.items()
      if entry["provider"] == "openai" and entry.get("gatewayTemplate")
  }
  assert described, "no OpenAI model exercises the gateway contract path"
  for name, entry in described.items():
    info = get_wire_model_info(f"openai/{name}")
    declared = info.openclaw_gateway_contract or {}
    assert entry["gatewayTemplate"] == info.openclaw_gateway_template
    for key in ("api", "baseUrl", "contextTokens", "cost", "input"):
      if key in declared:
        assert entry[key] == declared[key]


def test_policy_lookup_key_survives_every_id_shape_a_runtime_uses():
  """The policy key is the bare model name, not the full wire id.

  Each runtime hands the lookup a different id shape for the same model:
  OpenCode passes `model.api.id` (``z-ai/glm-5.2`` for OpenRouter), OpenClaw
  passes ``openrouter/z-ai/glm-5.2``, the vendored bundles pass a bare name.
  They all reduce it to the last ``/``-separated segment, so keying the policy
  by the full wire id would silently miss EVERY OpenRouter model -- whose wire
  id is itself ``vendor/model``. That is the exact silent-degradation class
  this registry exists to remove, so it is pinned here.
  """

  def runtime_lookup(model_id: str) -> str:
    """What every consumer computes; mirrors mvModelPolicy() in the patches."""
    return model_id.strip().lower().rsplit("/", 1)[-1]

  registration = ModelRegistration(
      alias="glm_testonly",
      name="zzz-labs/glm-9-testonly",
      provider="openrouter",
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      capabilities=ModelCapabilities(
          supports_thinking=True, thinking_efforts=("low", "high")
      ),
  )
  member = _SyntheticModel(registration)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = registration.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    models = build_model_policy()["models"]
    key = runtime_lookup("zzz-labs/glm-9-testonly")
    assert key in models, "OpenRouter model unreachable through the runtime key"
    assert models[key]["wireId"] == "zzz-labs/glm-9-testonly"
    # Every id shape a runtime may hand us resolves to the same entry.
    for shape in (
        "zzz-labs/glm-9-testonly",
        "openrouter/zzz-labs/glm-9-testonly",
        "ZZZ-Labs/GLM-9-TestOnly",
    ):
      assert models.get(runtime_lookup(shape)) is models[key], shape

  # wireId appears exactly when the bare lookup key differs from the wire id.
  policy = build_model_policy()["models"]
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.transport == "vllm":
      # Selected-only (see test_opencode_request_policy_is_generated_from_the_enum);
      # a vLLM served name may share a bare key with a provider model.
      continue
    entry = policy.get(_policy_key(info.name))
    if entry is not None:
      assert entry.get("wireId") == (
          info.name if _policy_key(info.name) != info.name else None
      )


def test_policy_key_collisions_fail_loudly():
  """Two models sharing a bare name must not silently overwrite each other."""
  a = ModelRegistration(
      alias="a_testonly",
      name="vendor-a/same-name-testonly",
      provider="openrouter",
      generation=ModelGeneration(
          thinking_level="low",
      ),
      capabilities=ModelCapabilities(
          supports_thinking=True, thinking_efforts=("low",)
      ),
  )
  b = ModelRegistration(
      alias="b_testonly",
      name="vendor-b/same-name-testonly",
      provider="openrouter",
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      capabilities=ModelCapabilities(
          supports_thinking=True, thinking_efforts=("high",)
      ),
  )
  patched = dict(ModelConfig.MODEL_CONFIGS)
  for reg in (a, b):
    patched[_SyntheticModel(reg)] = reg.to_model_info()
  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    with pytest.raises(
        ModelArtifactError, match="conflicting request-shaping policy"
    ):
      build_model_policy()
