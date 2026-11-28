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

"""
Model configuration and constants.
"""

import copy
import dataclasses
from dataclasses import dataclass
from dataclasses import replace
from enum import Enum
import functools
import json
import math
import os
from pathlib import Path
import re
from typing import Callable
from typing import get_args
from typing import List
from typing import Optional

from multiverse_cli.route_policy import is_vertex_provider

from multiverse.config import PROJECT_ROOT
from multiverse.credentials.environment import EnvConfig
from multiverse.credentials.environment import require_vertex_disabled
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.rotation import resolve_api_keys
from multiverse.model_registry.model_documents import merge_variant_settings as _merge_variant_settings
from multiverse.model_registry.model_documents import model_document_paths
from multiverse.model_registry.model_documents import read_model_document
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.model_registry.shared_settings import ModelMetadata
from multiverse.model_registry.shared_settings import ModelPricing
from multiverse.model_registry.shared_settings import parse_section
from multiverse.model_registry.shared_settings import project_runtime_fields
from multiverse.model_registry.shared_settings import replays_reasoning
from multiverse.model_registry.shared_settings import require_full_declaration
from multiverse.model_registry.shared_settings import with_default_declaration
from multiverse.vllm_deployment.config import validate_model_deployment
from multiverse.vllm_deployment.config import validate_vllm_client_settings

MODELS_JSON_PATH = PROJECT_ROOT / "models.json"
MODEL_CATALOG_SNAPSHOT_ENV = "MULTIVERSE_MODEL_CATALOG_SNAPSHOT"


def _validate_model_catalog(catalog, source="models.json") -> dict:
  if not isinstance(catalog, dict) or any(
      not isinstance(key, str) or not isinstance(value, dict)
      for key, value in catalog.items()
  ):
    raise ValueError(f"{source} must map model references to objects")
  return catalog


def capture_model_catalog_snapshot() -> str:
  """Freeze the custom catalog for one runner invocation and its evaluators.

  The environment value is a non-secret configuration snapshot, passed to
  evaluator containers by name rather than placed on a Docker command line.
  A changed models.json therefore affects the next run, not later tasks in
  this run. Built-in registrations continue to take precedence.
  """
  if MODELS_JSON_PATH.exists():
    with open(MODELS_JSON_PATH, encoding="utf-8") as catalog_file:
      catalog = json.load(catalog_file)
  else:
    catalog = {}
  _validate_model_catalog(catalog)
  snapshot = json.dumps(catalog, sort_keys=True, separators=(",", ":"))
  os.environ[MODEL_CATALOG_SNAPSHOT_ENV] = snapshot
  get_model_configuration.cache_clear()
  return snapshot


# Flat models.json request and thinking fields (the runtime names). Anything
# else is rejected.
_CUSTOM_MODEL_FIELDS = frozenset({
    *(field.name for field in dataclasses.fields(ModelGeneration)),
    "supports_thinking",
    "thinking_efforts",
    "thinking_contract",
    "thinking_effort_with_manual_budget",
})


def _validate_custom_model(data: dict, settings: dict) -> "ModelInfo":
  """Validate a flat models.json record without changing its policy."""
  from pydantic import TypeAdapter
  from pydantic import ValidationError

  from multiverse.model_registry.shared_settings import validate_sections

  allowed = _CUSTOM_MODEL_FIELDS | {
      "api_base_env",
      "api_key_env",
      "catalog_cost",
      "context_window",
      "harness_options",
      "litellm_model_name",
      "litellm_model_registration",
      "litellm_reasoning_registration",
      "max_input_tokens",
      "max_tokens",
      "name",
      "opencode_catalog",
      "opencode_options",
      "provider",
      "supports_sampling",
      "transport",
      "whole_toolset_discovery",
  }
  unknown = set(data) - allowed
  if unknown:
    key = sorted(unknown)[0]
    raise ValueError(f"unsupported field {key!r}")
  for name in (
      "name",
      "provider",
      "api_key_env",
      "api_base_env",
      "transport",
      "litellm_model_name",
  ):
    value = data.get(name)
    if value is not None and (not isinstance(value, str) or not value.strip()):
      raise ValueError(f"{name}: expected a non-empty string")
  # Strict JSON validation accepts JSON arrays for tuple fields, but does not
  # coerce strings into numbers or booleans. Validate the resolved route too.
  try:
    info = TypeAdapter(ModelInfo).validate_json(
        json.dumps(settings), strict=True
    )
  except ValidationError as error:
    raise ValueError(
        "; ".join(
            f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
            for item in error.errors(include_input=False, include_url=False)
        )
    ) from error
  generation = ModelGeneration(**{
      field.name: getattr(info, field.name)
      for field in dataclasses.fields(ModelGeneration)
  })
  validate_sections(
      ModelCapabilities(
          context_window=info.context_window,
          max_input_tokens=info.max_input_tokens,
          max_output_tokens=info.max_tokens,
          supports_sampling=info.supports_sampling,
          supports_thinking=info.supports_thinking,
          thinking_efforts=info.thinking_efforts,
          thinking_contract=info.thinking_contract,
          thinking_effort_with_manual_budget=(
              info.thinking_effort_with_manual_budget
          ),
      ),
      generation,
      None,
      ModelMetadata(),
      ModelAdvanced(),
  )
  _validate_sampling_policy(
      info.name, info.supports_sampling, info.default_temperature
  )
  return info


PROVIDER_API_KEY_ENVS = {
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}

# The Claude 4.5 generation has no adaptive thinking: its API rejects
# `thinking.type=adaptive` ('"thinking.type.enabled" is not supported for
# this model...') and requires a manual token budget. Adaptive thinking
# starts with the 4.6 generation. These families are listed explicitly: a
# loose "4-5" substring would silently opt an unrelated future model into the
# manual-budget wire contract.
#
# Registered models do not consult this tuple: each one declares
# `capabilities.thinking_contract` in its JSON file, and adapters read the
# resolved record. The tuple is the fallback for Claude ids that have no
# registration: `anthropic/<any-name>` references and models.json records both
# resolve to a ModelInfo with `thinking_contract=None`, and those need a
# request format chosen for them.
CLAUDE_MANUAL_THINKING_PREFIXES = (
    "claude-sonnet-4-5",
    "claude-haiku-4-5",
    "claude-opus-4-5",
)

# Claude families that ONLY support adaptive thinking but have NO Model enum
# member yet. The Anthropic API 400s on manual extended thinking for these
# ('"thinking.type.enabled" is not supported for this model. Use
# "thinking.type.adaptive"...'), and the in-container Hermes guard matches by
# name prefix, so a forward-compat id the pinned image has not seen must still
# be covered. A *registered* adaptive-only model does NOT belong here — it
# declares or derives its guard prefix, and build_hermes_policy combines those
# registered prefixes with this anticipatory tuple.
# Keeping only unregistered families here is what makes adding an adaptive-only
# Claude model exactly one edit: the registration, never this literal.
_HERMES_ANTICIPATED_ADAPTIVE_ONLY_PREFIXES = (
    "claude-opus-4-7",
    "claude-opus-4-8",
)

VLLM_PROFILE_ENV = "MULTIVERSE_VLLM_PROFILE"
VLLM_PROFILES = frozenset({"local", "hosted"})
# The profile of a vLLM model when none is given: the user's own endpoint.
# The attested hosted profile is used only when it is asked for.
DEFAULT_VLLM_PROFILE = "local"
_UNSUPPORTED_VLLM_PROVIDERS = frozenset({"local_vllm", "hosted_vllm"})
_NATIVE_PROVIDER_PREFIXES = {
    "anthropic": "anthropic",
    "gemini": "google",
    "google": "google",
    "openai": "openai",
    "openrouter": "openrouter",
}

_LOGGED_API_KEY_RESOLUTIONS: set = set()

# Reasoning-effort vocabulary, weakest first. A model whose provider dropped a
# rung declares its narrower ladder as `thinking_efforts`.
THINKING_EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")
# Ladder of a reasoning model that declares no `thinking_efforts`: the efforts
# every provider family accepts on every model. Anything else (Gemini Flash
# minimal, GPT-5 minimal, Claude 4.6+ max, Claude 4.7+/GPT xhigh) is accepted
# only when the model declares it; Anthropic has no minimal effort at all.
_DEFAULT_THINKING_EFFORTS = ("low", "medium", "high")
# Effort of a `provider/model` reference that no configuration describes.
DEFAULT_REFERENCE_THINKING_LEVEL = "high"
# What the check request found for the models of a run that have no
# configuration, as JSON by `resolved_settings_key`. The launcher sets it for
# the runner, and evaluator containers receive it by name.
RESOLVED_DEFAULT_SETTINGS_ENV = "MULTIVERSE_RESOLVED_DEFAULT_SETTINGS"


def selected_thinking_effort(thinking_level: Optional[str]) -> str:
  """The declared effort, normalized. There is no default level.

  Every thinking registration that sends an effort declares
  ``thinking_level`` (validated at load), so a missing one here is an error.
  """
  if not isinstance(thinking_level, str) or not thinking_level.strip():
    raise ValueError(
        "no thinking_level is declared for this thinking model; declare"
        " generation.thinking_level (there is no default effort)"
    )
  return thinking_level.strip().lower()


def thinking_level_required(
    supports_thinking: bool,
    thinking_contract: Optional[str],
    effort_with_budget: bool,
) -> bool:
  """Whether a model must declare thinking_level: it thinks and sends effort.

  Anthropic manual-budget models think by thinking_budget_tokens and send no
  effort, unless they accept one alongside the budget (Opus 4.5).
  """
  return supports_thinking and (
      thinking_contract != "manual_budget" or effort_with_budget
  )


