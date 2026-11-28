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

"""The OpenClaw thinking level comes from the selected registration.

The pinned gateway decides a Gemini request's ``thinkingLevel`` from an id
pattern unless the Google policy entry carries ``thinkingEfforts``; a model
that matches neither got ``includeThoughts`` alone (the provider's default
effort). Its ``thinkingDefault`` was also a constant ``high``, so a LOW variant
ran HIGH. Both must follow the registration, never the model's name.
"""

from dataclasses import replace
import json

import pytest

from multiverse.harnesses.openclaw.backend import _build_config_set_commands
from multiverse.harnesses.openclaw.backend import _model_policy_env
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import allowed_thinking_efforts
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration

# The registry's ladder for a Google thinking model that declares none.
_GEMINI_LEVELS = list(allowed_thinking_efforts("google", None))
_NO_LEVEL = "must declare thinking_level"


def _example(filename):
  """The record of one file in configs/examples/."""
  path = MODEL_CONFIG_DIR / "examples" / filename
  ((_, registration),) = _load_model_registrations(path.parent, paths=[path])
  return registration.to_model_info()


# Every built-in configuration of a native provider declares thinking. The
# two examples without it cover a record that does not.
_NON_THINKING_NATIVE = [
    _example("openai-standard.json"),
    _example("anthropic-standard.json"),
]


def _manual_budget(info):
  return (
      info.provider == "anthropic"
      and info.thinking_contract == "manual_budget"
      and info.thinking_budget_tokens is not None
  )


def _missing_level(info):
  """A thinking registration without a level is a launch error (no default).

  A manual-budget Claude registration declares a budget instead.
  """
  return (
      info.supports_thinking
      and not info.thinking_level
      and not _manual_budget(info)
  )


_CAPABILITY_FIELDS = ("supports_thinking", "thinking_efforts")


def _google(name, **settings):
  capabilities = {
      key: settings.pop(key) for key in _CAPABILITY_FIELDS if key in settings
  }
  return ModelRegistration(
      alias=name.replace("-", "_").replace(".", "_"),
      name=name,
      provider="google",
      capabilities=ModelCapabilities(
          supports_sampling=False,
          context_window=1_048_576,
          max_output_tokens=65_536,
          **capabilities,
      ),
      generation=ModelGeneration(**settings),
  ).to_model_info()


def _thinking_default(info, model=None):
  commands = _build_config_set_commands(
      port=18789,
      token="t",
      model=model or f"{info.provider}/{info.name}",
      turn_deadline_seconds=900,
      model_info=info,
      vllm_base_url=(
          "http://vllm:8000/v1" if info.transport == "vllm" else None
      ),
  )
  values = [
      command.split()[-1]
      for command in commands
      if isinstance(command, str)
      and command.startswith("config set agents.defaults.thinkingDefault ")
  ]
  assert len(values) == 1, values
  return values[0]


def _entry(info):
  policy = json.loads(_model_policy_env(info))
  return policy["models"].get(info.name.rsplit("/", 1)[-1].lower())


# --- thinkingDefault ---------------------------------------------------------


def test_low_variant_runs_low_not_high():
  info = _google("gemini-5-test", supports_thinking=True, thinking_level="LOW")
  assert _thinking_default(info) == "low"


@pytest.mark.parametrize("level", ["minimal", "low", "medium", "high"])
def test_declared_level_is_the_thinking_default(level):
  info = _google(
      "gemini-5-test",
      supports_thinking=True,
      thinking_level=level.upper(),
      thinking_efforts=("minimal", "low", "medium", "high"),
  )
  assert _thinking_default(info) == level


@pytest.mark.parametrize("level", ["xhigh", "max"])
def test_declared_top_rung_is_the_thinking_default(level):
  base = next(
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.name == "gpt-6.1-sol"
  )
  assert _thinking_default(replace(base, thinking_level=level.upper())) == level


def test_thinking_model_without_a_level_is_refused_at_launch():
  # The registry refuses this registration too; the launcher does not rely
  # on it, so bypass the record's own validation to reach the backstop.
  info = _google("gemini-5-test", supports_thinking=True, thinking_level="HIGH")
  object.__setattr__(info, "thinking_level", None)
  with pytest.raises(ValueError, match=_NO_LEVEL):
    _thinking_default(info)
  with pytest.raises(ValueError, match=_NO_LEVEL):
    _model_policy_env(info)


