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

"""Shared, side-effect-free discovery and decoding of model documents."""

import copy
import json
from pathlib import Path

SHARED_DOCUMENT_FIELDS = frozenset({
    "alias",
    "name",
    "provider",
    "deployment",
    "api_key_env",
    "api_base_env",
    "whole_toolset_discovery",
    "openrouter_quantization_pin",
    "openrouter_provider_pin",
    "capabilities",
    "generation",
    "pricing",
    "metadata",
    "advanced",
})


class _ObjectPairs(list):
  pass


def _object(value, path=""):
  if isinstance(value, _ObjectPairs):
    result = {}
    for key, child in value:
      location = f"{path}.{key}" if path else key
      if key in result:
        raise ValueError(f"{location}: duplicate JSON field")
      result[key] = _object(child, location)
    return result
  if isinstance(value, list):
    return [_object(child, f"{path}[{i}]") for i, child in enumerate(value)]
  return value


def _reject_constant(value):
  raise ValueError(f"invalid JSON constant {value!r}")


def read_json_object(path: Path) -> dict:
  """Reject duplicate keys and non-JSON numbers, with nested field paths."""
  value = _object(
      json.loads(
          path.read_text(encoding="utf-8"),
          object_pairs_hook=_ObjectPairs,
          parse_constant=_reject_constant,
      )
  )
  if not isinstance(value, dict):
    raise ValueError("expected one model configuration object")
  return value


# The two files in the configuration directory that describe no model: the
# default settings. `_default.json` holds the ones of every model of an API
# provider, and `_vllm_default.json` the ones of a model served with vLLM. A
# model without a configuration runs with them, a configuration states only
# what differs from them, and harness adapters read the same record. Their
# names start with an underscore, so that a listing of the directory shows
# them first; no model file starts with one.
DEFAULT_SETTINGS_FILE = "_default.json"
VLLM_DEFAULT_SETTINGS_FILE = "_vllm_default.json"
DEFAULT_SETTINGS_PATH = (
    Path(__file__).resolve().parent / "configs" / DEFAULT_SETTINGS_FILE
)
VLLM_DEFAULT_SETTINGS_PATH = (
    Path(__file__).resolve().parent / "configs" / VLLM_DEFAULT_SETTINGS_FILE
)
# The Anthropic request format and the OpenAI reasoning replay do not exist
# on the vLLM transport, so they have no vLLM default.
_VLLM_DEFAULT_SETTING_FIELDS = {
    "capabilities": frozenset(
        {"supports_thinking", "supports_sampling", "thinking_efforts"}
    ),
    "generation": frozenset({"thinking_level", "default_temperature"}),
}
_DEFAULT_SETTING_FIELDS = {
    "capabilities": frozenset({
        "supports_thinking",
        "supports_sampling",
        "thinking_efforts",
        "thinking_contract",
    }),
    "generation": frozenset(
        {"thinking_level", "default_temperature", "responses_reasoning_replay"}
    ),
}


def _validate_default_sections(
    settings: dict, path: str, fields: dict = _DEFAULT_SETTING_FIELDS
) -> None:
  for section, value in settings.items():
    location = f"{path}{section}"
    if section not in fields:
      raise ValueError(f"{location}: unknown section")
    if not isinstance(value, dict):
      raise ValueError(f"{location}: expected an object")
    unknown = value.keys() - fields[section]
    if unknown:
      raise ValueError(
          f"{location}.{sorted(unknown)[0]}: not a setting with a default"
      )


def read_default_settings(path: Path = DEFAULT_SETTINGS_PATH) -> dict:
  """Read the default settings file.

  `capabilities` and `generation` hold the defaults of every API provider;
  `providers.<provider>` holds the ones of a single provider.
  """
  try:
    settings = read_json_object(path)
    providers = settings.pop("providers", {})
    if not isinstance(providers, dict):
      raise ValueError("providers: expected an object")
    _validate_default_sections(settings, "")
    for provider, overrides in providers.items():
      if not isinstance(overrides, dict):
        raise ValueError(f"providers.{provider}: expected an object")
      _validate_default_sections(overrides, f"providers.{provider}.")
  except (OSError, ValueError) as error:
    raise ValueError(f"{path}: {error}") from error
  return {**settings, "providers": providers}


def read_vllm_default_settings(
    path: Path = VLLM_DEFAULT_SETTINGS_PATH,
) -> dict:
  """Read the default settings of a model served with vLLM.

  The file has the `capabilities` and `generation` sections only.
  """
  try:
    settings = read_json_object(path)
    _validate_default_sections(settings, "", _VLLM_DEFAULT_SETTING_FIELDS)
  except (OSError, ValueError) as error:
    raise ValueError(f"{path}: {error}") from error
  return {
      section: settings.get(section, {})
      for section in _VLLM_DEFAULT_SETTING_FIELDS
  }


def default_settings_for(provider: str, defaults: dict) -> dict:
  """The default sections of one provider: the shared ones, then its own."""
  merged = {
      section: copy.deepcopy(defaults.get(section, {}))
      for section in _DEFAULT_SETTING_FIELDS
  }
  for section, overrides in (
      defaults.get("providers", {}).get(provider, {}).items()
  ):
    merged[section].update(copy.deepcopy(overrides))
  return merged


def model_document_paths(directory: Path, paths=None) -> list[Path]:
  if not directory.is_dir():
    raise ValueError(f"model configuration directory is missing: {directory}")
  result = [
      p
      for p in sorted(paths if paths is not None else directory.glob("*.json"))
      if p.is_file() and not p.name.startswith("_")
  ]
  if not result:
    raise ValueError(
        f"model configuration directory has no JSON files: {directory}"
    )
  return result


def validate_model_document(data: dict) -> dict:
  """Validate transport-owned fields."""
  data = dict(data)
  if "deployment" in data and data.get("provider") != "vllm":
    raise ValueError("deployment requires provider vllm")
  if data.get("provider") == "vllm":
    missing = {"alias", "name", "provider"} - data.keys()
    if missing:
      raise ValueError(f"missing required fields: {', '.join(sorted(missing))}")
    if "deployment" in data and not isinstance(data["deployment"], dict):
      raise ValueError("deployment: expected an object when supplied")
    unknown = data.keys() - SHARED_DOCUMENT_FIELDS - {"variants"}
    if unknown:
      raise ValueError(f"unknown fields: {', '.join(sorted(unknown))}")
    for field in ("alias", "name"):
      if not isinstance(data[field], str) or not data[field].strip():
        raise ValueError(f"{field}: expected a non-empty string")
    if any(
        data.get(field) is not None for field in ("api_key_env", "api_base_env")
    ):
      raise ValueError(
          "vllm credentials and endpoints are selected by --vllm_profile"
      )
  return data


def read_model_document(path: Path) -> dict:
  return validate_model_document(read_json_object(path))


def merge_variant_settings(
    base: dict, overrides: dict, *, within_section: bool = False
) -> dict:
  """Merge nested settings; arrays replace and null clears inherited values."""
  merged = copy.deepcopy(base)
  for key, value in overrides.items():
    if (
        isinstance(value, dict)
        and isinstance(merged.get(key), dict)
        and (
            within_section
            or key in {
                "capabilities",
                "generation",
                "pricing",
                "metadata",
                "advanced",
            }
        )
    ):
      merged[key] = merge_variant_settings(
          merged[key], value, within_section=True
      )
    else:
      merged[key] = copy.deepcopy(value)
  return merged
