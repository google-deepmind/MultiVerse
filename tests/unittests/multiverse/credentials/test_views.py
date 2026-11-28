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

"""Tests for credential views and environment checks."""

from __future__ import annotations

import os
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest import mock

import pytest

from multiverse.credentials.environment import EnvConfig
from multiverse.credentials.environment import require_vertex_disabled_in_env_file
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.environment import VERTEX_SELECTOR_NAMES
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.rotation import resolve_api_keys
from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import credential_snapshot_scope
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_API_BASE
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
from multiverse.credentials.views import get_active_credential_snapshot
from multiverse.credentials.views import install_credential_snapshot
from multiverse.credentials.views import resolve_vllm_api_base
from multiverse.credentials.views import validate_vllm_base
from multiverse.model_registry.model_config import ModelConfig
from multiverse.providers.provider_capacity import capacity_policy_environment


def _write_env(path: Path, text: str) -> None:
  path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize("failure", [None, RuntimeError, KeyboardInterrupt])
def test_runner_credential_scope_restores_caller(
    tmp_path, monkeypatch, failure
):
  source = tmp_path / ".env"
  _write_env(source, "OPENAI_API_KEY=frozen-key\nLOG_LEVEL=DEBUG\n")
  monkeypatch.setenv("OPENAI_API_KEY", "caller-key")
  monkeypatch.setenv("ANTHROPIC_API_KEY", "unselected-key")
  monkeypatch.setattr(EnvConfig, "LOG_LEVEL", "WARNING")
  monkeypatch.setattr(ModelConfig, "_env_loaded", False)
  original = get_active_credential_snapshot()
  snapshot = create_credential_snapshot(
      ["openai/test"], env_path=source, environ={}
  )
  try:
    with credential_snapshot_scope():
      install_credential_snapshot(snapshot)
      ModelConfig._ensure_env_loaded()
      assert ModelConfig._env_loaded is True
      assert os.environ["OPENAI_API_KEY"] == "frozen-key"
      assert "ANTHROPIC_API_KEY" not in os.environ
      assert Path(snapshot.env_file).is_file()
      if failure is not None:
        raise failure("finish the run")
  except (RuntimeError, KeyboardInterrupt) as error:
    assert type(error) is failure
  assert get_active_credential_snapshot() is original
  assert os.environ["OPENAI_API_KEY"] == "caller-key"
  assert os.environ["ANTHROPIC_API_KEY"] == "unselected-key"
  assert EnvConfig.LOG_LEVEL == "WARNING"
  assert ModelConfig._env_loaded is False
  assert not Path(snapshot.env_file).exists()


def test_nested_credential_scope_keeps_outer_files_alive(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "OPENAI_API_KEY=test-key\n")
  with credential_snapshot_scope():
    outer = create_credential_snapshot(
        ["openai/test"], env_path=source, environ={}
    )
    install_credential_snapshot(outer)
    with credential_snapshot_scope():
      inner = create_credential_snapshot(
          ["openai/test"], env_path=source, environ={}
      )
      install_credential_snapshot(inner)
      assert Path(outer.env_file).is_file()
    assert get_active_credential_snapshot() is outer
    assert Path(outer.env_file).is_file()
    assert not Path(inner.env_file).exists()
  assert not Path(outer.env_file).exists()


@pytest.mark.parametrize("selector", VERTEX_SELECTOR_NAMES)
def test_runtime_env_file_rejects_truthy_vertex_selector(tmp_path, selector):
  source = tmp_path / "runtime.env"
  _write_env(source, f"{selector}=true\nGEMINI_API_KEY=must-not-be-used\n")

  with pytest.raises(
      VertexRoutingUnsupportedError, match="Vertex AI routing is unsupported"
  ):
    require_vertex_disabled_in_env_file(source)


def test_runtime_env_file_false_selector_overrides_ambient_without_mutating_host(
    tmp_path,
):
  """The file's explicit false selector wins over an ambient truthy one, and
  validation leaves the host environment exactly as it found it.

  Precedence is carried by the reader handed to the validator, never by deleting
  names from os.environ: the Vertex AI setting names include generic host
  configuration such as GOOGLE_APPLICATION_CREDENTIALS.
  """
  source = tmp_path / "runtime.env"
  _write_env(
      source,
      "GEMINI_USE_VERTEX=false\nGOOGLE_GENAI_USE_VERTEXAI=off\n",
  )
  ambient = {
      "GEMINI_USE_VERTEX": "true",
      "GOOGLE_GENAI_USE_VERTEXAI": "true",
      "GOOGLE_CLOUD_PROJECT": "host-project",
      "GOOGLE_CLOUD_LOCATION": "host-location",
      "GOOGLE_APPLICATION_CREDENTIALS": "/host/adc.json",
  }

  with mock.patch.dict(os.environ, ambient, clear=True):
    require_vertex_disabled_in_env_file(source)
    assert {name: os.environ.get(name) for name in ambient} == ambient


@pytest.mark.parametrize(
    "file_text", ("GEMINI_USE_VERTEX=\n", "GEMINI_USE_VERTEX\n")
)
def test_empty_or_bare_file_selector_does_not_fall_back_to_ambient_true(
    tmp_path, file_text
):
  source = tmp_path / ".env"
  _write_env(source, file_text)
  ambient = {
      "GEMINI_USE_VERTEX": "true",
      "GOOGLE_APPLICATION_CREDENTIALS": "/host/adc.json",
  }

  with mock.patch.dict(os.environ, ambient, clear=True):
    require_vertex_disabled_in_env_file(source)
    EnvConfig.load(source)
    # The file owns precedence, so neither call raises; neither mutates the host.
    assert {name: os.environ.get(name) for name in ambient} == ambient


