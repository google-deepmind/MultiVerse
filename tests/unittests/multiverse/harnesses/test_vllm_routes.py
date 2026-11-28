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

"""vLLM action models use explicit scoped routes in native harness clients."""

from dataclasses import replace
import json
import os
from types import SimpleNamespace

import pytest

from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.common.vllm_route import VLLM_HARNESS_KEY_ENV
from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.openclaw.backend import _build_config_set_commands as build_openclaw_config_commands
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.harnesses.openhands.backend import _open_hands_selected_info
from multiverse.harnesses.openhands.backend import build_openhands_eval_environment
from multiverse.harnesses.openhands.backend import build_openhands_llm_options
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.harness_artifacts import build_opencode_catalog
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.providers.model_factory import ModelFactory
from multiverse.providers.provider_capacity import _pool_key
from multiverse.vllm_deployment.config import load_profile_registry
from tests.unittests.multiverse.harnesses.test_model_policy_injection import launch_runner_owned_openclaw_gateway


def test_e2e_model_uses_committed_client_settings_without_a_server_profile():
  info = get_model_configuration("vllm/qwen3-1.7b-e2e", vllm_profile="local")
  assert (
      get_model_configuration("vllm_qwen3_1_7b_e2e", vllm_profile="local")
      == info
  )
  assert info.default_temperature == 0.0
  assert info.max_tokens == 1024
  assert info.context_window == 65536
  assert "qwen3-1.7b-e2e" not in load_profile_registry().profiles


