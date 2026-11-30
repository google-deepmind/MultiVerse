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

"""JSON is the only authoring surface for built-in model configurations."""

from dataclasses import replace
import json
import os
import pickle
import re
import shutil
import subprocess
import sys
import textwrap

import pytest

from multiverse.model_registry import model_config
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import ModelFileError
from multiverse.model_registry.model_documents import model_document_paths


def _record(default_alias="future_model", **overrides):
  """The smallest complete declaration, with section-level overrides merged."""
  record = {
      "alias": default_alias,
      "name": "future-wire-id",
      "provider": "openai",
      "capabilities": {"supports_thinking": False, "supports_sampling": True},
      "generation": {},
  }
  for key, value in overrides.items():
    if key in ("capabilities", "generation") and isinstance(value, dict):
      record[key] = {**record[key], **value}
    else:
      record[key] = value
  return record


def _write(directory, record, filename=None):
  path = directory / (filename or f"{record['name'].rsplit('/', 1)[-1]}.json")
  path.write_text(json.dumps(record), encoding="utf-8")
  return path


def test_minimal_config_keeps_defaults_and_requires_no_credentials(tmp_path):
  _write(tmp_path, _record())
  member_name, registration = _load_model_registrations(tmp_path)[0]
  info = registration.to_model_info()
  assert member_name == "FUTURE_MODEL"
  assert registration.alias == "future_model"
  assert info.name == "future-wire-id"
  assert info.api_key_env == "OPENAI_API_KEY"
  assert info.transport == "native"
  assert info.default_temperature == 1.0
  assert info.max_tokens is None
  assert info.supports_thinking is False


def test_json_arrays_and_null_preserve_policy_types(tmp_path):
  _write(
      tmp_path,
      _record(
          provider="openrouter",
          capabilities={
              "supports_sampling": False,
              "supports_thinking": True,
              "thinking_efforts": ["low", "high"],
          },
          generation={"thinking_level": "HIGH", "betas": ["test-beta"]},
          openrouter_quantization_pin=["fp8"],
          openrouter_provider_pin=["test-host"],
          advanced={
              "opencode": {
                  "options": {"nested": {"enabled": True, "items": [1, None]}}
              }
          },
      ),
  )
  _, registration = _load_model_registrations(tmp_path)[0]
  assert registration.to_model_info().thinking_efforts == ("low", "high")
  assert registration.generation.betas == ("test-beta",)
  assert registration.openrouter_quantization_pin == ("fp8",)
  assert registration.openrouter_provider_pin == ("test-host",)
  info = registration.to_model_info()
  assert info.default_temperature is None
  assert info.betas == ["test-beta"]
  assert info.opencode_options == {
      "nested": {"enabled": True, "items": [1, None]},
      # Projected from the required declared thinking_level.
      "reasoningEffort": "high",
  }


@pytest.mark.parametrize("field", ["alias", "name", "provider"])
def test_missing_required_field_names_file_and_field(tmp_path, field):
  record = _record()
  del record[field]
  path = _write(tmp_path, record, "future-wire-id.json")
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert f"missing required fields: {field}" in str(error.value)


@pytest.mark.parametrize(
    "field,value",
    [
        ("enum_name", "FUTURE_MODEL"),
        ("alias", 42),
        ("alias", None),
        ("alias", ""),
        ("alias", "_private"),
        ("alias", "123model"),
        ("name", ""),
        ("name", []),
        ("provider", "unsupported-provider"),
        ("provider", None),
        ("order", 0),
        ("supports_thinking", "true"),
        ("supports_thinking", 1),
        ("supports_thinking", None),
        ("max_tokens", True),
        ("max_tokens", 100.5),
        ("default_temperature", "0.5"),
        ("default_temperature", True),
        ("api_key_env", 123),
        ("betas", "beta"),
        ("thinking_efforts", ["high", 1]),
        ("opencode_catalog", []),
        ("openrouter_provider_pin", {}),
        ("max_token", 100),
        ("transport", "litellm"),
    ],
)
def test_invalid_field_names_file_and_field(tmp_path, field, value):
  path = _write(tmp_path, _record(**{field: value}), "future-wire-id.json")
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert field in str(error.value)