def test_non_thinking_model_disables_thinking():
  info = _google("gemini-5-test", supports_thinking=False)
  assert _thinking_default(info) == "off"


def test_unregistered_model_gets_no_assumed_thinking_level():
  commands = _build_config_set_commands(
      port=18789, token="t", model="m", turn_deadline_seconds=900
  )
  assert not any(
      isinstance(command, str) and "agents.defaults.thinkingDefault" in command
      for command in commands
  )


def test_level_outside_openclaw_vocabulary_fails_setup():
  # Refused before any config is written (by the shared effort gate).
  with pytest.raises(ValueError, match="DYNAMIC"):
    _thinking_default(
        replace(
            _google(
                "gemini-5-test", supports_thinking=True, thinking_level="HIGH"
            ),
            thinking_level="DYNAMIC",
        )
    )


@pytest.mark.parametrize(
    "info",
    list(ModelConfig.MODEL_CONFIGS.values()),
    ids=[str(key) for key in ModelConfig.MODEL_CONFIGS],
)
def test_every_registration_projects_its_own_level(info):
  if _missing_level(info):
    with pytest.raises(ValueError, match=_NO_LEVEL):
      _thinking_default(info)
    return
  if not info.supports_thinking:
    expected = "off"
  elif _manual_budget(info) and not info.thinking_level:
    expected = "high"  # only switches thinking on; the budget is pinned
  else:
    expected = info.thinking_level.strip().lower()
  assert _thinking_default(info) == expected


# --- Google thinking-level policy --------------------------------------------


def test_google_thinking_model_without_ladder_gets_a_thinking_level_ladder():
  """The audit's case: no name pattern and no declared ladder."""
  info = _google("gemini-5-test", supports_thinking=True, thinking_level="HIGH")
  entry = _entry(info)
  assert entry is not None
  assert entry["provider"] == "google"
  assert entry["thinkingEfforts"] == _GEMINI_LEVELS
  # Existing request shaping is kept.
  assert entry["supportsSampling"] is False


def test_google_thinking_model_with_sampling_gets_an_entry():
  info = replace(
      _google("gemini-5-test", supports_thinking=True, thinking_level="HIGH"),
      supports_sampling=True,
      default_temperature=None,
      openclaw_gateway_template=None,
  )
  # Nothing else about this model is non-standard, so the shared projection
  # has no entry for it at all.
  assert (
      "gemini-5-test" not in build_model_policy(selected_model=info)["models"]
  )
  entry = _entry(info)
  assert entry == {
      "provider": "google",
      "reasoning": True,
      "thinkingEfforts": _GEMINI_LEVELS,
      "thinkingLevel": "high",
  }


def test_declared_ladder_is_not_widened():
  info = _google(
      "gemini-5-test",
      supports_thinking=True,
      thinking_level="HIGH",
      thinking_efforts=("low", "medium", "high"),
  )
  assert _entry(info)["thinkingEfforts"] == ["low", "medium", "high"]


def test_non_thinking_google_model_gets_no_ladder():
  info = _google("gemini-5-test", supports_thinking=False)
  assert "thinkingEfforts" not in (_entry(info) or {})


@pytest.mark.parametrize(
    "info",
    [
        info
        for info in ModelConfig.MODEL_CONFIGS.values()
        if info.provider in ("google", "anthropic", "openai")
    ]
    + _NON_THINKING_NATIVE,
    ids=lambda info: f"{info.provider}/{info.name}",
)
def test_native_registration_declares_whether_it_thinks(info):
  """The gateway catalog's own flag must not decide whether thinking is sent.

  A record that does not declare thinking (the two examples without it) gets
  reasoning=false, so the gateway sends no thinking config at all -- not an
  off/minimal mapping.
  """
  if _missing_level(info):
    return  # refused at launch; see test_every_registration_projects_...
  assert _entry(info)["reasoning"] is bool(info.supports_thinking)