def test_snapshot_file_false_selector_overrides_ambient_without_mutating_host(
    tmp_path,
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=selected-key\n"
      "GEMINI_USE_VERTEX=false\n"
      "GOOGLE_GENAI_USE_VERTEXAI=off\n",
  )
  ambient = {
      "GEMINI_USE_VERTEX": "true",
      "GOOGLE_GENAI_USE_VERTEXAI": "true",
      "GOOGLE_CLOUD_PROJECT": "host-project",
      "GOOGLE_CLOUD_LOCATION": "host-location",
      "GOOGLE_APPLICATION_CREDENTIALS": "/host/adc.json",
  }

  for injected_environ in (None, {}):
    with mock.patch.dict(os.environ, ambient, clear=True):
      kwargs = {} if injected_environ is None else {"environ": injected_environ}
      snapshot = create_credential_snapshot(
          ["gemini_3_5_flash"], env_path=source, **kwargs
      )
      try:
        # Building a snapshot resolves configuration; it must not mutate the
        # process it is resolved in. install_credential_snapshot() is the only
        # step allowed to export values.
        assert {name: os.environ.get(name) for name in ambient} == ambient
        assert (
            snapshot.primary_key_for_model("gemini_3_5_flash") == "selected-key"
        )
      finally:
        snapshot.cleanup()


@pytest.mark.parametrize(
    "selector_line", ("GEMINI_USE_VERTEX=", "GEMINI_USE_VERTEX")
)
def test_snapshot_empty_or_bare_selector_owns_precedence(
    tmp_path, selector_line
):
  source = tmp_path / ".env"
  _write_env(
      source,
      f"GEMINI_API_KEY=selected-key\n{selector_line}\n",
  )

  with mock.patch.dict(
      os.environ,
      {"GEMINI_USE_VERTEX": "true"},
      clear=True,
  ):
    snapshot = create_credential_snapshot(["gemini_3_5_flash"], env_path=source)
    try:
      # The file's empty selector owns precedence without the ambient value
      # having to be deleted from this process.
      assert os.environ["GEMINI_USE_VERTEX"] == "true"
      assert (
          snapshot.primary_key_for_model("gemini_3_5_flash") == "selected-key"
      )
    finally:
      snapshot.cleanup()


def test_snapshot_resolves_only_selected_model_credentials(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "\n".join([
          "GEMINI_API_KEYS=gemini-a,gemini-b",
          "ANTHROPIC_API_KEY=anthropic-a",
          "ANTHROPIC_BASE_URL=https://anthropic-region.example/",
          "OPENAI_API_KEY=openai-file",
          "OPENAI_BASE_URL=https://region.example/v1/",
      ]),
  )

  snapshot = create_credential_snapshot(
      ["gpt_5_4", "claude_sonnet_5"],
      env_path=source,
      environ={"OPENAI_API_KEY": "openai-process"},
  )
  try:
    assert snapshot.primary_key("GEMINI_API_KEY") == ""
    assert snapshot.key_pool("GEMINI_API_KEY") == ()
    assert snapshot.value("GEMINI_API_KEYS") == ""
    assert snapshot.value("GOOGLE_API_KEY") == ""
    assert snapshot.value("GOOGLE_GENERATIVE_AI_API_KEY") == ""
    assert snapshot.primary_key_for_model("gpt_5_4") == "openai-file"
    assert snapshot.key_pool_for_model("gpt_5_4") == ("openai-file",)
    assert snapshot.primary_key_for_model("claude_sonnet_5") == "anthropic-a"
    assert snapshot.value("ANTHROPIC_BASE_URL") == (
        "https://anthropic-region.example"
    )
    assert snapshot.value("OPENAI_BASE_URL") == "https://region.example/v1"
    openai_view = snapshot.view_for_model("gpt_5_4")
    assert dict(openai_view.environment) == {
        "OPENAI_API_KEY": "openai-file",
        "OPENAI_BASE_URL": "https://region.example/v1",
    }
    assert "GEMINI_API_KEY" not in openai_view.environment
    assert "ANTHROPIC_API_KEY" not in openai_view.environment
    anthropic_view = snapshot.view_for_model("claude_sonnet_5")
    assert dict(anthropic_view.environment) == {
        "ANTHROPIC_API_KEY": "anthropic-a",
        "ANTHROPIC_BASE_URL": "https://anthropic-region.example",
    }
    assert "GEMINI_API_KEY" not in anthropic_view.environment
    assert "OPENAI_API_KEY" not in anthropic_view.environment
    assert "OPENAI_BASE_URL" not in anthropic_view.environment
    assert snapshot.env_files_for_models(
        ["gpt_5_4", "claude_sonnet_5"],
    ) == (
        openai_view.env_file,
        anthropic_view.env_file,
    )
    assert set(snapshot.credential_values) == {
        "anthropic-a",
        "openai-file",
    }
    assert stat.S_IMODE(os.stat(snapshot._private_dir).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(snapshot.env_file).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(openai_view.env_file).st_mode) == 0o600
    assert "GEMINI_API_KEY" not in Path(openai_view.env_file).read_text(
        encoding="utf-8"
    )
  finally:
    snapshot.cleanup()


