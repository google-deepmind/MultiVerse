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

"""Read the model policy supplied by the repository launcher at startup.

The Hermes environment cannot import multiverse. The launcher serializes its
validated declarations instead; there is no baked fallback model registry.
"""

from __future__ import annotations

import json
import os

RUNTIME_POLICY_ENV = "MULTIVERSE_HERMES_MODEL_POLICY"
# Optional ``google_thinking_levels`` maps the selected Google thinking model to
# its registry-declared Gemini level. Optional ``model_sampling`` maps the
# selected model to its registry temperature (null: no sampling parameters).
# Optional ``non_thinking_models`` lists the selected model when the registry
# does not declare it thinking-capable: it gets no thinking configuration.
GEMINI_THINKING_LEVELS = ("minimal", "low", "medium", "high")
_POLICY_KEYS = (
    "adaptive_only_claude_prefixes",
    "trusted_openrouter_reasoning_models",
    "no_sampling_google_models",
)


def _validate(policy: object) -> dict:
  if not isinstance(policy, dict) or policy.get("version") != 1:
    raise ValueError("Hermes model policy requires version 1")
  for key in _POLICY_KEYS:
    values = policy.get(key)
    if not isinstance(values, list) or any(
        not isinstance(value, str) or not value.strip() for value in values
    ):
      raise ValueError(f"Hermes model policy has invalid {key}")
  levels = policy.get("google_thinking_levels", {})
  if not isinstance(levels, dict) or any(
      not isinstance(name, str)
      or not name.strip()
      or level not in GEMINI_THINKING_LEVELS
      for name, level in levels.items()
  ):
    raise ValueError("Hermes model policy has invalid google_thinking_levels")
  sampling = policy.get("model_sampling", {})
  if not isinstance(sampling, dict) or any(
      not isinstance(name, str)
      or not name.strip()
      or not (
          temperature is None
          or (type(temperature) in (int, float) and 0 <= temperature <= 2)
      )
      for name, temperature in sampling.items()
  ):
    raise ValueError("Hermes model policy has invalid model_sampling")
  non_thinking = policy.get("non_thinking_models", [])
  if not isinstance(non_thinking, list) or any(
      not isinstance(name, str) or not name.strip() for name in non_thinking
  ):
    raise ValueError("Hermes model policy has invalid non_thinking_models")
  contracts = policy.get("model_contracts", {})
  if not isinstance(contracts, dict):
    raise ValueError("Hermes model policy has invalid model_contracts")
  for name, contract in contracts.items():
    if not isinstance(name, str) or not isinstance(contract, dict):
      raise ValueError("Hermes model policy has invalid model_contracts entry")
    if type(contract.get("enabled")) is not bool or contract.get(
        "contract"
    ) not in (None, "adaptive", "manual_budget"):
      raise ValueError(f"Hermes model policy has invalid contract for {name}")
    maximum = contract.get("max_tokens")
    if maximum is not None and (type(maximum) is not int or maximum <= 0):
      raise ValueError(f"Hermes model policy has invalid max_tokens for {name}")
    if contract.get("contract") == "manual_budget":
      budget, maximum = contract.get("budget_tokens"), contract.get(
          "max_tokens"
      )
      if (
          type(budget) is not int
          or type(maximum) is not int
          or not 0 < budget < maximum
      ):
        raise ValueError(f"Hermes model policy has invalid budget for {name}")
  return policy


def _load() -> dict:
  runtime = os.environ.get(RUNTIME_POLICY_ENV)
  if runtime is not None:
    try:
      return _validate(json.loads(runtime))
    except (ValueError, TypeError) as error:
      # site.py catches ordinary Exception subclasses while processing a
      # .pth line, prints a warning, then continues with the remaining startup
      # imports. This hook runs before toolset_lockdown, so an invalid policy
      # must escape that handler and terminate interpreter startup.
      raise SystemExit(
          f"Invalid {RUNTIME_POLICY_ENV}; refusing Hermes startup: {error}"
      ) from error
  raise SystemExit(
      f"Missing {RUNTIME_POLICY_ENV}; start Hermes through the repository"
      " launcher"
  )


_POLICY = _load()


def model_contract(model: str):
  """Exact selected-model declarations take precedence over prefix fallbacks."""
  bare = model.removeprefix("anthropic/")
  return _POLICY.get("model_contracts", {}).get(bare)


def google_thinking_level(model: str):
  """The registry-declared Gemini thinkingLevel for the model, else None."""
  bare = str(model or "").strip().removeprefix("google/")
  return _POLICY.get("google_thinking_levels", {}).get(bare)


def declares_no_thinking(model: str) -> bool:
  """Whether the registry declares the selected model not thinking-capable."""
  names = _POLICY.get("non_thinking_models", [])
  bare = str(model or "").strip()
  return bare in names or bare.split("/", 1)[-1] in names


def model_sampling(model: str) -> tuple:
  """(declared, temperature) for the selected model; None means no sampling."""
  sampling = _POLICY.get("model_sampling", {})
  for name in (model, model.split("/", 1)[-1]):
    if name in sampling:
      return True, sampling[name]
  return False, None


def policy_entries(key: str) -> tuple:
  """The required generated policy entry as model names or family prefixes."""
  if key not in _POLICY_KEYS:
    raise SystemExit(f"Unknown Hermes model policy key {key!r}")
  values = _POLICY.get(key)
  if not isinstance(values, list):
    raise SystemExit(f"Hermes model policy has invalid {key}")
  if any(not isinstance(value, str) or not value.strip() for value in values):
    raise SystemExit(f"Hermes model policy has invalid {key}")
  return tuple(values)