@pytest.mark.parametrize(
    "overrides,field",
    [
        ({"generation": {"thinking_level": "HIGH"}}, "supports_thinking"),
        (
            {"generation": {"thinking_budget_tokens": 100}},
            "thinking_budget_tokens",
        ),
        (
            {
                "capabilities": {
                    "context_window": 100,
                    "max_input_tokens": 101,
                },
                "generation": {},
            },
            "max_input_tokens",
        ),
        (
            {
                "capabilities": {
                    "supports_thinking": True,
                    "thinking_efforts": ["low"],
                },
                "generation": {"thinking_level": "HIGH"},
            },
            "thinking_efforts",
        ),
        (
            {"advanced": {"openclaw": {"include_reasoning": True}}},
            "openclaw_gateway_template",
        ),
    ],
)
def test_existing_capability_validation_is_applied(tmp_path, overrides, field):
  path = _write(tmp_path, _record(**overrides))
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert field in str(error.value)


@pytest.mark.parametrize(
    "content",
    [
        "{",
        "[]",
        "null",
        '"text"',
        '{"alias": "a", "alias": "b"}',
        '{"default_temperature": NaN}',
        '{"nested": {"cost": Infinity}}',
    ],
)
def test_invalid_json_names_the_file(tmp_path, content):
  path = tmp_path / "broken.json"
  path.write_text(content, encoding="utf-8")
  with pytest.raises(ValueError, match=re.escape(str(path))):
    _load_model_registrations(tmp_path)


@pytest.mark.parametrize(
    "aliases,error_text",
    [
        (("a", "a"), "duplicate alias"),
        (("a-b", "a_b"), "duplicate derived enum name"),
        (("model", "MODEL"), "duplicate derived enum name"),
    ],
)
def test_duplicate_identities_name_both_files(tmp_path, aliases, error_text):
  first = _write(tmp_path, _record(aliases[0], name="model-a"))
  second = _write(tmp_path, _record(aliases[1], name="model-b"))
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert error_text in str(error.value)
  assert str(first) in str(error.value)
  assert str(second) in str(error.value)


def test_two_files_of_one_model_name_both_and_say_what_to_do(tmp_path):
  _write(tmp_path, _record("primary"))
  _write(tmp_path, _record("alternate"), "future-wire-id--other.json")
  # The files are read in the order of their names.
  read_first, read_second = sorted(tmp_path.glob("*.json"))
  with pytest.raises(ModelFileError) as error:
    _load_model_registrations(tmp_path)
  message = str(error.value)
  # Which of the two files is the new one is not known, so the message takes
  # no side: it names both and the model they share.
  assert message.startswith(
      f"{read_second}: name: two files describe the model"
  )
  assert f"this one and {read_first}." in message
  assert "A model has one file." in message
  assert "give one of them another name" in message
  assert "variants" in message


def test_a_file_that_cannot_be_used_is_an_error_of_its_own_kind(tmp_path):
  path = tmp_path / "broken.json"
  path.write_text("{", encoding="utf-8")
  # The command line prints this error without a traceback; code that
  # expects a ValueError from the loader keeps working.
  with pytest.raises(ModelFileError) as error:
    _load_model_registrations(tmp_path)
  assert isinstance(error.value, ValueError)
  assert str(error.value).startswith(f"{path}: ")


def test_same_model_name_is_allowed_for_different_providers(tmp_path):
  _write(tmp_path, _record("native"))
  _write(
      tmp_path,
      _record("routed", provider="openrouter"),
      "future-wire-id--openrouter.json",
  )
  assert {r.provider for _, r in _load_model_registrations(tmp_path)} == {
      "openai",
      "openrouter",
  }


