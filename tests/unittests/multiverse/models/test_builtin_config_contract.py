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

"""Every built-in model file declares the full configuration contract."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from multiverse.models.model_config import _load_model_registrations
from multiverse.models.model_config import MODEL_CONFIG_DIR
from multiverse.models.model_config import thinking_level_required
from multiverse.models.model_documents import merge_variant_settings

_FILES = sorted(MODEL_CONFIG_DIR.glob("*.json")) + sorted(
    (MODEL_CONFIG_DIR / "examples").glob("*.json")
)


def _declarations(path: Path):
  document = json.loads(path.read_text(encoding="utf-8"))
  variants = document.pop("variants", {})
  yield document["alias"], document
  for alias, overrides in variants.items():
    yield alias, merge_variant_settings(document, overrides)


@pytest.mark.parametrize("path", _FILES, ids=lambda path: path.name)
def test_builtin_config_declares_the_full_contract(path):
  for alias, declared in _declarations(path):
    capabilities = declared["capabilities"]
    generation = declared["generation"]
    assert isinstance(generation, dict), alias
    for flag in ("supports_thinking", "supports_sampling"):
      assert type(capabilities.get(flag)) is bool, (alias, flag)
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
        ({"generation": None}, "generation: section is required"),
        (
            {"capabilities": {"thinking_efforts": None}},
            "capabilities.thinking_efforts: required",
        ),
        (
            {"capabilities": {"thinking_efforts": ["low", "medium"]}},
            "outside the thinking_efforts ladder",
        ),
    ],
)
def test_incomplete_or_misplaced_declarations_are_rejected(
    tmp_path, changes, message
):
  document = _document(**changes)
  capabilities = document["capabilities"]
  if capabilities.get("thinking_efforts", ...) is None:
    capabilities.pop("thinking_efforts")
  (tmp_path / "probe.json").write_text(json.dumps(document))
  with pytest.raises(ValueError, match=message.replace(".", r"\.")):
    _load_model_registrations(tmp_path)


def test_sampling_and_thinking_flags_must_be_explicit(tmp_path):
  document = _document()
  del document["capabilities"]["supports_sampling"]
  (tmp_path / "probe.json").write_text(json.dumps(document))
  with pytest.raises(ValueError, match=r"capabilities\.supports_sampling"):
    _load_model_registrations(tmp_path)


def test_custom_models_json_rejects_unknown_keys(monkeypatch):
  from multiverse.models.model_config import get_model_configuration
  from multiverse.models.model_config import MODEL_CATALOG_SNAPSHOT_ENV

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
