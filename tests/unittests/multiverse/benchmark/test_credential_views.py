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

"""Tests that each runtime receives only its own credential view."""

from pathlib import Path
import shutil
from types import MappingProxyType
from types import SimpleNamespace
from unittest import mock

from multiverse.benchmark import worker
from multiverse.credentials.views import CredentialView
from multiverse.harnesses.hermes.backend import HERMES_IMAGE
from multiverse.harnesses.hermes.backend import start_hermes_backend
from multiverse.harnesses.openclaw.backend import start_openclaw_backend
from multiverse.harnesses.opencode.backend import start_opencode_backend


def _snapshot():
  view = CredentialView(
      environment=MappingProxyType({"ANTHROPIC_API_KEY": "action-only"}),
      env_file="/private/action.env",
  )
  snapshot = mock.Mock()
  snapshot.view_for_model.return_value = view
  return snapshot


@mock.patch(
    "multiverse.harnesses.opencode.backend._wait_for_mcp",
    return_value=True,
)
@mock.patch(
    "multiverse.harnesses.opencode.backend._verify_runtime_catalog_loaded"
)
@mock.patch(
    "multiverse.harnesses.opencode.backend._wait_for_server",
    return_value=True,
)
@mock.patch("multiverse.harnesses.opencode.backend.setup_opencode_container")
def test_opencode_receives_only_action_model_view(
    setup, _server, _catalog, _mcp
):
  snapshot = _snapshot()
  workspace = start_opencode_backend(
      container_name="container",
      port=7102,
      mcp_port=7101,
      action_model="claude_sonnet_5",
      credential_snapshot=snapshot,
      resolved_image_id="sha256:" + "a" * 64,
  )
  try:
    snapshot.view_for_model.assert_called_once_with("claude_sonnet_5")
    assert setup.call_args.kwargs["env_file"] == "/private/action.env"
    assert setup.call_args.kwargs["provider_environment"] == {
        "ANTHROPIC_API_KEY": "action-only"
    }
  finally:
    shutil.rmtree(workspace, ignore_errors=True)


@mock.patch("multiverse.harnesses.openclaw.backend.subprocess.Popen")
@mock.patch(
    "multiverse.harnesses.openclaw.backend._wait_for_gateway",
    return_value=True,
)
@mock.patch("multiverse.harnesses.openclaw.backend.setup_openclaw_container")
def test_openclaw_receives_only_action_model_view(setup, _gateway, _popen):
  snapshot = _snapshot()

  def fake_setup(**kwargs):
    return {
        "workspace": kwargs["workspace"],
        "container_id": "container-id",
        "image_id": "sha256:" + "b" * 64,
        "session_key": "session-key",
        "session_id": "session-id",
        "transcript_filename": "session.jsonl",
    }

  setup.side_effect = fake_setup
  gateway_environment = mock.Mock(return_value={"BOUNDARY": "sealed"})
  isolation = SimpleNamespace(
      trusted_network_id="trusted-network",
      resource_label_args=[
          "--label",
          "multiverse-openclaw-isolation=true",
          "--label",
          "multiverse-run-pid=123",
      ],
      gateway_key_mount="/key:/key:ro",
      multiverse_base_url="http://multiverse",
      ssh_target="sandbox",
      discovery_mode="whole-toolset",
      gateway_security_environment=gateway_environment,
  )
  info = start_openclaw_backend(
      container_name="container",
      port=7102,
      rest_port=7100,
      action_model="claude_sonnet_5",
      token="token",
      turn_deadline_seconds=60,
      isolation=isolation,
      sample_id="sample",
      run_id="runner-123",
      credential_snapshot=snapshot,
      resolved_image_id="sha256:" + "b" * 64,
  )
  try:
    snapshot.view_for_model.assert_called_once_with("claude_sonnet_5")
    assert setup.call_args.kwargs["env_file"] == "/private/action.env"
    assert setup.call_args.kwargs["provider_environment"] == {
        "ANTHROPIC_API_KEY": "action-only"
    }
    assert setup.call_args.kwargs["model"] == "anthropic/claude-sonnet-5"
    assert setup.call_args.kwargs["gateway_network_args"] == [
        "--network",
        "trusted-network",
        "--network-alias",
        "openclaw-gateway",
    ]
    assert setup.call_args.kwargs["gateway_publish_args"] == [
        "-p",
        "127.0.0.1:7102:7102",
    ]
    assert setup.call_args.kwargs["gateway_mounts"] == ["/key:/key:ro"]
    assert setup.call_args.kwargs["gateway_environment"] == {
        "BOUNDARY": "sealed"
    }
    gateway_environment.assert_called_once_with(
        run_id="runner-123", sample_id="sample"
    )
    assert Path(info["logs_dir"], "gateway.log").exists()
    assert Path(info["logs_dir"]).parent == Path(info["workspace"])
    assert _popen.call_args.kwargs["stdout"].closed
  finally:
    shutil.rmtree(info["workspace"], ignore_errors=True)