def test_variants_inherit_settings_and_preserve_explicit_overrides(tmp_path):
  _write(
      tmp_path,
      _record(
          capabilities={
              "max_output_tokens": 64000,
              "supports_thinking": True,
              "thinking_efforts": ["low", "medium", "high"],
          },
          generation={"thinking_level": "HIGH"},
          advanced={"opencode": {"options": {"nested": {"values": [1]}}}},
          variants={
              "old_alias": {},
              "low": {"generation": {"thinking_level": "LOW"}},
              "custom": {
                  "advanced": {"opencode": {"options": {"different": True}}}
              },
          },
      ),
  )
  registrations = {r.alias: r for _, r in _load_model_registrations(tmp_path)}
  for registration in registrations.values():
    info = registration.to_model_info()
    assert registration.name == "future-wire-id"
    assert registration.provider == "openai"
    assert info.max_tokens == 64000
    assert info.thinking_efforts == ("low", "medium", "high")
  assert registrations["old_alias"].to_model_info().thinking_level == "HIGH"
  assert registrations["low"].to_model_info().thinking_level == "LOW"
  # A variant may not clear the level of a thinking model.
  _write(
      tmp_path,
      _record(
          capabilities={
              "max_output_tokens": 64000,
              "supports_thinking": True,
              "thinking_efforts": ["low", "medium", "high"],
          },
          generation={"thinking_level": "HIGH"},
          variants={"unset": {"generation": {"thinking_level": None}}},
      ),
  )
  with pytest.raises(
      ValueError, match="must declare generation.thinking_level"
  ):
    _load_model_registrations(tmp_path)
  # Section objects deep-merge, and the effort follows each alias's level.
  # Every OpenAI thinking model also gets OpenCode's Responses reasoning
  # defaults, whatever its name.
  openai_reasoning = {
      "forceReasoning": True,
      "reasoningSummary": "auto",
      "store": False,
      "include": ["reasoning.encrypted_content"],
  }
  assert registrations["custom"].to_model_info().opencode_options == {
      **openai_reasoning,
      "nested": {"values": [1]},
      "different": True,
      "reasoningEffort": "high",
  }
  registrations["old_alias"].to_model_info().opencode_options["nested"][
      "values"
  ].append(2)
  assert registrations["future_model"].to_model_info().opencode_options == {
      **openai_reasoning,
      "nested": {"values": [1]},
      "reasoningEffort": "high",
  }
  assert registrations["low"].to_model_info().opencode_options == {
      **openai_reasoning,
      "nested": {"values": [1]},
      "reasoningEffort": "low",
  }


def test_primary_then_variants_load_deterministically(tmp_path):
  _write(
      tmp_path,
      _record(
          "primary",
          variants={"z": {}, "a": {}},
      ),
  )
  _write(
      tmp_path,
      _record("second", name="second-model", variants={"c": {}, "b": {}}),
  )
  assert [r.alias for _, r in _load_model_registrations(tmp_path)] == [
      "primary",
      "a",
      "z",
      "second",
      "b",
      "c",
  ]


@pytest.mark.parametrize(
    "settings,variants",
    [
        (
            {
                "provider": "google",
                "capabilities": {
                    "supports_thinking": True,
                    "thinking_efforts": ["low", "high"],
                },
                "generation": {"thinking_level": "HIGH"},
            },
            {
                "a_low": {"generation": {"thinking_level": "LOW"}},
                "b_high": {"generation": {"thinking_level": "HIGH"}},
            },
        ),
        (
            {"provider": "anthropic"},
            {"a_1m": {"generation": {"betas": ["context-1m-2025-08-07"]}}},
        ),
    ],
)
def test_shared_lookup_uses_primary_defaults_before_variants(
    tmp_path, monkeypatch, settings, variants
):
  _write(tmp_path, _record("z_primary", **settings, variants=variants))
  registrations = _load_model_registrations(tmp_path)
  primary = registrations[0][1].to_model_info()
  monkeypatch.setattr(
      model_config.ModelConfig,
      "MODEL_CONFIGS",
      {
          name: registration.to_model_info()
          for name, registration in registrations
      },
  )
  model_config.get_wire_model_info.cache_clear()
  try:
    # The variant names sort before the primary alias, but cannot become
    # the shared default merely because their spelling comes first.
    shared = model_config.get_wire_model_info(
        f"{primary.provider}/{primary.name}"
    )
    assert shared == primary
    # The primary's own level (a thinking primary must declare one).
    assert shared.thinking_level == primary.thinking_level
    assert shared.betas is None
  finally:
    model_config.get_wire_model_info.cache_clear()


@pytest.mark.parametrize("variants", [None, [], "alias"])
def test_variants_require_an_object(tmp_path, variants):
  path = _write(tmp_path, _record(variants=variants))
  with pytest.raises(ValueError, match="variants: expected an object") as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)