def test_openhands_vllm_uses_selected_endpoint_and_key(tmp_path, monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
  monkeypatch.setenv("OPENAI_BASE_URL", "https://unrelated.example/v1")
  snapshot = create_credential_snapshot(
      ["vllm/qwen3-1.7b-e2e"],
      env_path=tmp_path / "absent.env",
      environ={"LOCAL_VLLM_API_KEY": "selected-vllm-key"},
      vllm_profile="local",
      local_vllm_base="http://127.0.0.1:8777/v1",
  )
  try:
    environment = build_openhands_eval_environment(
        action_model="vllm/qwen3-1.7b-e2e",
        mcp_port=7101,
        credential_snapshot=snapshot,
    )
    assert environment["OPENHANDS_MODEL"] == "openai/qwen3-1.7b-e2e"
    assert environment["OPENHANDS_BASE_URL"] == "http://127.0.0.1:8777/v1"
    assert environment["OPENHANDS_API_KEY"] == "selected-vllm-key"
    options = build_openhands_llm_options(
        environment["OPENHANDS_MODEL"],
        get_model_configuration("vllm/qwen3-1.7b-e2e"),
    )
    assert options["max_input_tokens"] == 65536
    assert options["max_output_tokens"] == 1024
    assert options["reasoning_effort"] is None
    assert os.environ["OPENAI_API_KEY"] == "unrelated-key"
    assert os.environ["OPENAI_BASE_URL"] == "https://unrelated.example/v1"
  finally:
    snapshot.cleanup()


def test_openhands_vllm_temperature_survives_container_policy(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  monkeypatch.setenv(LOCAL_VLLM_BASE_SETTING, "http://127.0.0.1:8777/v1")
  monkeypatch.setenv("LOCAL_VLLM_API_KEY", "selected-key")
  selected = get_model_configuration("vllm/qwen3-1.7b-e2e")
  environment = build_openhands_eval_environment(
      action_model="vllm/qwen3-1.7b-e2e", mcp_port=7101
  )
  monkeypatch.setenv(
      "OPENHANDS_MODEL_INFO", environment["OPENHANDS_MODEL_INFO"]
  )
  restored = _open_hands_selected_info(environment["OPENHANDS_MODEL"])
  assert (
      json.loads(environment["OPENHANDS_MODEL_INFO"])["model_info"][
          "default_temperature"
      ]
      == selected.default_temperature
  )
  assert (
      build_openhands_llm_options(environment["OPENHANDS_MODEL"], restored)[
          "temperature"
      ]
      == 0.0
  )
  missing_temperature = json.loads(environment["OPENHANDS_MODEL_INFO"])
  missing_temperature["model_info"].pop("default_temperature")
  monkeypatch.setenv("OPENHANDS_MODEL_INFO", json.dumps(missing_temperature))
  with pytest.raises(SetupInfrastructureError):
    _open_hands_selected_info(environment["OPENHANDS_MODEL"])


def test_opencode_policy_pins_json_temperature_for_vllm():
  selected = get_model_configuration(
      "vllm/qwen3-1.7b-e2e", vllm_profile="local"
  )
  policy = build_model_policy(selected_model=selected)["models"][selected.name]
  assert policy["provider"] == "vllm"
  assert policy["defaultTemperature"] == selected.default_temperature == 0.0


def test_keyless_local_model_and_relay_share_capacity_pool(monkeypatch):
  monkeypatch.setenv(LOCAL_VLLM_BASE_SETTING, "http://127.0.0.1:8777/v1/")
  monkeypatch.delenv("LOCAL_VLLM_API_KEY", raising=False)
  monkeypatch.delenv("LOCAL_VLLM_API_KEYS", raising=False)
  model = "vllm/qwen3-1.7b-e2e"
  direct = ModelFactory.get_llm(model, vllm_profile="local")
  route = resolve_vllm_harness_route(
      model,
      model_info=direct.model_info,
      provider_environment={LOCAL_VLLM_BASE_SETTING: direct.api_base},
  )
  relay = SimpleNamespace(
      model_name="vllm/harness-attempt",
      api_base=route.api_base,
      credential_pool_id=route.credential_pool_id,
  )
  assert _pool_key("vllm", direct) == _pool_key("vllm", relay)


@pytest.mark.parametrize(
    "served_name,max_model_len",
    [
        (profile.served_model_name, profile.max_model_len)
        for profile in load_profile_registry().profiles.values()
    ],
)
def test_existing_vllm_json_profiles_configure_native_adapters(
    monkeypatch, served_name, max_model_len
):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  route = resolve_vllm_harness_route(
      f"vllm/{served_name}",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"
      },
  )
  assert 0 < route.model.context_window <= max_model_len
  config = build_opencode_config(
      model=f"vllm/{served_name}",
      mcp_url="http://127.0.0.1:7101/mcp",
      model_info=route.model,
      vllm_route=route,
  )
  assert (
      config["provider"]["vllm"]["models"][served_name]["limit"]["context"]
      == route.model.context_window
  )
  commands = build_openclaw_config_commands(
      port=7102,
      token="control-token",
      model=f"vllm/{served_name}",
      model_info=route.model,
      turn_deadline_seconds=240,
      vllm_base_url="http://172.20.0.1:7104/v1",
  )
  registration = next(
      json.loads(command[3])
      for command in commands
      if isinstance(command, list)
      and command[:3] == ["config", "set", "models.providers.vllm"]
  )
  assert (
      registration["models"][0]["contextWindow"] == route.model.context_window
  )


def test_opencode_custom_provider_reaches_the_selected_vllm_route(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"
      },
  )
  config = build_opencode_config(
      model="vllm/qwen3-1.7b-e2e",
      mcp_url="http://127.0.0.1:7101/mcp",
      model_info=route.model,
      vllm_route=route,
  )
  assert config["provider"]["vllm"]["npm"] == "@ai-sdk/openai-compatible"
  assert config["provider"]["vllm"]["options"]["baseURL"] == route.api_base
  assert config["small_model"] == config["model"] == "vllm/qwen3-1.7b-e2e"
  assert config["enabled_providers"] == ["vllm"]
  assert "reasoningEffort" not in config["provider"]["vllm"]["models"][
      route.model.name
  ].get("options", {})
  assert config["provider"]["vllm"]["models"][route.model.name]["limit"] == {
      "context": 65536,
      "output": 1024,
  }
  catalog = build_opencode_catalog(selected_model=route.model)
  assert catalog["vllm"]["npm"] == "@ai-sdk/openai-compatible"
  assert catalog["vllm"]["models"][route.model.name]["limit"] == {
      "context": 65536,
      "output": 1024,
  }