def test_snapshot_omits_unselected_non_gemini_provider_keys(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=benchmark-wide\n"
      "OPENROUTER_API_KEY=selected-action\n"
      "OPENAI_BASE_URL=https://unused-openai.example/v1/\n",
  )

  snapshot = create_credential_snapshot(
      ["kimi_k3"], env_path=source, environ={}
  )
  try:
    assert snapshot.primary_key("GEMINI_API_KEY") == ""
    assert snapshot.primary_key_for_model("kimi_k3") == "selected-action"
    assert dict(snapshot.view_for_model("kimi_k3").environment) == {
        "OPENROUTER_API_KEY": "selected-action"
    }
    assert snapshot.primary_key("OPENAI_API_KEY") == ""
    assert snapshot.primary_key("ANTHROPIC_API_KEY") == ""
    assert snapshot.value("OPENAI_BASE_URL") == ""
  finally:
    snapshot.cleanup()


def test_snapshot_freezes_capacity_policy_from_dotenv(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=framework-key\n"
      "MULTIVERSE_HARNESS_STARTUP_MAX_IN_FLIGHT=7\n"
      "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS=30\n"
      "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS=60\n"
      "MULTIVERSE_OPENCLAW_MAX_ACTIVE=4\n"
      "MULTIVERSE_PROVIDER_MAX_IN_FLIGHT=9\n"
      "MULTIVERSE_OPENAI_MAX_IN_FLIGHT=11\n"
      "MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS=12\n",
  )

  snapshot = create_credential_snapshot(
      ["gemini_3_5_flash"],
      env_path=source,
      environ={
          "MULTIVERSE_HARNESS_STARTUP_MAX_IN_FLIGHT": "2",
          "MULTIVERSE_PROVIDER_MAX_IN_FLIGHT": "3",
      },
  )
  with mock.patch.dict(os.environ, {}, clear=True):
    install_credential_snapshot(snapshot)
    try:
      assert snapshot.value("MULTIVERSE_HARNESS_STARTUP_MAX_IN_FLIGHT") == ""
      assert snapshot.value("MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS") == "30"
      assert snapshot.value("MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS") == "60"
      assert snapshot.value("MULTIVERSE_OPENCLAW_MAX_ACTIVE") == ""
      assert snapshot.value("MULTIVERSE_PROVIDER_MAX_IN_FLIGHT") == ""
      assert snapshot.value("MULTIVERSE_OPENAI_MAX_IN_FLIGHT") == ""
      assert (
          snapshot.value("MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS") == "12"
      )
      assert capacity_policy_environment() == {
          "MULTIVERSE_HARNESS_STARTUP_WAIT_SECONDS": "30",
          "MULTIVERSE_OPENCLAW_ACTIVE_WAIT_SECONDS": "60",
          "MULTIVERSE_PROVIDER_DEFAULT_COOLDOWN_SECONDS": "12",
      }
      assert (
          "MULTIVERSE_NOT_A_CAPACITY_SETTING"
          not in snapshot.runtime_setting_names
      )
    finally:
      snapshot.cleanup()


def test_installed_snapshot_ignores_later_file_and_environment_edits(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "GEMINI_API_KEY=frozen-gemini\n")

  with mock.patch.dict(os.environ, {}, clear=False):
    os.environ["OPENAI_BASE_URL"] = "https://stale-openai.example/v1/"
    os.environ["OPENAI_API_KEY"] = "stale-openai"
    os.environ["ANTHROPIC_API_KEYS"] = "stale-anthropic"
    os.environ["ANTHROPIC_API_BASE"] = "https://stale-litellm.example/"
    os.environ["ANTHROPIC_BASE_URL"] = "https://stale-anthropic.example/"
    os.environ["DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS"] = "9999"
    os.environ["LITELLM_DROP_PARAMS"] = "true"
    os.environ["LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX"] = "true"
    os.environ["LITELLM_MODE"] = "DEV"
    os.environ["LITELLM_MODIFY_PARAMS"] = "true"
    os.environ["GEMINI_USE_VERTEX"] = "false"
    os.environ["GOOGLE_GENAI_USE_VERTEXAI"] = "false"
    os.environ["GOOGLE_CLOUD_PROJECT"] = "stale-project"
    os.environ["GOOGLE_CLOUD_LOCATION"] = "stale-location"
    os.environ["GOOGLE_APPLICATION_CREDENTIALS"] = "/stale/adc.json"
    os.environ["OPENROUTER_API_KEY"] = "stale-openrouter"
    os.environ["HOSTED_VLLM_API_KEY"] = "stale-hosted-vllm"
    os.environ["HOSTED_VLLM_API_BASE"] = "http://127.0.0.1:8777/v1"
    os.environ["LOCAL_VLLM_API_KEY"] = "stale-local-vllm"
    os.environ["LOCAL_VLLM_API_BASE"] = "http://127.0.0.1:8778/v1"
    os.environ["MULTIVERSE_VLLM_PROFILE"] = "local"
    os.environ["MULTIVERSE_VLLM_DEPLOYMENT_REPORT"] = "/stale/report.json"
    snapshot = create_credential_snapshot(["gemini_3_5_flash"], env_path=source)
    install_credential_snapshot(snapshot)
    try:
      frozen_file = Path(snapshot.env_file).read_bytes()
      _write_env(source, "GEMINI_API_KEY=edited-file\n")
      os.environ["GEMINI_API_KEY"] = "edited-process"
      os.environ["GEMINI_API_KEYS"] = "edited-pool"

      EnvConfig.load(source)

      assert EnvConfig.GEMINI_API_KEY == "frozen-gemini"
      assert resolve_api_keys("GEMINI_API_KEY") == ["frozen-gemini"]
      assert "OPENAI_BASE_URL" not in os.environ
      assert "OPENAI_API_KEY" not in os.environ
      assert "ANTHROPIC_API_KEYS" not in os.environ
      assert "ANTHROPIC_API_BASE" not in os.environ
      assert "ANTHROPIC_BASE_URL" not in os.environ
      assert "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS" not in os.environ
      assert "LITELLM_DROP_PARAMS" not in os.environ
      assert "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX" not in os.environ
      assert "LITELLM_MODE" not in os.environ
      assert "LITELLM_MODIFY_PARAMS" not in os.environ
      assert "GEMINI_USE_VERTEX" not in os.environ
      assert "GOOGLE_GENAI_USE_VERTEXAI" not in os.environ
      assert "GOOGLE_CLOUD_PROJECT" not in os.environ
      assert "GOOGLE_CLOUD_LOCATION" not in os.environ
      assert "GOOGLE_APPLICATION_CREDENTIALS" not in os.environ
      assert "OPENROUTER_API_KEY" not in os.environ
      assert "HOSTED_VLLM_API_KEY" not in os.environ
      assert "HOSTED_VLLM_API_BASE" not in os.environ
      assert "LOCAL_VLLM_API_KEY" not in os.environ
      assert "LOCAL_VLLM_API_BASE" not in os.environ
      assert "MULTIVERSE_VLLM_PROFILE" not in os.environ
      assert "MULTIVERSE_VLLM_DEPLOYMENT_REPORT" not in os.environ
      assert Path(snapshot.env_file).read_bytes() == frozen_file
    finally:
      snapshot.cleanup()