@mock.patch("multiverse.harnesses.hermes.backend.setup_hermes_container")
@mock.patch(
    "multiverse.harnesses.hermes.backend.attest_hermes_image_lockdown",
    return_value="sha256:" + "a" * 64,
)
def test_hermes_receives_only_action_model_view(attest, setup):
  snapshot = _snapshot()
  profile = start_hermes_backend(
      container_name="container",
      port=7102,
      mcp_port=7101,
      action_model="claude_sonnet_5",
      credential_snapshot=snapshot,
  )
  try:
    snapshot.view_for_model.assert_called_once_with("claude_sonnet_5")
    attest.assert_called_once_with(
        image_ref=HERMES_IMAGE,
        self_improving=False,
        reasoning_effort="high",
    )
    assert setup.call_args.kwargs["env_file"] == "/private/action.env"
    assert setup.call_args.kwargs["image_ref"] == "sha256:" + "a" * 64
    assert setup.call_args.kwargs["reasoning_effort"] == "high"
  finally:
    shutil.rmtree(profile, ignore_errors=True)


def _run_eval_container_command(
    snapshot, *, harness_type=None, harness_environment=None
):
  process = mock.Mock(returncode=0)
  process.wait.return_value = None
  harness_env = harness_environment
  if harness_env is None and harness_type is not None:
    harness_env = {"HARNESS_TYPE": harness_type}
  with (
      mock.patch.object(worker.os.path, "isfile", return_value=True),
      mock.patch.object(worker, "open", mock.mock_open()),
      mock.patch.object(
          worker.subprocess, "Popen", return_value=process
      ) as popen,
  ):
    success, _, _ = worker.run_docker_for_sample(
        sample_file_path="/tmp/sample.json",
        index=1,
        sample_id="sample",
        agent="end_user_harness_agent"
        if harness_type
        else "bare_harness_agent",
        action_model="claude_sonnet_5",
        user_simulator_model="gemini_3_5_flash",
        verifier_model="gpt_5_4",
        docker_image="eval-image",
        eval_name="credential-test",
        harness_env=harness_env,
        credential_snapshot=snapshot,
    )
  assert success
  return popen.call_args.args[0], popen.call_args.kwargs


def test_evaluator_receives_frozen_model_catalog_by_environment(monkeypatch):
  from multiverse.model_registry.model_config import MODEL_CATALOG_SNAPSHOT_ENV

  snapshot = '{"review":{"provider":"anthropic","name":"claude-review"}}'
  monkeypatch.setenv(MODEL_CATALOG_SNAPSHOT_ENV, snapshot)
  credentials = mock.Mock()
  credentials.env_files_for_models.return_value = ("/private/view.env",)
  command, kwargs = _run_eval_container_command(credentials)
  image_index = command.index("eval-image")
  assert command[image_index - 2 : image_index] == [
      "--env",
      MODEL_CATALOG_SNAPSHOT_ENV,
  ]
  assert kwargs["env"][MODEL_CATALOG_SNAPSHOT_ENV] == snapshot
  assert snapshot not in command