@pytest.mark.parametrize(
    "overrides,field",
    [
        (None, "expected an object"),
        ([], "expected an object"),
        ({"alias": "different"}, "alias"),
        ({"name": "different"}, "name"),
        ({"provider": "google"}, "provider"),
        ({"enum_name": "DIFFERENT"}, "enum_name"),
        ({"max_token": 123}, "max_token"),
        (
            {"capabilities": {"max_output_tokens": True}},
            "max_output_tokens",
        ),
        ({"order": 0}, "order"),
        ({"capabilities": {"thinking_efforts": [1]}}, "thinking_efforts"),
        ({"capabilities": {"supports_thinking": False}}, "supports_thinking"),
    ],
)
def test_invalid_variant_names_file_alias_and_field(tmp_path, overrides, field):
  path = _write(
      tmp_path,
      _record(
          capabilities={
              "supports_thinking": True,
              "thinking_efforts": ["high"],
          },
          generation={"thinking_level": "HIGH"},
          variants={"alternate": overrides},
      ),
  )
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert "variants.alternate" in str(error.value)
  assert field in str(error.value)


@pytest.mark.parametrize(
    "alias,error_text",
    [
        ("future_model", "duplicate alias"),
        ("future-model", "duplicate derived enum name"),
        ("_private", "alias"),
        ("", "alias"),
    ],
)
def test_invalid_variant_identity(tmp_path, alias, error_text):
  path = _write(tmp_path, _record(variants={alias: {}}))
  with pytest.raises(ValueError) as error:
    _load_model_registrations(tmp_path)
  assert str(path) in str(error.value)
  assert f"variants.{alias}" in str(error.value)
  assert error_text in str(error.value)


def test_variant_identity_collision_across_files_names_both_sources(tmp_path):
  first = _write(tmp_path, _record(name="model-a", variants={"alternate": {}}))
  second = _write(tmp_path, _record("alternate", name="model-b"))
  with pytest.raises(ValueError, match="duplicate alias") as error:
    _load_model_registrations(tmp_path)
  assert str(first) in str(error.value)
  assert "variants.alternate" in str(error.value)
  assert str(second) in str(error.value)


@pytest.mark.parametrize(
    "alias", ["future_model", "future-model", "future.model"]
)
def test_enum_name_is_derived_from_alias_without_matching_filename(
    tmp_path, alias
):
  _write(tmp_path, _record(alias))
  member_name, registration = _load_model_registrations(tmp_path)[0]
  assert member_name == "FUTURE_MODEL"
  assert registration.alias == alias


@pytest.mark.parametrize(
    "alias,level",
    [
        ("claude_haiku_4_5", None),
        ("gemini_3_1_pro_low", "LOW"),
        ("gemini_3_1_pro_high", "HIGH"),
        ("gemini_3_flash", "HIGH"),
    ],
)
def test_alias_is_the_member_value_and_survives_pickling(alias, level):
  member = Model(alias)
  assert member.value == member.registration.alias == alias
  assert Model[alias.upper()] is member
  assert pickle.loads(pickle.dumps(member)) is member
  assert model_config.get_model_configuration(alias).thinking_level == level
  assert model_config.ModelConfig.validate_model_name(alias)


def test_gemini_3_1_pro_low_variant_is_its_own_registration():
  primary = Model("gemini_3_1_pro_high")
  low = Model("gemini_3_1_pro_low")
  assert low is not primary
  assert low.value == low.registration.alias == "gemini_3_1_pro_low"
  assert Model["GEMINI_3_1_PRO_LOW"] is low
  primary_info = model_config.get_model_configuration("gemini_3_1_pro_high")
  low_info = model_config.get_model_configuration("gemini_3_1_pro_low")
  assert primary_info.name == low_info.name == "gemini-3.1-pro-preview"
  assert primary_info.thinking_level == "HIGH"
  assert low_info.thinking_level == "LOW"
  assert primary_info.thinking_efforts == low_info.thinking_efforts
  assert primary_info.thinking_efforts == ("low", "medium", "high")