def test_anthropic_snapshot_without_base_scrubs_inherited_sdk_route(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=framework-key\nANTHROPIC_API_KEY=verifier-key\n",
  )
  snapshot = create_credential_snapshot(
      ["claude_sonnet_5"], env_path=source, environ={}
  )

  with mock.patch.dict(
      os.environ,
      {"ANTHROPIC_BASE_URL": "https://stale-anthropic.example/v1"},
  ):
    install_credential_snapshot(snapshot)
    try:
      assert "ANTHROPIC_BASE_URL" not in os.environ
    finally:
      snapshot.cleanup()


def test_anthropic_snapshot_normalizes_blank_and_trailing_slash_routes(
    tmp_path,
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=framework-key\nANTHROPIC_API_KEY=verifier-key\n",
  )

  for raw_base, expected in (
      ("   ", ""),
      (" https://route.example/v1// ", "https://route.example/v1"),
  ):
    snapshot = create_credential_snapshot(
        ["claude_sonnet_5"],
        env_path=source,
        environ={"ANTHROPIC_BASE_URL": raw_base},
    )
    try:
      assert snapshot.value("ANTHROPIC_BASE_URL") == expected
      assert snapshot.api_base_for_model("claude_sonnet_5") == expected
    finally:
      snapshot.cleanup()


def test_anthropic_snapshot_freezes_transport_specific_base_precedence(
    tmp_path,
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=framework-key\n"
      "ANTHROPIC_API_KEY=verifier-key\n"
      "ANTHROPIC_API_BASE=https://litellm.example/v1//\n"
      "ANTHROPIC_BASE_URL=https://native.example//\n",
  )
  native_model = "claude_sonnet_5"
  litellm_model = "litellm/anthropic/claude-shadow-test"
  snapshot = create_credential_snapshot(
      [native_model, litellm_model], env_path=source, environ={}
  )
  try:
    assert snapshot.model_transports[native_model] == "native"
    assert snapshot.model_transports[litellm_model] == "litellm"
    assert snapshot.api_base_for_model(native_model) == "https://native.example"
    assert snapshot.api_base_for_model(litellm_model) == (
        "https://litellm.example/v1"
    )
    assert dict(snapshot.view_for_model(native_model).environment) == {
        "ANTHROPIC_API_KEY": "verifier-key",
        "ANTHROPIC_BASE_URL": "https://native.example",
    }
    assert dict(snapshot.view_for_model(litellm_model).environment) == {
        "ANTHROPIC_API_BASE": "https://litellm.example/v1",
        "ANTHROPIC_API_KEY": "verifier-key",
        "ANTHROPIC_BASE_URL": "https://native.example",
    }
  finally:
    snapshot.cleanup()


def test_litellm_anthropic_snapshot_scrubs_both_inherited_base_names(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=framework-key\nANTHROPIC_API_KEY=verifier-key\n",
  )
  snapshot = create_credential_snapshot(
      ["litellm/anthropic/claude-shadow-test"],
      env_path=source,
      environ={},
  )

  with mock.patch.dict(
      os.environ,
      {
          "ANTHROPIC_API_BASE": "https://stale-litellm.example/v1",
          "ANTHROPIC_BASE_URL": "https://stale-native.example",
          "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS": "9999",
          "LITELLM_DROP_PARAMS": "true",
          "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX": "true",
          "LITELLM_MODE": "DEV",
          "LITELLM_MODIFY_PARAMS": "true",
      },
  ):
    install_credential_snapshot(snapshot)
    try:
      assert "ANTHROPIC_API_BASE" not in os.environ
      assert "ANTHROPIC_BASE_URL" not in os.environ
      assert "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS" not in os.environ
      assert "LITELLM_DROP_PARAMS" not in os.environ
      assert "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX" not in os.environ
      assert "LITELLM_MODE" not in os.environ
      assert "LITELLM_MODIFY_PARAMS" not in os.environ
    finally:
      snapshot.cleanup()