def allowed_thinking_efforts(
    provider: str, thinking_efforts: Optional[tuple]
) -> tuple:
  """The declared ladder, else the default ladder every provider accepts.

  ``provider`` is kept in the signature for callers; the undeclared default
  is the same for every provider.
  """
  del provider
  if thinking_efforts is not None:
    return tuple(thinking_efforts)
  return _DEFAULT_THINKING_EFFORTS


def require_supported_thinking_effort(
    alias: str,
    provider: str,
    thinking_efforts: Optional[tuple],
    effort: object,
    *,
    source: str = "selected effort",
) -> str:
  """The one effort gate every harness and client shares; fails closed.

  Returns the normalized effort, or raises ValueError for an unknown name or
  an effort outside the model's ladder. Nothing is remapped or clamped.
  """
  if not isinstance(effort, str) or not effort.strip():
    raise ValueError(f"{alias!r}: {source} must be a non-empty effort name")
  selected = effort.strip().lower()
  if selected not in THINKING_EFFORT_LEVELS:
    raise ValueError(
        f"{alias!r}: {source} {effort!r} is not an effort level; supported"
        f" levels are {list(THINKING_EFFORT_LEVELS)}"
    )
  ladder = allowed_thinking_efforts(provider, thinking_efforts)
  if selected not in ladder:
    origin = (
        "thinking_efforts ladder"
        if thinking_efforts is not None
        else "default effort ladder (declare thinking_efforts to widen it)"
    )
    raise ValueError(
        f"{alias!r}: {source} {selected!r} is outside the {origin}"
        f" {list(ladder)}; select a supported effort"
    )
  return selected


def validate_model_thinking_effort(
    model_info: "ModelInfo", effort: object, *, source: str = "selected effort"
) -> str:
  """`require_supported_thinking_effort` for a resolved ModelInfo."""
  if not model_info.supports_thinking:
    raise ValueError(
        f"{model_info.name!r}: {source} {effort!r} requires a model with"
        " supports_thinking"
    )
  return require_supported_thinking_effort(
      model_info.name,
      model_info.provider,
      model_info.thinking_efforts,
      effort,
      source=source,
  )


def reject_effort_without_effort_contract(
    alias: str,
    thinking_contract: Optional[str],
    effort_with_budget: bool,
    effort: object,
) -> None:
  """A manual-budget Claude takes a token budget, not an effort level.

  Only Opus 4.5-style contracts (thinking_effort_with_manual_budget) send an
  effort. Selecting one for any other manual-budget model would be silently
  ignored by every harness, so it is refused.
  """
  if (
      thinking_contract == "manual_budget"
      and not effort_with_budget
      and effort is not None
  ):
    raise ValueError(
        f"{alias!r}: effort {effort!r} has no effect on a manual_budget model"
        " without thinking_effort_with_manual_budget; it uses"
        " thinking_budget_tokens instead"
    )


def _validate_sampling_policy(
    alias: str, supports_sampling: bool, default_temperature: Optional[float]
) -> None:
  """A sampling model sends its declared temperature on every path."""
  if supports_sampling and default_temperature is None:
    raise ValueError(
        f"{alias!r}: a sampling model sends default_temperature on every"
        " path; declare a number (the default is 1.0) or set"
        " capabilities.supports_sampling: false"
    )


def _validate_thinking_policy(
    alias: str,
    provider: str,
    supports_thinking: bool,
    thinking_level: Optional[str],
    thinking_efforts: Optional[tuple],
    thinking_contract: Optional[str] = None,
    effort_with_budget: bool = False,
) -> Optional[str]:
  """Validate and normalize the declared effort against its ladder."""
  if thinking_level is None and thinking_level_required(
      supports_thinking, thinking_contract, effort_with_budget
  ):
    raise ValueError(
        f"{alias!r}: a thinking model must declare generation.thinking_level"
        " (how much it thinks); there is no default effort"
    )
  canonical_level = None
  if thinking_level is not None:
    if not supports_thinking:
      raise ValueError(
          f"{alias!r}: thinking_level requires supports_thinking=True"
      )
    if not isinstance(thinking_level, str) or not thinking_level.strip():
      raise ValueError(
          f"{alias!r}: thinking_level must be a non-empty effort name"
      )
    selected = selected_thinking_effort(thinking_level)
    canonical_level = selected.upper()

  if thinking_efforts is not None:
    if not supports_thinking:
      raise ValueError(
          f"{alias!r}: thinking_efforts declares the effort ladder of a"
          " reasoning model; set supports_thinking or drop it"
      )
    if not isinstance(thinking_efforts, (tuple, list)) or not thinking_efforts:
      raise ValueError(
          f"{alias!r}: thinking_efforts must not be empty -- omit it to"
          " inherit the provider family's default ladder"
      )
    unknown = [
        effort
        for effort in thinking_efforts
        if not isinstance(effort, str) or effort not in THINKING_EFFORT_LEVELS
    ]
    if unknown:
      raise ValueError(
          f"{alias!r}: unknown thinking_efforts {unknown};"
          f" supported levels are {list(THINKING_EFFORT_LEVELS)}"
      )
    if len(set(thinking_efforts)) != len(thinking_efforts):
      raise ValueError(
          f"{alias!r}: thinking_efforts must not contain duplicate levels"
      )
    if list(thinking_efforts) != sorted(
        thinking_efforts, key=THINKING_EFFORT_LEVELS.index
    ):
      raise ValueError(
          f"{alias!r}: thinking_efforts must be ordered weakest-first"
          " -- harness catalogs present it as an ordered ladder"
      )

  if supports_thinking and canonical_level is not None:
    require_supported_thinking_effort(
        alias,
        provider,
        thinking_efforts,
        canonical_level,
        source="selected thinking_level",
    )
  return canonical_level


# Forward-compat templates the pinned OpenClaw gateway can clone a model
# contract from, by provider. Gateway-local vocabulary; see
# ModelRegistration.advanced.openclaw.gateway_template.
OPENCLAW_GATEWAY_TEMPLATES = {
    "google": ("flash", "pro", "flash-lite"),
    "anthropic": ("claude-sonnet-4-5", "claude-opus-4-5"),
    "openai": ("gpt-5.2", "gpt-5.2-pro", "gpt-5-mini", "gpt-5-nano"),
}
_OPENCLAW_GATEWAY_APIS = {
    "google": frozenset({"google-generative-ai"}),
    "anthropic": frozenset({"anthropic-messages"}),
    "openai": frozenset({"openai-responses"}),
}


def _validate_openclaw_gateway_contract(
    alias: str, provider: str, contract: dict
) -> None:
  """Checks the section validators cannot make on a projected contract.

  The contract is built only from validated sections (see
  `shared_settings.project_runtime_fields`), so its keys, limits, reasoning
  flag and prices are already well formed.
  """
  if "api" in contract:
    allowed_apis = _OPENCLAW_GATEWAY_APIS.get(provider, frozenset())
    if contract["api"] not in allowed_apis:
      raise ValueError(
          f"{alias!r}: openclaw_gateway_contract api {contract['api']!r} is"
          f" not supported by provider {provider!r}; supported APIs are"
          f" {sorted(allowed_apis)}"
      )
  if "baseUrl" in contract and not contract["baseUrl"].strip():
    raise ValueError(
        f"{alias!r}: openclaw_gateway_contract baseUrl must be a non-empty"
        " string"
    )
  inputs = contract.get("input")
  if inputs is not None and (not inputs or len(set(inputs)) != len(inputs)):
    raise ValueError(
        f"{alias!r}: openclaw_gateway_contract input must be a non-empty list"
        " without duplicate modalities"
    )


class VertexModelUnsupportedError(VertexRoutingUnsupportedError):
  """A model reference or resolved configuration selects Vertex AI.

  Vertex AI routing is not supported.
  """


def reject_vertex_model_reference(model_name: str) -> None:
  """Fail closed when a public model reference selects Vertex AI.

  Detection is confined to provider and resource-path positions. Ordinary
  served model identifiers may therefore contain words such as ``vertex``
  without being mistaken for a Vertex route.
  """
  if not isinstance(model_name, str):
    return
  parts = [part.strip().lower() for part in model_name.split("/")]
  if not parts:
    return

  first = parts[0]
  # A bare string is a served-model name or models.json alias, not a provider
  # component. Its resolved record is checked below by
  # `_reject_vertex_model_configuration`; only slash-delimited provider or
  # resource positions are classified here.
  is_vertex_route = len(parts) > 1 and (
      first == "projects" or is_vertex_provider(first)
  )
  if len(parts) == 1:
    is_vertex_route = is_vertex_provider(first)
  if first == "litellm" and len(parts) > 1:
    inner_provider = parts[1]
    is_vertex_route = is_vertex_route or (
        inner_provider == "projects"
        or is_vertex_provider(inner_provider)
        or (
            inner_provider in {"google", "gemini"}
            and len(parts) > 2
            and parts[2] == "projects"
        )
    )
  elif first in {"google", "gemini"} and len(parts) > 1:
    is_vertex_route = is_vertex_route or parts[1] == "projects"

  if is_vertex_route:
    raise VertexModelUnsupportedError(
        f"{model_name!r}: Vertex AI routing is unsupported; use a public Gemini"
        " model reference with GEMINI_API_KEY"
    )


def _has_served_model(value: str) -> bool:
  """Return whether a slash-delimited tail contains a real model identifier."""
  return bool(value.replace("/", "").strip())


