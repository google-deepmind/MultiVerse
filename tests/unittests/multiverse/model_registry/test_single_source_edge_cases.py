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

"""Registration validation, catalog synthesis, and gateway fallback behavior."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.harness_artifacts import ModelArtifactError
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.model_registry.shared_settings import ModelPricing
from multiverse.utils.model_utils import OPENROUTER_PROVIDER_PINS
from multiverse.utils.model_utils import OPENROUTER_QUANTIZATION_PINS


class _SyntheticModel:
  """Stand-in enum member carrying one registration (not added to Model)."""

  def __init__(self, registration: ModelRegistration):
    self.registration = registration
    self.value = registration.alias
    self.name = registration.alias.upper()


# ── #5 no-sampling two-field invariant (was silent) ───────────────────────


def test_no_sampling_capability_also_omits_temperature():
  """Sampling is declared once: a model that cannot sample sends neither
  sampling parameters nor a temperature, whatever generation defaults say."""
  info = ModelRegistration(
      alias="x",
      name="x",
      provider="openai",
      capabilities=ModelCapabilities(supports_sampling=False),
      generation=ModelGeneration(default_temperature=1.0),
  ).to_model_info()
  assert info.supports_sampling is False
  assert info.default_temperature is None
  assert (
      ModelRegistration(alias="y", name="y", provider="openai")
      .to_model_info()
      .supports_sampling
  )


# ── #3 adaptive-only Claude guard prefix ──────────────────────────────────


def test_hermes_adaptive_guard_prefix_rejects_non_anthropic():
  with pytest.raises(ValueError, match="only to Anthropic"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="openai",
        advanced=ModelAdvanced(hermes={"adaptive_guard_prefix": "x"}),
    )


def test_hermes_adaptive_guard_prefix_requires_adaptive_contract():
  with pytest.raises(ValueError, match="'adaptive'"):
    ModelRegistration(
        alias="x",
        name="claude-x",
        provider="anthropic",
        capabilities=ModelCapabilities(
            max_output_tokens=64000,
            supports_thinking=True,
            thinking_contract="manual_budget",
        ),
        generation=ModelGeneration(
            thinking_budget_tokens=48000,
        ),
        advanced=ModelAdvanced(hermes={"adaptive_guard_prefix": "claude-x"}),
    )


def test_hermes_adaptive_guard_prefix_must_match_the_name():
  with pytest.raises(ValueError, match="does not start with"):
    ModelRegistration(
        alias="x",
        name="claude-x",
        provider="anthropic",
        generation=ModelGeneration(
            thinking_level="HIGH",
        ),
        advanced=ModelAdvanced(hermes={"adaptive_guard_prefix": "gemini-x"}),
        capabilities=ModelCapabilities(
            supports_thinking=True, thinking_contract="adaptive"
        ),
    )


# ── #7 OpenRouter routing pins derive from the registrations ──────────────


def test_openrouter_pins_are_derived_from_registrations():
  expected_quant = {
      info.name: list(info.openrouter_quantization_pin)
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "openrouter" and info.openrouter_quantization_pin
  }
  expected_provider = {
      info.name: list(info.openrouter_provider_pin)
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "openrouter" and info.openrouter_provider_pin
  }
  assert OPENROUTER_QUANTIZATION_PINS == expected_quant
  assert OPENROUTER_PROVIDER_PINS == expected_provider
  # Spot-check concrete values so this is not purely a mirror of the derivation.
  # Native host where one exists, otherwise one audited third-party host.
  assert OPENROUTER_PROVIDER_PINS["moonshotai/kimi-k3"] == ["moonshotai"]
  assert OPENROUTER_PROVIDER_PINS["z-ai/glm-5.2"] == ["z-ai"]
  assert OPENROUTER_PROVIDER_PINS["openai/gpt-oss-120b"] == ["deepinfra"]
  assert OPENROUTER_QUANTIZATION_PINS == {}


def test_openrouter_pins_reject_non_openrouter_provider():
  with pytest.raises(ValueError, match="openrouter"):
    ModelRegistration(
        alias="x",
        name="x",
        provider="openai",
        openrouter_quantization_pin=("fp8",),
    )


# ── OpenCode catalog is derived from scalar fields (no blob needed) ───────


def _synthetic_nonbase_no_catalog(*, with_limits=True) -> ModelRegistration:
  return ModelRegistration(
      alias="synthetic_nocatalog",
      name="zzz-labs/nocatalog-testonly",
      provider="openrouter",
      capabilities=ModelCapabilities(
          context_window=200000 if with_limits else None,
          max_output_tokens=8192 if with_limits else None,
          supports_thinking=True,
      ),
      generation=ModelGeneration(thinking_level="HIGH"),
      pricing=ModelPricing(input=1, output=3, cache_read=0.1),
  )


def test_opencode_row_synthesized_when_no_catalog_declared():
  """A text model absent from the base catalog needs no opencode_catalog blob:
  the row is derived from context_window / max_tokens / catalog_cost."""
  reg = _synthetic_nonbase_no_catalog()
  member = _SyntheticModel(reg)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = reg.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    overlay = build_opencode_catalog()
    row = overlay["openrouter"]["models"]["zzz-labs/nocatalog-testonly"]

  assert row["id"] == "zzz-labs/nocatalog-testonly"
  assert row["limit"] == {"context": 200000, "output": 8192}
  assert row["tool_call"] is True
  assert row["reasoning"] is True
  assert row["modalities"] == {"input": ["text"], "output": ["text"]}
  # catalog_cost keys are mapped to OpenCode's snake_case cost keys.
  assert row["cost"] == {"input": 1, "output": 3, "cache_read": 0.1}


def test_opencode_synthesis_requires_context_and_output_limits():
  reg = _synthetic_nonbase_no_catalog(with_limits=False)
  member = _SyntheticModel(reg)
  patched = dict(ModelConfig.MODEL_CONFIGS)
  patched[member] = reg.to_model_info()

  with patch.object(ModelConfig, "MODEL_CONFIGS", patched):
    with pytest.raises(ModelArtifactError, match="capabilities.context_window"):
      build_opencode_catalog(selected_model=patched[member])

    assert reg.name not in build_opencode_catalog()[reg.provider]["models"]


# ── OpenClaw caps native working context from the record's window ─────────


def test_openclaw_context_cap_falls_back_to_context_window():
  """A native model that declares only context_window (no smaller input limit)
  still caps OpenClaw's working context from the enum, so a family the gateway
  catalog does not know cannot inherit the generic ~200k default."""
  from multiverse.harnesses.openclaw.backend import _build_config_set_commands

  commands = _build_config_set_commands(
      model="google/gemini-3.6-flash",
      port=9000,
      token="not-persisted",
      turn_deadline_seconds=900,
  )
  assert "config set agents.defaults.contextTokens 1048576" in commands


def test_openclaw_context_cap_set_for_openrouter_model_from_window():
  """The window cap is emitted for OpenRouter models too (from context_window),
  matching the per-model contextWindow so the two cannot disagree."""
  from multiverse.harnesses.openclaw.backend import _build_config_set_commands

  commands = _build_config_set_commands(
      model="openrouter/openai/gpt-oss-120b",
      port=9000,
      token="not-persisted",
      turn_deadline_seconds=900,
  )
  assert "config set agents.defaults.contextTokens 131072" in commands


# ── The vendored pi-ai offline fallback remains compatibility-only ────────

from pathlib import Path as _Path

_PI_AI_PATCH = (
    _Path(__file__).resolve().parents[4]
    / "docker/patches/openclaw/openclaw-runtime-base.patch"
)


def _pi_ai_adaptive_fallback_substrings() -> list:
  """The compatibility literals used when no generated policy is supplied.

  `openclaw-runtime-base.patch` carries a pnpm patch for
  @mariozechner/pi-ai whose `supportsAdaptiveThinking` reads
  MULTIVERSE_MODEL_POLICY first and then falls back to these substrings for
  older or unregistered ids. A newly registered adaptive family is handled by
  the generated policy, so this compatibility list is not a second
  model registry.
  """
  import re

  text = _PI_AI_PATCH.read_text(encoding="utf-8")
  start = text.index("function supportsAdaptiveThinking(modelId)")
  end = text.index("Map ThinkingLevel to Anthropic effort levels", start)
  return list(
      dict.fromkeys(
          re.findall(r'modelId\.includes\("([^"]+)"\)', text[start:end])
      )
  )


def _pi_ai_adaptive_thinking_function_source() -> str:
  """Extract the patched function body, dropping unified-diff markers."""
  lines = _PI_AI_PATCH.read_text(encoding="utf-8").splitlines()
  start = next(
      index
      for index, line in enumerate(lines)
      if "function supportsAdaptiveThinking(modelId)" in line
  )
  source = []
  for line in lines[start:]:
    if line.startswith("+-") or line.startswith("-"):
      continue
    if line.startswith("++"):
      line = line[2:]
    elif line[:1] in {"+", " "}:
      line = line[1:]
    source.append(line)
    if line.strip() == "}" and len(line) - len(line.lstrip()) == 1:
      break
  assert (
      source
      and source[0].strip() == "function supportsAdaptiveThinking(modelId) {"
  )
  assert source[-1].strip() == "}"
  return "\n".join(source)


def test_new_adaptive_claude_registration_uses_generated_policy():
  """A new family reaches patched pi-ai through policy without a list edit."""
  import json
  import subprocess

  fallback = _pi_ai_adaptive_fallback_substrings()
  assert fallback, "could not parse the pi-ai adaptive fallback list"
  info = ModelRegistration(
      alias="future_adaptive_claude",
      name="claude-future-family-z9",
      provider="anthropic",
      generation=ModelGeneration(
          thinking_level="HIGH",
      ),
      capabilities=ModelCapabilities(
          adaptive_thinking_required=True,
          supports_thinking=True,
          thinking_contract="adaptive",
      ),
  ).to_model_info()

  policy = build_model_policy(selected_model=info)
  assert policy["models"][info.name]["adaptiveThinking"] == "required"

  assert not any(token in info.name for token in fallback)
  source = _pi_ai_adaptive_thinking_function_source()
  script = "\n".join((
      f"const source = {json.dumps(source)};",
      (
          "const makeCheck = (env) => new Function('process', source + "
          "'\\nreturn supportsAdaptiveThinking;')({env});"
      ),
      "const name = 'claude-future-family-z9';",
      "const withoutPolicy = makeCheck({})(name);",
      f"const policy = JSON.parse({json.dumps(json.dumps(policy))});",
      (
          "const withPolicy = makeCheck({MULTIVERSE_MODEL_POLICY:"
          " JSON.stringify(policy)})(name);"
      ),
      "console.log(JSON.stringify({withoutPolicy, withPolicy}));",
  ))
  result = subprocess.run(
      ["node", "-e", script], capture_output=True, text=True, check=True
  )
  assert json.loads(result.stdout) == {
      "withoutPolicy": False,
      "withPolicy": True,
  }


def test_pi_ai_adaptive_fallback_never_claims_a_manual_budget_model():
  """The fallback must not promote a manual-budget family to adaptive."""
  fallback = _pi_ai_adaptive_fallback_substrings()
  wrongly_claimed = sorted(
      info.name
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "anthropic"
      and info.thinking_contract == "manual_budget"
      and any(token in info.name for token in fallback)
  )
  assert not wrongly_claimed, (
      f"manual-budget model(s) {wrongly_claimed} match the pi-ai adaptive"
      " fallback; they would be sent thinking.type=adaptive, which the 4.5"
      " generation rejects."
  )


@pytest.mark.parametrize(
    "modalities,expected",
    [
        ({"input": None}, None),
        ({"input": ["text", "image"]}, ("text", "image")),
    ],
)
def test_local_catalog_modalities_project_as_arrays(modalities, expected):
  info = ModelInfo(
      name="local-model",
      provider="openai",
      api_key_env="OPENAI_API_KEY",
      opencode_catalog={"modalities": modalities},
  )
  assert info.capabilities.input_modalities == expected


def test_local_catalog_modality_string_is_rejected_not_split():
  info = ModelInfo(
      name="local-model",
      provider="openai",
      api_key_env="OPENAI_API_KEY",
      opencode_catalog={"modalities": {"input": "text"}},
  )
  with pytest.raises(ValueError, match="expected an array of strings"):
    info.capabilities