def test_hermes_main_and_compression_stay_on_the_selected_route(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1",
          "LOCAL_VLLM_API_KEY": "private-hosted-key",
      },
  )
  config = build_hermes_config(
      model="vllm/qwen3-1.7b-e2e",
      mcp_url="http://127.0.0.1:7101/sse",
      model_info=route.model,
      vllm_route=route,
  )
  assert config["provider"] == "custom"
  assert config["model"]["default"] == route.model.name
  assert config["model"]["base_url"] == route.api_base
  assert config["model"]["api_mode"] == "chat_completions"
  assert config["model"]["max_tokens"] == 1024
  assert config["model"]["context_length"] == 65536
  compression = config["auxiliary"]["compression"]
  assert compression["provider"] == "custom"
  assert compression["model"] == route.model.name
  assert compression["base_url"] == route.api_base
  assert compression["api_key"] == config["model"]["api_key"]
  assert compression["extra_body"]["temperature"] == 0.0
  assert config["custom_providers"][0]["extra_body"] == {"temperature": 0.0}
  assert "private-hosted-key" not in str(config)


def test_openclaw_vllm_catalog_uses_relay_and_scoped_env_key(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1",
      },
  )
  commands = build_openclaw_config_commands(
      port=7102,
      token="control-token",
      model="vllm/qwen3-1.7b-e2e",
      model_info=route.model,
      turn_deadline_seconds=240,
      vllm_base_url="http://172.20.0.1:7104/v1",
  )
  import json

  command = next(
      item
      for item in commands
      if isinstance(item, list)
      and item[:3] == ["config", "set", "models.providers.vllm"]
  )
  provider = json.loads(command[3])
  assert provider["baseUrl"] == "http://172.20.0.1:7104/v1"
  assert provider["api"] == "openai-completions"
  assert provider["apiKey"]["source"] == "env"
  assert provider["models"][0]["id"] == route.model.name
  assert provider["models"][0]["maxTokens"] == 1024


@pytest.mark.parametrize("temperature", [0.0, 0.35, None])
@pytest.mark.parametrize("with_params", [False, True])
def test_openclaw_vllm_temperature_reaches_native_agent_params(
    monkeypatch, temperature, with_params
):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  selected = replace(
      get_model_configuration("vllm/qwen3-1.7b-e2e"),
      default_temperature=temperature,
      harness_options=(
          {"openclaw": {"params": {"transport": "sse"}}} if with_params else {}
      ),
  )
  commands = build_openclaw_config_commands(
      port=7102,
      token="control-token",
      model="vllm/qwen3-1.7b-e2e",
      model_info=selected,
      turn_deadline_seconds=240,
      vllm_base_url="http://172.20.0.1:7104/v1",
  )
  params_commands = [
      command
      for command in commands
      if isinstance(command, list)
      and command[:3] == ["config", "set", "agents.defaults.params"]
  ]
  expected = {"transport": "sse"} if with_params else {}
  if temperature is not None:
    expected["temperature"] = temperature
  assert len(params_commands) == bool(expected)
  if expected:
    assert json.loads(params_commands[0][3]) == expected
  assert selected.harness_options == (
      {"openclaw": {"params": {"transport": "sse"}}} if with_params else {}
  )


def test_frozen_vllm_route_never_borrows_ambient_credentials(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  monkeypatch.setenv(LOCAL_VLLM_BASE_SETTING, "http://127.0.0.1:9999/v1")
  monkeypatch.setenv("LOCAL_VLLM_API_KEY", "ambient-key")
  # A frozen environment without the endpoint gets the default endpoint and
  # no key, never the ambient ones.
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e", provider_environment={}
  )
  assert route.api_base == DEFAULT_LOCAL_VLLM_BASE
  assert route.api_key == "local-vllm-keyless"


def test_frozen_hosted_vllm_route_has_no_default_endpoint(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "hosted")
  monkeypatch.setenv("HOSTED_VLLM_API_BASE", "http://127.0.0.1:9999/v1")
  monkeypatch.setenv("HOSTED_VLLM_API_KEY", "ambient-key")
  with pytest.raises(ValueError, match="HOSTED_VLLM_API_BASE"):
    resolve_vllm_harness_route(
        "vllm/qwen3-1.7b-e2e",
        provider_environment={"HOSTED_VLLM_API_KEY": "frozen-key"},
    )