def _log_api_key_resolution(
    model_name: str, env_var: str, key: Optional[str]
) -> None:
  """Print whether the selected model credential is configured.

  Deduplicates by (model_name, env_var) so repeated lookups stay quiet.
  Never derive log output from secret material: even a key's length or suffix
  becomes retained correlation data in runner and per-sample logs.
  """
  cache_key = (model_name, env_var)
  if cache_key in _LOGGED_API_KEY_RESOLUTIONS:
    return
  _LOGGED_API_KEY_RESOLUTIONS.add(cache_key)

  if not env_var or env_var == "not_needed":
    print(f"[api_key] {model_name}: no API key required (env_var={env_var!r})")
    return
  if not key:
    print(f"[api_key] {model_name}: env_var={env_var} → MISSING (env not set)")
    return
  print(f"[api_key] {model_name}: env_var={env_var} → configured")


@dataclass(frozen=True)
class ModelRegistration:
  """The single authoritative declaration for one built-in model.

  Each ``configs/<model-name>.json`` file supplies shared model settings and
  optional per-alias variants. The loader expands these into registrations
  and ``Model`` members. ``ModelConfig.MODEL_CONFIGS`` is built from those
  registrations, and adapters read the resolved ``ModelInfo``.

  ``alias`` is the explicit public CLI selector.

  ``api_key_env`` defaults to the provider's standard credential variable, so
  an ordinary registration only names the provider. Every other setting is
  authored once, in the sections; the flat values adapters read are projected
  from them.
  """

  alias: str
  name: str
  provider: str
  api_key_env: Optional[str] = None
  api_base_env: Optional[str] = None
  whole_toolset_discovery: bool = False
  # OpenRouter provider-routing pins, declared per model so a new OpenRouter
  # model carries its own measurement policy instead of a hand-edited dict in
  # model_utils. `quantization` is a HARD precision filter; `provider` pins the
  # serving host order. model_utils builds its routing tables from these.
  openrouter_quantization_pin: Optional[tuple] = None
  openrouter_provider_pin: Optional[tuple] = None
  capabilities: Optional[ModelCapabilities] = None
  generation: Optional[ModelGeneration] = None
  pricing: Optional[ModelPricing] = None
  metadata: Optional[ModelMetadata] = None
  advanced: Optional[ModelAdvanced] = None
  deployment: Optional[dict] = None
  # Flat runtime settings projected once from the sections.
  _settings: "ModelInfo" = dataclasses.field(
      init=False, repr=False, compare=False
  )

  def __post_init__(self) -> None:
    capabilities = (
        self.capabilities
        if self.capabilities is not None
        else ModelCapabilities()
    )
    metadata = self.metadata if self.metadata is not None else ModelMetadata()
    advanced = self.advanced if self.advanced is not None else ModelAdvanced()
    values = project_runtime_fields(
        capabilities,
        # Catalog metadata alone does not opt an alias into new request
        # defaults; an explicit generation section selects the shared
        # request contract (see `provider_contract_version`).
        self.generation if self.generation is not None else ModelGeneration(),
        self.pricing,
        metadata,
        advanced,
        provider=self.provider,
        name=self.name,
    )
    if values["betas"] is not None:
      values["betas"] = list(values["betas"])
    object.__setattr__(self, "capabilities", capabilities)
    object.__setattr__(self, "metadata", metadata)
    object.__setattr__(self, "advanced", advanced)
    if not self.alias or not self.alias.strip():
      raise ValueError("ModelRegistration requires a non-empty alias")
    if not self.name or not self.name.strip():
      raise ValueError(f"{self.alias!r}: registration requires a model name")
    if self.provider not in {*_NATIVE_PROVIDER_PREFIXES.values(), "vllm"}:
      raise ValueError(
          f"{self.alias!r}: unsupported provider {self.provider!r}; supported"
          " providers are"
          f" {sorted({*_NATIVE_PROVIDER_PREFIXES.values(), 'vllm'})}"
      )
    if self.provider == "vllm":
      if self.deployment is not None:
        validate_model_deployment(
            self.deployment,
            self.name,
            self.generation or ModelGeneration(),
            capabilities,
        )
      else:
        validate_vllm_client_settings(
            self.generation or ModelGeneration(), capabilities
        )
      if self.api_key_env is not None or self.api_base_env is not None:
        raise ValueError(
            "vllm credentials and endpoint are selected by --vllm_profile"
        )
    elif self.deployment is not None:
      raise ValueError("deployment requires provider vllm")
    values.update(
        name=self.name,
        provider=self.provider,
        api_key_env=(
            self.api_key_env
            if self.api_key_env is not None
            else PROVIDER_API_KEY_ENVS.get(self.provider, "not_needed")
        ),
        api_base_env=self.api_base_env,
        whole_toolset_discovery=self.whole_toolset_discovery,
        openrouter_quantization_pin=self.openrouter_quantization_pin,
        openrouter_provider_pin=self.openrouter_provider_pin,
        # Every built-in JSON configuration declares a generation section and
        # therefore uses contract 2 (vLLM keeps 1: its transport identity is
        # explicit). Contract 1 describes the records that are not built
        # from a configuration file: models.json overrides, unregistered
        # provider-qualified references, and programmatic constructions.
        provider_contract_version=(
            2 if self.generation is not None and self.provider != "vllm" else 1
        ),
    )
    missing = set(_REGISTRATION_TO_INFO_FIELDS) - values.keys()
    if missing:
      raise TypeError(
          "ModelInfo fields missing from the registration projection: "
          + ", ".join(sorted(missing))
      )
    settings = ModelInfo(
        **values,
        transport="vllm" if self.provider == "vllm" else "native",
        litellm_model_name=None,
        vllm_profile=None,
    )
    object.__setattr__(self, "_settings", settings)
    if settings.thinking_contract not in (None, "manual_budget", "adaptive"):
      raise ValueError(
          f"{self.alias!r}: thinking_contract must be 'manual_budget',"
          " 'adaptive', or None"
      )
    # A declared budget that no request shape reads is a silently dropped
    # declaration -- exactly the failure mode this registry exists to remove.
    if (
        settings.thinking_budget_tokens is not None
        and settings.thinking_contract != "manual_budget"
    ):
      raise ValueError(
          f"{self.alias!r}: thinking_budget_tokens only applies to the"
          " 'manual_budget' thinking contract"
      )
    if settings.thinking_contract == "manual_budget" and (
        settings.thinking_budget_tokens is None
    ):
      raise ValueError(
          f"{self.alias!r}: the 'manual_budget' thinking contract requires"
          " thinking_budget_tokens"
      )
    if settings.thinking_contract == "manual_budget" and (
        type(settings.max_tokens) is not int
        or settings.max_tokens <= settings.thinking_budget_tokens
    ):
      raise ValueError(
          f"{self.alias!r}: capabilities.max_output_tokens: manual_budget"
          " requires an integer greater than generation.thinking_budget_tokens"
          f" ({settings.thinking_budget_tokens})"
      )
    if settings.thinking_effort_with_manual_budget and (
        settings.thinking_contract != "manual_budget"
    ):
      raise ValueError(
          f"{self.alias!r}: thinking_effort_with_manual_budget only applies to"
          " the 'manual_budget' thinking contract"
      )
    reject_effort_without_effort_contract(
        self.alias,
        settings.thinking_contract,
        settings.thinking_effort_with_manual_budget,
        settings.thinking_level,
    )
    if settings.thinking_contract is not None and self.provider != "anthropic":
      raise ValueError(
          f"{self.alias!r}: thinking_contract describes the Anthropic request"
          f" shape and does not apply to provider {self.provider!r}"
      )
    if (
        settings.max_input_tokens is not None
        and settings.context_window is not None
        and settings.max_input_tokens > settings.context_window
    ):
      raise ValueError(
          f"{self.alias!r}: max_input_tokens exceeds context_window"
      )
    if (
        not settings.supports_sampling
        and settings.default_temperature is not None
    ):
      raise ValueError(
          f"{self.alias!r}: supports_sampling=False requires"
          " default_temperature=None (a no-sampling model must omit"
          " temperature on every path)"
      )
    _validate_sampling_policy(
        self.alias, settings.supports_sampling, settings.default_temperature
    )
    if settings.hermes_adaptive_guard_prefix is not None:
      if self.provider != "anthropic":
        raise ValueError(
            f"{self.alias!r}: hermes_adaptive_guard_prefix applies only to"
            " Anthropic models"
        )
      if settings.thinking_contract != "adaptive":
        raise ValueError(
            f"{self.alias!r}: hermes_adaptive_guard_prefix requires the"
            " 'adaptive' thinking contract"
        )
      if not self.name.startswith(settings.hermes_adaptive_guard_prefix):
        raise ValueError(
            f"{self.alias!r}: model name {self.name!r} does not start with its"
            " hermes_adaptive_guard_prefix"
            f" {settings.hermes_adaptive_guard_prefix!r}"
        )
    if (
        self.openrouter_quantization_pin is not None
        or self.openrouter_provider_pin is not None
    ) and self.provider != "openrouter":
      raise ValueError(
          f"{self.alias!r}: OpenRouter routing pins apply only to openrouter"
          " models"
      )
    if settings.openclaw_gateway_template is not None:
      allowed = OPENCLAW_GATEWAY_TEMPLATES.get(self.provider)
      if allowed is None:
        raise ValueError(
            f"{self.alias!r}: openclaw_gateway_template applies only to"
            f" {sorted(OPENCLAW_GATEWAY_TEMPLATES)} models"
        )
      if settings.openclaw_gateway_template not in allowed:
        raise ValueError(
            f"{self.alias!r}: unknown openclaw_gateway_template"
            f" {settings.openclaw_gateway_template!r}; {self.provider}"
            f" templates are {list(allowed)}"
        )
    if settings.openclaw_gateway_contract is not None:
      if settings.openclaw_gateway_template is None:
        raise ValueError(
            f"{self.alias!r}: openclaw_gateway_contract has no effect without"
            " openclaw_gateway_template -- the gateway patches the contract"
            " onto a cloned template"
        )
      _validate_openclaw_gateway_contract(
          self.alias, self.provider, settings.openclaw_gateway_contract
      )
    if (
        settings.adaptive_thinking_required
        and settings.thinking_contract != "adaptive"
    ):
      raise ValueError(
          f"{self.alias!r}: adaptive_thinking_required needs the 'adaptive'"
          " thinking contract"
      )

  def to_model_info(self) -> "ModelInfo":
    """Return an isolated copy of the normalized runtime record."""
    return copy.deepcopy(self._settings)