def test_evaluator_receives_what_the_model_check_found(monkeypatch):
  """A model without a configuration is sent with the settings that the
  host checked, inside the container as well."""
  from multiverse.model_registry.model_config import RESOLVED_DEFAULT_SETTINGS_ENV

  found = '{"openai/a-model-without-a-file":{"send_temperature":false}}'
  credentials = mock.Mock()
  credentials.env_files_for_models.return_value = ("/private/view.env",)

  monkeypatch.delenv(RESOLVED_DEFAULT_SETTINGS_ENV, raising=False)
  command, _ = _run_eval_container_command(credentials)
  assert RESOLVED_DEFAULT_SETTINGS_ENV not in command

  monkeypatch.setenv(RESOLVED_DEFAULT_SETTINGS_ENV, found)
  command, kwargs = _run_eval_container_command(credentials)
  position = command.index(RESOLVED_DEFAULT_SETTINGS_ENV)
  assert command[position - 1] == "--env"
  assert position < command.index("eval-image")
  assert kwargs["env"][RESOLVED_DEFAULT_SETTINGS_ENV] == found
  assert found not in command


def test_local_eval_container_receives_only_its_hosted_model_roles():
  snapshot = mock.Mock()
  snapshot.env_files_for_models.return_value = (
      "/private/action.env",
      "/private/framework.env",
      "/private/verifier.env",
  )
  snapshot.env_file = "/private/full-run.env"

  command, _ = _run_eval_container_command(snapshot)

  snapshot.env_files_for_models.assert_called_once_with(
      ["claude_sonnet_5", "gemini_3_5_flash", "gpt_5_4"],
  )
  assert "/private/full-run.env" not in command
  assert [
      command[index + 1]
      for index, argument in enumerate(command)
      if argument == "--env-file"
  ] == list(snapshot.env_files_for_models.return_value)
  for name in (
      "GEMINI_USE_VERTEX",
      "GOOGLE_GENAI_USE_VERTEXAI",
      "GOOGLE_CLOUD_PROJECT",
      "GOOGLE_CLOUD_LOCATION",
      "GOOGLE_APPLICATION_CREDENTIALS",
  ):
    assert ["--env", f"{name}="] == command[
        command.index(f"{name}=") - 1 : command.index(f"{name}=") + 1
    ]
  assert not any("/etc/gcp/" in arg for arg in command)


def test_external_harness_eval_omits_action_provider_but_openhands_keeps_it():
  snapshot = mock.Mock()
  snapshot.env_file = "/private/full-run.env"
  snapshot.env_files_for_models.side_effect = [
      ("/private/framework.env", "/private/verifier.env"),
      (
          "/private/action.env",
          "/private/framework.env",
          "/private/verifier.env",
      ),
  ]

  external_command, _ = _run_eval_container_command(
      snapshot, harness_type="opencode"
  )
  openhands_command, _ = _run_eval_container_command(
      snapshot, harness_type="openhands"
  )

  assert snapshot.env_files_for_models.call_args_list == [
      mock.call(
          ["gemini_3_5_flash", "gpt_5_4"],
      ),
      mock.call(
          ["claude_sonnet_5", "gemini_3_5_flash", "gpt_5_4"],
      ),
  ]
  assert "/private/action.env" not in external_command
  assert "/private/action.env" in openhands_command
  assert "/private/full-run.env" not in external_command
  assert "/private/full-run.env" not in openhands_command


def test_harness_secrets_are_inherited_without_entering_docker_argv():
  snapshot = mock.Mock()
  snapshot.env_files_for_models.return_value = ("/private/action.env",)
  secrets = {
      "OPENHANDS_API_KEY": "openrouter-secret-value",
      "CONTROL_TOKEN": "control-secret-value",
      "HARNESS_TOKEN": "harness-secret-value",
  }

  command, popen_kwargs = _run_eval_container_command(
      snapshot,
      harness_environment={"HARNESS_TYPE": "openhands", **secrets},
  )

  assert all(
      secret not in argument
      for secret in secrets.values()
      for argument in command
  )
  for name, value in secrets.items():
    assert ["--env", name] in [
        command[index : index + 2] for index in range(len(command) - 1)
    ]
    assert popen_kwargs["env"][name] == value
