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

"""Project model declarations into per-run harness configuration.

Launchers deliver these values to their containers. No committed generated
files or external catalog are required, and these builders never write files.
"""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Optional

from multiverse.model_registry.harness_options import merge_options
from multiverse.model_registry.model_config import _HERMES_ANTICIPATED_ADAPTIVE_ONLY_PREFIXES
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelInfo

# Bumped only when the schema changes shape; consumers tolerate unknown keys.
MODEL_POLICY_VERSION = 1
HERMES_POLICY_VERSION = 1


class ModelArtifactError(ValueError):
  """A registration cannot be projected into a harness artifact or policy."""


def _validate_opencode_row(model_id: str, row: dict) -> None:
  """Reject rows OpenCode would silently read as zero-limit defaults."""
  if not isinstance(row, dict):
    raise ModelArtifactError(f"{model_id}: opencode_catalog must be an object")
  limit = row.get("limit") or {}
  if not isinstance(limit, dict):
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog.limit must be an object"
    )
  if not (isinstance(limit.get("context"), int) and limit["context"] > 0):
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog needs limit.context > 0"
    )
  if not (isinstance(limit.get("output"), int) and limit["output"] > 0):
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog needs limit.output > 0"
    )
  if row.get("tool_call") is not True:
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog must set tool_call=true"
    )
  modalities = row.get("modalities") or {}
  if not isinstance(modalities, dict):
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog.modalities must be an object"
    )
  for direction in ("input", "output"):
    values = modalities.get(direction) or []
    if not isinstance(values, list) or "text" not in values:
      raise ModelArtifactError(
          f"{model_id}: opencode_catalog needs 'text' in modalities.{direction}"
      )
  for field in ("name", "reasoning", "temperature", "attachment"):
    if field not in row:
      raise ModelArtifactError(
          f"{model_id}: opencode_catalog is missing {field!r}"
      )
  if not isinstance(row["name"], str) or not row["name"].strip():
    raise ModelArtifactError(
        f"{model_id}: opencode_catalog.name must be non-empty"
    )
  for field in ("reasoning", "temperature", "attachment"):
    if not isinstance(row[field], bool):
      raise ModelArtifactError(
          f"{model_id}: opencode_catalog.{field} must be boolean"
      )


def _opencode_registration_defaults(info: ModelInfo) -> dict:
  """Project registration fields into defaults shared by OpenCode rows."""
  row = {
      "id": info.name,
      "name": info.name,
      "family": info.provider,
      "attachment": False,
      "reasoning": bool(info.supports_thinking),
      "temperature": bool(info.supports_sampling),
      "tool_call": True,
      "modalities": {"input": ["text"], "output": ["text"]},
  }
  limits = {}
  if info.context_window is not None:
    limits["context"] = info.context_window
  if info.max_tokens is not None:
    limits["output"] = info.max_tokens
  if info.max_input_tokens is not None:
    limits["input"] = info.max_input_tokens
  if limits:
    row["limit"] = limits
  if info.catalog_cost:
    cost = {}
    for source, value in info.catalog_cost.items():
      mapped = _OPENCODE_COST_KEY_MAP.get(source)
      if mapped is not None:
        cost[mapped] = value
    if cost:
      row["cost"] = cost
  return row


# catalog_cost is provider-neutral; OpenCode's row uses snake_case cost keys.
# Accept both the catalog_cost spelling and the OpenCode spelling so a
# registration can declare either.
_OPENCODE_COST_KEY_MAP = {
    "input": "input",
    "output": "output",
    "cacheRead": "cache_read",
    "cacheWrite": "cache_write",
    "cache_read": "cache_read",
    "cache_write": "cache_write",
}