# Anthropic's manual extended-thinking budget for the prefix fallback that
# covers unregistered Claude ids. Built-in models declare their budget in JSON.
CLAUDE_MANUAL_THINKING_BUDGET_TOKENS = 48000


class _RegisteredModel(Enum):
  """Enum behavior shared by the models discovered from JSON files."""

  def __new__(cls, registration: ModelRegistration):
    obj = object.__new__(cls)
    obj._value_ = registration.alias
    obj.registration = registration
    return obj


def _model_enum_name(alias: str) -> str:
  member_name = re.sub(r"\W", "_", alias).upper()
  if (
      not member_name.isidentifier()
      or member_name.startswith("_")
      or hasattr(_RegisteredModel, member_name)
  ):
    raise ValueError(
        "alias: must produce a non-reserved Python enum identifier"
    )
  return member_name


def _registration_json_value(field: dataclasses.Field, value: object):
  """Check JSON types against the registration schema without coercion."""
  allowed = get_args(field.type) or (field.type,)
  if value is None and type(None) in allowed:
    if field.name in {"capabilities", "generation", "metadata", "advanced"}:
      raise ValueError(f"{field.name}: expected an object")
    return None
  expected = next(kind for kind in allowed if kind is not type(None))
  if expected in (
      ModelCapabilities,
      ModelGeneration,
      ModelPricing,
      ModelMetadata,
      ModelAdvanced,
  ):
    return parse_section(field.name, value)
  if expected is tuple:
    if not isinstance(value, list) or any(
        not isinstance(item, str) for item in value
    ):
      raise ValueError(f"{field.name}: expected an array of strings")
    return tuple(value)
  if expected is float:
    valid = type(value) in (int, float) and math.isfinite(value)
  else:
    valid = type(value) is expected
  if not valid:
    raise ValueError(f"{field.name}: expected {expected.__name__}")
  return value


def _registration_from_json(
    data: dict, fields: dict[str, dataclasses.Field]
) -> ModelRegistration:
  """Validate a primary or expanded variant using the same field schema."""
  if "harness_options" in data:
    raise ValueError(
        "harness_options: author options under advanced.<harness>.options"
    )
  if "provider_contract_version" in data:
    raise ValueError(
        "provider_contract_version: internal field; do not author it in JSON"
    )
  required = {
      name
      for name, field in fields.items()
      if field.default is dataclasses.MISSING
      and field.default_factory is dataclasses.MISSING
  }
  missing = required - data.keys()
  if missing:
    raise ValueError(f"missing required fields: {', '.join(sorted(missing))}")
  unknown = data.keys() - fields.keys()
  if unknown:
    raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
  # A configuration of an API provider states only what differs from the
  # defaults; what it leaves out is filled in before anything reads it.
  data = with_default_declaration(data)
  sections = {
      name: _registration_json_value(fields[name], copy.deepcopy(value))
      for name, value in data.items()
  }
  require_full_declaration(data)
  return ModelRegistration(**sections)


def _load_model_registrations(
    config_dir: Path,
    *,
    paths: Optional[list[Path]] = None,
    sources: Optional[dict[str, Path]] = None,
) -> list[tuple[str, ModelRegistration]]:
  """Load shared model configurations and expand their per-alias variants.

  Files load by filename, with the primary alias first and variants sorted
  by alias. Model identities come from the JSON contents, independently of
  filenames. Enum names derive from stable aliases.
  """
  fields = {
      field.name: field
      for field in dataclasses.fields(ModelRegistration)
      if field.init
  }
  registrations = []
  aliases = {}
  member_names = {}
  wire_models = {}
  deployments = {}
  for path in model_document_paths(config_dir, paths):
    try:
      data = read_model_document(path)
      variants = data.pop("variants", {})
      if not isinstance(variants, dict):
        raise ValueError(
            "variants: expected an object mapping aliases to overrides"
        )
      registration = _registration_from_json(data, fields)
      if (
          registration.provider == "vllm"
          and registration.deployment is not None
      ):
        # A deployment section without profile_id is a self-hosted recipe;
        # only managed profiles have an ID that must be unique.
        profile_id = registration.deployment.get("profile_id")
        if profile_id is not None:
          if profile_id in deployments:
            raise ValueError(
                "duplicate deployment.profile_id; also defined in"
                f" {deployments[profile_id]}"
            )
          deployments[profile_id] = path
      wire = (registration.provider, registration.name)
      if wire in wire_models:
        raise ValueError(
            "name: duplicate provider/model; also defined in"
            f" {wire_models[wire]}; declare aliases in that file's variants"
            " instead"
        )
      wire_models[wire] = path
      entries = [("", registration)]
      for alias, overrides in sorted(variants.items()):
        location = f"variants.{alias}"
        try:
          if not isinstance(overrides, dict):
            raise ValueError("expected an object of field overrides")
          identities = overrides.keys() & {
              "alias",
              "name",
              "provider",
              "deployment",
          }
          if identities:
            raise ValueError(
                "cannot override identity fields:"
                f" {', '.join(sorted(identities))}"
            )
          variant = _registration_from_json(
              {**_merge_variant_settings(data, overrides), "alias": alias},
              fields,
          )
          entries.append((location, variant))
        except (ValueError, TypeError) as error:
          raise ValueError(f"{location}: {error}") from error
      for location, registration in entries:
        source = f"{path} ({location})" if location else str(path)
        try:
          member_name = _model_enum_name(registration.alias)
          if registration.alias in aliases:
            raise ValueError(
                f"duplicate alias {registration.alias!r}; also defined in"
                f" {aliases[registration.alias]}"
            )
          if member_name in member_names:
            raise ValueError(
                f"alias: duplicate derived enum name {member_name!r}; also"
                f" defined in {member_names[member_name]}"
            )
        except ValueError as error:
          raise ValueError(f"{location or 'alias'}: {error}") from error
        if sources is not None:
          sources[registration.alias] = path
        aliases[registration.alias] = source
        member_names[member_name] = source
        registrations.append((member_name, registration))
    except (OSError, ValueError, TypeError) as error:
      raise ValueError(f"{path}: {error}") from error
  if not registrations:
    raise ValueError(
        f"model configuration directory has no JSON files: {config_dir}"
    )
  return registrations


