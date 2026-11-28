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

"""The JSON authoring sections project the request and catalog contracts."""

import dataclasses
import json

import pytest

from multiverse.harnesses.openclaw.backend import _build_config_set_commands
from multiverse.harnesses.openclaw.backend import _build_openrouter_model_definition
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.model_documents import model_document_paths
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.model_registry.shared_settings import ModelMetadata
from multiverse.model_registry.shared_settings import ModelPricing


def _write(tmp_path, record):
  path = tmp_path / f"{record['name']}.json"
  path.write_text(json.dumps(record), encoding="utf-8")
  return path


def test_every_builtin_uses_sections_without_flat_duplicate_fields():
  old_fields = {
      "max_tokens",
      "context_window",
      "supports_thinking",
      "thinking_level",
      "catalog_cost",
      "opencode_catalog",
      "opencode_options",
      "openclaw_gateway_contract",
      "openclaw_gateway_template",
      "litellm_model_registration",
      "litellm_reasoning_registration",
  }
  files = model_document_paths(MODEL_CONFIG_DIR)
  assert files
  for path in files:
    record = json.loads(path.read_text())
    assert not old_fields & record.keys(), path
    for variant in record.get("variants", {}).values():
      assert not old_fields & variant.keys(), path
  assert len(list(Model)) >= len(files)


@pytest.mark.parametrize("alias", ["claude_fable_5", "claude_sonnet_5"])
def test_claude_five_request_limits_match_capabilities(alias):
  info = ModelConfig.get_model_info(Model(alias))
  assert info.capabilities.context_window == 1_000_000
  assert info.capabilities.max_output_tokens == 128_000
  assert info.max_tokens == 128_000
  row = selected_opencode_catalog_row(info)
  assert row["limit"]["output"] == 128_000
  policy = build_model_policy()["models"][info.name]
  assert policy["contextWindow"] == 1_000_000
  assert policy["maxTokens"] == 128_000


def test_astra_pricing_and_auxiliary_settings_have_one_authored_source():
  record = json.loads((MODEL_CONFIG_DIR / "gpt-6-astra.json").read_text())
  assert "cost" not in record.get("advanced", {}).get("opencode", {})
  assert record["pricing"]["input"] == 10
  assert record["pricing"]["context_tiers"]["272000"]["output"] == 75
  assert Model("gpt_6_astra").registration.pricing.input == 10
  info = ModelConfig.get_model_info(Model("gpt_6_astra"))
  assert info.catalog_cost == {
      "input": 10,
      "output": 50,
      "cacheRead": 1,
      "cacheWrite": 12.5,
  }
  assert info.litellm_model_registration["input_cost_per_token"] == 10e-6
  assert (
      info.litellm_model_registration["output_cost_per_token_above_272k_tokens"]
      == 75e-6
  )
  assert info.opencode_options["reasoningEffort"] == "high"
  assert info.opencode_small_options["reasoningEffort"] == "low"
  assert info.responses_reasoning_replay is True


def test_new_model_flows_from_json_to_all_generated_harness_policies(
    tmp_path, monkeypatch
):
  _write(
      tmp_path,
      {
          "alias": "future_model",
          "name": "future-model",
          "provider": "openai",
          "capabilities": {
              "context_window": 200_000,
              "max_output_tokens": 32_000,
              "input_modalities": ["text", "image"],
              "attachment": True,
              "supports_thinking": True,
              "supports_sampling": False,
              "thinking_efforts": ["low", "medium", "high"],
          },
          "generation": {"thinking_level": "HIGH"},
          "pricing": {
              "input": 2,
              "output": 8,
              "cache_read": 0.2,
              "cache_write": 0,
          },
          "metadata": {"display_name": "Future Model", "family": "future"},
          "advanced": {
              "openclaw": {
                  "gateway_template": "gpt-5.2",
                  "use_capability_context": True,
                  "use_capability_output": True,
              }
          },
      },
  )
  _, registration = _load_model_registrations(tmp_path)[0]
  info = registration.to_model_info()
  member = type(
      "SyntheticModel",
      (),
      {"value": "future_model", "registration": registration},
  )()
  monkeypatch.setattr(ModelConfig, "MODEL_CONFIGS", {member: info})
  row = build_opencode_catalog()["openai"]["models"][info.name]
  assert row["limit"] == {"context": 200_000, "output": 32_000}
  assert row["cost"] == {
      "input": 2,
      "output": 8,
      "cache_read": 0.2,
      "cache_write": 0,
  }
  assert row["modalities"]["input"] == ["text", "image"]
  assert row["reasoning"] is True
  gateway = build_model_policy()["models"][info.name]
  assert gateway["contextWindow"] == 200_000
  assert gateway["maxTokens"] == 32_000
  assert gateway["reasoning"] is True
  assert build_hermes_policy()["version"]