def test_gemini_model_view_keeps_required_public_api_aliases(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEYS=gemini-a,gemini-b\n"
      "GEMINI_USE_VERTEX=false\n"
      "OPENAI_API_KEY=unused-openai\n",
  )

  snapshot = create_credential_snapshot(
      ["gemini_3_5_flash"], env_path=source, environ={}
  )
  try:
    view = snapshot.view_for_model("gemini_3_5_flash")
    assert dict(view.environment) == {
        "GEMINI_API_KEY": "gemini-a",
        "GEMINI_API_KEYS": "gemini-a,gemini-b",
        "GOOGLE_API_KEY": "gemini-a",
        "GOOGLE_GENERATIVE_AI_API_KEY": "gemini-a",
    }
    assert "OPENAI_API_KEY" not in view.environment
    assert snapshot.env_files_for_models(
        ["gemini_3_5_flash"],
    ) == (view.env_file,)
  finally:
    snapshot.cleanup()


def test_model_view_rejects_model_not_selected_at_snapshot_time(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "GEMINI_API_KEY=selected-key\n")
  snapshot = create_credential_snapshot(["gemini_3_5_flash"], env_path=source)
  try:
    with pytest.raises(ValueError, match="model was not selected"):
      snapshot.view_for_model("claude_sonnet_5")
  finally:
    snapshot.cleanup()


@pytest.mark.parametrize(
    ("selector", "value"),
    [
        ("GEMINI_USE_VERTEX", "true"),
        ("GEMINI_USE_VERTEX", "1"),
        ("GOOGLE_GENAI_USE_VERTEXAI", "yes"),
        ("GOOGLE_GENAI_USE_VERTEXAI", "unexpected"),
    ],
)
def test_snapshot_rejects_truthy_or_malformed_vertex_selectors(
    tmp_path, selector, value
):
  source = tmp_path / ".env"
  _write_env(
      source,
      f"GEMINI_API_KEY=selected-key\n{selector}={value}\n",
  )

  with pytest.raises(VertexRoutingUnsupportedError, match=selector):
    create_credential_snapshot(
        ["gemini_3_5_flash"], env_path=source, environ={}
    )


@pytest.mark.parametrize("selector", VERTEX_SELECTOR_NAMES)
def test_ambient_truthy_vertex_selector_is_rejected_without_mutating_host(
    tmp_path, selector
):
  """An ambient truthy selector with no file override fails closed, and
  failing closed does not license mutating the host either.
  """
  source = tmp_path / ".env"
  _write_env(source, "GEMINI_API_KEY=selected-key\n")
  ambient_environment = {
      selector: "true",
      "GOOGLE_CLOUD_PROJECT": "host-project",
      "GOOGLE_CLOUD_LOCATION": "host-location",
      "GOOGLE_APPLICATION_CREDENTIALS": "/host/adc.json",
  }

  with mock.patch.dict(os.environ, ambient_environment, clear=True):
    with pytest.raises(VertexRoutingUnsupportedError, match=selector):
      create_credential_snapshot(["gemini_3_5_flash"], env_path=source)
    assert {
        name: os.environ.get(name) for name in ambient_environment
    } == ambient_environment


def test_false_vertex_selectors_and_gcp_credentials_are_never_snapshotted(
    tmp_path,
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=selected-key\n"
      "GEMINI_USE_VERTEX=false\n"
      "GOOGLE_GENAI_USE_VERTEXAI=0\n"
      "GOOGLE_CLOUD_PROJECT=host-project\n"
      "GOOGLE_CLOUD_LOCATION=host-location\n"
      "GOOGLE_APPLICATION_CREDENTIALS=/host/adc.json\n",
  )

  snapshot = create_credential_snapshot(
      ["gemini_3_5_flash"], env_path=source, environ={}
  )
  try:
    vertex_names = set(VERTEX_RUNTIME_SETTING_NAMES)
    assert vertex_names.isdisjoint(snapshot.environment)
    assert vertex_names.isdisjoint(
        snapshot.view_for_model("gemini_3_5_flash").environment
    )
    assert vertex_names.issubset(snapshot.runtime_setting_names)

    with mock.patch.dict(
        os.environ,
        {name: "false" for name in vertex_names},
        clear=True,
    ):
      install_credential_snapshot(snapshot)
      assert vertex_names.isdisjoint(os.environ)
  finally:
    snapshot.cleanup()


def test_public_gemini_snapshot_requires_api_key(tmp_path):
  with pytest.raises(ValueError, match="missing credential.*GEMINI_API_KEY"):
    create_credential_snapshot(
        ["gemini_3_5_flash"],
        env_path=tmp_path / ".env",
        environ={},
    )


def test_custom_model_credential_name_is_frozen(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "VENDOR_TOKEN=vendor-secret\n")
  custom = SimpleNamespace(provider="vendor", api_key_env="VENDOR_TOKEN")

  with mock.patch(
      "multiverse.model_registry.model_config.get_model_configuration",
      return_value=custom,
  ):
    snapshot = create_credential_snapshot(["vendor/model"], env_path=source)
  try:
    assert snapshot.primary_key_for_model("vendor/model") == "vendor-secret"
    assert "VENDOR_TOKEN" in snapshot.credential_names
    assert "vendor-secret" in snapshot.credential_values
  finally:
    snapshot.cleanup()