@dataclass(frozen=True)
class ModelInfo:
  """Information about a specific model.

  Frozen: ``_get_model_configuration_cached`` is memoized and hands the same
  record to every caller, so an in-place edit anywhere would poison the cache
  for the rest of the run.
  """

  name: str
  provider: str
  api_key_env: str
  # None omits sampling for models that do not use this parameter.
  default_temperature: Optional[float] = 1.0
  supports_thinking: bool = False
  max_tokens: Optional[int] = None
  betas: Optional[List[str]] = None
  thinking_level: Optional[str] = None
  # Effort levels this model accepts, when narrower than its provider family's
  # default ladder. None inherits the family default.
  thinking_efforts: Optional[tuple] = None
  # Pinned-OpenClaw forward-compat template family (see the registration).
  openclaw_gateway_template: Optional[str] = None
  openclaw_gateway_contract: Optional[dict] = None
  adaptive_thinking_required: bool = False
  opencode_small_options: Optional[dict] = None
  # Add optional fields at the end: ModelInfo accepts positional
  # construction, so inserting a field above the options that precede this
  # comment silently changes the meaning of positional calls.
  api_base_env: Optional[str] = None
  # The transport is explicit. Provider-qualified names use a native client;
  # ``litellm/<provider>/<model>`` opts into LiteLLM; ``vllm/<model>`` uses
  # the OpenAI-compatible vLLM transport selected by ``vllm_profile``.
  transport: str = "native"
  litellm_model_name: Optional[str] = None
  vllm_profile: Optional[str] = None
  # Optional provider-advertised total context window. Harness adapters may
  # use it when their native model catalog does not know a selected model.
  context_window: Optional[int] = None

  # ── Declarative capability and policy fields ───────────────────────────
  # Adapters read the fields below instead of comparing model-name strings.
  # A model that needs one declares it once here; no adapter learns its name.

  # Provider input limit, declared only when it is SMALLER than the combined
  # context window. None means the input limit is the context window.
  max_input_tokens: Optional[int] = None
  # False omits sampling parameters (temperature/top_p/top_k) entirely.
  # Distinct from ``default_temperature=None``, which omits only temperature.
  supports_sampling: bool = True
  # Captured assistant reasoning is replayed back on later turns. Required by
  # some open-weight models, and a silent quality loss when wrongly dropped.
  replay_reasoning: bool = False
  # Anthropic request shape: "manual_budget" (thinking.enabled + an explicit
  # token budget) or "adaptive" (thinking.adaptive + effort). None leaves the
  # shape to the prefix fallback, which covers unregistered model ids.
  thinking_contract: Optional[str] = None
  thinking_budget_tokens: Optional[int] = None
  # Manual-budget models that ALSO accept output_config.effort (Opus 4.5).
  thinking_effort_with_manual_budget: bool = False
  # Replay opaque encrypted reasoning state across stateless tool
  # continuations (Responses API: store=False + reasoning.encrypted_content).
  responses_reasoning_replay: bool = False
  # Per-million-token costs published to harness model catalogs.
  catalog_cost: Optional[dict] = None
  # Extra ``litellm.register_model`` metadata for runtimes whose pinned
  # offline cost map predates this model.
  litellm_model_registration: Optional[dict] = None
  # OpenCode per-model `options` block, passed verbatim to the AI SDK as
  # providerOptions. Each provider needs its own SDK's native option shape.
  opencode_options: Optional[dict] = None
  # Projected OpenCode catalog metadata from shared declarations.
  opencode_catalog: Optional[dict] = None
  # Register this id as reasoning-capable with litellm, for ids its bundled
  # cost map does not already flag.
  litellm_reasoning_registration: bool = False
  # OpenClaw bounded whole-toolset discovery. Opt-in and audited: a model
  # stays on exact-tool discovery unless it declares this explicitly.
  whole_toolset_discovery: bool = False
  # Adaptive-only Claude guard prefix consumed by the generated Hermes policy
  # (see ModelRegistration.hermes_adaptive_guard_prefix).
  hermes_adaptive_guard_prefix: Optional[str] = None
  # OpenRouter routing pins consumed by model_utils' routing tables.
  openrouter_quantization_pin: Optional[tuple] = None
  openrouter_provider_pin: Optional[tuple] = None
  # Placed at the end so positional construction keeps its argument order.
  # Direct constructors and serialized payloads default to contract 1; shared
  # declarations select contract 2 at the registration boundary.
  provider_contract_version: int = 1
  harness_options: Optional[dict] = None

  def __post_init__(self) -> None:
    from multiverse.model_registry.harness_options import validate_harness_options

    validate_harness_options(self.harness_options)
    if type(
        self.provider_contract_version
    ) is not int or self.provider_contract_version not in (1, 2):
      raise ValueError(
          "provider_contract_version: unsupported internal version"
      )
    canonical_level = _validate_thinking_policy(
        self.name,
        self.provider,
        self.supports_thinking,
        self.thinking_level,
        self.thinking_efforts,
        self.thinking_contract,
        self.thinking_effort_with_manual_budget,
    )
    reject_effort_without_effort_contract(
        self.name,
        self.thinking_contract,
        self.thinking_effort_with_manual_budget,
        self.thinking_level,
    )
    if canonical_level is not None:
      object.__setattr__(self, "thinking_level", canonical_level)

  def request_temperature(self) -> Optional[float]:
    """Temperature every path sends, or None to send no sampling at all.

    Anthropic rejects temperature/top_p/top_k changes whenever thinking is
    enabled, and every harness enables it for a thinking Claude model, so such
    requests carry no sampling even when the model declares support for it.
    """
    if not self.supports_sampling:
      return None
    if self.provider == "anthropic" and self.supports_thinking:
      return None
    return self.default_temperature

  def request_output_cap(self) -> Optional[int]:
    """Explicit output cap sent with requests, or None for the route default.

    OpenRouter's declared limit is the smallest across the pinned hosts and
    can leave no room for the prompt, so OpenRouter requests carry no cap.
    """
    if self.provider == "openrouter":
      return None
    return self.max_tokens

  def effective_max_input_tokens(self) -> Optional[int]:
    """Input-token limit, falling back to the total context window."""
    if self.max_input_tokens is not None:
      return self.max_input_tokens
    return self.context_window

  @functools.cached_property
  def capabilities(self) -> ModelCapabilities:
    """Capability view of this flat runtime record."""
    catalog = self.opencode_catalog or {}
    limits = catalog.get("limit") or {}
    gateway = self.openclaw_gateway_contract or {}
    modalities = catalog.get("modalities") or {}

    def first(*values):
      return next((value for value in values if value is not None), None)

    def modality(key):
      # Local catalogs pass through models.json unvalidated; reject a string
      # rather than splitting it into characters.
      value = modalities.get(key)
      if value is None:
        return None
      if not isinstance(value, (list, tuple)) or not all(
          isinstance(item, str) and item for item in value
      ):
        raise ValueError(
            f"capabilities.{key}_modalities: expected an array of strings"
        )
      return tuple(value)

    return ModelCapabilities(
        context_window=first(
            limits.get("context"),
            gateway.get("contextWindow"),
            gateway.get("contextTokens"),
            self.context_window,
        ),
        max_input_tokens=first(limits.get("input"), self.max_input_tokens),
        max_output_tokens=first(
            limits.get("output"), gateway.get("maxTokens"), self.max_tokens
        ),
        supports_thinking=self.supports_thinking,
        supports_sampling=first(
            catalog.get("temperature"), self.supports_sampling
        ),
        input_modalities=modality("input"),
        output_modalities=modality("output"),
        attachment=catalog.get("attachment"),
        thinking_efforts=self.thinking_efforts,
        thinking_contract=self.thinking_contract,
        thinking_effort_with_manual_budget=(
            self.thinking_effort_with_manual_budget
        ),
        adaptive_thinking_required=self.adaptive_thinking_required,
    )


# ModelInfo fields that describe how a record was resolved rather than what was
# declared: built-in registrations are always native, with no LiteLLM alias or
# vLLM profile.
_MODEL_INFO_RESOLUTION_FIELDS = frozenset(
    {"transport", "litellm_model_name", "vllm_profile"}
)
_REGISTRATION_TO_INFO_FIELDS = tuple(
    field.name
    for field in dataclasses.fields(ModelInfo)
    if field.name not in _MODEL_INFO_RESOLUTION_FIELDS
)


MODEL_CONFIG_DIR = Path(__file__).resolve().parent / "configs"
_MODEL_REGISTRATIONS = _load_model_registrations(MODEL_CONFIG_DIR)
Model = _RegisteredModel("Model", _MODEL_REGISTRATIONS, module=__name__)
del _MODEL_REGISTRATIONS
Model.__doc__ = (
    "Supported models, automatically registered from configs/*.json."
)


class ModelConfig:
  """Configuration class for model settings."""

  _env_loaded = False

  @classmethod
  def _ensure_env_loaded(cls):
    """Ensure environment configuration is loaded."""
    if not cls._env_loaded:
      try:
        env_path = PROJECT_ROOT / ".env"
        EnvConfig.load(env_path)
        cls._env_loaded = True
      except VertexRoutingUnsupportedError:
        raise
      except Exception:
        pass

  # Both the enum and this map derive from configs/*.json. Adding a model
  # needs no Python edit or second configuration table.
  MODEL_CONFIGS = {model: model.registration.to_model_info() for model in Model}

  @classmethod
  def get_model_info(cls, model: Model) -> ModelInfo:
    """Return an isolated copy of the registered model information."""
    return copy.deepcopy(cls.MODEL_CONFIGS[model])

  @classmethod
  def get_model_name(cls, model: Model) -> str:
    """Get the actual model name for a given model enum."""
    return cls.MODEL_CONFIGS[model].name

  @classmethod
  def validate_model_name(cls, model_name: str) -> bool:
    """Validate if a model name is one of the supported models."""
    try:
      Model(model_name)
      return True
    except ValueError:
      return False


def registered_models_where(predicate: Callable[[ModelInfo], bool]) -> tuple:
  """Wire ids ('provider/name') of registered models matching `predicate`.

  Adapters derive capability lists from the registration so each model's
  capabilities are declared in one place.
  """
  return tuple(
      dict.fromkeys(
          f"{info.provider}/{info.name}"
          for info in ModelConfig.MODEL_CONFIGS.values()
          if predicate(info)
      )
  )


# Capability fields merged across registrations that share one wire id, and
# the merge rule for each. Booleans hold when any alias declares them.
_WIRE_MERGED_FLAGS = (
    "adaptive_thinking_required",
    "supports_thinking",
    "replay_reasoning",
    "responses_reasoning_replay",
    "litellm_reasoning_registration",
    "whole_toolset_discovery",
    "thinking_effort_with_manual_budget",
)
# Declared-value fields: prefer the primary configuration, then a variant
# when the primary leaves a capability unset.
_WIRE_MERGED_VALUES = (
    "max_input_tokens",
    "context_window",
    "max_tokens",
    "thinking_contract",
    "thinking_budget_tokens",
    "catalog_cost",
    "litellm_model_registration",
    "opencode_options",
    "opencode_catalog",
    "thinking_efforts",
    # The union record thinks if any alias does, so it also carries a
    # declared level (the primary's, else a thinking variant's).
    "thinking_level",
    "openclaw_gateway_template",
    "openclaw_gateway_contract",
    "opencode_small_options",
)


@functools.lru_cache
def _get_wire_model_info_cached(model: str) -> Optional[ModelInfo]:
  """Capabilities for a harness's ``provider/name`` model reference.

  Harness adapters address a model by its wire id, while registrations are
  keyed by public alias, and several aliases can share one wire id (the three
  Gemini 3.1 Pro aliases differ only in thinking level). This merges every
  registration for that id, so an adapter sees the model's capabilities
  regardless of which alias selected it.

  Returns None for an unregistered id — adapters keep their existing
  provider-shaped defaults for those, and must not assume a capability.

  The primary configuration supplies the shared defaults. Alias-specific
  settings such as ``thinking_level`` are selected by resolving that alias
  directly, rather than through this shared capability lookup.
  """
  if not isinstance(model, str) or not model.strip():
    return None
  provider, separator, name = model.partition("/")
  if separator:
    resolved_provider = (
        "vllm"
        if provider.strip().lower() == "vllm"
        else _NATIVE_PROVIDER_PREFIXES.get(provider.strip().lower())
    )
    if resolved_provider is None:
      # An unrecognized first segment belongs to the model id itself (the
      # OpenRouter ids are 'vendor/model'), so match on the whole string.
      resolved_provider, name = None, model
  else:
    # Adapters are also called with a bare served name. Match on the name
    # alone, and only when every match agrees on one provider -- a name
    # shared across providers is ambiguous, not a capability.
    resolved_provider, name = None, model
  matches = [
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.name == name
      and (resolved_provider is None or info.provider == resolved_provider)
  ]
  if resolved_provider is None and len({m.provider for m in matches}) > 1:
    return None
  if not matches:
    return None
  merged = matches[0]
  updates = {}
  for field_name in _WIRE_MERGED_FLAGS:
    updates[field_name] = any(getattr(m, field_name) for m in matches)
  for field_name in _WIRE_MERGED_VALUES:
    declared = next(
        (
            getattr(m, field_name)
            for m in matches
            if getattr(m, field_name) is not None
        ),
        None,
    )
    updates[field_name] = declared
  updates["supports_sampling"] = all(m.supports_sampling for m in matches)
  return replace(merged, **updates)


