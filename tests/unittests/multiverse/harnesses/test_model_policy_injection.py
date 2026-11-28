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

"""Runtime model policy must reach the gateway and its startup CLI containers.

The JSON-only images require an explicit policy. OpenClaw onboarding imports
the provider code too, so supplying the policy only to the final gateway is
insufficient. These tests cover the real launcher argument construction.
"""

from __future__ import annotations

import json
import os
import tempfile
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from multiverse.harnesses.openclaw.backend import setup_openclaw_container
from multiverse.harnesses.opencode.backend import setup_opencode_container
from multiverse.model_registry.harness_artifacts import build_model_policy

_IMAGE_ID = "sha256:" + "a" * 64


def _expected_policy() -> str:
  """Exactly what both backends are required to hand the container."""
  return json.dumps(build_model_policy(), separators=(",", ":"))


def _policy_value(argv: list[str]) -> str:
  """The value of the single -e MULTIVERSE_MODEL_POLICY=... pair in `argv`."""
  hits = [
      argv[index + 1].split("=", 1)[1]
      for index, token in enumerate(argv[:-1])
      if token == "-e"
      and argv[index + 1].startswith("MULTIVERSE_MODEL_POLICY=")
  ]
  assert len(hits) == 1, f"expected exactly one policy env pair, got {hits}"
  return hits[0]


def _docker_argv(calls, subcommand: str) -> list[str]:
  for call in calls:
    argv = call.args[0] if call.args else None
    if isinstance(argv, list) and argv[:2] == ["docker", subcommand]:
      return argv
  raise AssertionError(f"no `docker {subcommand}` call was made")


def test_opencode_container_receives_the_generated_policy():
  with tempfile.TemporaryDirectory() as workspace:
    with patch("multiverse.harnesses.opencode.backend.subprocess.run") as run:
      run.return_value = MagicMock(returncode=0, stdout="", stderr="")
      setup_opencode_container(
          container_name="opencode-agent",
          port=7102,
          mcp_url="http://localhost:7101/mcp",
          model="google/gemini-3.8-flash",
          workspace=workspace,
          resolved_image_id=_IMAGE_ID,
          provider_environment={},
          log_progress=False,
      )
  argv = _docker_argv(run.call_args_list, "run")
  assert _policy_value(argv) == _expected_policy()
  # The override must win over the ENV baked into the image, which means it
  # has to appear before the image reference on the command line.
  assert argv.index(
      "MULTIVERSE_MODEL_POLICY=" + _expected_policy()
  ) < argv.index(_IMAGE_ID)


def launch_runner_owned_openclaw_gateway(
    model="anthropic/claude-sonnet-5",
    provider_environment=None,
    expected_error="Docker did not record the OpenClaw gateway ID",
    env_file_contents="",
    **kwargs,
):
  """Real runner-owned OpenClaw launcher calls, with docker stubbed.

  Reaching the argv means standing up the complete runner-owned isolation
  boundary -- a partial one is refused by design -- plus the managed-workspace
  and cleanup plumbing, none of which the callers are about. Those are stubbed;
  the argv and environment are real. Returns (argv, env) per subprocess call.
  """
  import multiverse.harnesses.openclaw.backend as backend

  recorded: list = []

  def record(argv, *args, **call_kwargs):
    recorded.append((argv, call_kwargs.get("env") or {}))
    return MagicMock(returncode=0, stdout="", stderr="")

  with tempfile.TemporaryDirectory() as workspace:
    env_file = os.path.join(workspace, "credentials.env")
    with open(env_file, "w", encoding="utf-8") as output:
      output.write(env_file_contents)
    with (
        patch.object(backend, "subprocess") as subprocess_module,
        patch.object(
            backend, "managed_workspace_kind", return_value="openclaw_workspace"
        ),
        patch.object(backend, "set_cleanup_image_id"),
        patch.object(
            backend,
            "_workspace_chown_command",
            return_value=["docker", "run", "--rm", "chown"],
        ),
    ):
      subprocess_module.run.side_effect = record
      # The stubbed Docker does not create a cidfile. Any earlier failure is
      # unexpected and must fail this test helper.
      with pytest.raises(RuntimeError) as raised:
        backend.setup_openclaw_container(
            container_name="openclaw-gateway",
            port=7202,
            rest_port=7203,
            model=model,
            workspace=workspace,
            env_file=env_file,
            turn_deadline_seconds=600,
            resolved_image_id=_IMAGE_ID,
            provider_environment=provider_environment or {},
            log_progress=False,
            gateway_network_args=["--network", "multiverse-sandbox"],
            gateway_label_args=["--label", "io.multiverse.run=test"],
            gateway_publish_args=["-p", "127.0.0.1:7202:7202"],
            gateway_mounts=[f"{workspace}:/workspace"],
            gateway_environment={
                "OPENCLAW_EXEC_FORCE_SANDBOX": "1",
                "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_URL": "http://gate:8080",
                "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_KEY_FILE": "/run/key",
                "OPENCLAW_EXEC_SANDBOX_CLEANUP_URL": "http://gate:8080/cleanup",
                "OPENCLAW_EXEC_SANDBOX_CLEANUP_KEY_FILE": "/run/cleanup-key",
                "OPENCLAW_EXEC_MULTIVERSE_RUN_ID": "run-1",
                "OPENCLAW_EXEC_MULTIVERSE_SAMPLE_ID": "sample-1",
            },
            multiverse_base_url="http://multiverse-rest-gate:8080",
            ssh_sandbox={
                "target": "sandbox",
                "workspace_root": "/workspace",
                "identity_file": "/run/id",
                "known_hosts_file": "/run/known_hosts",
            },
            **kwargs,
        )
      assert str(raised.value) == expected_error
  return recorded


