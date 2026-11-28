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

"""OpenCode request shaping comes from the model registry, not model names.

The pinned @ai-sdk/openai treats only o1/o3/o4-mini/gpt-5 names as reasoning
models, and OpenCode's transform.ts picks sampling by name substrings. These
tests pin the registry-derived options that override both.
"""

from __future__ import annotations

import functools
import json
import subprocess
from unittest.mock import Mock

import pytest

from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses.common.vllm_route import VllmHarnessRoute
from multiverse.harnesses.opencode import backend
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR

_OPENAI_REASONING_DEFAULTS = {
    "forceReasoning": True,
    "reasoningSummary": "auto",
    "store": False,
    "include": ["reasoning.encrypted_content"],
}


def _info(tmp_path, sibling: str, name: str | None = None, **edits):
  data = json.loads((MODEL_CONFIG_DIR / f"{sibling}.json").read_text())
  data.pop("variants", None)
  if name is not None:
    data["name"] = name
    data["alias"] = "test_" + name.replace("/", "_").replace("-", "_").replace(
        ".", "_"
    )
    data.setdefault("metadata", {})["display_name"] = name
  for section, values in edits.items():
    data.setdefault(section, {}).update(values)
  path = tmp_path / f"{data['alias']}.json"
  path.write_text(json.dumps(data))
  registrations = _load_model_registrations(tmp_path, paths=[path])
  # One registration may be listed under several derived enum names.
  registration = next(r for _, r in registrations if r.alias == data["alias"])
  return registration.to_model_info()


def _model_options(info):
  model = f"{info.provider}/{info.name}"
  config = backend.build_opencode_config(
      model=model, mcp_url="http://127.0.0.1:1/mcp", model_info=info
  )
  return config["provider"][info.provider]["models"][info.name].get(
      "options", {}
  )


@pytest.mark.parametrize(
    ("sibling", "name"),
    [
        ("gpt-5.4", None),
        ("gpt-5.4", "gpt-7"),  # a name the pinned SDK does not recognize
        ("gpt-5-nano", "o3-2025-04-16"),  # an o-series name
        ("gpt-6.1-sol", None),  # responses_reasoning_replay
    ],
)
def test_every_openai_thinking_model_gets_reasoning_defaults(
    tmp_path, sibling, name
):
  info = _info(tmp_path, sibling, name)
  assert info.supports_thinking

  options = _model_options(info)

  assert {key: options[key] for key in _OPENAI_REASONING_DEFAULTS} == (
      _OPENAI_REASONING_DEFAULTS
  )
  assert options["reasoningEffort"] == "high"


def test_openai_non_thinking_model_gets_no_reasoning_options(tmp_path):
  info = _info(tmp_path, "examples/openai-standard")
  assert info.provider == "openai"
  assert not info.supports_thinking

  assert _model_options(info) == {}


def test_non_replay_model_may_override_a_default(tmp_path):
  info = _info(
      tmp_path,
      "gpt-5-nano",  # declares no advanced.opencode block to replace
      "gpt-7",
      advanced={"opencode": {"options": {"reasoningSummary": "detailed"}}},
  )

  options = _model_options(info)

  assert options["reasoningSummary"] == "detailed"
  assert options["forceReasoning"] is True


@pytest.mark.parametrize(
    "authored",
    [
        {"store": True},
        {"forceReasoning": False},
        {"include": ["file_search_call.results"]},
    ],
)
def test_replay_model_still_rejects_conflicting_options(tmp_path, authored):
  with pytest.raises(ValueError, match="replay"):
    _info(
        tmp_path,
        "gpt-6.1-sol",
        advanced={"opencode": {"options": authored}},
    )


def _plugin(config):
  [[url, options]] = config["plugin"]
  assert url == backend._OPENCODE_SAMPLING_PLUGIN_URL
  assert options.pop("attestationPath") == (
      "/workspace/" + backend._OPENCODE_SAMPLING_ATTESTATION
  )
  return options


@pytest.mark.parametrize(
    ("sibling", "name", "edits", "expected_temperature"),
    [
        ("qwen3.6-35b-a3b", None, {}, 1.0),
        ("kimi-k3", None, {}, 1.0),
        ("glm-5.3", None, {}, 1.0),
        (
            "glm-5.3",
            "z-ai/glm-6",
            {"generation": {"default_temperature": 0.7}},
            0.7,
        ),
        ("deepseek-v4.1-flash", None, {}, None),  # supports_sampling false
        ("gemini-3.1-pro-preview", None, {}, 1.0),
        ("gemini-3.8-flash", None, {}, None),  # supports_sampling false
        ("gemini-4-argon", None, {}, None),  # supports_sampling false
    ],
)
def test_sampling_comes_from_the_registry(
    tmp_path, sibling, name, edits, expected_temperature
):
  info = _info(tmp_path, sibling, name, **edits)
  model = f"{info.provider}/{info.name}"

  config = backend.build_opencode_config(
      model=model, mcp_url="http://127.0.0.1:1/mcp", model_info=info
  )

  assert _plugin(config) == {
      "providerID": info.provider,
      "modelID": info.name,
      "sampling": {"temperature": expected_temperature},
  }