def test_non_native_providers_get_no_reasoning_override():
  """Their catalog rows already come from the registration."""
  for info in ModelConfig.MODEL_CONFIGS.values():
    if info.provider in ("google", "anthropic", "openai") or _missing_level(
        info
    ):
      continue
    shared = build_model_policy(selected_model=info)["models"].get(
        info.name.rsplit("/", 1)[-1].lower(), {}
    )
    assert (_entry(info) or {}).get("reasoning") == shared.get("reasoning")


@pytest.mark.parametrize("level", ["LOW", "MEDIUM", "HIGH"])
def test_compaction_level_is_the_selected_level(level):
  info = _google("gemini-5-test", supports_thinking=True, thinking_level=level)
  assert _entry(info)["thinkingLevel"] == level.lower()


def test_compaction_temperature_follows_sampling():
  sampling = replace(
      _google("gemini-5-test", supports_thinking=True, thinking_level="LOW"),
      supports_sampling=True,
      default_temperature=0.3,
  )
  assert _entry(sampling)["requestTemperature"] == 0.3
  no_sampling = _google(
      "gemini-5-test", supports_thinking=True, thinking_level="LOW"
  )
  assert "requestTemperature" not in _entry(no_sampling)


def test_non_thinking_model_has_no_compaction_level():
  assert "thinkingLevel" not in (
      _entry(_google("gemini-5-test", supports_thinking=False)) or {}
  )


def _expected_temperature(info):
  if (
      info.supports_sampling
      and info.default_temperature is not None
      and not (info.provider == "anthropic" and info.supports_thinking)
  ):
    return info.default_temperature
  return None


def _expected_additions(info):
  additions = {}
  if info.supports_thinking:
    additions["thinkingLevel"] = (
        info.thinking_level.lower() if info.thinking_level else "high"
    )
  if _expected_temperature(info) is not None:
    additions["requestTemperature"] = _expected_temperature(info)
  if info.supports_thinking and _manual_budget(info):
    additions["thinkingBudgetTokens"] = info.thinking_budget_tokens
    additions["requestMaxTokens"] = info.max_tokens
    additions["effortWithBudget"] = bool(
        info.thinking_effort_with_manual_budget
    )
  if info.provider not in ("google", "anthropic", "openai"):
    return additions
  additions["reasoning"] = bool(info.supports_thinking)
  if (
      info.provider == "google"
      and info.supports_thinking
      and not info.thinking_efforts
  ):
    additions["thinkingEfforts"] = _GEMINI_LEVELS
  if info.provider == "anthropic":
    additions["preserveThinking"] = bool(
        info.supports_thinking and info.thinking_contract is not None
    )
  return additions


@pytest.mark.parametrize(
    "info",
    list(ModelConfig.MODEL_CONFIGS.values()),
    ids=[str(key) for key in ModelConfig.MODEL_CONFIGS],
)
def test_every_registration_gets_only_its_openclaw_additions(info):
  if _missing_level(info):
    with pytest.raises(ValueError, match=_NO_LEVEL):
      _model_policy_env(info)
    return
  expected = build_model_policy(selected_model=info)
  additions = _expected_additions(info)
  if additions:
    key = info.name.rsplit("/", 1)[-1].lower()
    entry = expected["models"].get(key) or {
        "provider": info.provider,
        **({"wireId": info.name} if key != info.name else {}),
    }
    expected["models"][key] = {**entry, **additions}
  assert json.loads(_model_policy_env(info)) == expected


# --- Claude prior-turn thinking ----------------------------------------------


def _claude(**changes):
  base = next(
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.name == "claude-opus-5-5"
  )
  return replace(base, name="claude-opus-6-test", **changes)


@pytest.mark.parametrize("contract", ["adaptive", "manual_budget"])
def test_claude_with_a_thinking_contract_preserves_prior_thinking(contract):
  entry = _entry(
      _claude(
          thinking_contract=contract,
          thinking_level="HIGH",
          # A manual budget takes the level only alongside its budget.
          thinking_effort_with_manual_budget=contract == "manual_budget",
      )
  )
  assert entry["provider"] == "anthropic"
  assert entry["preserveThinking"] is True


def test_claude_without_a_contract_does_not_preserve():
  """Registered, so the registry decides even against the id pattern."""
  assert _entry(_claude(thinking_contract=None))["preserveThinking"] is False