@pytest.mark.parametrize(
    ("api_key_env", "api_base_env", "setting_name"),
    [
        (
            "GOOGLE_APPLICATION_CREDENTIALS",
            None,
            "GOOGLE_APPLICATION_CREDENTIALS",
        ),
        ("VENDOR_TOKEN", "GOOGLE_CLOUD_PROJECT", "GOOGLE_CLOUD_PROJECT"),
    ],
)
def test_custom_model_cannot_restore_gcp_runtime_settings(
    tmp_path, api_key_env, api_base_env, setting_name
):
  source = tmp_path / ".env"
  _write_env(
      source,
      f"VENDOR_TOKEN=vendor-secret\n{setting_name}=host-value\n",
  )
  custom = SimpleNamespace(
      provider="vendor",
      api_key_env=api_key_env,
      api_base_env=api_base_env,
  )

  with (
      mock.patch(
          "multiverse.model_registry.model_config.get_model_configuration",
          return_value=custom,
      ),
      pytest.raises(
          VertexRoutingUnsupportedError,
          match="Vertex AI routing is unsupported",
      ),
  ):
    create_credential_snapshot(["vendor/model"], env_path=source, environ={})


def test_vllm_hosted_profile_freezes_selected_route_key_and_profile(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=infra-gemini\n"
      "HOSTED_VLLM_API_KEY=inference-token\n"
      "HOSTED_VLLM_API_BASE=http://127.0.0.1:8777/v1\n"
      "MULTIVERSE_VLLM_DEPLOYMENT_REPORT=/secure/deployment.json\n"
      "OPENAI_API_KEY=unselected-openai\n",
  )

  snapshot = create_credential_snapshot(
      ["vllm/qwen3.6-35b-a3b"],
      env_path=source,
      environ={},
      vllm_profile="hosted",
  )
  try:
    assert snapshot.primary_key_for_model("vllm/qwen3.6-35b-a3b") == (
        "inference-token"
    )
    assert snapshot.api_base_for_model("vllm/qwen3.6-35b-a3b") == (
        "http://127.0.0.1:8777/v1"
    )
    assert snapshot.value("MULTIVERSE_VLLM_PROFILE") == "hosted"
    assert snapshot.value("MULTIVERSE_VLLM_DEPLOYMENT_REPORT") == (
        "/secure/deployment.json"
    )
    assert dict(
        snapshot.view_for_model("vllm/qwen3.6-35b-a3b").environment
    ) == {
        "HOSTED_VLLM_API_BASE": "http://127.0.0.1:8777/v1",
        "HOSTED_VLLM_API_KEY": "inference-token",
        "MULTIVERSE_VLLM_PROFILE": "hosted",
    }
    assert "OPENAI_API_KEY" not in snapshot.environment
  finally:
    snapshot.cleanup()


def test_vllm_snapshot_without_a_profile_is_local(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "LOCAL_VLLM_API_BASE=http://127.0.0.1:8779/v1\n"
      "HOSTED_VLLM_API_KEY=unselected-hosted-key\n"
      "HOSTED_VLLM_API_BASE=http://127.0.0.1:8778/v1\n",
  )

  snapshot = create_credential_snapshot(
      ["vllm/arbitrary-model"], env_path=source, environ={}
  )
  try:
    assert snapshot.value("MULTIVERSE_VLLM_PROFILE") == "local"
    assert snapshot.api_base_for_model("vllm/arbitrary-model") == (
        "http://127.0.0.1:8779/v1"
    )
    assert snapshot.value("HOSTED_VLLM_API_BASE") == ""
  finally:
    snapshot.cleanup()


def test_resolve_vllm_api_base_defaults_only_the_local_setting():
  default = DEFAULT_LOCAL_VLLM_API_BASE
  assert default == "http://127.0.0.1:8777/v1"
  assert default == f"http://127.0.0.1:{DEFAULT_LOCAL_VLLM_PORT}/v1"
  validate_vllm_base(default, "local")
  for unset in (None, "", "   "):
    assert resolve_vllm_api_base("local", "LOCAL_VLLM_API_BASE", unset) == (
        default
    )
    # The hosted profile, and an endpoint setting a record names itself,
    # have no default: the caller reports them as missing.
    assert resolve_vllm_api_base("hosted", "HOSTED_VLLM_API_BASE", unset) == ""
    assert resolve_vllm_api_base("hosted", "LOCAL_VLLM_API_BASE", unset) == ""
    assert resolve_vllm_api_base("local", "CUSTOM_VLLM_BASE", unset) == ""
    assert resolve_vllm_api_base(None, "LOCAL_VLLM_API_BASE", unset) == ""
  configured = "http://127.0.0.1:18777/v1/"
  for profile, name in (
      ("local", "LOCAL_VLLM_API_BASE"),
      ("hosted", "HOSTED_VLLM_API_BASE"),
  ):
    assert resolve_vllm_api_base(profile, name, configured) == configured


