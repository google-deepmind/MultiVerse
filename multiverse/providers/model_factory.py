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

"""Builds the provider client for a model from its registry entry."""

import logging
import os
from typing import Union

from multiverse.credentials.environment import require_vertex_disabled
from multiverse.credentials.rotation import resolve_api_keys
from multiverse.credentials.views import get_active_credential_snapshot
from multiverse.credentials.views import resolve_vllm_api_base
from multiverse.credentials.views import validate_vllm_base
from multiverse.exceptions import SetupInfrastructureError
from multiverse.model_registry.exceptions import APIKeyMissingError
from multiverse.model_registry.exceptions import ModelNotSupportedError
from multiverse.model_registry.model_config import _log_api_key_resolution
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import resolved_default_model_info
from multiverse.model_registry.model_config import resolved_without_description
from multiverse.model_registry.provider_contracts import api_provider
from multiverse.providers.anthropic_client import AnthropicClient
from multiverse.providers.gemini_client import GeminiClient
from multiverse.providers.litellm_client import LiteLLMClient
from multiverse.providers.openai_client import OpenAIClient
from multiverse.providers.openrouter_client import OpenRouterClient

logger = logging.getLogger(__name__)

_DEFAULT_ANTHROPIC_BASE_URL = "https://api.anthropic.com"
_DEFAULT_OPENAI_BASE_URL = "https://api.openai.com/v1"
_DEFAULT_LITELLM_ANTHROPIC_MAX_TOKENS = 4096
_LITELLM_ANTHROPIC_BASE_ENVS = (
    "ANTHROPIC_API_BASE",
    "ANTHROPIC_BASE_URL",
)


def _resolve_snapshot_base(
    api_base_env: object, fallback_names: tuple[str, ...]
) -> str | None:
  """Resolve one normalized base URL from the active frozen snapshot."""
  configured_name = (
      api_base_env.strip()
      if isinstance(api_base_env, str) and api_base_env.strip()
      else None
  )
  names = tuple(
      dict.fromkeys((
          *((configured_name,) if configured_name else ()),
          *fallback_names,
      ))
  )
  snapshot = get_active_credential_snapshot()
  for name in names:
    value = (
        snapshot.environment.get(name)
        if snapshot is not None
        else os.getenv(name)
    )
    if value and value.strip():
      normalized = value.strip().rstrip("/")
      if normalized:
        return normalized
  return None


def _resolve_anthropic_base(
    api_base_env: object, fallback_names: tuple[str, ...]
) -> str:
  """Resolve one normalized Anthropic base from the active frozen snapshot."""
  return (
      _resolve_snapshot_base(api_base_env, fallback_names)
      or _DEFAULT_ANTHROPIC_BASE_URL
  )


def _resolve_litellm_anthropic_base(api_base_env: object) -> str:
  """Freeze the exact route LiteLLM would otherwise resolve at request time."""
  return _resolve_anthropic_base(api_base_env, _LITELLM_ANTHROPIC_BASE_ENVS)


def _resolve_native_anthropic_base(api_base_env: object) -> str:
  """Resolve a custom native base before the Anthropic SDK standard setting."""
  return _resolve_anthropic_base(api_base_env, ("ANTHROPIC_BASE_URL",))


def _resolve_native_openai_base(api_base_env: object) -> str:
  """Freeze the configured OpenAI route, including its public default."""
  return (
      _resolve_snapshot_base(api_base_env, ("OPENAI_BASE_URL",))
      or _DEFAULT_OPENAI_BASE_URL
  )


LLMType = Union[
    OpenAIClient,
    AnthropicClient,
    GeminiClient,
    LiteLLMClient,
    OpenRouterClient,
]