def test_gemini_3_flash_has_one_thinking_registration():
  current = model_config.get_model_configuration("gemini_3_flash")
  assert current.name == "gemini-3-flash-preview"
  assert current.supports_thinking is True
  assert current.replay_reasoning is True
  assert current.thinking_level == "HIGH"
  assert current.thinking_efforts == ("minimal", "low", "medium", "high")
  assert not [
      member
      for member in Model
      if member.registration.name == "gemini-3-flash-preview"
      and member.registration.alias != "gemini_3_flash"
  ]


@pytest.mark.parametrize(
    "filename,alias",
    [
        ("gemini-3.5-flash.json", "gemini_3_5_flash"),
        ("gemini-3.8-flash.json", "gemini_3_8_flash"),
        ("gpt-5.4.json", "gpt_5_4"),
        ("gpt-5.6-sol.json", "gpt_5_6_sol"),
        ("gpt-6-astra.json", "gpt_6_astra"),
    ],
)
def test_models_without_variants_register_their_alias(filename, alias):
  record = json.loads((MODEL_CONFIG_DIR / filename).read_text())
  assert not record.get("variants")
  assert record["alias"] == alias
  member = Model(alias)
  assert member is Model[alias.upper()]
  assert member.value == member.registration.alias == alias


@pytest.mark.parametrize(
    "reference",
    ["gpt_5_nano", "openai/gpt-5-nano", "litellm/openai/gpt-5-nano"],
)
def test_gpt_5_nano_preserves_catalog_settings_without_root_file(
    tmp_path, monkeypatch, reference
):
  monkeypatch.setattr(
      model_config, "MODELS_JSON_PATH", tmp_path / "models.json"
  )
  # Track the environment write made by capture_model_catalog_snapshot so
  # its empty snapshot cannot mask custom catalogs in later tests.
  monkeypatch.setenv(model_config.MODEL_CATALOG_SNAPSHOT_ENV, "{}")
  try:
    assert json.loads(model_config.capture_model_catalog_snapshot()) == {}
    wrapped = reference.startswith("litellm/")
    expected = model_config.ModelInfo(
        name="gpt-5-nano",
        provider="openai",
        api_key_env="OPENAI_API_KEY",
        # The configuration states that gpt-5-nano takes no temperature and
        # does not carry its reasoning over between calls. Neither is the
        # default of an OpenAI model, so both come from the file.
        default_temperature=None,
        supports_sampling=False,
        supports_thinking=True,
        thinking_level="HIGH",
        thinking_efforts=("low", "medium", "high"),
        responses_reasoning_replay=False,
        context_window=400000,
        max_input_tokens=272000,
        max_tokens=128000,
        transport="litellm" if wrapped else "native",
        litellm_model_name="openai/gpt-5-nano" if wrapped else None,
        opencode_options={
            "forceReasoning": True,
            "reasoningSummary": "auto",
            "store": False,
            "include": ["reasoning.encrypted_content"],
            "reasoningEffort": "high",
        },
        provider_contract_version=2,
    )
    actual = model_config.get_model_configuration(reference)
    # Catalog and gateway metadata are set aside below; the request settings
    # must equal the expected record. Catalog contents have independent
    # fixtures.
    assert actual.openclaw_gateway_template == "gpt-5.2"
    assert actual.openclaw_gateway_contract["cost"]["input"] == 0.05
    assert (
        replace(
            actual,
            opencode_catalog=None,
            openclaw_gateway_template=None,
            openclaw_gateway_contract=None,
            catalog_cost=None,
        )
        == expected
    )
  finally:
    model_config.get_model_configuration.cache_clear()


def test_aliases_that_differ_only_in_case_collide(tmp_path):
  _write(tmp_path, _record("claude_sonnet_4_5", name="model-a"))
  _write(tmp_path, _record("CLAUDE_SONNET_4_5", name="model-b"))
  with pytest.raises(ValueError, match="duplicate derived enum name"):
    _load_model_registrations(tmp_path)


@pytest.mark.parametrize(
    "filename",
    [
        "future-wire-id.json",
        "future-wire-id--high.json",
        "future-wire-id--1m.json",
    ],
)
def test_filename_uses_model_name_without_vendor_prefix(tmp_path, filename):
  _write(
      tmp_path,
      _record(name="vendor/future-wire-id", provider="openrouter"),
      filename,
  )
  _, registration = _load_model_registrations(tmp_path)[0]
  assert registration.name == "vendor/future-wire-id"
  assert registration.alias == "future_model"


