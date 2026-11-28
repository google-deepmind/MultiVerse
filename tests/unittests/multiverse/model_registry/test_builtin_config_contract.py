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

"""What a built-in model file states, and what it leaves to the defaults.

A configuration states only what differs from the default settings; with the
defaults filled in, every file is a full declaration. The defaults of an API
provider are in `_default.json` and the ones of a model served with vLLM in
`_vllm_default.json`.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import default_native_model_info
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import thinking_level_required
from multiverse.model_registry.model_documents import merge_variant_settings
from multiverse.model_registry.model_documents import model_document_paths
from multiverse.model_registry.shared_settings import API_PROVIDERS
from multiverse.model_registry.shared_settings import default_settings
from multiverse.model_registry.shared_settings import require_full_declaration
from multiverse.model_registry.shared_settings import vllm_default_settings
from multiverse.model_registry.shared_settings import with_default_declaration

_FILES = model_document_paths(MODEL_CONFIG_DIR) + sorted(
    (MODEL_CONFIG_DIR / "examples").glob("*.json")
)


def _defaulted_settings(*sources):
  """Every setting that the given default sections state."""
  fields = set()
  for sections in sources:
    for section in ("capabilities", "generation"):
      fields.update((section, field) for field in sections.get(section, {}))
  return tuple(sorted(fields))


# The settings that a configuration of an API provider may leave out: the
# ones of `_default.json`, for all providers or for one of them.
_DEFAULTED = _defaulted_settings(
    default_settings(), *default_settings()["providers"].values()
)
# The settings that a vLLM configuration may leave out: the ones of
# `_vllm_default.json`, and the context window, which is the server's
# `max_model_len`.
_VLLM_DEFAULTED = _defaulted_settings(vllm_default_settings()) + (
    ("capabilities", "context_window"),
)


def _declarations(path: Path):
  document = json.loads(path.read_text(encoding="utf-8"))
  variants = document.pop("variants", {})
  yield document["alias"], document
  for alias, overrides in variants.items():
    yield alias, merge_variant_settings(document, overrides)


def _normal(value):
  return value.lower() if isinstance(value, str) else value


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.name)
def test_builtin_config_is_a_full_declaration_with_the_defaults(path):
  for alias, stated in _declarations(path):
    declared = with_default_declaration(stated)
    require_full_declaration(declared)
    capabilities = declared["capabilities"]
    generation = declared["generation"]
    sends_effort = thinking_level_required(
        capabilities["supports_thinking"],
        capabilities.get("thinking_contract"),
        capabilities.get("thinking_effort_with_manual_budget", False),
    )
    ladder = capabilities.get("thinking_efforts")
    level = generation.get("thinking_level")
    if sends_effort:
      assert ladder, alias
      assert level is not None and level.lower() in ladder, (alias, level)
    else:
      assert ladder is None and level is None, alias
  registrations = _load_model_registrations(MODEL_CONFIG_DIR, paths=[path])
  for _, registration in registrations:
    info = registration.to_model_info()
    expected = 1 if info.provider == "vllm" else 2
    assert info.provider_contract_version == expected, registration.alias


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.name)
def test_builtin_config_states_only_what_differs_from_the_defaults(path):
  """A reader of a file sees the departures of the model at once, and a
  written-out default cannot go stale when the default changes."""
  stated = json.loads(path.read_text(encoding="utf-8"))
  stated.pop("variants", None)
  defaulted = (
      _DEFAULTED if stated["provider"] in API_PROVIDERS else _VLLM_DEFAULTED
  )
  for section, field in defaulted:
    assert stated.get(section) != {}, f"{section}: empty section"
    if field not in stated.get(section, {}):
      continue
    without = copy.deepcopy(stated)
    del without[section][field]
    default = with_default_declaration(without)[section].get(field)
    assert _normal(stated[section][field]) != _normal(
        default
    ), f"{section}.{field} states the default {default!r}; leave it out"


def test_a_self_hosted_model_states_only_its_server(tmp_path):
  """Repository, context length and parsers are what only the author of the
  file knows. The context window is the server's, the model reasons because
  the server is given a reasoning parser, and the rest is a default."""
  document = {
      "alias": "own_model",
      "name": "own-model",
      "provider": "vllm",
      "deployment": {
          "repository": "Org/Own-Model",
          "max_model_len": 32768,
          "tool_call_parser": "hermes",
          "reasoning_parser": "qwen3",
      },
  }
  (tmp_path / "own.json").write_text(json.dumps(document))

  ((_, registration),) = _load_model_registrations(tmp_path)
  info = registration.to_model_info()

  assert info.context_window == 32768
  assert info.supports_thinking is True
  assert info.thinking_level == "HIGH"
  assert info.thinking_efforts == ("low", "medium", "high")
  assert info.supports_sampling is True
  assert info.request_temperature() == 1.0
  assert info.max_tokens is None


def test_a_self_hosted_model_without_a_reasoning_parser_does_not_reason(
    tmp_path,
):
  document = {
      "alias": "plain_model",
      "name": "plain-model",
      "provider": "vllm",
      "deployment": {
          "repository": "Org/Plain-Model",
          "max_model_len": 32768,
          "tool_call_parser": "hermes",
      },
  }
  (tmp_path / "plain.json").write_text(json.dumps(document))

  ((_, registration),) = _load_model_registrations(tmp_path)
  info = registration.to_model_info()

  assert info.supports_thinking is False
  assert info.thinking_level is None
  assert info.thinking_efforts is None
  assert info.context_window == 32768


def test_a_self_hosted_model_keeps_what_its_file_states(tmp_path):
  document = {
      "alias": "stated_model",
      "name": "stated-model",
      "provider": "vllm",
      "capabilities": {
          "context_window": 16000,
          "max_output_tokens": 4000,
          "supports_thinking": False,
      },
      "deployment": {
          "repository": "Org/Stated-Model",
          "max_model_len": 32768,
          "tool_call_parser": "hermes",
          "reasoning_parser": "qwen3",
      },
  }
  (tmp_path / "stated.json").write_text(json.dumps(document))

  ((_, registration),) = _load_model_registrations(tmp_path)
  info = registration.to_model_info()

  assert info.context_window == 16000
  assert info.max_tokens == 4000
  assert info.supports_thinking is False
  assert info.thinking_level is None


def test_a_configuration_can_be_three_lines(tmp_path):
  """Alias, name and provider are enough: the model then runs with the same
  settings as a `provider/model` reference without a configuration."""
  (tmp_path / "probe.json").write_text(
      json.dumps(
          {"alias": "short_probe", "name": "short-probe", "provider": "openai"}
      )
  )

  ((_, registration),) = _load_model_registrations(tmp_path)
  info = registration.to_model_info()
  reference = default_native_model_info("openai", "short-probe")

  assert info.supports_thinking is True
  assert info.thinking_level == "HIGH"
  for field in (
      "supports_thinking",
      "thinking_level",
      "supports_sampling",
      "default_temperature",
      "max_tokens",
      "responses_reasoning_replay",
      "replay_reasoning",
  ):
    assert getattr(info, field) == getattr(reference, field), field
  assert info.request_temperature() == reference.request_temperature() == 1.0


@pytest.mark.parametrize(
    "provider,replay",
    (("openai", True), ("anthropic", False), ("google", False)),
)
def test_only_openai_carries_reasoning_over_by_this_setting(
    tmp_path, provider, replay
):
  (tmp_path / "probe.json").write_text(
      json.dumps(
          {"alias": "replay_probe", "name": "probe", "provider": provider}
      )
  )

  ((_, registration),) = _load_model_registrations(tmp_path)

  assert registration.to_model_info().responses_reasoning_replay is replay


def test_a_stated_value_is_kept_also_when_it_is_null():
  stated = {
      "alias": "kept",
      "name": "kept",
      "provider": "openai",
      "capabilities": {"supports_thinking": False},
      "generation": {"default_temperature": 0.5},
  }

  declared = with_default_declaration(stated)

  assert declared["capabilities"] == {
      "supports_thinking": False,
      "supports_sampling": True,
  }
  assert declared["generation"] == {"default_temperature": 0.5}
  assert "supports_sampling" not in stated["capabilities"]
  null_level = with_default_declaration(
      {"provider": "google", "generation": {"thinking_level": None}}
  )
  assert null_level["generation"]["thinking_level"] is None


def test_a_manual_budget_model_gets_no_effort_filled_in():
  declared = with_default_declaration({
      "provider": "anthropic",
      "capabilities": {"thinking_contract": "manual_budget"},
      "generation": {"thinking_budget_tokens": 16000},
  })

  assert "thinking_efforts" not in declared["capabilities"]
  assert "thinking_level" not in declared["generation"]


def test_a_vllm_configuration_gets_the_vllm_defaults():
  """Without a deployment section nothing says whether the server separates
  reasoning, so the default of `_vllm_default.json` holds: reasoning on."""
  document = {"alias": "local", "name": "served", "provider": "vllm"}

  declared = with_default_declaration(document)

  assert document == {"alias": "local", "name": "served", "provider": "vllm"}
  require_full_declaration(declared)
  assert declared["capabilities"] == {
      "supports_thinking": True,
      "supports_sampling": True,
      "thinking_efforts": ["low", "medium", "high"],
  }
  assert declared["generation"] == {
      "thinking_level": "high",
      "default_temperature": 1.0,
  }


def test_a_limit_above_the_served_length_is_reported_against_the_server():
  document = {
      "alias": "local",
      "name": "served",
      "provider": "vllm",
      "capabilities": {"max_output_tokens": 40000},
      "deployment": {"repository": "Org/Model", "max_model_len": 32768},
  }

  declared = with_default_declaration(document)

  assert "context_window" not in declared["capabilities"]


def _document(**changes):
  document = {
      "alias": "contract_probe",
      "name": "contract-probe",
      "provider": "google",
      "capabilities": {
          "context_window": 200000,
          "max_output_tokens": 32000,
          "supports_thinking": True,
          "supports_sampling": True,
          "thinking_efforts": ["low", "medium", "high"],
      },
      "generation": {"thinking_level": "HIGH"},
  }
  for section, value in changes.items():
    if value is None:
      document.pop(section)
    else:
      document[section] = {**document.get(section, {}), **value}
  return document


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        (
            {"generation": {"supports_thinking": True}},
            "generation.supports_thinking: unknown field",
        ),
        (
            {"capabilities": {"thinking_efforts": ["low", "medium"]}},
            "outside the thinking_efforts ladder",
        ),
        (
            {"capabilities": {"supports_sampling": None}},
            "capabilities.supports_sampling: required",
        ),
        (
            {"generation": {"thinking_level": None}},
            "must declare generation.thinking_level",
        ),
    ],
)
def test_misplaced_or_null_declarations_are_rejected(
    tmp_path, changes, message
):
  document = _document(**changes)
  (tmp_path / "probe.json").write_text(json.dumps(document))
  with pytest.raises(ValueError, match=message.replace(".", r"\.")):
    _load_model_registrations(tmp_path)


@pytest.mark.parametrize(
    "left_out",
    (
        ("capabilities", "supports_sampling"),
        ("capabilities", "supports_thinking"),
        ("capabilities", "thinking_efforts"),
        ("generation", "thinking_level"),
        ("generation", None),
    ),
)
def test_what_a_file_leaves_out_takes_the_default(tmp_path, left_out):
  full = _document()
  ((_, expected),) = _write_and_load(tmp_path / "full", full)
  section, field = left_out
  shorter = _document()
  if field is None:
    del shorter[section]
  else:
    del shorter[section][field]

  ((_, registration),) = _write_and_load(tmp_path / "shorter", shorter)

  assert registration.to_model_info() == expected.to_model_info()


def _write_and_load(directory, document):
  directory.mkdir()
  (directory / "probe.json").write_text(json.dumps(document))
  return _load_model_registrations(directory)


def test_custom_models_json_rejects_unknown_keys(monkeypatch):
  from multiverse.model_registry.model_config import get_model_configuration
  from multiverse.model_registry.model_config import MODEL_CATALOG_SNAPSHOT_ENV

  monkeypatch.setenv(
      MODEL_CATALOG_SNAPSHOT_ENV,
      json.dumps(
          {
              "openai/probe-model": {
                  "provider": "openai",
                  "not_a_field": True,
              }
          }
      ),
  )
  get_model_configuration.cache_clear()
  try:
    with pytest.raises(ValueError, match="unsupported field 'not_a_field'"):
      get_model_configuration("openai/probe-model")
  finally:
    get_model_configuration.cache_clear()