class ModelFactory:
  """Factory class for creating LLM instances."""

  @staticmethod
  def get_llm(model_name: str, *, vllm_profile: str | None = None) -> LLMType:
    require_vertex_disabled(os.getenv)

    logger.debug("Creating LLM for model: %s", model_name)
    # Provider names are case-insensitive, but a provider's served model id is
    # not. Preserve everything after the first slash so
    # `vllm/Qwen/CaseSensitive-ID` reaches vLLM unchanged.
    if "/" in model_name:
      provider, served_name = model_name.split("/", 1)
      model_name = f"{provider.lower()}/{served_name}"
    else:
      model_name = model_name.lower()

    model_info = get_model_configuration(model_name, vllm_profile=vllm_profile)
    # A `provider/model` reference that nothing describes is sent with the
    # default settings, not from its empty record.
    if resolved_without_description(model_name, vllm_profile=vllm_profile):
      model_info = resolved_default_model_info(
          model_info.provider, model_info.name
      )

    if model_info.provider == "unknown":
      raise ModelNotSupportedError(
          f"Model '{model_name}' is not a known model and cannot be used by the"
          " llm_agent. Define it in models.json, use a supported native"
          " provider/model reference, or use litellm/provider/model."
      )

    # Resolve the full list of configured API keys for this model. A single
    # configured key yields a one-element list (rotation disabled); setting
    # the plural "<NAME>S" env var yields several keys and enables rotation
    # on rate-limit / invalid-key errors.
    api_keys = ModelFactory._resolve_api_keys(model_info)
    keyless_local_vllm = (
        model_info.transport == "vllm"
        and model_info.vllm_profile == "local"
        and not api_keys
    )
    if (
        model_info.transport == "vllm"
        and model_info.vllm_profile == "hosted"
        and not api_keys
    ):
      raise SetupInfrastructureError(
          error_kind="missing_credential",
          phase="vllm_hosted_client",
          detail=f"missing credential: {model_info.api_key_env}",
      )
    if keyless_local_vllm:
      # The OpenAI SDK requires a non-empty client value even when a local
      # vLLM server was intentionally started without --api-key. This value
      # is not a credential and is never written into a credential snapshot.
      api_keys = ["not-needed"]

    if (
        model_info.provider in {"google", "gemini"}
        and model_info.api_key_env == "not_needed"
    ) or not api_keys:
      raise APIKeyMissingError(model_info.provider)

    logger.info(
        f"Creating LLM instance for model: {model_info.name} (provider:"
        f" {model_info.provider})"
    )

    return ModelFactory._create_llm(
        model_info, api_keys, keyless_local_vllm=keyless_local_vllm
    )

  @staticmethod
  def _resolve_api_keys(model_info: ModelInfo) -> list:
    """Resolve the configured API key(s) for this model.

    Returns all keys configured via the model's ``api_key_env`` — one for the
    common single-key case, more when the plural ``<NAME>S`` var is set to
    enable rotation — ``["not_needed"]`` for keyless models, or ``[]`` when
    nothing is configured (the caller raises ``APIKeyMissingError``).
    """
    if model_info.api_key_env == "not_needed":
      return ["not_needed"]
    if not model_info.api_key_env:
      return []
    keys = resolve_api_keys(model_info.api_key_env)
    if (
        model_info.transport == "vllm"
        and model_info.vllm_profile == "local"
        and not keys
    ):
      logger.info(
          "No LOCAL_VLLM_API_KEY configured; using the selected keyless"
          " loopback endpoint"
      )
      return []
    _log_api_key_resolution(
        model_name=model_info.name,
        env_var=model_info.api_key_env,
        key=keys[0] if keys else None,
    )
    return keys

  @staticmethod
  def _create_llm(
      model_info: ModelInfo, api_keys: list, *, keyless_local_vllm: bool = False
  ) -> LLMType:
    generation = model_info
    common_kwargs = {
        "model_name": model_info.name,
        # The registry temperature, or None (no sampling) on every client.
        "temperature": generation.request_temperature(),
    }

    should_use_litellm = model_info.transport in {"litellm", "vllm"}

    if should_use_litellm:
      logger.info(
          f"Using LiteLLMClient for model: {model_info.name} (provider:"
          f" {model_info.provider}, transport: {model_info.transport})"
      )

      provider = str(model_info.provider).lower()
      is_vllm = model_info.transport == "vllm"
      routed_provider = api_provider(model_info)
      litellm_model_name = (
          f"openai/{model_info.name}"
          if is_vllm
          else model_info.litellm_model_name or f"{provider}/{model_info.name}"
      )

      common_kwargs["model_name"] = litellm_model_name

      litellm_kwargs = {
          **common_kwargs,
          "api_keys": api_keys,
          "supports_thinking": generation.supports_thinking,
          # The request helper must see the selected record, not only the
          # shared wire name: a custom alias may override a built-in model's
          # thinking contract, budget, or output limit.
          "model_info": model_info,
          # Capacity is keyed by MultiVerse's logical provider, not necessarily
          # LiteLLM's wire prefix (gemini -> google; vLLM -> openai adapter).
          "logical_provider": provider,
          # OpenAI models use the Responses API in every harness.
          "responses_api": routed_provider == "openai" and not is_vllm,
      }
      if keyless_local_vllm:
        # The SDK placeholder is not a credential. The relay fingerprints an
        # empty real-key pool, and both clients must share that capacity pool.
        litellm_kwargs["credential_pool_id"] = ""
      api_base_env = getattr(model_info, "api_base_env", None)
      if is_vllm:
        profile = model_info.vllm_profile
        phase = f"vllm_{profile}_client"
        if not isinstance(api_base_env, str) or not api_base_env.strip():
          raise SetupInfrastructureError(
              error_kind="missing_endpoint_configuration",
              phase=phase,
              detail=(
                  f"{model_info.name} has no scoped endpoint environment"
                  " setting"
              ),
          )
        api_base_env = api_base_env.strip()
        api_base = resolve_vllm_api_base(
            profile, api_base_env, os.getenv(api_base_env)
        )
        if not api_base:
          raise SetupInfrastructureError(
              error_kind="missing_endpoint",
              phase=phase,
              detail=f"missing runtime setting: {api_base_env}",
          )
        try:
          validate_vllm_base(api_base, profile)
        except ValueError as error:
          raise SetupInfrastructureError(
              error_kind="invalid_endpoint",
              phase=phase,
              detail=str(error),
          ) from None
        # The relay normalizes this URL too; keep one capacity identity even
        # when the configured /v1 endpoint has a trailing slash.
        litellm_kwargs["api_base"] = api_base.rstrip("/")
      elif routed_provider == "openai":
        litellm_kwargs["api_base"] = _resolve_native_openai_base(api_base_env)
      elif routed_provider == "anthropic":
        # LiteLLM otherwise reads ANTHROPIC_API_BASE ahead of
        # ANTHROPIC_BASE_URL for every request. Resolve that precedence once
        # and pass the result explicitly so later environment or module-global
        # changes cannot move this client to an unfingerprinted endpoint.
        litellm_kwargs["api_base"] = _resolve_litellm_anthropic_base(
            api_base_env
        )
      elif isinstance(api_base_env, str) and api_base_env:
        api_base = os.getenv(api_base_env)
        if api_base:
          litellm_kwargs["api_base"] = api_base
      if is_vllm:
        litellm_kwargs["allowed_openai_params"] = ["reasoning_effort"]
        # Qwen/vLLM separates reasoning from visible content.  Feed captured
        # assistant reasoning back on later tool turns; otherwise the first
        # tool result silently loses the model's plan.  Keep this explicit to
        # the reviewed vLLM routes rather than changing every LiteLLM provider.
        litellm_kwargs["replay_reasoning"] = generation.supports_thinking
      if generation.request_output_cap() is not None:
        litellm_kwargs["max_tokens"] = generation.request_output_cap()
      elif routed_provider == "anthropic":
        # LiteLLM otherwise falls back to an import-time environment constant.
        # Pin a fixed default for arbitrary litellm/anthropic refs.
        litellm_kwargs["max_tokens"] = _DEFAULT_LITELLM_ANTHROPIC_MAX_TOKENS

      return LiteLLMClient(**litellm_kwargs)

    # Native aliases and provider-qualified references use dedicated clients.
    match model_info.provider:
      case "google":
        logger.info(
            "Using native GeminiClient (enum-defined) for model:"
            f" {model_info.name}"
        )
        gemini_kwargs = {}
        if generation.max_tokens is not None:
          gemini_kwargs["max_tokens"] = generation.max_tokens
        return GeminiClient(
            **common_kwargs,
            **gemini_kwargs,
            api_keys=api_keys,
            supports_thinking=generation.supports_thinking,
            thinking_level=generation.thinking_level,
        )
      case "openai":
        strict_enabled = (
            os.getenv("OPENAI_STRICT_SCHEMA", "false").lower() == "true"
        )
        logger.info(
            "Using native OpenAIClient (enum-defined) for model:"
            f" {model_info.name} (strict_enabled={strict_enabled})"
        )
        openai_kwargs = {}
        if generation.max_tokens is not None:
          openai_kwargs["max_tokens"] = generation.max_tokens
        return OpenAIClient(
            **common_kwargs,
            **openai_kwargs,
            api_keys=api_keys,
            base_url=_resolve_native_openai_base(
                getattr(model_info, "api_base_env", None)
            ),
            supports_thinking=generation.supports_thinking,
            strict_enabled=strict_enabled,
            thinking_level=generation.thinking_level,
            responses_reasoning_replay=generation.responses_reasoning_replay,
            supports_sampling=generation.supports_sampling,
        )
      case "anthropic":
        logger.info(
            "Using native AnthropicClient (enum-defined) for model:"
            f" {model_info.name}"
        )
        anthropic_kwargs = {
            **common_kwargs,
            "api_keys": api_keys,
            "base_url": _resolve_native_anthropic_base(
                getattr(model_info, "api_base_env", None)
            ),
            "supports_thinking": generation.supports_thinking,
            "thinking_level": generation.thinking_level,
            "thinking_contract": generation.thinking_contract,
            "thinking_budget_tokens": generation.thinking_budget_tokens,
            "thinking_effort_with_manual_budget": (
                generation.thinking_effort_with_manual_budget
            ),
            "max_tokens": generation.max_tokens,
        }
        if generation.betas:
          anthropic_kwargs["betas"] = list(generation.betas)
        return AnthropicClient(**anthropic_kwargs)
      case "openrouter":
        logger.info(f"Using OpenRouterClient for model: {model_info.name}")
        return OpenRouterClient(
            **common_kwargs,
            api_keys=api_keys,
            supports_thinking=generation.supports_thinking,
            thinking_level=generation.thinking_level,
            model_info=model_info,
        )
      case _:
        raise ModelNotSupportedError(
            "Unknown provider or unsupported enum-defined model:"
            f" {model_info.provider}"
        )