@pytest.mark.parametrize(
    "env_text",
    ["", "LOCAL_VLLM_API_BASE=\n", 'LOCAL_VLLM_API_BASE="  "\n'],
    ids=["unset", "empty", "blank"],
)
def test_vllm_local_profile_defaults_the_endpoint(tmp_path, env_text):
  source = tmp_path / ".env"
  _write_env(source, env_text)
  explicit_source = tmp_path / "explicit.env"
  _write_env(
      explicit_source, f"LOCAL_VLLM_API_BASE={DEFAULT_LOCAL_VLLM_API_BASE}\n"
  )
  model_name = "vllm/arbitrary-model"

  snapshot = create_credential_snapshot(
      [model_name], env_path=source, environ={}
  )
  explicit = create_credential_snapshot(
      [model_name], env_path=explicit_source, environ={}, vllm_profile="local"
  )
  try:
    assert snapshot.api_base_for_model(model_name) == (
        DEFAULT_LOCAL_VLLM_API_BASE
    )
    # The effective endpoint is what every reader of the snapshot gets: the
    # frozen environment, the evaluation container's env file, and the route
    # fingerprint, which is the same as when the default is written out.
    view = snapshot.view_for_model(model_name)
    assert dict(view.environment) == {
        "LOCAL_VLLM_API_BASE": DEFAULT_LOCAL_VLLM_API_BASE,
        "MULTIVERSE_VLLM_PROFILE": "local",
    }
    assert dict(view.environment) == dict(
        explicit.view_for_model(model_name).environment
    )
    assert f"LOCAL_VLLM_API_BASE={DEFAULT_LOCAL_VLLM_API_BASE}\n" in Path(
        view.env_file
    ).read_text(encoding="utf-8")
    fingerprint = snapshot.route_fingerprint_for_model(model_name)
    assert fingerprint is not None
    assert fingerprint == explicit.route_fingerprint_for_model(model_name)
    assert snapshot.scoring_route_fingerprint_for_model(model_name) == (
        explicit.scoring_route_fingerprint_for_model(model_name)
    )
  finally:
    snapshot.cleanup()
    explicit.cleanup()


def test_installed_local_default_reaches_the_process_environment(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "")
  with credential_snapshot_scope():
    snapshot = create_credential_snapshot(
        ["vllm/arbitrary-model"], env_path=source, environ={}
    )
    install_credential_snapshot(snapshot)
    assert os.environ["LOCAL_VLLM_API_BASE"] == DEFAULT_LOCAL_VLLM_API_BASE
    assert os.environ["MULTIVERSE_VLLM_PROFILE"] == "local"


def test_vllm_hosted_profile_has_no_default_endpoint(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "HOSTED_VLLM_API_KEY=inference-token\n")

  with pytest.raises(
      ValueError, match="missing runtime setting.*HOSTED_VLLM_API_BASE"
  ):
    create_credential_snapshot(
        ["vllm/arbitrary-model"],
        env_path=source,
        environ={},
        vllm_profile="hosted",
    )


def test_vllm_record_with_its_own_endpoint_setting_has_no_default(tmp_path):
  source = tmp_path / ".env"
  _write_env(source, "")
  model_info = SimpleNamespace(
      provider="vllm",
      api_key_env="LOCAL_VLLM_API_KEY",
      api_base_env="CUSTOM_VLLM_BASE",
      transport="vllm",
      vllm_profile="local",
  )

  with (
      mock.patch(
          "multiverse.model_registry.model_config.get_model_configuration",
          return_value=model_info,
      ),
      pytest.raises(ValueError, match="missing runtime setting.*CUSTOM_VLLM"),
  ):
    create_credential_snapshot(
        ["vllm/arbitrary-model"],
        env_path=source,
        environ={},
        vllm_profile="local",
    )


def test_vllm_hosted_profile_requires_scoped_key(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "HOSTED_VLLM_API_BASE=http://127.0.0.1:8777/v1\n",
  )

  with pytest.raises(ValueError, match="missing credential"):
    create_credential_snapshot(
        ["vllm/arbitrary-model"],
        env_path=source,
        environ={},
        vllm_profile="hosted",
    )


@pytest.mark.parametrize(
    "base",
    [
        "https://127.0.0.1:8777/v1",
        "http://example.com:8777/v1",
        "http://127.0.0.1:8777/other",
        "http://user@127.0.0.1:8777/v1",
        "http://127.0.0.1/v1",
        "http://127.0.0.1:0/v1",
    ],
)
def test_vllm_hosted_profile_base_must_be_explicit_loopback_route(
    tmp_path, base
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=infra-gemini\n"
      "HOSTED_VLLM_API_KEY=inference-token\n"
      f"HOSTED_VLLM_API_BASE={base}\n",
  )

  with pytest.raises(ValueError, match="HOSTED_VLLM_API_BASE"):
    create_credential_snapshot(
        ["vllm/qwen3.6-35b-a3b"],
        env_path=source,
        environ={},
        vllm_profile="hosted",
    )


def test_vllm_hosted_profile_must_declare_scoped_base_setting(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=infra-gemini\nHOSTED_VLLM_API_KEY=inference-token\n",
  )
  model_info = SimpleNamespace(
      provider="vllm",
      api_key_env="HOSTED_VLLM_API_KEY",
      api_base_env=None,
      transport="vllm",
      vllm_profile="hosted",
  )

  with (
      mock.patch(
          "multiverse.model_registry.model_config.get_model_configuration",
          return_value=model_info,
      ),
      pytest.raises(ValueError, match="missing endpoint configuration"),
  ):
    create_credential_snapshot(
        ["vllm/qwen3.6-35b-a3b"],
        env_path=source,
        environ={},
        vllm_profile="hosted",
    )