def test_openclaw_gateway_receives_the_generated_policy():
  """The gateway's `docker run` carries the same projection."""
  recorded = [argv for argv, _ in launch_runner_owned_openclaw_gateway()]

  gateway = [
      argv for argv in recorded if isinstance(argv, list) and _IMAGE_ID in argv
  ]
  assert gateway, f"no gateway container argv recorded ({len(recorded)} calls)"
  argv = gateway[-1]
  assert _policy_value(argv) == _expected_policy()
  # An explicit -e only wins over the image's baked ENV if it precedes the
  # image reference on the command line.
  policy_index = next(
      index
      for index, token in enumerate(argv)
      if token.startswith("MULTIVERSE_MODEL_POLICY=")
  )
  assert argv[policy_index - 1] == "-e"
  assert policy_index < argv.index(_IMAGE_ID)
  # LAN advertising is off: its mDNS probe can crash the gateway.
  bonjour_index = argv.index("OPENCLAW_DISABLE_BONJOUR=1")
  assert argv[bonjour_index - 1] == "-e"
  assert bonjour_index < argv.index(_IMAGE_ID)

  startup_commands = [
      argv
      for argv in recorded
      if isinstance(argv, list)
      and _IMAGE_ID in argv
      and any("dist/index.js" in part for part in argv)
  ]
  assert any("onboard" in argv for argv in startup_commands)
  assert any("config" in argv for argv in startup_commands)
  assert any("-i" in argv for argv in startup_commands)
  for argv in startup_commands:
    assert _policy_value(argv) == _expected_policy()


def test_policy_env_helpers_fail_setup_on_an_invalid_policy():
  """An unbuildable policy is a setup failure, never a silent fallback.

  Falling back to the baked image policy would drop a custom selected
  record's request shaping (for example send sampling parameters to a model
  that rejects them) while resume identity still records the intended policy.
  """
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.openclaw.backend import _model_policy_env
  from multiverse.harnesses.opencode.backend import _opencode_model_policy_env
  from multiverse.model_registry.harness_artifacts import ModelArtifactError

  for helper, error_kind in (
      (_opencode_model_policy_env, "opencode_model_policy_invalid"),
      (_model_policy_env, "openclaw_model_policy_invalid"),
  ):
    assert json.loads(helper())["models"], "helper returned an empty policy"
    with patch(
        "multiverse.model_registry.harness_artifacts.build_model_policy",
        side_effect=ModelArtifactError("conflicting request-shaping policy"),
    ):
      with pytest.raises(SetupInfrastructureError) as raised:
        helper()
    assert raised.value.error_kind == error_kind
    assert "conflicting request-shaping policy" in str(raised.value)
