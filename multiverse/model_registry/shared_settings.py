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

"""Typed, harness-neutral settings authored by built-in model JSON files.

Resolved ModelInfo records carry the flat runtime values projected from these
sections; a setting is never authored twice.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from dataclasses import fields
from dataclasses import replace
import functools
import math
from typing import Optional

from multiverse.model_registry.harness_options import validate_options
from multiverse.model_registry.model_documents import default_settings_for
from multiverse.model_registry.model_documents import read_default_settings
from multiverse.model_registry.model_documents import read_vllm_default_settings


@dataclass(frozen=True)
class ModelCapabilities:
  """What the model is and accepts (provider facts, not evaluation choices)."""

  context_window: Optional[int] = None
  max_input_tokens: Optional[int] = None
  max_output_tokens: Optional[int] = None
  # Built-in JSON must declare both explicitly (see REQUIRED_CAPABILITIES).
  supports_thinking: Optional[bool] = None
  supports_sampling: Optional[bool] = None
  input_modalities: Optional[tuple[str, ...]] = None
  output_modalities: Optional[tuple[str, ...]] = None
  attachment: Optional[bool] = None
  # Efforts the model accepts, weakest first.
  thinking_efforts: Optional[tuple[str, ...]] = None
  # Anthropic request shape the model accepts: "adaptive" or "manual_budget".
  thinking_contract: Optional[str] = None
  # A manual-budget model that also accepts an effort (Opus 4.5).
  thinking_effort_with_manual_budget: bool = False
  adaptive_thinking_required: bool = False


@dataclass(frozen=True)
class ModelGeneration:
  """What an evaluation sends to the model."""

  default_temperature: Optional[float] = 1.0
  thinking_level: Optional[str] = None
  thinking_budget_tokens: Optional[int] = None
  betas: Optional[tuple[str, ...]] = None
  responses_reasoning_replay: bool = False


# Capability flags that every declaration states as true or false. A
# configuration of an API provider may leave them out and takes the defaults
# of `with_default_declaration`; a vLLM configuration writes them.
REQUIRED_CAPABILITIES = ("supports_thinking", "supports_sampling")

# The providers whose models have default settings. The defaults themselves
# are not in code: they are read from configs/_default.json, the one source
# for a model without a configuration, for what a configuration leaves out,
# and for the record that harness adapters read.
API_PROVIDERS = frozenset({"openai", "anthropic", "google", "openrouter"})
# Defaults that apply only to a model that reasons, and of these the ones
# that apply only when it sends an effort (a manual-budget model sends none).
_REASONING_DEFAULTS = frozenset({
    "thinking_efforts",
    "thinking_level",
    "thinking_contract",
    "responses_reasoning_replay",
})
_EFFORT_DEFAULTS = frozenset({"thinking_efforts", "thinking_level"})


@functools.lru_cache(maxsize=None)
def default_settings() -> dict:
  """The default settings file of the API providers, read once."""
  return read_default_settings()


@functools.lru_cache(maxsize=None)
def vllm_default_settings() -> dict:
  """The default settings file of models served with vLLM, read once."""
  return read_vllm_default_settings()


@dataclass(frozen=True)
class ModelPricing:
  input: Optional[float] = None
  output: Optional[float] = None
  cache_read: Optional[float] = None
  cache_write: Optional[float] = None
  # USD per million tokens; tier keys are context-token thresholds.
  context_tiers: Optional[dict[str, dict[str, float]]] = None
  modes: Optional[dict[str, dict[str, float]]] = None


@dataclass(frozen=True)
class ModelMetadata:
  display_name: Optional[str] = None
  family: Optional[str] = None
  release_date: Optional[str] = None


@dataclass(frozen=True)
class ModelAdvanced:
  opencode: Optional[dict] = None
  openclaw: Optional[dict] = None
  hermes: Optional[dict] = None
  litellm: Optional[dict] = None
  openhands: Optional[dict] = None


_SECTIONS = {
    "capabilities": ModelCapabilities,
    "generation": ModelGeneration,
    "pricing": ModelPricing,
    "metadata": ModelMetadata,
    "advanced": ModelAdvanced,
}
_STRING_ARRAYS = {
    "input_modalities",
    "output_modalities",
    "betas",
    "thinking_efforts",
}
_POSITIVE_INTS = {
    "context_window",
    "max_input_tokens",
    "max_output_tokens",
    "thinking_budget_tokens",
}
_BOOLS = {
    "supports_sampling",
    "attachment",
    "supports_thinking",
    "thinking_effort_with_manual_budget",
    "responses_reasoning_replay",
    "adaptive_thinking_required",
}
_STRINGS = {
    "thinking_level",
    "thinking_contract",
    "display_name",
    "family",
    "release_date",
}
_ADVANCED_KEYS = {
    "opencode": frozenset({"catalog", "options", "auxiliary_options"}),
    "openclaw": frozenset({
        "gateway_template",
        "api",
        "base_url",
        "include_context_tokens",
        "include_input_modalities",
        "include_reasoning",
        "include_pricing",
        "use_capability_context",
        "use_capability_output",
        "use_catalog_defaults",
        "options",
    }),
    "hermes": frozenset({"adaptive_guard_prefix", "options"}),
    "litellm": frozenset({"register_reasoning", "register_costs"}),
    "openhands": frozenset({"options"}),
}
_OPENCODE_CATALOG_ONLY = frozenset({"experimental", "interleaved"})
# Providers whose thinking models replay reasoning across tool turns:
# OpenRouter (reasoning fields) and Google (thought signatures). Anthropic and
# OpenAI replay through their own thinking-block and Responses contracts.
_REPLAY_PROVIDERS = frozenset({"openrouter", "google"})


def replays_reasoning(provider, supports_thinking) -> bool:
  """Replay follows thinking; it is not a configurable option."""
  return provider in _REPLAY_PROVIDERS and bool(supports_thinking)


_PRICE_KEYS = frozenset({"input", "output", "cache_read", "cache_write"})


def _positive_int(value: object, path: str) -> None:
  if type(value) is not int or value <= 0:
    raise ValueError(f"{path}: expected a positive integer")


def _price(value: object, path: str) -> None:
  if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
    raise ValueError(f"{path}: expected a finite non-negative number")


def _validate_advanced(section: ModelAdvanced, path: str) -> None:
  for name in _ADVANCED_KEYS:
    value = getattr(section, name)
    if value is None:
      continue
    if not isinstance(value, dict):
      raise ValueError(f"{path}.{name}: expected an object")
    unknown = set(value) - _ADVANCED_KEYS[name]
    if unknown:
      raise ValueError(f"{path}.{name}.{sorted(unknown)[0]}: unknown field")
    if name != "opencode" and "options" in value:
      validate_options(name, value["options"], path=f"{path}.{name}.options")
    if name == "opencode":
      catalog = value.get("catalog", {})
      if not isinstance(catalog, dict):
        raise ValueError(f"{path}.opencode.catalog: expected an object")
      unknown = set(catalog) - _OPENCODE_CATALOG_ONLY
      if unknown:
        raise ValueError(
            f"{path}.opencode.catalog.{sorted(unknown)[0]}: shared model"
            " fields belong in capabilities, pricing, or metadata"
        )
      experimental = catalog.get("experimental")
      if isinstance(experimental, dict):
        modes = experimental.get("modes", {})
        if not isinstance(modes, dict):
          raise ValueError(
              f"{path}.opencode.catalog.experimental.modes: expected an object"
          )
        for mode, declaration in modes.items():
          if not isinstance(declaration, dict):
            raise ValueError(
                f"{path}.opencode.catalog.experimental.modes.{mode}:"
                " expected an object"
            )
          if "cost" in declaration:
            raise ValueError(
                f"{path}.opencode.catalog.experimental.modes.{mode}.cost:"
                " named rates belong in pricing.modes"
            )
      for option_key in ("options", "auxiliary_options"):
        options = value.get(option_key, {})
        validate_options(
            name,
            options,
            auxiliary=option_key == "auxiliary_options",
            path=f"{path}.opencode.{option_key}",
        )
    elif name == "openclaw":
      for flag in (
          "include_context_tokens",
          "include_input_modalities",
          "include_reasoning",
          "include_pricing",
          "use_capability_context",
          "use_capability_output",
          "use_catalog_defaults",
      ):
        if flag in value and type(value[flag]) is not bool:
          raise ValueError(f"{path}.openclaw.{flag}: expected a boolean")
      for field_name in ("gateway_template", "api", "base_url"):
        if field_name in value and (
            not isinstance(value[field_name], str) or not value[field_name]
        ):
          raise ValueError(
              f"{path}.openclaw.{field_name}: expected a non-empty string"
          )
      if value.get("use_catalog_defaults") and set(value) - {
          "use_catalog_defaults",
          "options",
      }:
        raise ValueError(
            f"{path}.openclaw.use_catalog_defaults: cannot combine catalog"
            " defaults with gateway overrides"
        )
    elif name == "hermes":
      prefix = value.get("adaptive_guard_prefix")
      if prefix is not None and (not isinstance(prefix, str) or not prefix):
        raise ValueError(
            f"{path}.hermes.adaptive_guard_prefix: expected a non-empty string"
        )
    elif name == "litellm":
      for key, declared in value.items():
        if type(declared) is not bool:
          raise ValueError(f"{path}.litellm.{key}: expected a boolean")


def validate_sections(
    capabilities: ModelCapabilities,
    generation: ModelGeneration,
    pricing: Optional[ModelPricing],
    metadata: ModelMetadata,
    advanced: ModelAdvanced,
) -> None:
  for name, section in (
      ("capabilities", capabilities),
      ("generation", generation),
      ("pricing", pricing),
      ("metadata", metadata),
      ("advanced", advanced),
  ):
    if section is None:
      if name == "pricing":
        continue
      raise ValueError(f"{name}: section is required")
    if not isinstance(section, _SECTIONS[name]):
      raise ValueError(f"{name}: expected {_SECTIONS[name].__name__}")
    for field in fields(section):
      value = getattr(section, field.name)
      path = f"{name}.{field.name}"
      if value is None:
        # Null clears optional values; a plain bool must stay a boolean (the
        # OpenClaw gateway reads a null reasoning flag as enabled).
        if field.type in (bool, "bool"):
          raise ValueError(f"{path}: expected a boolean")
        continue
      if field.name in _POSITIVE_INTS:
        _positive_int(value, path)
      elif field.name in _BOOLS:
        if type(value) is not bool:
          raise ValueError(f"{path}: expected a boolean")
      elif field.name in _STRINGS:
        if not isinstance(value, str) or not value.strip():
          raise ValueError(f"{path}: expected a non-empty string")
      elif field.name == "default_temperature":
        if type(value) not in (int, float) or not math.isfinite(value):
          raise ValueError(f"{path}: expected a finite number or null")
      elif field.name in _STRING_ARRAYS:
        if not isinstance(value, (list, tuple)) or not all(
            isinstance(item, str) and item for item in value
        ):
          raise ValueError(f"{path}: expected an array of strings")
      elif field.name in _PRICE_KEYS:
        _price(value, path)
      elif field.name in {"context_tiers", "modes"}:
        if not isinstance(value, dict):
          raise ValueError(f"{path}: expected an object")
        for threshold, rates in value.items():
          if not isinstance(threshold, str) or not threshold:
            raise ValueError(f"{path}: expected named tiers")
          if field.name == "context_tiers":
            _positive_int(
                int(threshold) if threshold.isdecimal() else None,
                f"{path}.{threshold}",
            )
          if not isinstance(rates, dict) or not rates:
            raise ValueError(f"{path}.{threshold}: expected rates")
          for kind, amount in rates.items():
            if kind not in _PRICE_KEYS:
              raise ValueError(f"{path}.{threshold}.{kind}: unknown rate")
            _price(amount, f"{path}.{threshold}.{kind}")
  if pricing is not None and (pricing.input is None or pricing.output is None):
    raise ValueError("pricing: input and output rates are required")
  if pricing is not None and pricing.context_tiers:
    for threshold in pricing.context_tiers:
      if int(threshold) not in (200_000, 272_000):
        raise ValueError(
            f"pricing.context_tiers.{threshold}: unsupported pinned SDK tier"
        )
  _validate_advanced(advanced, "advanced")
  if (advanced.litellm or {}).get("register_costs") and pricing is None:
    raise ValueError("advanced.litellm.register_costs requires pricing")

  if (
      capabilities.max_input_tokens
      and capabilities.context_window
      and capabilities.max_input_tokens > capabilities.context_window
  ):
    raise ValueError("capabilities.max_input_tokens: exceeds context_window")
  if (
      capabilities.max_output_tokens
      and capabilities.context_window
      and capabilities.max_output_tokens > capabilities.context_window
  ):
    raise ValueError("capabilities.max_output_tokens: exceeds context_window")
  if (advanced.openclaw or {}).get("gateway_template") and (
      capabilities.context_window is None
      or capabilities.max_output_tokens is None
  ):
    raise ValueError(
        "advanced.openclaw.gateway_template requires context and output limits"
    )
  if (
      (advanced.openclaw or {}).get("gateway_template") and pricing is not None
  ) or (advanced.openclaw or {}).get("include_pricing"):
    for field_name in ("cache_read", "cache_write"):
      if pricing is None or getattr(pricing, field_name) is None:
        raise ValueError(
            f"pricing.{field_name}: derived OpenClaw gateway pricing requires"
            " input, output, cache_read and cache_write. Supply known rates"
            " or omit pricing; do not invent an unknown cache rate."
        )


def require_full_declaration(data: dict) -> None:
  """Every JSON configuration states its thinking and sampling facts.

  A reader of the file never has to know a default: both capability flags
  are explicit, a generation section is present, and a model that sends an
  effort declares the effort ladder it accepts as well as the level sent.
  """
  if not isinstance(data.get("generation"), dict):
    raise ValueError(
        "generation: section is required (declare {} when no request"
        " setting differs from the defaults)"
    )
  capabilities = data.get("capabilities")
  if not isinstance(capabilities, dict):
    raise ValueError("capabilities: section is required")
  for field in REQUIRED_CAPABILITIES:
    if type(capabilities.get(field)) is not bool:
      raise ValueError(
          f"capabilities.{field}: required; declare true or false explicitly"
      )
  if not capabilities["supports_thinking"]:
    return
  # It sends an effort unless it is a manual-budget model without one.
  if (
      capabilities.get("thinking_contract") != "manual_budget"
      or capabilities.get("thinking_effort_with_manual_budget") is True
  ):
    if capabilities.get("thinking_efforts") is None:
      raise ValueError(
          "capabilities.thinking_efforts: required for a thinking model that"
          " sends an effort; declare the provider's effort ladder"
      )
  elif capabilities.get("thinking_efforts") is not None:
    raise ValueError(
        "capabilities.thinking_efforts: a manual_budget model without"
        " thinking_effort_with_manual_budget accepts no effort"
    )


def with_default_declaration(data: dict) -> dict:
  """A configuration of an API provider, with what it leaves out filled in.

  Such a file states only what differs from the defaults of
  configs/_default.json. A value that the file states, also an explicit null,
  is kept as it is, and `require_full_declaration` then holds for the result.

  Whether a model reasons and whether it samples are filled in first, since
  they decide which other defaults apply: a model that does not reason gets
  no effort and no reasoning replay, and a manual-budget model, which sends a
  token budget, gets no effort. A vLLM configuration gets the defaults of
  configs/_vllm_default.json (see `_with_vllm_defaults`), and a document of
  any other provider is returned unchanged.
  """
  if data.get("provider") == "vllm":
    return _with_vllm_defaults(data)
  if data.get("provider") not in API_PROVIDERS:
    return data
  data = copy.deepcopy(data)
  for section in ("capabilities", "generation"):
    if data.get(section) is None:
      data[section] = {}
  capabilities = data["capabilities"]
  if not isinstance(capabilities, dict) or not isinstance(
      data["generation"], dict
  ):
    return data
  defaults = default_settings_for(data["provider"], default_settings())
  for flag in REQUIRED_CAPABILITIES:
    if flag in defaults["capabilities"]:
      capabilities.setdefault(flag, defaults["capabilities"][flag])
  reasons = capabilities.get("supports_thinking") is True
  if reasons and "thinking_contract" in defaults["capabilities"]:
    # The request format decides whether an effort is sent at all.
    capabilities.setdefault(
        "thinking_contract", defaults["capabilities"]["thinking_contract"]
    )
  sends_effort = reasons and (
      capabilities.get("thinking_contract") != "manual_budget"
      or capabilities.get("thinking_effort_with_manual_budget") is True
  )
  for section in ("capabilities", "generation"):
    for field, value in defaults[section].items():
      if field in _EFFORT_DEFAULTS and not sends_effort:
        continue
      if field in _REASONING_DEFAULTS and not reasons:
        continue
      data[section].setdefault(field, copy.deepcopy(value))
  return data


def _with_vllm_defaults(data: dict) -> dict:
  """A configuration of a model served with vLLM, with what it leaves out.

  The file states the facts that only its author knows: the repository, the
  context length and the parsers of the server, in the `deployment` section.
  Two settings follow from that section. The context window is the server's
  `max_model_len`, and the model reasons exactly when the server is given a
  `reasoning_parser`, which is what separates its reasoning from its answer.
  Everything else is a default of configs/_vllm_default.json. A value that
  the file states is kept as it is.
  """
  data = copy.deepcopy(data)
  for section in ("capabilities", "generation"):
    if data.get(section) is None:
      data[section] = {}
  capabilities = data["capabilities"]
  if not isinstance(capabilities, dict) or not isinstance(
      data["generation"], dict
  ):
    return data
  deployment = data.get("deployment")
  if isinstance(deployment, dict):
    served = deployment.get("max_model_len")
    # A stated limit above what the server serves is reported against the
    # server's length, which the file states, and not against a context
    # window that the file does not state.
    if type(served) is int and not any(
        type(capabilities.get(limit)) is int and capabilities[limit] > served
        for limit in ("max_input_tokens", "max_output_tokens")
    ):
      capabilities.setdefault("context_window", served)
    capabilities.setdefault(
        "supports_thinking", deployment.get("reasoning_parser") is not None
    )
  defaults = vllm_default_settings()
  for flag in REQUIRED_CAPABILITIES:
    if flag in defaults["capabilities"]:
      capabilities.setdefault(flag, defaults["capabilities"][flag])
  reasons = capabilities.get("supports_thinking") is True
  for section in ("capabilities", "generation"):
    for field, value in defaults[section].items():
      if field in _REASONING_DEFAULTS and not reasons:
        continue
      data[section].setdefault(field, copy.deepcopy(value))
  return data


def with_default_local_record(provider: str, record: dict) -> dict:
  """A local `models.json` record of an API provider, with the defaults.

  A local record is flat: the settings of the `capabilities` and `generation`
  sections are its top-level keys. It states what differs from the default
  settings and gets the rest by the rules of `with_default_declaration`, so
  that a record that only caps the output, for example, keeps the reasoning
  of the model. A record of another provider is returned unchanged.
  """
  if provider not in API_PROVIDERS:
    return record
  defaults = default_settings_for(provider, default_settings())
  section_of = {
      field: section
      for section in ("capabilities", "generation")
      for field in defaults[section]
  }
  # Stated values that decide which defaults apply.
  section_of.setdefault("thinking_contract", "capabilities")
  section_of["thinking_effort_with_manual_budget"] = "capabilities"
  declaration = {"provider": provider, "capabilities": {}, "generation": {}}
  for field, section in section_of.items():
    if field in record:
      declaration[section][field] = record[field]
  filled = with_default_declaration(declaration)
  result = dict(record)
  for section in ("capabilities", "generation"):
    for field, value in filled[section].items():
      result.setdefault(field, value)
  return result


def parse_section(name: str, data: object):
  """Construct and validate one typed section from JSON-compatible values."""
  kind = _SECTIONS[name]
  if not isinstance(data, dict):
    raise ValueError(f"{name}: expected an object")
  field_names = {field.name for field in fields(kind)}
  unknown = set(data) - field_names
  if unknown:
    key = sorted(unknown)[0]
    raise ValueError(f"{name}.{key}: unknown field")
  converted = {}
  for key, value in data.items():
    if key in _STRING_ARRAYS and value is not None:
      if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name}.{key}: expected an array of strings")
      converted[key] = tuple(value)
    else:
      converted[key] = value
  section = kind(**converted)
  return section


_PRICE_TO_POLICY = {
    "input": "input",
    "output": "output",
    "cache_read": "cacheRead",
    "cache_write": "cacheWrite",
}


def _catalog_price(pricing: ModelPricing) -> dict:
  return {
      key: getattr(pricing, key)
      for key in _PRICE_KEYS
      if getattr(pricing, key) is not None
  }


def _policy_price(pricing: ModelPricing) -> dict:
  return {
      output: getattr(pricing, field)
      for field, output in _PRICE_TO_POLICY.items()
      if getattr(pricing, field) is not None
  }


def _litellm_price(pricing: ModelPricing) -> dict:
  fields_by_rate = {
      "input": "input_cost_per_token",
      "output": "output_cost_per_token",
      "cache_read": "cache_read_input_token_cost",
      "cache_write": "cache_creation_input_token_cost",
  }
  result = {
      output: getattr(pricing, field) / 1_000_000
      for field, output in fields_by_rate.items()
      if getattr(pricing, field) is not None
  }
  tier = (pricing.context_tiers or {}).get("272000", {})
  for field, value in tier.items():
    result[fields_by_rate[field] + "_above_272k_tokens"] = value / 1_000_000
  return result


def project_runtime_fields(
    capabilities: ModelCapabilities,
    generation: ModelGeneration,
    pricing: Optional[ModelPricing],
    metadata: ModelMetadata,
    advanced: ModelAdvanced,
    *,
    provider: Optional[str] = None,
    name: Optional[str] = None,
) -> dict:
  """Project one declaration into the existing runtime ModelInfo contract."""
  validate_sections(capabilities, generation, pricing, metadata, advanced)
  if capabilities.supports_sampling is False:
    # A model that cannot sample never receives sampling parameters.
    generation = replace(generation, default_temperature=None)
  if provider is not None and name is not None:
    from multiverse.model_registry.provider_contracts import derive_advanced

    advanced = derive_advanced(
        provider, name, capabilities, generation, pricing, advanced
    )
    validate_sections(capabilities, generation, pricing, metadata, advanced)
  supports_thinking = bool(capabilities.supports_thinking)
  result = {
      field.name: copy.deepcopy(getattr(generation, field.name))
      for field in fields(ModelGeneration)
  }
  # The flat runtime record keeps one field per fact; the thinking capability
  # fields are read from their capabilities home.
  result["supports_thinking"] = supports_thinking
  result["thinking_efforts"] = capabilities.thinking_efforts
  result["thinking_contract"] = capabilities.thinking_contract
  result["thinking_effort_with_manual_budget"] = (
      capabilities.thinking_effort_with_manual_budget
  )
  result["replay_reasoning"] = replays_reasoning(provider, supports_thinking)
  result["supports_sampling"] = capabilities.supports_sampling is not False
  # Limits have one home: the declared capabilities are also the request caps.
  result["context_window"] = capabilities.context_window
  result["max_input_tokens"] = capabilities.max_input_tokens
  result["max_tokens"] = capabilities.max_output_tokens
  result["adaptive_thinking_required"] = capabilities.adaptive_thinking_required
  if result["betas"] is not None:
    result["betas"] = tuple(result["betas"])
  if result["thinking_efforts"] is not None:
    result["thinking_efforts"] = tuple(result["thinking_efforts"])

  catalog = copy.deepcopy((advanced.opencode or {}).get("catalog", {}))
  if metadata.display_name is not None:
    catalog["name"] = metadata.display_name
  if metadata.family is not None:
    catalog["family"] = metadata.family
  if metadata.release_date is not None:
    catalog["release_date"] = metadata.release_date
  if capabilities.attachment is not None:
    catalog["attachment"] = capabilities.attachment
  catalog["reasoning"] = supports_thinking
  if capabilities.supports_sampling is not None:
    catalog["temperature"] = capabilities.supports_sampling
  modalities = {}
  if capabilities.input_modalities is not None:
    modalities["input"] = list(capabilities.input_modalities)
    # Every registered model outputs text unless it declares otherwise.
    modalities["output"] = list(capabilities.output_modalities or ("text",))
  elif capabilities.output_modalities is not None:
    modalities["output"] = list(capabilities.output_modalities)
  if modalities:
    catalog["modalities"] = modalities
  if pricing is not None:
    if "200000" in (pricing.context_tiers or {}):
      catalog.setdefault("cost", _catalog_price(pricing))[
          "context_over_200k"
      ] = copy.deepcopy(pricing.context_tiers["200000"])
    if pricing.modes:
      experimental = catalog.get("experimental")
      if not isinstance(experimental, dict):
        raise ValueError(
            "advanced.opencode.catalog.experimental: expected an object"
        )
      modes = experimental.get("modes")
      if not isinstance(modes, dict):
        raise ValueError(
            "advanced.opencode.catalog.experimental.modes: expected an object"
        )
      for mode, rates in pricing.modes.items():
        mode_data = modes.get(mode)
        if not isinstance(mode_data, dict):
          raise ValueError(
              f"advanced.opencode.catalog.experimental.modes.{mode}: missing"
          )
        mode_data["cost"] = copy.deepcopy(rates)
  result["opencode_catalog"] = catalog or None
  result["catalog_cost"] = (
      _policy_price(pricing) if pricing is not None else None
  )
  opencode = advanced.opencode or {}
  options = copy.deepcopy(opencode.get("options"))
  if options is not None and generation.thinking_level is not None:
    options["reasoningEffort"] = generation.thinking_level.lower()
  result["opencode_options"] = options
  result["opencode_small_options"] = copy.deepcopy(
      opencode.get("auxiliary_options")
  )

  gateway = advanced.openclaw or {}
  result["openclaw_gateway_template"] = gateway.get("gateway_template")
  contract = {}
  if "api" in gateway:
    contract["api"] = gateway["api"]
  if "base_url" in gateway:
    contract["baseUrl"] = gateway["base_url"]
  if gateway.get("include_reasoning"):
    contract["reasoning"] = supports_thinking
  if gateway.get("include_input_modalities"):
    if capabilities.input_modalities is None:
      raise ValueError(
          "advanced.openclaw.include_input_modalities requires"
          " capabilities.input_modalities"
      )
    contract["input"] = [
        mode
        for mode in capabilities.input_modalities
        if mode in {"text", "image"}
    ]
  if gateway.get("include_pricing"):
    if pricing is None:
      raise ValueError("advanced.openclaw.include_pricing requires pricing")
    contract["cost"] = _policy_price(pricing)
  if gateway.get("use_capability_context"):
    if capabilities.context_window is None:
      raise ValueError(
          "advanced.openclaw.use_capability_context requires"
          " capabilities.context_window"
      )
    contract["contextWindow"] = capabilities.context_window
  if gateway.get("include_context_tokens"):
    if capabilities.context_window is None:
      raise ValueError(
          "advanced.openclaw.include_context_tokens requires"
          " capabilities.context_window"
      )
    contract["contextTokens"] = (
        capabilities.max_input_tokens or capabilities.context_window
    )
  if gateway.get("use_capability_output"):
    if capabilities.max_output_tokens is None:
      raise ValueError(
          "advanced.openclaw.use_capability_output requires"
          " capabilities.max_output_tokens"
      )
    contract["maxTokens"] = capabilities.max_output_tokens
  result["openclaw_gateway_contract"] = contract or None
  result["hermes_adaptive_guard_prefix"] = (advanced.hermes or {}).get(
      "adaptive_guard_prefix"
  )
  litellm = advanced.litellm or {}
  result["litellm_reasoning_registration"] = bool(
      litellm.get("register_reasoning", False)
  )
  result["litellm_model_registration"] = (
      _litellm_price(pricing)
      if pricing is not None and litellm.get("register_costs")
      else None
  )
  result["harness_options"] = {
      harness: copy.deepcopy(getattr(advanced, harness)["options"])
      for harness in ("openclaw", "hermes", "openhands")
      if (getattr(advanced, harness) or {}).get("options")
  } or None
  return result
