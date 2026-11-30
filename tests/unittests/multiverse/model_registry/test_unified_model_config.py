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

"""Unified authoring must preserve deployment and selected-route boundaries."""

import copy
from dataclasses import replace
import json
from pathlib import Path

import pytest

from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
from multiverse.model_registry import model_config as models
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.model_documents import model_document_paths
from multiverse.vllm_deployment.config import load_profile_registry

FIXTURE = (
    Path(__file__).parents[1]
    / "harnesses/fixtures/vllm/smollm3-3b-unified.json"
)


def write_model(tmp_path, mutate=None):
  data = json.loads(FIXTURE.read_text())
  if mutate:
    mutate(data)
  path = tmp_path / "arbitrary-filename.json"
  path.write_text(json.dumps(data))
  return path


def test_mixed_directory_and_variants_share_one_deployment(tmp_path):
  write_model(
      tmp_path,
      lambda d: d.update(
          variants={
              "smollm_short": {"capabilities": {"max_output_tokens": 512}}
          }
      ),
  )
  (tmp_path / "api.json").write_text(
      json.dumps({
          "alias": "api_example",
          "name": "gpt-example",
          "provider": "openai",
          "capabilities": {
              "supports_thinking": False,
              "supports_sampling": True,
          },
          "generation": {},
      })
  )
  records = {
      record.alias: record
      for _, record in models._load_model_registrations(tmp_path)
  }
  registry = load_profile_registry(tmp_path)
  assert set(records) == {"api_example", "smollm3_unified", "smollm_short"}
  assert list(registry.profiles) == ["smollm3-3b-unified"]
  assert records["smollm_short"].to_model_info().max_tokens == 512
  assert records["smollm_short"].to_model_info().context_window == 65536
  before = registry.profile_hash("smollm3-3b-unified")
  data = json.loads((tmp_path / "arbitrary-filename.json").read_text())
  data["capabilities"]["max_output_tokens"] = 1024
  (tmp_path / "arbitrary-filename.json").unlink()
  (tmp_path / "renamed.json").write_text(json.dumps(data))
  assert (
      load_profile_registry(tmp_path).profile_hash("smollm3-3b-unified")
      == before
  )


@pytest.mark.parametrize(
    "update, field",
    [
        (
            {"capabilities": {"max_output_tokens": 70000}},
            "capabilities.max_output_tokens",
        ),
        # vLLM accepts a declared level (thinking models must declare one);
        # a level on a non-thinking model is rejected.
        (
            {"generation": {"thinking_level": "HIGH"}},
            "thinking_level requires capabilities.supports_thinking",
        ),
        ({"capabilities": {"supports_thinking": "yes"}}, "supports_thinking"),
        ({"capabilities": {"supports_thinking": None}}, "supports_thinking"),
        ({"api_base_env": "OTHER_ENDPOINT"}, "vllm"),
        ({"typo": True}, "unknown fields"),
        ({"variants": {"bad": {"api_base_env": "OVERRIDE"}}}, "variants.bad"),
        ({"variants": {"bad": {"typo": 1}}}, "variants.bad"),
        ({"variants": {"bad": {"deployment": {}}}}, "variants.bad"),
        (
            {
                "variants": {
                    "bad": {"capabilities": {"max_output_tokens": 70000}}
                }
            },
            "variants.bad",
        ),
    ],
)
def test_both_readers_reject_invalid_declarations(tmp_path, update, field):
  def apply(data):
    # Section updates merge into the fixture's complete declaration.
    for key, value in copy.deepcopy(update).items():
      if key in ("capabilities", "generation"):
        data[key].update(value)
      else:
        data[key] = value

  write_model(tmp_path, apply)
  for load in (models._load_model_registrations, load_profile_registry):
    with pytest.raises(ValueError, match=field):
      load(tmp_path)


@pytest.mark.parametrize(
    "profile,key,base",
    [
        # The local profile has no endpoint setting of a user: the record
        # names the setting under which a run carries the server's address.
        ("local", "LOCAL_VLLM_API_KEY", LOCAL_VLLM_BASE_SETTING),
        ("hosted", "HOSTED_VLLM_API_KEY", "HOSTED_VLLM_API_BASE"),
    ],
)
def test_registered_alias_and_wire_bind_same_route(
    profile, key, base, monkeypatch
):
  alias = "vllm_qwen3_6_35b_a3b"
  wire = "vllm/qwen3.6-35b-a3b"
  models.validate_vllm_selection([alias], profile)
  first = models.get_model_configuration(alias, vllm_profile=profile)
  second = models.get_model_configuration(wire, vllm_profile=profile)
  assert first == second
  assert first.api_key_env == key
  assert first.api_base_env == base
  assert first.provider_contract_version == 1
  # Without a profile, in the argument or the environment, both are local.
  monkeypatch.delenv("MULTIVERSE_VLLM_PROFILE", raising=False)
  local = models.get_model_configuration(alias, vllm_profile="local")
  assert models.get_model_configuration(alias) == local
  assert models.get_model_configuration(wire) == local


