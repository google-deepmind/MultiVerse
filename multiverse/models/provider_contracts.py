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

"""Provider mechanics shared by registration, adapters, and offline checks.

No registered-model lists belong here. The pinned gateway template IDs are
provider mechanics. Declarations can describe models newer than the SDK
catalogs; records without declared limits keep the catalog defaults.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:
  from multiverse.models.model_config import ModelInfo
  from multiverse.models.shared_settings import ModelAdvanced
  from multiverse.models.shared_settings import ModelCapabilities
  from multiverse.models.shared_settings import ModelGeneration
  from multiverse.models.shared_settings import ModelPricing

GATEWAY_TEMPLATES = {
    "anthropic": "claude-sonnet-4-5",
    "google": "flash",
    "openai": "gpt-5.2",
}
PROVIDER_APIS = {
    "anthropic": "anthropic-messages",
    "google": "google-generative-ai",
    "openai": "openai-responses",
    "openrouter": "openai-completions",
}

# SDK and credential mechanics, independent of the set of registered models.
OPENCODE_PROVIDERS = {
    "anthropic": {
        "name": "Anthropic",
        "npm": "@ai-sdk/anthropic",
        "env": ["ANTHROPIC_API_KEY"],
    },
    "google": {
        "name": "Google",
        "npm": "@ai-sdk/google",
        "env": ["GOOGLE_GENERATIVE_AI_API_KEY", "GEMINI_API_KEY"],
    },
    "openai": {
        "name": "OpenAI",
        "npm": "@ai-sdk/openai",
        "env": ["OPENAI_API_KEY"],
    },
    "openrouter": {
        "name": "OpenRouter",
        "npm": "@openrouter/ai-sdk-provider",
        "env": ["OPENROUTER_API_KEY"],
        "api": "https://openrouter.ai/api/v1",
    },
}


def api_provider(info: ModelInfo) -> str:
  """Provider selected by the wire route, distinct from accounting identity."""
  provider = info.provider.lower()
  if getattr(info, "transport", "native") == "litellm":
    wire = info.litellm_model_name or f"{provider}/{info.name}"
    provider = wire.split("/", 1)[0].lower()
  return "google" if provider == "gemini" else provider


def derive_advanced(
    provider: str,
    name: str,
    capabilities: ModelCapabilities,
    generation: ModelGeneration,
    pricing: ModelPricing | None,
    advanced: ModelAdvanced,
) -> ModelAdvanced:
  """Fill routine integration declarations without changing shared facts.

  Derivation requires declared limits, so merely registering a known alias
  does not replace a pinned catalog entry with invented limits. A catalog
  compatibility exception explicitly opts out of gateway synthesis.
  """
  if generation.responses_reasoning_replay and (
      provider != "openai" or not capabilities.supports_thinking
  ):
    raise ValueError(
        "generation.responses_reasoning_replay: requires OpenAI reasoning"
    )
  gateway = deepcopy(advanced.openclaw or {})
  context = capabilities.context_window
  output = capabilities.max_output_tokens
  if (
      provider == "anthropic"
      and context is not None
      and output is not None
      and capabilities.supports_thinking
      and capabilities.thinking_contract is None
  ):
    raise ValueError(
        "capabilities.thinking_contract: choose manual_budget or adaptive"
        " for a new Anthropic reasoning model"
    )
  automatic_gateway = (
      context is not None
      and output is not None
      and provider in GATEWAY_TEMPLATES
      and not gateway.get("use_catalog_defaults", False)
  )
  if automatic_gateway and "gateway_template" not in gateway:
    gateway["gateway_template"] = GATEWAY_TEMPLATES[provider]
    gateway["use_capability_context"] = True
    gateway["use_capability_output"] = True
    if provider == "openai":
      gateway.setdefault("api", "openai-responses")
      gateway.setdefault("include_reasoning", True)
      gateway["include_context_tokens"] = True
      if capabilities.input_modalities is not None:
        gateway["include_input_modalities"] = True
      if pricing is not None and all(
          getattr(pricing, field) is not None
          for field in ("input", "output", "cache_read", "cache_write")
      ):
        gateway["include_pricing"] = True
    elif capabilities.input_modalities is not None:
      projected = [
          mode
          for mode in capabilities.input_modalities
          if mode in {"text", "image"}
      ]
      # These templates already advertise text/image. Explicitly narrow any
      # different declaration instead of claiming unsupported capabilities.
      if projected != ["text", "image"]:
        gateway["include_input_modalities"] = True
    if not capabilities.supports_thinking:
      gateway["include_reasoning"] = True

  opencode = deepcopy(advanced.opencode or {})
  if (opencode.get("options") or {}).get(
      "forceReasoning"
  ) and not capabilities.supports_thinking:
    raise ValueError(
        "advanced.opencode.options.forceReasoning: conflicts with"
        " capabilities.supports_thinking false"
    )
  # The pinned @ai-sdk/openai decides "is a reasoning model" from the model
  # name (o1/o3/o4-mini/gpt-5 prefixes). For any other name it silently drops
  # reasoningEffort, the encrypted-reasoning include, and the developer role.
  # Drive this from the registry instead: every OpenAI thinking model gets the
  # same OpenCode reasoning defaults. Replay models additionally forbid
  # overriding them.
  if provider == "openai" and capabilities.supports_thinking:
    defaults = {
        "forceReasoning": True,
        "reasoningSummary": "auto",
        "store": False,
        "include": ["reasoning.encrypted_content"],
    }
    authored = opencode.get("options", {})
    if generation.responses_reasoning_replay:
      if authored.get("store", False) is not False or (
          "forceReasoning" in authored
          and authored["forceReasoning"] is not True
      ):
        raise ValueError(
            "advanced.opencode.options: conflicts with"
            " generation.responses_reasoning_replay"
        )
      if "include" in authored and (
          not isinstance(authored["include"], list)
          or "reasoning.encrypted_content" not in authored["include"]
      ):
        raise ValueError(
            "advanced.opencode.options.include: replay requires"
            " reasoning.encrypted_content"
        )
    defaults.update(authored)
    opencode["options"] = defaults

  hermes = deepcopy(advanced.hermes or {})
  if (
      provider == "anthropic"
      and capabilities.supports_thinking
      and capabilities.thinking_contract == "adaptive"
      and context is not None
      and output is not None
  ):
    hermes.setdefault("adaptive_guard_prefix", name)

  litellm = deepcopy(advanced.litellm or {})
  if provider == "openrouter" and capabilities.supports_thinking:
    litellm.setdefault("register_reasoning", True)
  return replace(
      advanced,
      openclaw=gateway or None,
      opencode=opencode or None,
      hermes=hermes or None,
      litellm=litellm or None,
  )


def api_contract(info: ModelInfo) -> str:
  """Describe the selected transport without consulting a live catalog."""
  if info.transport == "vllm":
    return "openai-completions"
  if info.provider == "openai":
    # Every harness sends OpenAI models through the Responses API (ADK via
    # LiteLLM's completion-to-Responses bridge).
    return "openai-responses"
  return PROVIDER_APIS.get(info.provider, "unsupported")


def litellm_capability_metadata(info: ModelInfo) -> dict:
  """Authoritative LiteLLM model-map fields for a declared model.

  LiteLLM and the OpenHands SDK read capabilities from LiteLLM's model map and
  fall back to model-name lists when an entry is missing or sparse. Every
  field the adapters rely on is therefore projected from the registry here,
  and the registration overrides whatever entry LiteLLM already holds. Prices
  stay out: cost accounting uses the registry, not LiteLLM.

  A ``None`` value means "the registry declares no such limit" and withdraws
  the field from an existing entry (register_model ignores ``None``).
  OpenRouter requests carry no output cap (``request_output_cap``), so a
  cataloged OpenRouter limit must not reintroduce one through SDK defaults.
  """
  if (
      getattr(info, "provider_contract_version", 1) != 2
      or info.capabilities.context_window is None
      or info.capabilities.max_output_tokens is None
      or info.provider not in PROVIDER_APIS
  ):
    return {}
  metadata = {
      "litellm_provider": (
          "gemini" if info.provider == "google" else info.provider
      ),
      "mode": "responses" if info.provider == "openai" else "chat",
      "max_input_tokens": info.effective_max_input_tokens(),
      # LiteLLM's ``max_tokens`` is an output limit for some entries and a
      # context window for others; the SDK falls back to it when
      # ``max_output_tokens`` is absent, so it always mirrors the declaration.
      "max_output_tokens": info.request_output_cap(),
      "max_tokens": info.request_output_cap(),
      "supports_reasoning": info.supports_thinking,
      # LiteLLM's Anthropic transform otherwise decides from the model name
      # whether temperature/top_p/top_k are accepted.
      "supports_sampling_params": info.supports_sampling,
      "supports_function_calling": True,
      "supports_system_messages": True,
  }
  if info.capabilities.input_modalities is not None:
    metadata["supports_vision"] = "image" in info.capabilities.input_modalities
  if info.supports_thinking and info.thinking_efforts is not None:
    # LiteLLM rejects these effort levels unless the map advertises them.
    for level in ("xhigh", "max"):
      metadata[f"supports_{level}_reasoning_effort"] = (
          level in info.thinking_efforts
      )
  if info.provider == "anthropic":
    # Explicit cache_control breakpoints; the SDK otherwise consults its own
    # model-name list and leaves caching off for unlisted Claude IDs.
    metadata["supports_prompt_caching"] = True
    if info.thinking_contract == "adaptive":
      # Pinned LiteLLM downgrades explicit adaptive thinking to a manual
      # budget for unfamiliar IDs unless its map declares this contract.
      metadata["supports_adaptive_thinking"] = True
  return metadata


def explicitly_non_reasoning(info: ModelInfo | None) -> bool:
  """A resolved model that does not declare thinking gets no thinking request.

  Every record (configs/*.json of any contract version, models.json,
  provider-qualified references) states ``supports_thinking``; without it no
  harness adds reasoning configuration, exactly as the native clients send.
  Only unresolved pass-through names (provider ``unknown``) carry no facts.
  """
  return bool(
      info is not None
      and not info.supports_thinking
      and getattr(info, "provider", None) != "unknown"
  )


def matches_provider(
    info: ModelInfo | None, provider: str, name_match: bool
) -> bool:
  """Return whether a model belongs to ``provider``.

  A vLLM or contract-2 record matches on its declared provider. Every other
  record, and a missing record, uses the caller's name-based ``name_match``.
  """
  if info is not None and (
      info.transport == "vllm"
      or getattr(info, "provider_contract_version", 1) == 2
  ):
    return info.provider == provider
  return name_match