def test_local_default_endpoint_is_one_route_on_every_path(
    tmp_path, monkeypatch
):
  """Unset and written-out default endpoints resolve to the same route."""
  model = "vllm/qwen3-1.7b-e2e"
  for name in (
      "MULTIVERSE_VLLM_PROFILE",
      LOCAL_VLLM_BASE_SETTING,
      "LOCAL_VLLM_API_KEY",
      "LOCAL_VLLM_API_KEYS",
  ):
    monkeypatch.delenv(name, raising=False)

  # Model factory (built-in agent, user simulator, verifier).
  assert ModelFactory.get_llm(model).api_base == DEFAULT_LOCAL_VLLM_BASE
  # Harness paths: process environment, frozen view, and frozen snapshot.
  ambient = resolve_vllm_harness_route(model)
  frozen = resolve_vllm_harness_route(model, provider_environment={})
  snapshot = create_credential_snapshot(
      [model], env_path=tmp_path / "absent.env", environ={}
  )
  explicit = create_credential_snapshot(
      [model],
      env_path=tmp_path / "absent.env",
      environ={},
      vllm_profile="local",
      local_vllm_base=DEFAULT_LOCAL_VLLM_BASE,
  )
  try:
    from_snapshot = resolve_vllm_harness_route(
        model, credential_snapshot=snapshot
    )
    from_view = resolve_vllm_harness_route(
        model,
        provider_environment=dict(snapshot.view_for_model(model).environment),
    )
    openhands = build_openhands_eval_environment(
        action_model=model, mcp_port=7101, credential_snapshot=snapshot
    )
    written_out = resolve_vllm_harness_route(
        model, credential_snapshot=explicit
    )
  finally:
    snapshot.cleanup()
    explicit.cleanup()
  routes = (ambient, frozen, from_snapshot, from_view, written_out)
  assert {route.api_base for route in routes} == {DEFAULT_LOCAL_VLLM_BASE}
  assert {route.model.vllm_profile for route in routes} == {"local"}
  assert openhands["OPENHANDS_BASE_URL"] == DEFAULT_LOCAL_VLLM_BASE
  # Hermes and OpenCode write the endpoint into their own configuration.
  opencode = build_opencode_config(
      model=model,
      mcp_url="http://127.0.0.1:7101/mcp",
      model_info=frozen.model,
      vllm_route=frozen,
  )
  assert opencode["provider"]["vllm"]["options"]["baseURL"] == (
      DEFAULT_LOCAL_VLLM_BASE
  )
  hermes = build_hermes_config(
      model=model,
      mcp_url="http://127.0.0.1:7101/sse",
      model_info=frozen.model,
      vllm_route=frozen,
  )
  assert hermes["model"]["base_url"] == DEFAULT_LOCAL_VLLM_BASE


@pytest.mark.parametrize(
    "api_base",
    [
        "http://127.0.0.1:18777/v1",
        "http://203.0.113.5:31255/v1",
        "http://gpu.example:8777/v1",
        "http://[2001:db8::5]:8777/v1",
    ],
)
def test_local_address_of_the_run_is_one_route_on_every_path(
    tmp_path, monkeypatch, api_base
):
  """The address a run was started with reaches every client of the model.

  It may be on another machine. A worker reads it from the process
  environment, a harness from the frozen settings of the run, both under the
  name that carries it.
  """
  model = "vllm/qwen3-1.7b-e2e"
  for name in (
      "MULTIVERSE_VLLM_PROFILE",
      "LOCAL_VLLM_API_KEY",
      "LOCAL_VLLM_API_KEYS",
  ):
    monkeypatch.delenv(name, raising=False)
  # The process environment of a worker of this run.
  monkeypatch.setenv(LOCAL_VLLM_BASE_SETTING, api_base)

  # Model factory (built-in agent, user simulator, verifier).
  assert ModelFactory.get_llm(model).api_base == api_base
  # Harness paths: process environment, frozen view, and frozen snapshot.
  ambient = resolve_vllm_harness_route(model)
  frozen = resolve_vllm_harness_route(
      model, provider_environment={LOCAL_VLLM_BASE_SETTING: api_base}
  )
  snapshot = create_credential_snapshot(
      [model],
      env_path=tmp_path / "absent.env",
      environ={},
      local_vllm_base=api_base,
  )
  try:
    from_snapshot = resolve_vllm_harness_route(
        model, credential_snapshot=snapshot
    )
    from_view = resolve_vllm_harness_route(
        model,
        provider_environment=dict(snapshot.view_for_model(model).environment),
    )
    openhands = build_openhands_eval_environment(
        action_model=model, mcp_port=7101, credential_snapshot=snapshot
    )
  finally:
    snapshot.cleanup()
  routes = (ambient, frozen, from_snapshot, from_view)
  assert {route.api_base for route in routes} == {api_base}
  assert {route.model.vllm_profile for route in routes} == {"local"}
  assert {route.api_key for route in routes} == {"local-vllm-keyless"}
  assert openhands["OPENHANDS_BASE_URL"] == api_base
  opencode = build_opencode_config(
      model=model,
      mcp_url="http://127.0.0.1:7101/mcp",
      model_info=frozen.model,
      vllm_route=frozen,
  )
  assert opencode["provider"]["vllm"]["options"]["baseURL"] == api_base
  hermes = build_hermes_config(
      model=model,
      mcp_url="http://127.0.0.1:7101/sse",
      model_info=frozen.model,
      vllm_route=frozen,
  )
  assert hermes["model"]["base_url"] == api_base