@pytest.mark.parametrize(
    "filename",
    [
        "future_model.json",
        "other-model.json",
        "future-wire-id--.json",
        "future-wire-id--HIGH.json",
        "future-wire-id--_private.json",
        "My OpenAI model.json",
    ],
)
def test_filename_does_not_determine_model_identity(tmp_path, filename):
  _write(tmp_path, _record(), filename)
  member_name, registration = _load_model_registrations(tmp_path)[0]
  assert member_name == "FUTURE_MODEL"
  assert registration.alias == "future_model"
  assert registration.to_model_info().name == "future-wire-id"


def test_missing_and_empty_directory_fail(tmp_path):
  with pytest.raises(ValueError, match="directory is missing"):
    _load_model_registrations(tmp_path / "missing")
  (tmp_path / "README.md").write_text("No registrations", encoding="utf-8")
  with pytest.raises(ValueError, match="has no JSON files"):
    _load_model_registrations(tmp_path)


def test_discovery_sorts_filenames_and_ignores_other_files(tmp_path):
  for alias, filename in [
      ("z", "05.json"),
      ("c", "03.json"),
      ("b", "04.json"),
      ("y", "01.json"),
      ("a", "02.json"),
  ]:
    _write(tmp_path, _record(alias, name=f"model-{alias}"), filename)
  (tmp_path / "README.md").write_text("ignored", encoding="utf-8")
  (tmp_path / "template.json.example").write_text("ignored", encoding="utf-8")
  (tmp_path / "vllm").mkdir()
  (tmp_path / "vllm/profile.json").write_text("ignored", encoding="utf-8")
  assert [r.alias for _, r in _load_model_registrations(tmp_path)] == [
      "y",
      "a",
      "c",
      "b",
      "z",
  ]


@pytest.mark.parametrize("member", list(Model), ids=lambda member: member.name)
def test_enum_interfaces_and_pickle_remain_compatible(member):
  assert getattr(Model, member.name) is member
  assert Model[member.name] is member
  assert Model(member.value) is member
  assert member.registration.alias == member.value
  assert pickle.loads(pickle.dumps(member)) is member


@pytest.mark.parametrize(
    "example_path",
    sorted((MODEL_CONFIG_DIR / "examples").glob("*.json")),
    ids=lambda path: path.stem,
)
def test_readme_example_is_a_valid_configuration(tmp_path, example_path):
  readme = (MODEL_CONFIG_DIR / "README.md").read_text(encoding="utf-8")
  assert f"examples/{example_path.name}" in readme
  record = json.loads(example_path.read_text())
  assert "advanced" not in record
  _write(tmp_path, record)
  registrations = _load_model_registrations(tmp_path)
  member_name, registration = registrations[0]
  assert member_name == record["alias"].upper()
  assert registration.alias == record["alias"]
  assert registration.provider == record["provider"]
  if registration.provider == "google":
    assert {
        r.alias: r.to_model_info().thinking_level for _, r in registrations
    } == {"example_google": "HIGH"}
  if registration.capabilities.thinking_contract == "manual_budget":
    assert (
        registration.generation.thinking_budget_tokens
        < registration.capabilities.max_output_tokens
    )