def test_nested_variants_inherit_fields_and_clear_nullable_values(tmp_path):
  _write(
      tmp_path,
      {
          "alias": "future_high",
          "name": "future-model",
          "provider": "openai",
          "capabilities": {
              "supports_thinking": True,
              "supports_sampling": False,
              "thinking_efforts": ["low", "medium", "high"],
          },
          "generation": {"thinking_level": "HIGH"},
          "variants": {
              "future_low": {"generation": {"thinking_level": "LOW"}},
              # A thinking model has no default level, so clearing the level
              # (and the ladder) with null makes the variant non-thinking.
              "future_unset": {
                  "capabilities": {
                      "supports_thinking": False,
                      "thinking_efforts": None,
                  },
                  "generation": {"thinking_level": None},
              },
              "future_narrow": {
                  "capabilities": {"thinking_efforts": ["high"]},
                  "generation": {"thinking_level": "HIGH"},
              },
          },
      },
  )
  registrations = {r.alias: r for _, r in _load_model_registrations(tmp_path)}
  assert registrations["future_low"].capabilities.supports_thinking is True
  assert registrations["future_low"].capabilities.thinking_efforts == (
      "low",
      "medium",
      "high",
  )
  assert registrations["future_low"].to_model_info().thinking_level == "LOW"
  assert registrations["future_unset"].to_model_info().thinking_level is None
  assert registrations["future_unset"].to_model_info().thinking_efforts is None
  assert registrations["future_narrow"].to_model_info().thinking_efforts == (
      "high",
  )
  assert registrations["future_high"].to_model_info().thinking_efforts == (
      "low",
      "medium",
      "high",
  )


@pytest.mark.parametrize(
    "field,value",
    [
        ("capabilities.context_window", True),
        ("capabilities.max_output_tokens", -1),
        ("capabilities.input_modalities", "text"),
        ("capabilities.supports_thinking", "true"),
        ("pricing.output", -1),
        ("advanced.opencode.catalog.limit", {"output": 1}),
        (
            "advanced.opencode.catalog.experimental.modes.fast.cost",
            {"input": 1},
        ),
        ("advanced.openclaw.contextWindow", 1000),
    ],
)
def test_nested_validation_names_file_and_path(tmp_path, field, value):
  record = {
      "alias": "future_model",
      "name": "future-model",
      "provider": "openai",
      "capabilities": {"supports_thinking": False, "supports_sampling": True},
      "generation": {},
  }
  target = record
  parts = field.split(".")
  for part in parts[:-1]:
    target = target.setdefault(part, {})
  target[parts[-1]] = value
  if parts[0] == "pricing":
    record["pricing"].update({"input": 1, "output": value})
  path = _write(tmp_path, record)
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert field in str(error.value)


def test_direct_registration_uses_the_same_validation():
  with pytest.raises(ValueError, match="capabilities.context_window"):
    ModelRegistration(
        alias="bad",
        name="bad",
        provider="openai",
        capabilities=ModelCapabilities(context_window=-1),
    )
  registration = ModelRegistration(
      alias="future",
      name="future",
      provider="openai",
      capabilities=ModelCapabilities(
          max_output_tokens=10_000,
          supports_thinking=True,
      ),
      generation=ModelGeneration(thinking_level="HIGH"),
      pricing=ModelPricing(input=1, output=3),
      metadata=ModelMetadata(display_name="Future"),
      advanced=ModelAdvanced(),
  )
  assert registration.to_model_info().capabilities.max_output_tokens == 10_000