def test_vllm_sampling_comes_from_the_registry(tmp_path):
  info = _info(tmp_path, "vllm-qwen3-1.7b-e2e")
  assert info.transport == "vllm"
  route = VllmHarnessRoute(
      model=info, api_base="http://127.0.0.1:9/v1", api_key="test"
  )

  config = backend.build_opencode_config(
      model=f"vllm/{info.name}",
      mcp_url="http://127.0.0.1:1/mcp",
      model_info=info,
      vllm_route=route,
  )

  assert _plugin(config) == {
      "providerID": "vllm",
      "modelID": info.name,
      "sampling": {"temperature": 0.0},
  }


@pytest.mark.parametrize(
    "sibling,temperature",
    [
        # No sampling declared: the plugin removes any OpenCode default.
        ("claude-opus-5-5", None),
        # Sampling declared, but Anthropic thinking forbids it.
        ("claude-opus-4-6", None),
    ],
)
def test_anthropic_requests_pin_registry_sampling(
    tmp_path, sibling, temperature
):
  # Anthropic loads the plugin too, so sampling is not left to OpenCode.
  info = _info(tmp_path, sibling)

  config = backend.build_opencode_config(
      model=f"{info.provider}/{info.name}",
      mcp_url="http://127.0.0.1:1/mcp",
      model_info=info,
  )

  assert _plugin(config) == {
      "providerID": "anthropic",
      "modelID": info.name,
      "sampling": {"temperature": temperature},
  }


@pytest.mark.parametrize(
    ("sibling", "name"),
    [
        ("gpt-5.4", None),
        ("gpt-5.6-sol", None),
        ("gpt-6.1-sol", None),
        ("gpt-5-nano", "o3-2025-04-16"),  # an o-series name
        ("examples/openai-standard", None),  # no reasoning, temperature 1.0
    ],
)
def test_openai_drops_only_opencodes_name_based_verbosity(
    tmp_path, sibling, name
):
  info = _info(tmp_path, sibling, name)

  config = backend.build_opencode_config(
      model=f"openai/{info.name}",
      mcp_url="http://127.0.0.1:1/mcp",
      model_info=info,
  )

  # The registry temperature (none for no-sampling models; it is not left
  # to OpenCode) and removal of the name-gated option.
  assert _plugin(config) == {
      "providerID": "openai",
      "modelID": info.name,
      "dropOptions": ["textVerbosity"],
      "sampling": {"temperature": info.request_temperature()},
  }


def test_registry_declared_verbosity_is_kept(tmp_path):
  info = _info(
      tmp_path,
      "gpt-5-nano",
      advanced={"opencode": {"options": {"textVerbosity": "high"}}},
  )

  config = backend.build_opencode_config(
      model=f"openai/{info.name}",
      mcp_url="http://127.0.0.1:1/mcp",
      model_info=info,
  )

  options = config["provider"]["openai"]["models"][info.name]["options"]
  assert options["textVerbosity"] == "high"
  assert _plugin(config) == {
      "providerID": "openai",
      "modelID": info.name,
      "sampling": {"temperature": None},
  }


def test_sampling_openai_model_gets_its_registry_temperature(tmp_path):
  # The configuration declares 0.5, so the plugin pins that temperature.
  info = _info(
      tmp_path,
      "examples/openai-standard",
      generation={"default_temperature": 0.5},
  )
  assert info.supports_sampling and not info.supports_thinking
  config = backend.build_opencode_config(
      model=f"openai/{info.name}",
      mcp_url="http://127.0.0.1:1/mcp",
      model_info=info,
  )
  assert _plugin(config)["sampling"] == {"temperature": 0.5}


def test_runtime_dir_holds_plugin_and_read_only_config_home(tmp_path):
  backend.prepare_opencode_runtime_dir(tmp_path)

  written = tmp_path / backend._OPENCODE_SAMPLING_PLUGIN_FILENAME
  source = written.read_text(encoding="utf-8")
  assert backend._OPENCODE_SAMPLING_PLUGIN_URL.endswith(
      "/.multiverse-runtime/" + written.name
  )
  assert '"chat.params"' in source
  assert "output.topP = undefined" in source
  assert "output.topK = undefined" in source
  assert "options.sampling.temperature ?? undefined" in source
  assert "delete output.options?.[key]" in source
  assert "writeFileSync(options.attestationPath" in source
  # OpenCode skips its npm install only for an unwritable config directory,
  # and must find its .gitignore already present there.
  config_home = tmp_path / backend._OPENCODE_XDG_CONFIG_DIRNAME / "opencode"
  assert (config_home / ".gitignore").is_file()