@pytest.mark.parametrize(
    ("key_line", "expected_key", "expected_view"),
    [
        (
            "LOCAL_VLLM_API_KEY=optional-local-token\n",
            "optional-local-token",
            {
                "LOCAL_VLLM_API_BASE": "http://127.0.0.1:8777/v1",
                "LOCAL_VLLM_API_KEY": "optional-local-token",
            },
        ),
        (
            "",
            "",
            {"LOCAL_VLLM_API_BASE": "http://127.0.0.1:8777/v1"},
        ),
    ],
)
def test_vllm_local_profile_supports_keyed_and_keyless_loopback_routes(
    tmp_path, key_line, expected_key, expected_view
):
  source = tmp_path / ".env"
  _write_env(
      source,
      "GEMINI_API_KEY=infra-gemini\n"
      f"{key_line}"
      "LOCAL_VLLM_API_BASE=http://127.0.0.1:8777/v1\n"
      "HOSTED_VLLM_API_KEY=unselected-hosted-key\n"
      "HOSTED_VLLM_API_BASE=http://127.0.0.1:8778/v1\n"
      "MULTIVERSE_VLLM_DEPLOYMENT_REPORT=/unselected/report.json\n",
  )
  model_name = "vllm/Qwen/CaseSensitive-ID"

  snapshot = create_credential_snapshot(
      [model_name], env_path=source, environ={}, vllm_profile="local"
  )
  try:
    assert snapshot.primary_key_for_model(model_name) == expected_key
    assert snapshot.api_base_for_model(model_name) == "http://127.0.0.1:8777/v1"
    assert dict(snapshot.view_for_model(model_name).environment) == {
        **expected_view,
        "MULTIVERSE_VLLM_PROFILE": "local",
    }
    assert snapshot.value("HOSTED_VLLM_API_KEY") == ""
    assert snapshot.value("HOSTED_VLLM_API_BASE") == ""
    assert snapshot.value("MULTIVERSE_VLLM_DEPLOYMENT_REPORT") == ""
  finally:
    snapshot.cleanup()


def test_vllm_local_profile_preserves_complete_rotation_pool(tmp_path):
  source = tmp_path / ".env"
  _write_env(
      source,
      "LOCAL_VLLM_API_KEYS=local-first,local-second\n"
      "LOCAL_VLLM_API_BASE=http://127.0.0.1:8777/v1\n",
  )
  model_name = "vllm/qwen3.6-35b-a3b-fp8"

  snapshot = create_credential_snapshot(
      [model_name], env_path=source, environ={}, vllm_profile="local"
  )
  try:
    assert snapshot.primary_key_for_model(model_name) == "local-first"
    assert snapshot.key_pool_for_model(model_name) == (
        "local-first",
        "local-second",
    )
  finally:
    snapshot.cleanup()


@pytest.mark.parametrize(
    "base",
    [
        "https://127.0.0.1:8777/v1",
        "http://localhost:8777/v1",
        "http://0.0.0.0:8777/v1",
        "http://192.0.2.1:8777/v1",
        "http://127.0.0.1:8777/other",
        "http://user@127.0.0.1:8777/v1",
        "http://127.0.0.1/v1",
        "http://127.0.0.1:0/v1",
        "http://127.0.0.1:8777/v1?route=other",
        "http://127.0.0.1:8777/v1#fragment",
    ],
)
def test_vllm_local_profile_base_must_be_explicit_numeric_loopback_route(
    tmp_path, base
):
  source = tmp_path / ".env"
  _write_env(source, f"LOCAL_VLLM_API_BASE={base}\n")

  with pytest.raises(ValueError, match="LOCAL_VLLM_API_BASE"):
    create_credential_snapshot(
        ["vllm/arbitrary-model"],
        env_path=source,
        environ={},
        vllm_profile="local",
    )


@pytest.mark.parametrize(
    "base", ["http://127.0.0.1:8777/v1", "http://[::1]:8777/v1"]
)
def test_vllm_local_profile_accepts_ipv4_and_ipv6_loopback_routes(
    tmp_path, base
):
  source = tmp_path / ".env"
  _write_env(source, f"LOCAL_VLLM_API_BASE={base}\n")

  snapshot = create_credential_snapshot(
      ["vllm/arbitrary-model"],
      env_path=source,
      environ={},
      vllm_profile="local",
  )
  try:
    assert snapshot.api_base_for_model("vllm/arbitrary-model") == base
  finally:
    snapshot.cleanup()


def test_invalid_custom_credential_name_fails_closed(tmp_path):
  custom = SimpleNamespace(provider="vendor", api_key_env="bad-name")
  with mock.patch(
      "multiverse.model_registry.model_config.get_model_configuration",
      return_value=custom,
  ):
    try:
      create_credential_snapshot(["vendor/model"], env_path=tmp_path / ".env")
    except ValueError as error:
      assert "invalid credential environment name" in str(error)
    else:
      raise AssertionError("invalid custom credential name was accepted")


@pytest.mark.parametrize("transport", ["native", "litellm"])
@pytest.mark.parametrize(
    "custom_base", ["", "  ", " https://custom.example/v1/ "]
)
def test_openai_route_identity_matches_custom_or_standard_fallback(
    tmp_path, custom_base, transport
):
  from dataclasses import replace

  from multiverse.model_registry.model_config import get_model_configuration
  from multiverse.providers.model_factory import _resolve_native_openai_base

  info = replace(
      get_model_configuration("gpt_5_4"),
      api_base_env="SELECTED_BASE",
      transport=transport,
  )
  with mock.patch(
      "multiverse.model_registry.model_config.get_model_configuration",
      return_value=info,
  ):
    snapshot = create_credential_snapshot(
        ["review_model"],
        env_path=tmp_path / "absent.env",
        environ={
            "SELECTED_BASE": custom_base,
            "OPENAI_BASE_URL": " https://standard.example/v1/ ",
            "OPENAI_API_KEY": "offline-test",
        },
    )
  try:
    with mock.patch(
        "multiverse.providers.model_factory.get_active_credential_snapshot",
        return_value=snapshot,
    ):
      assert snapshot.api_base_for_model(
          "review_model"
      ) == _resolve_native_openai_base("SELECTED_BASE")
  finally:
    snapshot.cleanup()