def get_wire_model_info(model: str) -> Optional[ModelInfo]:
  """Return a caller-owned copy of the cached built-in wire capabilities."""
  return copy.deepcopy(_get_wire_model_info_cached(model))


get_wire_model_info.cache_clear = (  # type: ignore[attr-defined]
    _get_wire_model_info_cached.cache_clear
)


def normalize_vllm_profile(profile: Optional[str]) -> Optional[str]:
  """Normalize the explicit vLLM routing/trust profile."""
  if profile is None:
    return None
  normalized = str(profile).strip().lower()
  if normalized not in VLLM_PROFILES:
    raise ValueError(
        "vLLM profile must be one of: " + ", ".join(sorted(VLLM_PROFILES))
    )
  return normalized


def validate_vllm_selection(
    model_names: List[str] | tuple[str, ...],
    profile: Optional[str],
    *,
    value_for_name: Optional[Callable[[str], Optional[str]]] = None,
) -> Optional[str]:
  """Validate the public vLLM syntax before any model/client is resolved.

  Returns the profile of the run: the given one, `DEFAULT_VLLM_PROFILE` when a
  vLLM model is selected and no profile is given, or None when no vLLM model
  is selected.
  """
  for model_name in dict.fromkeys(model_names):
    validate_vertex_disabled_for_model(
        model_name, value_for_name=value_for_name
    )

  normalized_profile = normalize_vllm_profile(profile)
  generic_refs = []
  for model_name in model_names:
    parts = str(model_name).split("/")
    provider = parts[0].lower()
    if provider in _UNSUPPORTED_VLLM_PROVIDERS or (
        provider == "litellm"
        and len(parts) > 1
        and parts[1].lower() in _UNSUPPORTED_VLLM_PROVIDERS
    ):
      raise ValueError(
          f"{model_name!r} uses a unsupported vLLM prefix; use"
          " 'vllm/<model> --vllm_profile local|hosted'"
      )
    if provider == "litellm" and len(parts) > 1 and parts[1].lower() == "vllm":
      raise ValueError(
          "vLLM cannot be selected through LiteLLM notation; use"
          " 'vllm/<model> --vllm_profile local|hosted'"
      )
    if provider == "vllm":
      if len(parts) < 2 or not _has_served_model("/".join(parts[1:])):
        raise ValueError("vLLM model references must be 'vllm/<model>'")
      generic_refs.append(model_name)
    else:
      try:
        if Model(model_name).registration.provider == "vllm":
          generic_refs.append(model_name)
      except ValueError:
        pass
  if generic_refs and normalized_profile is None:
    return DEFAULT_VLLM_PROFILE
  if normalized_profile is not None and not generic_refs:
    raise ValueError(
        "--vllm_profile requires at least one vllm/<model> reference"
    )
  return normalized_profile


def _vllm_route_settings(profile: str) -> tuple[str, str]:
  if profile == "local":
    return ("LOCAL_VLLM_API_KEY", "LOCAL_VLLM_API_BASE")
  if profile == "hosted":
    return ("HOSTED_VLLM_API_KEY", "HOSTED_VLLM_API_BASE")
  raise ValueError(
      "vLLM profile must be one of: " + ", ".join(sorted(VLLM_PROFILES))
  )


@dataclass(frozen=True)
class _ModelReference:
  """Parsed public model reference with syntax-owned transport semantics."""

  lookup_key: str
  provider: Optional[str]
  model_name: str
  transport: Optional[str]
  litellm_model_name: Optional[str] = None


def _parse_model_reference(model_name: str) -> _ModelReference:
  """Parse one model reference without changing case in the served model id."""
  if not isinstance(model_name, str) or not model_name.strip():
    raise ValueError("Model reference must be a non-empty string")
  if "/" not in model_name:
    return _ModelReference(
        lookup_key=model_name,
        provider=None,
        model_name=model_name,
        transport=None,
    )

  prefix, served_name = model_name.split("/", 1)
  prefix = prefix.lower()
  if prefix in _UNSUPPORTED_VLLM_PROVIDERS:
    raise ValueError(
        f"{model_name!r} uses a unsupported vLLM prefix; use"
        " 'vllm/<model> --vllm_profile local|hosted'"
    )
  if prefix == "vllm":
    if not _has_served_model(served_name):
      raise ValueError("vLLM model references must be 'vllm/<model>'")
    return _ModelReference(
        lookup_key=f"vllm/{served_name}",
        provider="vllm",
        model_name=served_name,
        transport="vllm",
    )
  if prefix == "litellm":
    inner_provider, separator, inner_model = served_name.partition("/")
    inner_provider = inner_provider.lower()
    if (
        not separator
        or not inner_provider
        or not _has_served_model(inner_model)
    ):
      raise ValueError(
          "LiteLLM model references must be 'litellm/<provider>/<model>'"
      )
    if (
        inner_provider in _UNSUPPORTED_VLLM_PROVIDERS
        or inner_provider == "vllm"
    ):
      raise ValueError(
          "vLLM cannot be selected through LiteLLM notation; use"
          " 'vllm/<model> --vllm_profile local|hosted'"
      )
    if inner_provider == "litellm":
      raise ValueError("Nested 'litellm/litellm/...' references are invalid")
    logical_provider = _NATIVE_PROVIDER_PREFIXES.get(
        inner_provider, inner_provider
    )
    return _ModelReference(
        # Explicit LiteLLM references inherit capability/default configuration
        # from the matching provider/model entry rather than requiring a second
        # duplicate models.json key.
        lookup_key=f"{inner_provider}/{inner_model}",
        provider=logical_provider,
        model_name=inner_model,
        transport="litellm",
        litellm_model_name=f"{inner_provider}/{inner_model}",
    )
  if prefix in _NATIVE_PROVIDER_PREFIXES:
    if not _has_served_model(served_name):
      raise ValueError(f"Native model references must be '{prefix}/<model>'")
    return _ModelReference(
        lookup_key=f"{prefix}/{served_name}",
        provider=_NATIVE_PROVIDER_PREFIXES[prefix],
        model_name=served_name,
        transport="native",
    )
  raise ValueError(
      f"Unsupported model prefix {prefix!r}; use a native provider,"
      " 'litellm/<provider>/<model>', or 'vllm/<model>'"
  )


def _bind_vllm_route(info: ModelInfo, profile: str) -> ModelInfo:
  key_env, base_env = _vllm_route_settings(profile)
  return replace(
      info,
      api_key_env=key_env,
      api_base_env=base_env,
      transport="vllm",
      vllm_profile=profile,
  )


# (reference, vLLM profile) pairs that resolved to no description at all: a
# native `provider/model` reference that neither a configuration file nor
# models.json names. Filled by `_get_model_configuration_cached` and emptied
# with its cache.
_UNCONFIGURED_REFERENCES: set = set()


def _undescribed_native_model_info(provider: str, model_name: str) -> ModelInfo:
  """The record of a native reference that nothing describes.

  It states no reasoning, so a harness adapter adds no reasoning
  configuration for it. MultiVerse's own clients do not send requests from
  this record; see `get_client_model_configuration`.
  """
  return ModelInfo(
      name=model_name,
      provider=provider,
      api_key_env=PROVIDER_API_KEY_ENVS[provider],
      supports_thinking=False,
      default_temperature=1.0,
      max_tokens=None,
      transport="native",
  )


def default_native_model_info(provider: str, model_name: str) -> ModelInfo:
  """The default settings of a `provider/model` reference without a file.

  MultiVerse's own clients run a model that nothing describes the way the
  configured models run: reasoning on at high effort, temperature 1.0, no
  output cap where the provider allows a request without one, and reasoning
  carried over between the calls of a conversation. Anthropic takes its
  request format from the model family (`CLAUDE_MANUAL_THINKING_PREFIXES`),
  sends no temperature while it reasons, and requires a cap.

  The check request of `multiverse.providers.default_settings_check` finds what
  a provider does not accept; `resolved_default_model_info` applies it.
  """
  return ModelInfo(
      name=model_name,
      provider=provider,
      api_key_env=PROVIDER_API_KEY_ENVS[provider],
      default_temperature=1.0,
      supports_thinking=True,
      max_tokens=None,
      thinking_level=DEFAULT_REFERENCE_THINKING_LEVEL,
      transport="native",
      supports_sampling=True,
      replay_reasoning=replays_reasoning(provider, True),
      responses_reasoning_replay=provider == "openai",
  )


def resolved_settings_key(provider: str, model_name: str) -> str:
  """The key of a model in the resolved default settings of a run."""
  return f"{provider}/{model_name}"