def test_non_thinking_claude_does_not_preserve_or_think():
  entry = _entry(
      _claude(
          supports_thinking=False,
          thinking_level=None,
          thinking_efforts=None,
          thinking_contract=None,
      )
  )
  assert entry["preserveThinking"] is False
  assert entry["reasoning"] is False


def test_only_the_selected_entry_changes():
  info = _google("gemini-5-test", supports_thinking=True, thinking_level="HIGH")
  shared = build_model_policy(selected_model=info)["models"]
  emitted = json.loads(_model_policy_env(info))["models"]
  assert set(emitted) == set(shared)
  for key, entry in shared.items():
    if key != "gemini-5-test":
      assert emitted[key] == entry


# --- sampling -----------------------------------------------------------------


def _params(info, model=None):
  commands = _build_config_set_commands(
      port=18789,
      token="t",
      model=model or f"{info.provider}/{info.name}",
      turn_deadline_seconds=900,
      model_info=info,
      vllm_base_url=(
          "http://vllm:8000/v1" if info.transport == "vllm" else None
      ),
  )
  values = [
      json.loads(command[3])
      for command in commands
      if isinstance(command, list) and command[2] == "agents.defaults.params"
  ]
  return values[-1] if values else {}


@pytest.mark.parametrize(
    "info",
    list(ModelConfig.MODEL_CONFIGS.values()),
    ids=[str(key) for key in ModelConfig.MODEL_CONFIGS],
)
def test_registry_temperature_is_sent_only_when_sampling_is_accepted(info):
  if _missing_level(info):
    with pytest.raises(ValueError, match=_NO_LEVEL):
      _params(info)
    return
  params = _params(info)
  if (
      info.supports_sampling
      and info.default_temperature is not None
      and not (info.provider == "anthropic" and info.supports_thinking)
  ):
    assert params.get("temperature") == info.default_temperature
  else:
    assert "temperature" not in params


def test_openrouter_temperature_keeps_provider_routing():
  info = next(
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "openrouter"
      and info.supports_sampling
      and info.default_temperature is not None
      and not _missing_level(info)
  )
  params = _params(info, model=f"openrouter/{info.name}")
  assert params["temperature"] == info.default_temperature


def test_anthropic_thinking_never_gets_a_temperature():
  info = _claude(supports_sampling=True, default_temperature=1.0)
  assert "temperature" not in _params(info)


def test_non_thinking_anthropic_gets_its_temperature():
  info = _claude(
      supports_thinking=False,
      thinking_level=None,
      thinking_efforts=None,
      thinking_contract=None,
      supports_sampling=True,
      default_temperature=0.7,
  )
  assert _params(info)["temperature"] == 0.7


# --- out-of-ladder efforts fail closed ------------------------------------------


@pytest.mark.parametrize(
    "build",
    [
        # Google default ladder is low..high: minimal and xhigh are refused.
        lambda: _google(
            "gemini-5-test", supports_thinking=True, thinking_level="MINIMAL"
        ),
        lambda: _google(
            "gemini-5-test", supports_thinking=True, thinking_level="XHIGH"
        ),
        # A declared ladder is exact.
        lambda: replace(
            _google(
                "gemini-5-test",
                supports_thinking=True,
                thinking_level="HIGH",
                thinking_efforts=("low", "medium", "high"),
            ),
            thinking_level="MINIMAL",
        ),
        lambda: replace(_claude(), thinking_level="MINIMAL"),
    ],
)
def test_out_of_ladder_effort_is_refused_at_launch(build):
  with pytest.raises(ValueError, match="outside the"):
    _thinking_default(build())


def test_manual_budget_claude_sends_its_declared_budget():
  """Claude 4.5 thinking is a declared budget, not a level."""
  info = next(
      info
      for info in ModelConfig.MODEL_CONFIGS.values()
      if _manual_budget(info) and not info.thinking_level
  )
  entry = _entry(info)
  assert entry["thinkingBudgetTokens"] == info.thinking_budget_tokens
  assert entry["requestMaxTokens"] == info.max_tokens
  assert entry["effortWithBudget"] is False
  assert _thinking_default(info) == "high"