def test_openclaw_projects_capability_only_limits_and_supported_modalities():
  openrouter = ModelRegistration(
      alias="future_openrouter",
      name="vendor/future-model",
      provider="openrouter",
      capabilities=ModelCapabilities(
          context_window=250_000,
          supports_thinking=True,
      ),
      generation=ModelGeneration(thinking_level="HIGH"),
  ).to_model_info()
  route = _build_openrouter_model_definition(
      "openrouter/vendor/future-model", openrouter
  )
  assert route["contextWindow"] == 250_000
  # No declared output limit: keep the gateway's normal budget.
  assert route["maxTokens"] == 8192

  responses = ModelRegistration(
      alias="future_responses",
      name="future-responses",
      provider="openai",
      capabilities=ModelCapabilities(
          context_window=400_000,
          max_output_tokens=128_000,
          input_modalities=("text",),
      ),
  ).to_model_info()
  # OpenAI models share the gateway template; capability limits and
  # modalities reach the gateway through the run's policy entry.
  entry = build_model_policy(selected_model=responses)["models"][
      "future-responses"
  ]
  assert entry["input"] == ["text"]
  assert entry["contextWindow"] == 400_000
  assert entry["maxTokens"] == 128_000


def _openrouter_row(*, thinking, max_output_tokens):
  info = ModelRegistration(
      alias="future_openrouter",
      name="vendor/future-model",
      provider="openrouter",
      capabilities=ModelCapabilities(
          context_window=250_000,
          max_output_tokens=max_output_tokens,
          supports_thinking=thinking,
      ),
      generation=ModelGeneration(thinking_level="HIGH" if thinking else None),
  ).to_model_info()
  return _build_openrouter_model_definition(
      "openrouter/vendor/future-model", info
  )


def test_openclaw_thinking_model_uses_declared_output_limit():
  # Reasoning shares the per-turn limit; 8192 left DeepSeek and GLM with
  # stopReason "length" and no answer.
  assert (
      _openrouter_row(thinking=True, max_output_tokens=131_072)["maxTokens"]
      == 131_072
  )


def test_openclaw_non_thinking_model_keeps_default_output_budget():
  assert (
      _openrouter_row(thinking=False, max_output_tokens=131_072)["maxTokens"]
      == 8192
  )


def test_invalid_variant_reports_alias_and_nested_field(tmp_path):
  path = _write(
      tmp_path,
      {
          "alias": "future_high",
          "name": "future-model",
          "provider": "openai",
          "capabilities": {
              "supports_thinking": False,
              "supports_sampling": True,
          },
          "generation": {},
          "variants": {
              "future_low": {
                  "capabilities": {"max_output_tokens": -1},
              }
          },
      },
  )
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert "variants.future_low" in str(error.value)
  assert "capabilities.max_output_tokens" in str(error.value)


def test_duplicate_nested_json_key_reports_variant_path(tmp_path):
  path = tmp_path / "future-model.json"
  path.write_text(
      '{"alias":"future_high","name":"future-model",'
      '"provider":"openai","variants":{'
      '"future_low":{"generation":{"thinking_level":"LOW",'
      '"thinking_level":"HIGH"}}}}',
      encoding="utf-8",
  )
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert "variants.future_low.generation.thinking_level" in str(error.value)


_PLAIN_BOOL_FIELDS = [
    (section, field.name)
    for section, cls in (
        ("generation", ModelGeneration),
        ("capabilities", ModelCapabilities),
        ("pricing", ModelPricing),
    )
    for field in dataclasses.fields(cls)
    if field.type in (bool, "bool")
]


@pytest.mark.parametrize("section,field", _PLAIN_BOOL_FIELDS)
def test_plain_boolean_settings_reject_null(section, field):
  """A null bool would reach OpenClaw as a reasoning flag it reads as on."""
  sections = {
      "capabilities": ModelCapabilities(context_window=8192),
      "generation": ModelGeneration(),
      "pricing": ModelPricing(input=1, output=2),
  }
  sections[section] = dataclasses.replace(sections[section], **{field: None})
  with pytest.raises(
      ValueError, match=f"{section}.{field}: expected a boolean"
  ):
    ModelRegistration(
        alias="null_bool", name="null-bool", provider="openai", **sections
    )


def test_nullable_settings_still_clear_with_null():
  info = ModelRegistration(
      alias="nullable",
      name="nullable",
      provider="openai",
      capabilities=ModelCapabilities(
          supports_thinking=None, attachment=None, supports_sampling=False
      ),
      generation=ModelGeneration(thinking_level=None),
  ).to_model_info()
  assert info.default_temperature is None
  assert info.thinking_level is None