def _synthesize_opencode_row(
    info: ModelInfo, *, requested: bool = False
) -> dict:
  """Complete a catalog row from the shared settings projection.

  Built-in JSON authors limits, modalities, and pricing in shared sections.
  The projected catalog carries only metadata that the shared schema cannot
  express, such as experimental mode options.
  """
  overrides = info.opencode_catalog
  if overrides is None:
    overrides = {}
  if not isinstance(overrides, dict):
    raise ModelArtifactError(f"{info.name}: opencode_catalog must be an object")
  row = merge_options(_opencode_registration_defaults(info), overrides)
  if row.get("id") != info.name:
    raise ModelArtifactError(
        f"{info.name}: opencode_catalog id {row.get('id')!r} does not match"
        " the registered model name"
    )
  limit = row.get("limit") or {}
  if not isinstance(limit, dict) or not all(
      isinstance(limit.get(field), int) and limit[field] > 0
      for field in ("context", "output")
  ):
    raise ModelArtifactError(
        f"{info.name}: missing OpenCode metadata. Declare"
        " capabilities.context_window and capabilities.max_output_tokens in"
        " its JSON configuration so its runtime catalog row can be generated."
    )
  _validate_opencode_row(info.name, row)
  if requested:
    # OpenCode adds its own thinking request for any row marked
    # ``reasoning``. For the selected model the flag is whether we request
    # thinking (``supports_thinking``), not the advertised capability, so a
    # model the registry does not declare thinking gets no thinking config.
    row["reasoning"] = bool(info.supports_thinking)
  return row


def build_opencode_catalog(
    *, selected_model: Optional[ModelInfo] = None
) -> dict:
  """Build the run's OpenCode catalog from declarations, without upstream I/O.

  Incomplete unrelated records may still be useful to native clients. Only
  the selected model is required to be usable by OpenCode; its variant wins
  over the primary registration for the same provider/model identity.
  """
  from multiverse.model_registry.provider_contracts import OPENCODE_PROVIDERS

  catalog = {
      provider: {"id": provider, **deepcopy(contract), "models": {}}
      for provider, contract in OPENCODE_PROVIDERS.items()
  }
  if selected_model is not None and selected_model.transport == "vllm":
    # Its endpoint and scoped key are supplied by the per-run configuration.
    catalog["vllm"] = {
        "id": "vllm",
        "name": "vLLM",
        "npm": "@ai-sdk/openai-compatible",
        "env": [],
        "models": {},
    }
  for info in _policy_records(selected_model):
    if info.provider not in catalog:
      if info is selected_model:
        raise ModelArtifactError(
            f"{info.name}: unsupported OpenCode provider {info.provider!r}"
        )
      continue
    models = catalog[info.provider]["models"]
    try:
      models[info.name] = _synthesize_opencode_row(
          info, requested=info is selected_model
      )
    except ModelArtifactError:
      if info is selected_model:
        raise
  return catalog


def _opencode_runtime_row(row: dict) -> Optional[dict]:
  """Adapt catalog metadata to OpenCode's stricter config-file schema."""
  row = deepcopy(row)
  if isinstance(row.get("experimental"), dict):
    # models.dev stores optional mode metadata here, but opencode.json accepts
    # only a boolean. Keep that metadata in the generated catalog; sending it
    # in the selected-model config prevents the entire server from starting.
    row.pop("experimental")
  return row or None


def selected_opencode_catalog_row(info: ModelInfo) -> dict:
  """Expose the same declared row through OpenCode's config-file schema."""
  row = _synthesize_opencode_row(info, requested=True)
  return _opencode_runtime_row(row)


def _policy_records(
    selected_model: Optional[ModelInfo] = None,
) -> list[ModelInfo]:
  """Primary declarations per wire identity, overridden by the selected variant."""
  records = {}
  # The loader inserts a document's primary declaration before its variants.
  # Unselected variants must not compete for one runtime catalog entry.
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.transport != "vllm":
      records.setdefault((info.provider, info.name), info)
  if selected_model is not None:
    records[(selected_model.provider, selected_model.name)] = selected_model
  return list(records.values())


