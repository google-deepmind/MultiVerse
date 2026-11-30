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

"""Harness-owned options reach runtime boundaries without an upstream allowlist."""

import json
from unittest.mock import patch

import pytest

from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.openclaw.backend import _build_config_set_commands
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.harnesses.openhands import backend as openhands
from multiverse.model_registry.harness_options import options_for
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelAdvanced
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.utils.model_utils import make_opencode_reasoning_options


def load_candidate(tmp_path, advanced, **extra):
  path = tmp_path / "candidate.json"
  path.write_text(
      json.dumps({
          "alias": "candidate",
          "name": "example-unbundled-model",
          "provider": "openai",
          "generation": {},
          "advanced": advanced,
          "capabilities": {
              "context_window": 200000,
              "max_output_tokens": 32000,
              "supports_thinking": False,
              "supports_sampling": True,
          },
          **extra,
      })
  )
  return path, _load_model_registrations(tmp_path)[0][1].to_model_info()


@pytest.mark.parametrize(
    "harness", ["opencode", "openclaw", "hermes", "openhands"]
)
def test_arbitrary_json_values_reach_selected_record_and_are_isolated(
    tmp_path, harness
):
  values = {
      "futureFeature": {
          "number": 1.5,
          "array": [True, None, "with spaces"],
          "removed": None,
      }
  }
  _, info = load_candidate(tmp_path, {harness: {"options": values}})

  def resolve():
    if harness == "opencode":
      return make_opencode_reasoning_options(
          f"openai/{info.name}", model_info=info
      )
    return options_for(info, harness)

  resolved = resolve()
  assert resolved["futureFeature"] == values["futureFeature"]
  resolved["futureFeature"]["array"].append("mutation")
  assert resolve()["futureFeature"] == values["futureFeature"]


@pytest.mark.parametrize(
    "harness", ["opencode", "openclaw", "hermes", "openhands"]
)
@pytest.mark.parametrize(
    "key",
    [
        "temperature",
        "max_output_tokens",
        "reasoningEffort",
        "model",
        "baseURL",
        "api_key",
    ],
)
def test_reserved_fields_rejected_even_in_nested_options(
    tmp_path, harness, key
):
  with pytest.raises(
      ValueError,
      match=rf"candidate.json.*advanced.{harness}.options.extra.{key}",
  ):
    load_candidate(tmp_path, {harness: {"options": {"extra": {key: "value"}}}})


@pytest.mark.parametrize(
    "value", [float("nan"), float("inf"), {1, 2}, object()]
)
def test_direct_python_construction_requires_json_values(value):
  with pytest.raises(ValueError, match="advanced.hermes.options.future"):
    ModelRegistration(
        alias="candidate",
        name="test",
        provider="openai",
        generation=ModelGeneration(),
        advanced=ModelAdvanced(hermes={"options": {"future": value}}),
    )


def test_opencode_options_do_not_erase_declared_reasoning_or_non_reasoning_options(
    tmp_path,
):
  path, info = load_candidate(
      tmp_path, {"opencode": {"options": {"futureFeature": "value"}}}
  )
  record = json.loads(path.read_text())
  record["capabilities"]["supports_thinking"] = True
  record["capabilities"]["thinking_efforts"] = ["low", "medium", "high"]
  record["generation"] = {"thinking_level": "low"}
  path.write_text(json.dumps(record))
  info = _load_model_registrations(tmp_path)[0][1].to_model_info()
  config = build_opencode_config(
      model=f"openai/{info.name}",
      model_info=info,
      mcp_url="http://localhost:9000/mcp",
  )
  options = config["provider"]["openai"]["models"][info.name]["options"]
  assert options["futureFeature"] == "value"
  assert options["reasoningEffort"] == "low"


def test_hermes_merges_profile_options_without_losing_defaults(tmp_path):
  _, info = load_candidate(
      tmp_path,
      {
          "hermes": {
              "options": {
                  "compression": {
                      "threshold": 0.9,
                      "futureFeature": ["one", "two"],
                  },
                  "futureFeature": None,
              }
          }
      },
  )
  config = build_hermes_config(
      model=f"openai/{info.name}",
      model_info=info,
      mcp_url="http://localhost:9000/mcp",
  )
  assert config["compression"]["threshold"] == 0.9
  assert config["compression"]["futureFeature"] == ["one", "two"]
  assert config["model"]["default"] == info.name
  assert config["futureFeature"] is None


def test_openclaw_argv_preserves_json_strings_and_routing(tmp_path):
  _, info = load_candidate(
      tmp_path,
      {
          "openclaw": {
              "options": {
                  "params": {
                      "futureFeature": "spaces and 'quotes' $(never-a-shell)"
                  },
              }
          }
      },
      provider="openrouter",
      name="vendor/model",
      openrouter_provider_pin=["Example"],
  )
  commands = _build_config_set_commands(
      port=9000,
      token="test",
      model="openrouter/vendor/model",
      turn_deadline_seconds=900,
      provider_environment={},
      model_info=info,
  )
  command = commands[-1]
  assert command[:3] == ["config", "set", "agents.defaults.params"]
  forwarded = json.loads(command[3])
  assert forwarded["futureFeature"] == "spaces and 'quotes' $(never-a-shell)"
  assert forwarded["provider"]["only"] == ["Example"]
  assert command[4] == "--strict-json"