def _resolved_default_settings() -> dict:
  """What the check request of this run found, by model.

  A record may hold `send_temperature: false` (the provider rejects a
  temperature) and `max_tokens` (the model's maximum output, where a provider
  requires a cap). Anything else is refused, so the value cannot become a
  second way to configure a model.
  """
  raw = os.environ.get(RESOLVED_DEFAULT_SETTINGS_ENV)
  if not raw:
    return {}
  try:
    settings = json.loads(raw)
  except json.JSONDecodeError as error:
    raise ValueError(
        f"{RESOLVED_DEFAULT_SETTINGS_ENV} is not valid JSON"
    ) from error
  if not isinstance(settings, dict):
    raise ValueError(f"{RESOLVED_DEFAULT_SETTINGS_ENV} must be a JSON object")
  for key, record in settings.items():
    if not isinstance(record, dict) or set(record) - {
        "send_temperature",
        "max_tokens",
    }:
      raise ValueError(
          f"{RESOLVED_DEFAULT_SETTINGS_ENV}[{key!r}]: expected only"
          " send_temperature and max_tokens"
      )
    if record.get("send_temperature", False) is not False:
      raise ValueError(
          f"{RESOLVED_DEFAULT_SETTINGS_ENV}[{key!r}].send_temperature: only"
          " false is recorded"
      )
    limit = record.get("max_tokens")
    if limit is not None and (type(limit) is not int or limit <= 0):
      raise ValueError(
          f"{RESOLVED_DEFAULT_SETTINGS_ENV}[{key!r}].max_tokens: expected a"
          " positive integer"
      )
  return settings


def resolved_default_model_info(provider: str, model_name: str) -> ModelInfo:
  """The default settings, with what this run's check request found."""
  info = default_native_model_info(provider, model_name)
  record = _resolved_default_settings().get(
      resolved_settings_key(provider, model_name), {}
  )
  if record.get("send_temperature") is False:
    info = replace(info, supports_sampling=False, default_temperature=None)
  if record.get("max_tokens") is not None:
    info = replace(info, max_tokens=record["max_tokens"])
  return info


def resolved_without_description(
    model_name: str, *, vllm_profile: Optional[str] = None
) -> bool:
  """Whether this reference was resolved and nothing described its model.

  It reads the outcome of the resolution that already happened and starts
  none, so it is false for a reference that was never resolved.
  """
  profile = normalize_vllm_profile(
      vllm_profile
      if vllm_profile is not None
      else os.environ.get(VLLM_PROFILE_ENV)
  )
  return (model_name, profile) in _UNCONFIGURED_REFERENCES


def uses_default_settings(
    model_name: str, *, vllm_profile: Optional[str] = None
) -> bool:
  """Whether MultiVerse's clients run this model with the default settings.

  True for a `provider/model` reference of a native provider that neither a
  configuration file nor models.json describes.
  """
  get_model_configuration(model_name, vllm_profile=vllm_profile)
  return resolved_without_description(model_name, vllm_profile=vllm_profile)


def get_client_model_configuration(
    model_name: str, *, vllm_profile: Optional[str] = None
) -> ModelInfo:
  """The record that MultiVerse's own clients send requests from.

  The built-in agent, the user simulator and the verifiers call models
  through `ModelFactory`. For a model with a configuration this is the
  record of `get_model_configuration`. A native reference that nothing
  describes gets the default settings in its place.
  """
  info = get_model_configuration(model_name, vllm_profile=vllm_profile)
  if uses_default_settings(model_name, vllm_profile=vllm_profile):
    return resolved_default_model_info(info.provider, info.name)
  return info


@functools.lru_cache
def _get_model_configuration_cached(
    model_name: str, vllm_profile: Optional[str]
) -> ModelInfo:
  """Central function to get model configuration with layered lookup.

  1. Check built-in Model enum.
  2. Check optional models.json file.
  3. Fallback to a default ModelInfo for unknown models.

  A vLLM model with no profile given is bound to `DEFAULT_VLLM_PROFILE`.
  """
  print(f"Resolving model configuration for: {model_name}")
  # The profile a vLLM route is bound to. `vllm_profile` itself stays as it
  # was given: it is part of this function's cache key, and a model of
  # another transport has no profile.
  vllm_route_profile = vllm_profile or DEFAULT_VLLM_PROFILE
  reference = _parse_model_reference(model_name)

  # Layer 1: Check built-in Model enum
  try:
    model_enum = Model(model_name)
    info = ModelConfig.get_model_info(model_enum)
  except ValueError:
    info = None
  if info is not None:
    return (
        _bind_vllm_route(info, vllm_route_profile)
        if info.transport == "vllm"
        else info
    )

  # Explicit wire references select the primary common registration.
  if reference.transport == "vllm":
    for info in ModelConfig.MODEL_CONFIGS.values():
      if info.provider == "vllm" and info.name == reference.model_name:
        return _bind_vllm_route(info, vllm_route_profile)

  # Layer 2: Check the run-bound catalog, or the file for manual callers.
  frozen_catalog = os.environ.get(MODEL_CATALOG_SNAPSHOT_ENV)
  if frozen_catalog is not None:
    try:
      frozen_models = json.loads(frozen_catalog)
    except json.JSONDecodeError as error:
      raise ValueError("run model catalog snapshot is invalid JSON") from error
    _validate_model_catalog(frozen_models, "run model catalog snapshot")
  if frozen_catalog is not None or MODELS_JSON_PATH.exists():
    try:
      if frozen_catalog is not None:
        custom_models = frozen_models
      else:
        with open(MODELS_JSON_PATH, "r") as f:
          custom_models = _validate_model_catalog(json.load(f))
      # A litellm/provider/model reference deliberately looks up the underlying
      # provider/model entry. For every other syntax, retain an exact-key first
      # lookup so case-sensitive model ids remain configurable.
      custom_key = reference.lookup_key
      if reference.transport != "litellm" and model_name in custom_models:
        custom_key = model_name
      if custom_key in custom_models:
        model_data = custom_models[custom_key]
        required_transport = reference.transport
        default_provider = (
            reference.provider
            or str(model_data.get("provider", "unknown")).lower()
        )
        default_name = reference.model_name
        if required_transport is not None:
          default_transport = required_transport
        elif default_provider in _NATIVE_PROVIDER_PREFIXES.values():
          default_transport = "native"
        else:
          # A bare models.json alias may describe a provider for which
          # MultiVerse has no first-party client. Keep those aliases usable through
          # LiteLLM, while making every provider-qualified public reference
          # explicit and prefix-controlled.
          default_transport = "litellm"
        configured_transport = str(
            model_data.get("transport", default_transport)
        ).lower()
        if configured_transport not in {"native", "litellm", "vllm"}:
          raise ValueError(
              f"models.json transport for {custom_key!r} must be native,"
              " litellm, or vllm"
          )
        # The explicit litellm/ wrapper owns the selected transport while the
        # underlying provider/model entry owns only model behavior. It is valid
        # for that underlying entry to describe its normal native route.
        transport = (
            "litellm"
            if required_transport == "litellm"
            else configured_transport
        )
        if (
            required_transport is not None
            and required_transport != "litellm"
            and transport != required_transport
        ):
          raise ValueError(
              f"models.json transport for {custom_key!r} conflicts with its"
              " explicit model prefix"
          )
        provider = str(model_data.get("provider", default_provider)).lower()
        provider = _NATIVE_PROVIDER_PREFIXES.get(provider, provider)
        if required_transport is not None and provider != default_provider:
          raise ValueError(
              f"models.json provider for {custom_key!r} conflicts with its"
              " explicit model prefix"
          )
        if configured_transport == "vllm" and required_transport != "vllm":
          raise ValueError(
              f"models.json vLLM transport for {custom_key!r} requires the"
              " public 'vllm/<model>' key"
          )
        if transport == "native" and provider not in set(
            _NATIVE_PROVIDER_PREFIXES.values()
        ):
          raise ValueError(
              f"models.json native transport for {custom_key!r} requires a"
              " supported native provider"
          )
        name = model_data.get("name", default_name)
        route_profile = vllm_route_profile if transport == "vllm" else None
        default_key_env = PROVIDER_API_KEY_ENVS.get(provider, "not_needed")
        default_base_env = None
        if transport == "vllm":
          provider = "vllm"
          default_key_env, default_base_env = _vllm_route_settings(
              route_profile
          )
        resolved_litellm_name = None
        if transport == "litellm":
          resolved_litellm_name = model_data.get("litellm_model_name")
          if not resolved_litellm_name:
            if reference.litellm_model_name:
              wire_provider = reference.litellm_model_name.split("/", 1)[0]
              resolved_litellm_name = f"{wire_provider}/{name}"
            else:
              resolved_litellm_name = f"{provider}/{name}"
        settings = dict(model_data)
        settings.update(
            name=name,
            provider=provider,
            api_key_env=model_data.get("api_key_env", default_key_env),
            api_base_env=model_data.get("api_base_env", default_base_env),
            transport=transport,
            litellm_model_name=resolved_litellm_name,
            vllm_profile=route_profile,
            # This audited opt-in is never enabled by a local override.
            whole_toolset_discovery=False,
        )
        settings["replay_reasoning"] = replays_reasoning(
            provider, model_data.get("supports_thinking")
        )
        try:
          return _validate_custom_model(model_data, settings)
        except ValueError as error:
          detail = str(error).replace(
              "capabilities.max_output_tokens", "max_tokens"
          )
          detail = detail.replace("capabilities.", "").replace(
              "generation.", ""
          )
          raise ValueError(f"models.json[{custom_key!r}]: {detail}") from error
    except (json.JSONDecodeError, IOError) as e:
      raise ValueError(f"Could not load or parse models.json: {e}") from e

  # default_temperature=1.0 preserves the generic fallback. It also keeps
  # verifier majority voting meaningful — a temperature-0 rater returns
  # near-identical votes, tripling cost for no signal.
  # A qualified wire reference uses its primary declaration. The loader puts
  # it before variants; selecting a variant's effort requires its public alias.
  # This retains limits and metadata without borrowing a variant's generation
  # settings or falling back to an incomplete generic record.
  if reference.transport in {"native", "litellm"}:
    builtin = next(
        (
            info
            for info in ModelConfig.MODEL_CONFIGS.values()
            if info.provider == reference.provider
            and info.name == reference.model_name
        ),
        None,
    )
    if builtin is not None:
      return replace(
          builtin,
          transport=reference.transport,
          litellm_model_name=reference.litellm_model_name,
          vllm_profile=None,
      )

  # Layer 3a: vLLM is one transport with an explicit routing/trust profile.
  if reference.transport == "vllm":
    key_env, base_env = _vllm_route_settings(vllm_route_profile)
    return ModelInfo(
        name=reference.model_name,
        provider="vllm",
        api_key_env=key_env,
        api_base_env=base_env,
        supports_thinking=False,
        default_temperature=1.0,
        max_tokens=None,
        transport="vllm",
        vllm_profile=vllm_route_profile,
    )

  # Layer 3b: LiteLLM is opt-in and keeps its inner provider/model reference.
  if reference.transport == "litellm":
    return ModelInfo(
        name=reference.model_name,
        provider=reference.provider,
        api_key_env=PROVIDER_API_KEY_ENVS.get(reference.provider, "not_needed"),
        supports_thinking=False,
        default_temperature=1.0,
        max_tokens=None,
        transport="litellm",
        litellm_model_name=reference.litellm_model_name,
    )

  # Layer 3c: recognized provider prefixes select first-party clients. Nothing
  # describes this model; MultiVerse's own clients run it with the default
  # settings (`get_client_model_configuration`).
  if reference.transport == "native":
    _UNCONFIGURED_REFERENCES.add((model_name, vllm_profile))
    return _undescribed_native_model_info(
        reference.provider, reference.model_name
    )

  # Layer 4: unknown bare names pass through for harness resolution.
  print(
      f"Model '{model_name}' not found in built-in models or models.json. Using"
      " default configuration."
  )
  return ModelInfo(
      name=model_name,
      provider="unknown",
      api_key_env="not_needed",
      supports_thinking=False,
      default_temperature=1.0,
      max_tokens=None,
  )