def build_model_policy(*, selected_model=None) -> dict:
  """Per-model request-shaping facts for runtimes we patch but do not own.

  OpenCode's ``transform.ts`` and the OpenClaw gateway decide whether a model
  accepts sampling parameters, which reasoning-effort rungs it exposes, and --
  for a model the gateway's baked catalog predates -- its context window,
  output cap and cost. Runtime patches look up those decisions in this
  projection of the model registrations instead of naming individual models.

  Keyed by the model's BARE name -- the last ``/``-separated segment of its
  wire id. Every consumer looks a model up by taking that last segment, because
  each runtime hands it a different id shape for the same model
  (``gemini-3.8-flash``, ``google/gemini-3.8-flash``,
  ``openrouter/z-ai/glm-5.2``). Keying by the full wire id would silently miss
  every OpenRouter model, whose id is itself ``vendor/model``. ``wireId`` is
  emitted only when it differs from the key, so the file stays self-describing
  without restating the common case.

  Only models whose behavior differs from their provider family's default are
  emitted: a record here means "this model needs something non-standard", so an
  empty lookup is a safe fall-through to the runtime's own logic.
  """
  models: dict[str, dict] = {}
  # vLLM main and auxiliary calls share one endpoint/model. Sending unrelated
  # provider policies can collide with its served name in the pinned readers.
  records = (
      [selected_model]
      if selected_model is not None and selected_model.transport == "vllm"
      else _policy_records(selected_model)
  )
  for info in records:
    entry: dict = {}
    if info.transport == "vllm":
      # OpenCode's Qwen default is 0.55. The selected JSON contract must win,
      # including zero and null (omit temperature) values.
      entry["defaultTemperature"] = info.default_temperature
    # Declared only when False: the runtimes' default is to send sampling
    # params, and an entry asserting the default would be noise.
    if not info.supports_sampling:
      entry["supportsSampling"] = False
    if info.thinking_efforts:
      entry["thinkingEfforts"] = list(info.thinking_efforts)
    # The OpenClaw gateway serves a model its baked catalog predates by cloning
    # a template family and patching the contract onto it. Without the
    # contract it falls back to a ~200k default window and compacts ~5x early.
    if info.openclaw_gateway_template:
      entry["gatewayTemplate"] = info.openclaw_gateway_template
      # An explicit gateway contract wins over the model's default limits.
      override = info.openclaw_gateway_contract or {}
      context_window = override.get("contextWindow", info.context_window)
      max_tokens = override.get("maxTokens", info.max_tokens)
      if context_window is not None:
        entry["contextWindow"] = context_window
      if max_tokens is not None:
        entry["maxTokens"] = max_tokens
      entry["reasoning"] = bool(info.supports_thinking)
      if info.catalog_cost:
        entry["cost"] = dict(info.catalog_cost)
      # Any remaining declared contract field (api, baseUrl, cost, input,
      # contextTokens) is passed through verbatim -- the gateway patches the
      # whole row onto the cloned template. Dropping one silently reverts that
      # field to the runtime's default, which for `cost` means no pricing at
      # all rather than an obviously wrong value.
      for field, value in override.items():
        if field in ("contextWindow", "maxTokens"):
          continue
        if isinstance(value, dict):
          entry[field] = dict(value)
        elif isinstance(value, (list, tuple)):
          entry[field] = list(value)
        else:
          entry[field] = value
    # OpenCode's auxiliary-model call site, passed verbatim.
    if info.opencode_small_options:
      entry["smallOptions"] = dict(info.opencode_small_options)
    # Anthropic request shape: the gateway and the vendored pi-ai bundle both
    # decide adaptive-vs-budget thinking from a hardcoded id list unless told.
    if info.provider == "anthropic" and info.thinking_contract == "adaptive":
      entry["adaptiveThinking"] = (
          "required" if info.adaptive_thinking_required else "supported"
      )
    if not entry:
      continue
    entry["provider"] = info.provider
    key = info.name.rsplit("/", 1)[-1].lower()
    if key != info.name:
      entry["wireId"] = info.name
    previous = models.get(key)
    if previous is not None and previous != entry:
      raise ModelArtifactError(
          f"{info.name}: conflicting request-shaping policy for lookup key"
          f" {key!r}: {previous['provider']}/{previous.get('wireId', key)}"
          f" and {info.provider}/{info.name}. The pinned harness policy"
          " requires distinct bare model names across providers."
      )
    models[key] = entry
  return {
      "version": MODEL_POLICY_VERSION,
      "models": {name: models[name] for name in sorted(models)},
  }