@pytest.mark.parametrize(
    "api_base",
    [
        "http://203.0.113.5:31255/v1",
        "http://gpu.example:8777/v1",
        "http://localhost:8777/v1",
        "http://0.0.0.0:8777/v1",
    ],
)
def test_another_host_is_a_local_route_and_never_a_hosted_one(
    monkeypatch, api_base
):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  local = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      provider_environment={LOCAL_VLLM_BASE_SETTING: api_base},
  )
  assert local.api_base == api_base

  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "hosted")
  with pytest.raises(ValueError, match="HOSTED_VLLM_API_BASE must be"):
    resolve_vllm_harness_route(
        "vllm/qwen3-1.7b-e2e",
        provider_environment={
            "HOSTED_VLLM_API_BASE": api_base,
            "HOSTED_VLLM_API_KEY": "frozen-key",
        },
    )


@pytest.mark.parametrize(
    "api_base",
    [
        "https://gpu.example:8777/v1",
        "http://gpu.example/v1",
        "http://user:password@gpu.example:8777/v1",
        "http://gpu.example:8777/v1?route=other",
        "http://gpu.example:8777/v1#fragment",
        "http://gpu.example:8777/other",
    ],
)
def test_local_route_keeps_the_form_of_its_address(monkeypatch, api_base):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  with pytest.raises(
      ValueError, match="the vLLM server address must be http://HOST:PORT/v1"
  ):
    resolve_vllm_harness_route(
        "vllm/qwen3-1.7b-e2e",
        provider_environment={LOCAL_VLLM_BASE_SETTING: api_base},
    )


def test_hosted_vllm_route_requires_its_own_key(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "hosted")
  monkeypatch.setenv("OPENAI_API_KEY", "unrelated-key")
  with pytest.raises(ValueError, match="requires an API key"):
    resolve_vllm_harness_route(
        "vllm/qwen3-1.7b-e2e",
        provider_environment={
            "HOSTED_VLLM_API_BASE": "http://127.0.0.1:8777/v1"
        },
    )


def test_vllm_route_uses_first_key_from_frozen_rotation_pool(monkeypatch):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1",
          "LOCAL_VLLM_API_KEY": " first , second ",
      },
  )
  assert route.api_key == "first"
  assert "first" not in repr(route)


def _launch_runner_owned_vllm_gateway(monkeypatch, **relay):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  return launch_runner_owned_openclaw_gateway(
      model="vllm/qwen3-1.7b-e2e",
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1",
          "LOCAL_VLLM_API_KEY": "upstream-secret",
      },
      env_file_contents=(
          "LOCAL_VLLM_API_KEY=upstream-secret\n"
          "LOCAL_VLLM_API_KEYS=upstream-secret,second-secret\n"
          "HOSTED_VLLM_API_KEY=unselected-hosted-secret\n"
      ),
      **relay,
  )