@pytest.mark.parametrize("with_variants", [False, True])
def test_json_only_onboarding_reaches_resolver_and_harnesses(
    tmp_path, with_variants
):
  """Load the unchanged Python module beside a catalog with four new JSONs.

  A fresh process avoids replacing the running test suite's enum. Importing
  from another working directory also checks module-relative discovery, as
  used by the evaluator's COPY of the entire multiverse source directory.
  """
  shutil.copyfile(model_config.__file__, tmp_path / "model_config.py")
  configs = tmp_path / "configs"
  shutil.copytree(MODEL_CONFIG_DIR, configs)
  for provider in ("openai", "anthropic", "google", "openrouter"):
    record = _record(
        f"json_test_{provider}",
        name=f"json-test-{provider}",
        provider=provider,
        whole_toolset_discovery=True,
        capabilities={
            "context_window": 1_000_000,
            "max_output_tokens": 64000,
            "supports_thinking": True,
            "thinking_efforts": ["low", "medium", "high"],
        },
        generation={"thinking_level": "HIGH"},
    )
    if with_variants:
      record["variants"] = {
          f"json_test_{provider}_low": {"generation": {"thinking_level": "LOW"}}
      }
    if provider == "anthropic":
      record["capabilities"]["thinking_contract"] = "adaptive"
      record["advanced"] = {
          "hermes": {"adaptive_guard_prefix": "json-test-anthropic"}
      }
    if provider == "google":
      record["capabilities"]["supports_sampling"] = False
    if provider == "openrouter":
      record["name"] = "test-vendor/json-test-openrouter"
    _write(configs, record, f"custom-{provider}-settings.json")

  code = textwrap.dedent("""\
      import importlib.util
      import json
      import pickle
      import sys
      from pathlib import Path

      path = Path(sys.argv[1])
      with_variants = sys.argv[2] == "True"
      spec = importlib.util.spec_from_file_location(
          "multiverse.model_registry.model_config", path
      )
      c = importlib.util.module_from_spec(spec)
      sys.modules[spec.name] = c
      spec.loader.exec_module(c)

      from multiverse.model_registry import harness_artifacts as a
      from multiverse.harnesses.openclaw.backend import _openclaw_discovery_mode
      from multiverse.utils.model_utils import (
          make_openhands_reasoning_config,
          make_openhands_chat_reasoning_overrides,
          make_opencode_reasoning_options,
          make_litellm_reasoning_kwargs,
      )

      overlay = a.build_opencode_catalog()
      policy = a.build_model_policy()["models"]
      for provider in ("openai", "anthropic", "google", "openrouter"):
          alias = "json_test_" + provider
          member = c.Model(alias)
          assert c.Model[alias.upper()] is member
          info = c.get_model_configuration(alias)
          assert pickle.loads(pickle.dumps(member)) is member
          assert c.ModelConfig.validate_model_name(alias)
          wire = provider + "/" + info.name
          qualified = c.get_model_configuration(wire)
          wrapped = c.get_model_configuration("litellm/" + wire)
          assert wrapped.transport == "litellm"
          # Wire references use the primary declaration even with variants.
          assert qualified == info
          assert wrapped.thinking_efforts == ("low", "medium", "high")
          assert wrapped.thinking_level == info.thinking_level
          # Replay follows thinking for providers that replay through
          # reasoning fields / thought signatures.
          replays = provider in ("google", "openrouter")
          assert c.get_wire_model_info(wire).replay_reasoning is replays
          assert (
              wire in c.registered_models_where(lambda i: i.replay_reasoning)
          ) is replays
          row = overlay[provider]["models"][info.name]
          assert row["reasoning"] is True
          assert row["limit"] == {"context": 1_000_000, "output": 64000}
          assert policy[info.name.rsplit("/", 1)[-1]]["thinkingEfforts"] == [
              "low", "medium", "high"
          ]
          assert _openclaw_discovery_mode(wire, info) == "whole-toolset"
          adapter_wire = ("gemini/" + info.name) if provider == "google" else wire
          assert (make_openhands_reasoning_config(adapter_wire)
                  or make_openhands_chat_reasoning_overrides(adapter_wire))
          assert make_opencode_reasoning_options(adapter_wire)
          assert make_litellm_reasoning_kwargs(adapter_wire)

          if with_variants:
              variant_alias = alias + "_low"
              variant_member = c.Model(variant_alias)
              assert c.Model[variant_alias.upper()] is variant_member
              assert pickle.loads(pickle.dumps(variant_member)) is variant_member
              assert c.ModelConfig.validate_model_name(variant_alias)
              variant_info = c.get_model_configuration(variant_alias)
              assert variant_member.value == variant_alias
              assert variant_member.registration.alias == variant_alias
              assert variant_info.name == info.name
              assert variant_info.thinking_level == "LOW"
              assert variant_info.max_tokens == info.max_tokens

      hermes = a.build_hermes_policy()
      assert "json-test-anthropic" in hermes["adaptive_only_claude_prefixes"]
      assert "json-test-google" in hermes["no_sampling_google_models"]
      assert ("test-vendor/json-test-openrouter"
              in hermes["trusted_openrouter_reasoning_models"])

      # Files are read once at startup, not again during cached resolution.
      record_path = path.parent / "configs/custom-openai-settings.json"
      record = json.loads(record_path.read_text())
      record["capabilities"]["max_output_tokens"] = 123
      record_path.write_text(json.dumps(record))
      c.get_model_configuration.cache_clear()
      assert c.get_model_configuration("json_test_openai").max_tokens == 64000
      print("JSON-only onboarding passed for all four providers")
  """)
  env = dict(os.environ)
  repo = str(MODEL_CONFIG_DIR.parents[2])
  env["PYTHONPATH"] = os.pathsep.join([repo, env.get("PYTHONPATH", "")])
  result = subprocess.run(
      [
          sys.executable,
          "-c",
          code,
          str(tmp_path / "model_config.py"),
          str(with_variants),
      ],
      cwd=tmp_path,
      env=env,
      capture_output=True,
      text=True,
      timeout=60,
      check=False,
  )
  assert result.returncode == 0, result.stdout + result.stderr
  assert "JSON-only onboarding passed for all four providers" in result.stdout