def test_setup_mounts_the_prepared_runtime_and_config_home(
    tmp_path, monkeypatch
):
  run = Mock()
  monkeypatch.setattr(backend.subprocess, "run", run)
  workspace = tmp_path / "workspace"
  workspace.mkdir()
  stale = workspace / backend._OPENCODE_SAMPLING_ATTESTATION
  stale.write_text('{"options": "stale"}')

  backend.setup_opencode_container(
      container_name="opencode-test",
      port=7102,
      mcp_url="http://localhost:7101/mcp",
      model="openrouter/qwen/qwen3.6-35b-a3b",
      workspace=str(workspace),
      provider_environment={},
      resolved_image_id="sha256:" + "a" * 64,
      log_progress=False,
  )

  argv = run.call_args.args[0]
  runtime = workspace / ".multiverse-runtime"
  assert f"{runtime}:/workspace/.multiverse-runtime:ro" in argv
  xdg = argv.index(
      "XDG_CONFIG_HOME=/workspace/.multiverse-runtime/"
      + backend._OPENCODE_XDG_CONFIG_DIRNAME
  )
  assert argv[xdg - 1] == "-e"
  assert (runtime / backend._OPENCODE_SAMPLING_PLUGIN_FILENAME).is_file()
  assert (
      runtime / backend._OPENCODE_XDG_CONFIG_DIRNAME / "opencode" / ".gitignore"
  ).is_file()
  assert not stale.exists()
  config = json.loads((workspace / "opencode.json").read_text())
  assert config["plugin"][0][0] == backend._OPENCODE_SAMPLING_PLUGIN_URL


def _attested_workspace(tmp_path, attestation):
  config = {
      "plugin": [[
          backend._OPENCODE_SAMPLING_PLUGIN_URL,
          {"providerID": "google", "modelID": "m", "temperature": None},
      ]]
  }
  (tmp_path / "opencode.json").write_text(json.dumps(config))
  if attestation is not None:
    (tmp_path / backend._OPENCODE_SAMPLING_ATTESTATION).write_text(attestation)
  return str(tmp_path)


def test_attestation_of_the_configured_options_passes(tmp_path):
  workspace = _attested_workspace(
      tmp_path,
      json.dumps({
          "options": {
              "providerID": "google",
              "modelID": "m",
              "temperature": None,
          }
      }),
  )

  backend._verify_sampling_plugin_loaded(workspace, timeout_s=0)


@pytest.mark.parametrize(
    "attestation",
    [
        None,  # plugin never loaded (measured: missing file, load error)
        "not json",
        json.dumps({
            "options": {
                "providerID": "google",
                "modelID": "m",
                "temperature": 1,
            }
        }),
    ],
)
def test_missing_or_mismatched_attestation_fails_closed(tmp_path, attestation):
  workspace = _attested_workspace(tmp_path, attestation)

  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_sampling_plugin_loaded(workspace, timeout_s=0)

  assert raised.value.error_kind == "opencode_sampling_plugin_not_loaded"


def test_config_without_the_plugin_needs_no_attestation(tmp_path):
  (tmp_path / "opencode.json").write_text("{}")

  backend._verify_sampling_plugin_loaded(str(tmp_path), timeout_s=0)


def test_unreadable_config_fails_closed(tmp_path):
  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_sampling_plugin_loaded(str(tmp_path), timeout_s=0)

  assert raised.value.error_kind == "opencode_sampling_plugin_unverifiable"


def test_runtime_verification_requires_the_attestation(tmp_path, monkeypatch):
  workspace = _attested_workspace(tmp_path, None)
  runtime = tmp_path / ".multiverse-runtime"
  runtime.mkdir()
  (runtime / "models.json").write_text('{"google": {"models": {"m": {}}}}')
  monkeypatch.setattr(
      backend.subprocess,
      "run",
      lambda *a, **k: subprocess.CompletedProcess(
          args=[],
          returncode=0,
          stdout=b'{"providers": [{"id": "google", "models": {"m": {}}}]}',
      ),
  )
  monkeypatch.setattr(
      backend,
      "_verify_sampling_plugin_loaded",
      functools.partial(backend._verify_sampling_plugin_loaded, timeout_s=0),
  )

  with pytest.raises(SetupInfrastructureError) as raised:
    backend._verify_runtime_catalog_loaded(4096, workspace, "google/m")

  assert raised.value.error_kind == "opencode_sampling_plugin_not_loaded"