def test_runner_owned_openclaw_gateway_gets_only_the_relay_token(monkeypatch):
  """The relay listens on a bridge address other containers can reach, so the
  gateway authenticates with a per-relay token and never holds the upstream
  key (a keyless local server's placeholder key is public)."""
  recorded = _launch_runner_owned_vllm_gateway(
      monkeypatch,
      vllm_base_url="http://172.20.0.1:7104/v1",
      vllm_api_key="relay-token",
  )
  keyed = [env for _, env in recorded if VLLM_HARNESS_KEY_ENV in env]
  assert keyed, f"no container received the vLLM key ({len(recorded)} calls)"
  assert {env[VLLM_HARNESS_KEY_ENV] for env in keyed} == {"relay-token"}
  assert all("upstream-secret" not in str(argv) for argv, _ in recorded)
  for argv, env in recorded:
    assert "LOCAL_VLLM_API_KEY" not in env
    if "--env-file" in argv:
      for name in (
          "LOCAL_VLLM_API_KEY",
          "LOCAL_VLLM_API_KEYS",
          "HOSTED_VLLM_API_KEY",
          "HOSTED_VLLM_API_KEYS",
      ):
        assert ["-e", f"{name}="] in [
            argv[index : index + 2] for index in range(len(argv) - 1)
        ]


def test_runner_owned_openclaw_gateway_refuses_a_relay_without_its_token(
    monkeypatch,
):
  recorded = _launch_runner_owned_vllm_gateway(
      monkeypatch,
      vllm_base_url="http://172.20.0.1:7104/v1",
      expected_error="the isolated vLLM gateway requires its owned relay",
  )
  assert not [env for _, env in recorded if VLLM_HARNESS_KEY_ENV in env]


def test_runner_owned_openclaw_gateway_omits_a_custom_upstream_key(
    monkeypatch,
):
  """A models.json record may rename its key variable; scrub that one too."""
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  info = replace(
      get_model_configuration("vllm/qwen3-1.7b-e2e", vllm_profile="local"),
      api_key_env="AUDIT_ROUTE_KEY",
  )
  recorded = launch_runner_owned_openclaw_gateway(
      model="vllm/qwen3-1.7b-e2e",
      model_info=info,
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1",
          "AUDIT_ROUTE_KEY": "custom-upstream-secret",
      },
      env_file_contents=(
          "AUDIT_ROUTE_KEY=custom-upstream-secret\n"
          "AUDIT_ROUTE_KEYS=custom-upstream-secret,second\n"
      ),
      vllm_base_url="http://172.20.0.1:7104/v1",
      vllm_api_key="relay-token",
  )
  keyed = [env for _, env in recorded if VLLM_HARNESS_KEY_ENV in env]
  assert {env[VLLM_HARNESS_KEY_ENV] for env in keyed} == {"relay-token"}
  env_file_runs = [argv for argv, _ in recorded if "--env-file" in argv]
  assert env_file_runs
  for argv in env_file_runs:
    pairs = [argv[index : index + 2] for index in range(len(argv) - 1)]
    for name in ("AUDIT_ROUTE_KEY", "AUDIT_ROUTE_KEYS"):
      assert ["-e", f"{name}="] in pairs
  for _, env in recorded:
    assert "AUDIT_ROUTE_KEY" not in env


def test_vllm_sampling_restriction_overrides_a_default_temperature():
  info = replace(
      get_model_configuration("vllm/qwen3-1.7b-e2e", vllm_profile="local"),
      supports_sampling=False,
      default_temperature=0.5,
  )
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      model_info=info,
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"
      },
  )
  config = build_hermes_config(
      model="vllm/qwen3-1.7b-e2e",
      model_info=info,
      vllm_route=route,
      mcp_url="http://localhost/mcp",
  )
  assert "temperature" not in config["custom_providers"][0]["extra_body"]
  assert "temperature" not in config["auxiliary"]["compression"]["extra_body"]
  assert (
      build_openhands_llm_options("vllm/qwen3-1.7b-e2e", info)["temperature"]
      is None
  )


@pytest.mark.parametrize("sampling,temperature", [(False, 0.0), (True, None)])
def test_hermes_omits_absent_vllm_temperature(sampling, temperature):
  info = replace(
      get_model_configuration("vllm/qwen3-1.7b-e2e", vllm_profile="local"),
      supports_sampling=sampling,
      default_temperature=temperature,
  )
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e",
      model_info=info,
      provider_environment={
          LOCAL_VLLM_BASE_SETTING: "http://127.0.0.1:8777/v1"
      },
  )
  config = build_hermes_config(
      model="vllm/qwen3-1.7b-e2e",
      model_info=info,
      vllm_route=route,
      mcp_url="http://127.0.0.1/sse",
  )
  assert "temperature" not in config["custom_providers"][0]["extra_body"]
  assert "temperature" not in config["auxiliary"]["compression"]["extra_body"]