@pytest.mark.parametrize(
    "options", [{"params.provider": "escape"}, {"params": None}]
)
def test_openclaw_cannot_bypass_routing_with_paths_or_null(tmp_path, options):
  with pytest.raises(ValueError):
    load_candidate(tmp_path, {"openclaw": {"options": options}})


def test_openhands_host_container_roundtrip_carries_options(
    tmp_path, monkeypatch
):
  _, info = load_candidate(
      tmp_path,
      {
          "openhands": {
              "options": {"litellm_extra_body": {"futureFeature": [1, None]}}
          }
      },
  )
  with (
      patch.object(openhands, "get_model_configuration", return_value=info),
      patch.object(openhands, "get_model_api_key", return_value="offline"),
  ):
    env = openhands.build_openhands_eval_environment(
        action_model="candidate", mcp_port=9000
    )
  monkeypatch.setenv("OPENHANDS_MODEL_INFO", env["OPENHANDS_MODEL_INFO"])
  recovered = openhands._open_hands_selected_info(env["OPENHANDS_MODEL"])
  assert options_for(recovered, "openhands") == options_for(info, "openhands")


def test_variants_merge_options_replace_arrays_and_preserve_null(tmp_path):
  path, _ = load_candidate(
      tmp_path,
      {
          "hermes": {
              "options": {
                  "future": {"array": [1], "nullable": "old", "keep": True}
              }
          }
      },
      variants={
          "candidate_variant": {
              "advanced": {
                  "hermes": {
                      "options": {"future": {"array": [2, 3], "nullable": None}}
                  }
              }
          }
      },
  )
  registrations = _load_model_registrations(tmp_path, paths=[path])
  by_alias = {reg.alias: reg.to_model_info() for _, reg in registrations}
  assert options_for(by_alias["candidate_variant"], "hermes")["future"] == {
      "array": [2, 3],
      "nullable": None,
      "keep": True,
  }
  assert options_for(by_alias["candidate"], "hermes")["future"]["array"] == [1]


def test_checker_does_not_print_arbitrary_option_values(tmp_path):
  from tests.unittests.multiverse.model_registry.test_model_onboarding import run_check

  path, _ = load_candidate(
      tmp_path, {"opencode": {"options": {"futureFeature": "sensitive-marker"}}}
  )
  result, report = run_check("--file", path, "--harness", "opencode")
  assert result.returncode == 0
  row = report["models"][0]["harnesses"][0]
  assert row["status"] == "external_verification_required"
  assert "sensitive-marker" not in result.stdout + result.stderr
  assert "options_destination" in row
  _, repeated = run_check("--file", path, "--harness", "opencode")
  assert repeated == report


def test_runtime_record_also_validates_options():
  with pytest.raises(ValueError, match="routing"):
    ModelInfo(
        "test",
        "openai",
        "unused",
        harness_options={"hermes": {"provider": "another"}},
    )


def test_pinned_openhands_forwards_options_on_multiple_requests(
    tmp_path, monkeypatch
):
  sdk = pytest.importorskip("openhands.sdk")
  from litellm import ModelResponse
  from openhands.sdk.llm import Message
  from openhands.sdk.llm import TextContent

  _, info = load_candidate(
      tmp_path,
      {
          "openhands": {
              "options": {
                  "seed": 123,
                  "litellm_extra_body": {"service_tier": "default"},
              }
          }
      },
  )
  calls = []

  def transport(
      self, *, messages, enable_streaming=False, on_token=None, **kwargs
  ):
    calls.append(
        self._prepare_transport_kwargs(
            messages=messages, enable_streaming=enable_streaming, **kwargs
        )
    )
    return ModelResponse(
        model=self.model,
        choices=[{
            "index": 0,
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "Recorded."},
        }],
        usage={"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
    )

  monkeypatch.setattr(sdk.LLM, "_transport_call", transport)
  llm = sdk.LLM(
      model="openai/gpt-4.1",
      api_key="offline-only",
      **openhands.build_openhands_llm_options("openai/gpt-4.1", info),
  )
  messages = [Message(role="user", content=[TextContent(text="Check item A.")])]
  for _ in range(2):
    result = llm.completion(messages=messages)
    messages.extend([
        result.message,
        Message(role="user", content=[TextContent(text="Continue.")]),
    ])
  assert len(calls) == 2
  for call in calls:
    assert call["seed"] == 123
    assert call["extra_body"]["service_tier"] == "default"