def _reject_vertex_model_configuration(
    model_name: str, model_info: ModelInfo
) -> None:
  """Reject Vertex routing hidden in one already-resolved model record."""
  if is_vertex_provider(str(model_info.provider)):
    reject_vertex_model_reference(f"{model_info.provider}/{model_info.name}")
  resolved_name = str(model_info.name)
  if resolved_name.split("/", 1)[0].strip().lower() == "projects":
    reject_vertex_model_reference(resolved_name)
  if model_info.litellm_model_name:
    reject_vertex_model_reference(model_info.litellm_model_name)
    reject_vertex_model_reference(f"litellm/{model_info.litellm_model_name}")
  for field_name in ("api_key_env", "api_base_env"):
    setting_name = getattr(model_info, field_name, None)
    if (
        isinstance(setting_name, str)
        and setting_name.strip() in VERTEX_RUNTIME_SETTING_NAMES
    ):
      raise VertexModelUnsupportedError(
          f"{model_name!r} configures {field_name}={setting_name.strip()!r}:"
          " Vertex AI routing is unsupported"
      )


def get_model_configuration(
    model_name: str, *, vllm_profile: Optional[str] = None
) -> ModelInfo:
  """Resolve a model using an explicit transport and optional vLLM profile.

  The vLLM profile is the given one, else the one in `VLLM_PROFILE_ENV`, else
  `DEFAULT_VLLM_PROFILE`.
  """
  reject_vertex_model_reference(model_name)
  profile = normalize_vllm_profile(
      vllm_profile
      if vllm_profile is not None
      else os.environ.get(VLLM_PROFILE_ENV)
  )
  model_info = _get_model_configuration_cached(model_name, profile)
  _reject_vertex_model_configuration(model_name, model_info)
  return copy.deepcopy(model_info)


def _clear_model_configuration_cache() -> None:
  _get_model_configuration_cached.cache_clear()
  _UNCONFIGURED_REFERENCES.clear()


get_model_configuration.cache_clear = (  # type: ignore[attr-defined]
    _clear_model_configuration_cache
)


def validate_vertex_disabled_for_model(
    model_name: str,
    *,
    vllm_profile: Optional[str] = None,
    value_for_name: Optional[Callable[[str], Optional[str]]] = None,
) -> None:
  """Reject raw or configured Vertex routes without owning other validation.

  Manual harness builders use this before their permissive model-resolution
  fallback. Unknown providers and other ordinary reference errors remain for
  that fallback to handle, while a models.json alias that resolves to Vertex
  propagates the dedicated fail-closed exception.

  `value_for_name`, when given, is the only configuration source consulted.
  Callers that have already resolved configuration -- a frozen credential
  snapshot, or a runtime env file whose explicit false selector must win over
  inherited process state -- pass their own reader. That keeps the documented
  file-over-process precedence without scrubbing this process's environment to
  achieve it.
  """
  # Pure: validating a route -- including a route with no Google involvement --
  # must not erase this process's GCP configuration.
  require_vertex_disabled(value_for_name or os.getenv)

  reject_vertex_model_reference(model_name)
  try:
    profile = (
        normalize_vllm_profile(vllm_profile)
        if vllm_profile is not None
        else None
    )
    model_info = _get_model_configuration_cached(model_name, profile)
    _reject_vertex_model_configuration(model_name, model_info)
  except VertexRoutingUnsupportedError:
    raise
  except ValueError:
    return


def get_model_api_key(
    model_name: str, *, vllm_profile: Optional[str] = None
) -> Optional[str]:
  """Resolve the primary credential for any enum, JSON, or provider/model ref."""
  ModelConfig._ensure_env_loaded()
  model_info = get_model_configuration(model_name, vllm_profile=vllm_profile)
  api_key_env = model_info.api_key_env
  keys = resolve_api_keys(api_key_env)
  key = keys[0] if keys else None
  _log_api_key_resolution(
      model_name=model_name,
      env_var=api_key_env,
      key=key,
  )
  return key


def get_provider_by_model_name(name: str) -> str:
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.name == name:
      return info.provider


def get_provider_for_model_ref(name: str) -> str:
  """Resolve a provider label from either a config key or concrete name."""
  reject_vertex_model_reference(name)
  provider = get_provider_by_model_name(name)
  if provider:
    return provider
  try:
    return Model(name).registration.provider
  except ValueError:
    pass
  try:
    provider = get_model_configuration(name).provider
  except VertexRoutingUnsupportedError:
    raise
  except Exception:
    provider = None
  return provider if provider and provider != "unknown" else "unknown"


def get_vllm_deployment(model_name: str) -> Optional[dict]:
  """Return the `deployment` section declared for a vLLM model reference.

  The reference is the alias of a model file, or `vllm/<name>`, which selects
  the file's own declaration as model resolution does. The result is None
  when the reference has no model file or its file has no `deployment`
  section. It is the section as written, for example for provenance; the
  server settings it describes are not part of a model's behavior identity.
  """
  try:
    registration = Model(model_name).registration
  except ValueError:
    registration = None
    prefix, separator, served_name = str(model_name).partition("/")
    if separator and prefix.lower() == "vllm":
      registration = next(
          (
              member.registration
              for member in Model
              if member.registration.provider == "vllm"
              and member.registration.name == served_name
          ),
          None,
      )
  if (
      registration is None
      or registration.provider != "vllm"
      or registration.deployment is None
  ):
    return None
  return copy.deepcopy(registration.deployment)


def canonical_model_dir_name(
    model: str,
    *,
    vllm_profile: Optional[str] = None,
    vllm_routing_fingerprint: Optional[str] = None,
) -> str:
  """Single source of truth for the on-disk dir / stamped name for a model.

  Runner, container, and host-side scorer all resolve to the same directory
  for a given action_model, even when the input is provider-qualified
  (e.g. ``gemini/gemini-2.5-pro``). Falls back to the raw input (with
  slashes sanitized) when config lookup fails — unknown models still get a
  stable path instead of crashing the run.
  """

  def bind_vllm_route(identity: str, *, action_is_vllm: bool) -> str:
    if vllm_routing_fingerprint is None:
      return identity
    profile = normalize_vllm_profile(vllm_profile)
    if profile is None:
      raise ValueError("vLLM routing fingerprint requires a vLLM profile")
    fingerprint = str(vllm_routing_fingerprint).lower()
    if not re.fullmatch(r"[0-9a-f]{64}", fingerprint):
      raise ValueError("vLLM routing fingerprint must be a SHA-256 digest")
    if action_is_vllm:
      return f"{identity}__{fingerprint[:12]}"
    return f"{identity}__vllm_{profile}__{fingerprint[:12]}"

  try:
    info = get_model_configuration(model, vllm_profile=vllm_profile)
  except ValueError:
    # Reserved or unsupported prefixes are configuration errors. Never turn
    # them into apparently valid result directories.
    raise
  except Exception:
    return bind_vllm_route(model.replace("/", "_"), action_is_vllm=False)
  name = info.name
  if info.transport == "vllm":
    profile = info.vllm_profile or normalize_vllm_profile(vllm_profile)
    identity = f"vllm_{profile}_{name}".replace("/", "_")
    return bind_vllm_route(identity, action_is_vllm=True)
  if info.transport == "litellm":
    identity = f"litellm_{info.litellm_model_name}".replace("/", "_")
    return bind_vllm_route(identity, action_is_vllm=False)
  raw_provider, separator, _ = model.partition("/")
  if separator and raw_provider.lower() in _NATIVE_PROVIDER_PREFIXES:
    identity = f"{info.provider}_{name}".replace("/", "_")
    return bind_vllm_route(identity, action_is_vllm=False)
  return bind_vllm_route(name.replace("/", "_"), action_is_vllm=False)