def test_client_only_vllm_registration_keeps_transport_validation(tmp_path):
  data = {
      "alias": "client_only",
      "name": "served-model",
      "provider": "vllm",
      "generation": {"api_mode": "responses"},
  }
  (tmp_path / "client-only.json").write_text(json.dumps(data))
  with pytest.raises(ValueError, match="generation.api_mode"):
    models._load_model_registrations(tmp_path)


def test_vllm_policy_is_scoped_even_if_api_model_name_collides():
  info = models.get_model_configuration(
      "vllm_qwen3_6_35b_a3b", vllm_profile="local"
  )
  selected = replace(info, name="gpt-5.4", max_tokens=1234)
  policy = build_model_policy(selected_model=selected)
  assert set(policy["models"]) == {"gpt-5.4"}
  # The shared policy never carries a vLLM entry, even where an API model
  # (here OpenRouter's qwen/qwen3.6-35b-a3b) shares the bare name.
  assert not [
      key
      for key, entry in build_model_policy()["models"].items()
      if entry.get("provider") == "vllm"
  ]


def test_alias_provider_classification_does_not_need_endpoint_credentials():
  assert models.get_provider_for_model_ref("vllm_qwen3_6_35b_a3b") == "vllm"


def test_generated_editor_schema_accepts_shipped_shared_documents():
  from jsonschema import Draft202012Validator

  from tools.validate_model_config import editor_schema

  schema = editor_schema()
  Draft202012Validator.check_schema(schema)
  validator = Draft202012Validator(schema)
  for path in model_document_paths(models.MODEL_CONFIG_DIR):
    validator.validate(json.loads(path.read_text()))
  validator.validate(json.loads(FIXTURE.read_text()))


def test_deployment_section_is_found_by_alias_and_by_served_name():
  by_alias = models.get_vllm_deployment("vllm_qwen3_6_35b_a3b_fp8_a40")
  assert (
      by_alias
      == json.loads(
          (
              models.MODEL_CONFIG_DIR / "vllm-qwen3.6-35b-a3b-fp8-a40.json"
          ).read_text()
      )["deployment"]
  )
  for reference in ("vllm/qwen3.6-35b-a3b-fp8", "VLLM/qwen3.6-35b-a3b-fp8"):
    assert models.get_vllm_deployment(reference) == by_alias
  # The section is returned as a copy: the registry cannot be edited.
  by_alias["repository"] = "Edited/In-Place"
  assert (
      models.get_vllm_deployment("vllm_qwen3_6_35b_a3b_fp8_a40")["repository"]
      == "Qwen/Qwen3.6-35B-A3B-FP8"
  )


@pytest.mark.parametrize(
    "reference",
    [
        # A vLLM model file without a deployment section.
        "vllm_qwen3_1_7b_e2e",
        "vllm/qwen3-1.7b-e2e",
        # No model file: a bare served name, an unknown alias.
        "vllm/inkling-2-mini",
        "no_such_alias",
        # The served name is case-sensitive.
        "vllm/QWEN3.6-35B-A3B-FP8",
        # Not vLLM models.
        "gpt_5_6_sol",
        "openai/gpt-5.6-sol",
        "litellm/vllm/qwen3.6-35b-a3b-fp8",
    ],
)
def test_model_without_a_declared_deployment_has_none(reference):
  assert models.get_vllm_deployment(reference) is None


