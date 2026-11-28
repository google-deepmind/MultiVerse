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

"""Tests for multiverse.vllm_deployment.operator."""

from __future__ import annotations

from argparse import Namespace
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from multiverse.vllm_deployment import operator
from multiverse.vllm_deployment.operator import _build_parser
from multiverse.vllm_deployment.operator import _smoke_arguments
from multiverse.vllm_deployment.operator import cleanup_deployment
from multiverse.vllm_deployment.smoke import SmokeError

CONTROL_TOKEN = "control-" + "a" * 64
INSTANCE_ID = "0123456789abcdef0123456789abcdef"


class FakeResponse:

  def __init__(self, status_code: int, body: bytes = b"") -> None:
    self.status_code = status_code
    self.body = body
    self.closed = False

  def iter_content(self, chunk_size: int):
    for offset in range(0, len(self.body), chunk_size):
      yield self.body[offset : offset + chunk_size]

  def close(self) -> None:
    self.closed = True


class FakeSession:

  def __init__(self, response: FakeResponse) -> None:
    self.response = response
    self.trust_env = True
    self.calls: list[dict[str, Any]] = []

  def delete(self, url: str, **kwargs: Any) -> FakeResponse:
    self.calls.append({"url": url, **kwargs})
    return self.response


def _token_file(tmp_path: Path) -> Path:
  path = tmp_path / "control.token"
  path.write_text(CONTROL_TOKEN, encoding="ascii")
  path.chmod(0o600)
  return path


def test_cleanup_deletes_only_exact_instance_without_proxy_or_redirect(
    tmp_path: Path,
):
  response = FakeResponse(204)
  session = FakeSession(response)
  cleanup_deployment(
      controller_url="http://127.0.0.1:18000",
      control_token_file=_token_file(tmp_path),
      instance_id=INSTANCE_ID,
      session=session,
  )

  assert session.trust_env is False
  assert session.calls == [{
      "url": f"http://127.0.0.1:18000/v1/deployments/{INSTANCE_ID}",
      "headers": {"Authorization": f"Bearer {CONTROL_TOKEN}"},
      "timeout": (5.0, 60.0),
      "allow_redirects": False,
      "stream": True,
  }]
  assert response.closed is True


@pytest.mark.parametrize(
    "controller_url,instance_id",
    [
        ("http://gpu-host:8000", INSTANCE_ID),
        ("http://127.0.0.1:8000", "vllm-qwen3.6-35b-a3b"),
        ("http://127.0.0.1:8000", "0" * 31),
    ],
)
def test_cleanup_rejects_non_loopback_and_non_instance_targets(
    tmp_path: Path, controller_url: str, instance_id: str
):
  session = FakeSession(FakeResponse(204))
  with pytest.raises((SmokeError, ValueError)):
    cleanup_deployment(
        controller_url=controller_url,
        control_token_file=_token_file(tmp_path),
        instance_id=instance_id,
        session=session,
    )
  assert session.calls == []


def test_deploy_client_arguments_derive_local_values_and_retain():
  config = SimpleNamespace(
      controller_host="127.0.0.1",
      controller_port=8000,
      inference_host="127.0.0.1",
      inference_port=8777,
      control_token_file=Path("/secure/control.token"),
      inference_token_file=Path("/secure/inference.token"),
  )
  args = Namespace(
      command="deploy",
      profile_id="qwen3.6-35b-a3b",
      report=Path("/secure/report.json"),
      profiles=Path("/repo/profiles.json"),
      controller_url=None,
      inference_url=None,
      control_token_file=None,
      inference_token_file=None,
  )

  arguments = _smoke_arguments(args, config)
  assert arguments == [
      "--profile",
      "qwen3.6-35b-a3b",
      "--controller_url",
      "http://127.0.0.1:8000",
      "--inference_url",
      "http://127.0.0.1:8777",
      "--control_token_file",
      "/secure/control.token",
      "--inference_token_file",
      "/secure/inference.token",
      "--profiles",
      "/repo/profiles.json",
      "--report",
      "/secure/report.json",
      "--retain_on_success",
  ]