def model_policy_env(selected_model=None) -> str:
  """The request-shaping policy as compact JSON for MULTIVERSE_MODEL_POLICY.

  Shared by the OpenCode and OpenClaw backends. Raises ModelArtifactError when
  the policy cannot be built, so callers fail before inference instead of
  silently dropping a selected model's request shaping.
  """
  return json.dumps(
      build_model_policy(selected_model=selected_model), separators=(",", ":")
  )


def setup_model_policy_env(
    selected_model, *, error_kind: str, phase: str
) -> str:
  """`model_policy_env`, reporting an unbuildable policy as a setup failure.

  The JSON-only images require an explicit runtime policy, so there is no
  fallback to the policy baked into the image.
  """
  from multiverse.exceptions import SetupInfrastructureError

  try:
    return model_policy_env(selected_model)
  except ModelArtifactError as error:
    raise SetupInfrastructureError(
        error_kind=error_kind, phase=phase, detail=str(error)
    ) from error


def build_hermes_policy(*, selected_model=None) -> dict:
  """The enum-derived model facts the in-container Hermes patches need.

  ``adaptive_only_claude_prefixes`` is the union of every registered model's
  ``advanced.hermes.adaptive_guard_prefix`` (in registry order) and the
  anticipatory prefixes for families with no enum member yet, so a new
  adaptive-only Claude model flows in from its registration alone.
  ``trusted_openrouter_reasoning_models`` lists the bare OpenRouter wire ids
  (``vendor/model``, the form Hermes sees at runtime) of every registered
  reasoning-capable OpenRouter model, in registry order and
  de-duplicated. ``no_sampling_google_models`` lists the Gemini wire names that
  declare ``supports_sampling=False``; the native-adapter patch strips
  temperature/top_p/top_k for exactly those, so a new no-sampling Flash release
  is covered by its registration instead of a hand-edited literal inside the
  container. All three read the live ``MODEL_CONFIGS`` at launch.
  """
  adaptive_prefixes: list[str] = []
  trusted_openrouter: list[str] = []
  no_sampling_google: list[str] = []
  model_contracts = {}
  records = _policy_records(selected_model)
  for info in records:
    # Every registered Anthropic contract reaches Hermes, including one with
    # no declared output or context limit. Without it, Hermes picks the
    # thinking request shape from the model name. A missing max_tokens keeps
    # Hermes's own output cap.
    if info.provider == "anthropic" and info.provider_contract_version >= 2:
      model_contracts[info.name] = {
          "enabled": info.supports_thinking,
          "contract": info.thinking_contract,
          "budget_tokens": info.thinking_budget_tokens,
          "effort_with_budget": info.thinking_effort_with_manual_budget,
          "max_tokens": info.max_tokens,
      }
    prefix = info.hermes_adaptive_guard_prefix
    if prefix and prefix not in adaptive_prefixes:
      adaptive_prefixes.append(prefix)
    if info.provider == "openrouter" and info.supports_thinking:
      if info.name not in trusted_openrouter:
        trusted_openrouter.append(info.name)
    if info.provider == "google" and not info.supports_sampling:
      if info.name not in no_sampling_google:
        no_sampling_google.append(info.name)
  for prefix in _HERMES_ANTICIPATED_ADAPTIVE_ONLY_PREFIXES:
    if prefix not in adaptive_prefixes:
      adaptive_prefixes.append(prefix)
  # The selected model's registry temperature (None: no sampling) on every
  # Hermes request (multiverse_hermes_patches/sampling_policy.py).
  model_sampling = (
      {selected_model.name: selected_model.request_temperature()}
      if selected_model is not None
      else {}
  )
  non_thinking = (
      [selected_model.name]
      if selected_model is not None and not selected_model.supports_thinking
      else []
  )
  return {
      "version": HERMES_POLICY_VERSION,
      "adaptive_only_claude_prefixes": adaptive_prefixes,
      "trusted_openrouter_reasoning_models": trusted_openrouter,
      "no_sampling_google_models": no_sampling_google,
      **({"model_contracts": model_contracts} if model_contracts else {}),
      **({"model_sampling": model_sampling} if model_sampling else {}),
      **({"non_thinking_models": non_thinking} if non_thinking else {}),
  }