def test_generated_editor_schema_describes_the_relaxed_deployment_section():
  from jsonschema import Draft202012Validator

  from tools.validate_model_config import editor_schema

  schema = editor_schema()
  deployment = schema["properties"]["deployment"]
  # Only the repository and the context length are required, and no field
  # is limited to a list of values.
  assert sorted(deployment["required"]) == ["max_model_len", "repository"]
  assert "served_model_name" not in deployment["properties"]
  assert "enum" not in json.dumps(deployment)
  assert "const" not in json.dumps(deployment)
  assert deployment["additionalProperties"] is False

  validator = Draft202012Validator(schema)
  examples = models.MODEL_CONFIG_DIR / "examples"
  self_hosted = json.loads((examples / "vllm-self-hosted.json").read_text())
  assert sorted(self_hosted["deployment"]) == [
      "max_model_len",
      "reasoning_parser",
      "repository",
      "tool_call_parser",
  ]
  validator.validate(self_hosted)
  validator.validate(json.loads((examples / "vllm.json").read_text()))
  minimal = copy.deepcopy(self_hosted)
  minimal["deployment"] = {
      "repository": "Example/Model",
      "max_model_len": 65536,
      "dtype": "bfloat16",
      "quantization": "awq",
      "revision": "main",
  }
  validator.validate(minimal)
  for missing in ("repository", "max_model_len"):
    incomplete = copy.deepcopy(minimal)
    del incomplete["deployment"][missing]
    assert not validator.is_valid(incomplete)


def test_examples_cover_both_deployment_forms(tmp_path):
  examples = models.MODEL_CONFIG_DIR / "examples"
  for name in ("vllm-self-hosted.json", "vllm.json"):
    (tmp_path / name).write_text((examples / name).read_text())
  records = {
      record.alias: record
      for _, record in models._load_model_registrations(tmp_path)
  }
  assert "profile_id" not in records["example_self_hosted_model"].deployment
  assert records["example_local_model"].deployment["profile_id"] == (
      "example-local-model"
  )
  # Only the managed form is a profile of the secured controller.
  assert list(load_profile_registry(tmp_path).profiles) == [
      "example-local-model"
  ]
  for alias in records:
    info = models._bind_vllm_route(records[alias].to_model_info(), "local")
    assert info.api_base_env == LOCAL_VLLM_BASE_SETTING


def test_cli_alias_discovery_uses_checkout_not_cwd_or_benchmark_imports(
    tmp_path,
):
  import subprocess
  import sys

  directory = tmp_path / "multiverse/model_registry/configs"
  directory.mkdir(parents=True)
  # Unrelated files in the caller's cwd must neither select models nor break
  # discovery of aliases installed with this checkout.
  (directory / "broken.json").write_text("not valid JSON")
  cli_path = models.MODEL_CONFIG_DIR.parents[2] / "cli"
  script = f"""
import importlib.abc, sys
sys.path.insert(0, {str(cli_path)!r})
class BlockBenchmark(importlib.abc.MetaPathFinder):
  def find_spec(self, fullname, path, target=None):
    if fullname == 'multiverse' or fullname.startswith('multiverse.'):
      raise AssertionError('CLI imported benchmark package')
sys.meta_path.insert(0, BlockBenchmark())
from multiverse_cli.commands import _validate_vllm_cli_selection
from click import UsageError
alias = 'vllm_qwen3_6_35b_a3b'
for selected in ([alias], ['gpt_5_4', alias], ['gpt_5_4', 'gpt_5_4', alias]):
  for profile in ('local', 'hosted'):
    assert _validate_vllm_cli_selection(selected, profile) == profile
  assert _validate_vllm_cli_selection(selected, None) == 'local'
assert _validate_vllm_cli_selection(['vllm/served-model'], None) == 'local'
assert _validate_vllm_cli_selection(['gpt_5_4'], None) is None
try:
  _validate_vllm_cli_selection(['gpt_5_4'], 'local')
except UsageError as error:
  assert 'requires at least one' in str(error)
else:
  raise AssertionError('a profile without a vLLM model was accepted')
"""
  result = subprocess.run(
      [sys.executable, "-I", "-c", script],
      cwd=tmp_path,
      capture_output=True,
      text=True,
  )
  assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("supports_thinking", [None, False])
def test_api_reasoning_null_is_rejected_but_false_reaches_gateway(
    tmp_path, supports_thinking
):
  data = {
      "alias": "review_reasoning",
      "name": "review-reasoning",
      "provider": "openai",
      "capabilities": {
          "context_window": 8192,
          "max_output_tokens": 512,
          "supports_thinking": supports_thinking,
          "supports_sampling": True,
      },
      "generation": {"thinking_level": None},
  }
  (tmp_path / "model.json").write_text(json.dumps(data))
  if supports_thinking is None:
    with pytest.raises(ValueError, match="capabilities.supports_thinking"):
      models._load_model_registrations(tmp_path)
  else:
    record = models._load_model_registrations(tmp_path)[0][1].to_model_info()
    assert record.openclaw_gateway_contract["reasoning"] is False
    assert record.thinking_level is None