def test_disposable_smoke_arguments_have_no_report_or_retention():
  config = SimpleNamespace(
      controller_host="127.0.0.1",
      controller_port=8000,
      inference_host="127.0.0.1",
      inference_port=8777,
      control_token_file=Path("/secure/control.token"),
      inference_token_file=Path("/secure/inference.token"),
  )
  args = Namespace(
      command="smoke",
      profile_id="qwen3.6-35b-a3b",
      profiles=Path("/repo/profiles.json"),
      controller_url=None,
      inference_url=None,
      control_token_file=None,
      inference_token_file=None,
  )

  arguments = _smoke_arguments(args, config)
  assert "--report" not in arguments
  assert "--retain_on_success" not in arguments


def test_only_retained_deploy_accepts_and_requires_report():
  parser = _build_parser()
  common = ["--server_config", "/trusted/server.json"]
  with pytest.raises(SystemExit):
    parser.parse_args([
        *common,
        "smoke",
        "--profile_id",
        "qwen3.6-35b-a3b",
        "--report",
        "/secure/report.json",
    ])
  with pytest.raises(SystemExit):
    parser.parse_args([
        *common,
        "deploy",
        "--profile_id",
        "qwen3.6-35b-a3b",
    ])


def _self_hosted_profiles(tmp_path: Path) -> Path:
  """A model directory whose only vLLM file is a self-hosted recipe."""
  directory = tmp_path / "configs"
  directory.mkdir()
  (directory / "recipe.json").write_text(
      json.dumps({
          "alias": "self_hosted",
          "name": "self-hosted-8b",
          "provider": "vllm",
          "capabilities": {
              "supports_thinking": False,
              "supports_sampling": True,
          },
          "generation": {},
          "deployment": {
              "repository": "Example/Model-8B",
              "max_model_len": 32768,
          },
      }),
      encoding="utf-8",
  )
  return directory


@pytest.mark.parametrize(
    "command",
    [
        ["prefetch", "--profile_id", "self-hosted-8b"],
        ["smoke", "--profile_id", "self-hosted-8b"],
        [
            "deploy",
            "--profile_id",
            "self-hosted-8b",
            "--report",
            "/secure/report.json",
        ],
    ],
)
def test_operator_says_that_a_profile_needs_a_profile_id(
    tmp_path: Path, capsys, command
):
  """The operator acts on a managed profile; a recipe without profile_id is
  refused with the reason before the server configuration is read."""
  profiles = _self_hosted_profiles(tmp_path)
  with (
      patch.object(operator, "load_server_config") as load_server_config,
      pytest.raises(SystemExit) as stopped,
  ):
    operator.main([
        "--server_config",
        str(tmp_path / "absent-server.json"),
        "--profiles",
        str(profiles),
        *command,
    ])

  assert stopped.value.code == 2
  load_server_config.assert_not_called()
  message = " ".join(capsys.readouterr().err.split())
  assert "unknown profile: self-hosted-8b" in message
  assert f"No model file in {profiles}" in message
  assert '"profile_id": "self-hosted-8b"' in message
  assert "without profile_id is a self-hosted recipe" in message


def test_operator_passes_a_managed_profile_on_to_its_tool(tmp_path: Path):
  with (
      patch.object(operator, "load_server_config") as load_server_config,
      patch(
          "multiverse.vllm_deployment.prefetch.main", return_value=0
      ) as prefetch_main,
  ):
    result = operator.main([
        "--server_config",
        "/trusted/server.json",
        "prefetch",
        "--profile_id",
        "qwen3.6-35b-a3b-fp8-a40",
    ])

  assert result == 0
  load_server_config.assert_called_once()
  assert prefetch_main.call_args.args[0][:2] == [
      "--profile_id",
      "qwen3.6-35b-a3b-fp8-a40",
  ]