def _canonical_key_order(document: dict) -> list:
  """Schema order: identity/routing and sections as declared, variants last."""
  import dataclasses

  from multiverse.model_registry import shared_settings

  top = [
      "schema_version",
      *(
          f.name
          for f in dataclasses.fields(model_config.ModelRegistration)
          if f.init
      ),
      "variants",
  ]
  problems = []
  if list(document) != sorted(document, key=top.index):
    problems.append(f"top level: expected {sorted(document, key=top.index)}")
  for section, cls in (
      ("capabilities", shared_settings.ModelCapabilities),
      ("generation", shared_settings.ModelGeneration),
      ("pricing", shared_settings.ModelPricing),
      ("metadata", shared_settings.ModelMetadata),
      ("advanced", shared_settings.ModelAdvanced),
  ):
    keys = list(document.get(section) or {})
    order = [f.name for f in dataclasses.fields(cls)]
    if keys != sorted(keys, key=order.index):
      problems.append(f"{section}: expected {sorted(keys, key=order.index)}")
  for alias, variant in (document.get("variants") or {}).items():
    problems += [
        f"variants.{alias}: {p}" for p in _canonical_key_order(variant)
    ]
  return problems


def test_model_configs_use_one_canonical_key_order():
  """Every config lists keys in schema order, so files read the same way."""
  paths = [
      *model_document_paths(MODEL_CONFIG_DIR),
      *sorted((MODEL_CONFIG_DIR / "examples").glob("*.json")),
  ]
  assert paths
  problems = {
      path.name: issues
      for path in paths
      if (issues := _canonical_key_order(json.loads(path.read_text())))
  }
  assert not problems, problems


@pytest.mark.parametrize(
    "provider,supports_thinking,expected",
    [
        ("openrouter", True, True),
        ("google", True, True),
        ("openrouter", False, False),
        ("openai", True, False),
        ("anthropic", True, False),
    ],
)
def test_reasoning_replay_follows_thinking(
    tmp_path, provider, supports_thinking, expected
):
  capabilities = {"supports_thinking": supports_thinking}
  generation = {}
  if supports_thinking:
    capabilities["thinking_efforts"] = ["low", "high"]
    generation["thinking_level"] = "HIGH"
  if provider == "anthropic" and supports_thinking:
    capabilities["thinking_contract"] = "adaptive"
  _write(
      tmp_path,
      _record(
          name=(
              "vendor/future-wire-id"
              if provider == "openrouter"
              else "future-wire-id"
          ),
          provider=provider,
          capabilities=capabilities,
          generation=generation,
      ),
  )
  _, registration = _load_model_registrations(tmp_path)[0]
  assert registration.to_model_info().replay_reasoning is expected


def test_reasoning_replay_is_not_a_config_option(tmp_path):
  _write(
      tmp_path,
      _record(
          provider="google",
          capabilities={
              "supports_thinking": True,
              "thinking_efforts": ["high"],
          },
          generation={"thinking_level": "HIGH", "replay_reasoning": False},
      ),
  )
  with pytest.raises(ValueError, match="replay_reasoning"):
    _load_model_registrations(tmp_path)
