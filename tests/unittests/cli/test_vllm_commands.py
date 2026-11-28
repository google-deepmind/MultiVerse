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

"""Tests for the `multiverse vllm_commands` command."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys

from click.testing import CliRunner
from multiverse_cli import commands as multiverse_cli
import pytest

from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
from multiverse.vllm_deployment.self_hosted import EXAMPLE_CONFIG
from multiverse.vllm_deployment.self_hosted import render_commands

FULL_ALIAS = "vllm_qwen3_6_35b_a3b_fp8_a40"
CLI_DIRECTORY = Path(multiverse_cli.__file__).resolve().parents[1]


def _invoke(*arguments):
  return CliRunner().invoke(multiverse_cli.cli, ["vllm_commands", *arguments])


def test_prints_the_commands_of_a_model_with_a_deployment_section():
  result = _invoke(FULL_ALIAS)

  assert result.exit_code == 0, result.output
  assert result.output == render_commands(FULL_ALIAS) + "\n"
  serve, evaluation = result.output.rstrip("\n").split("\n\n")
  assert serve.startswith("# On the GPU machine")
  assert "vllm serve Qwen/Qwen3.6-35B-A3B-FP8 \\\n" in serve
  assert "  --host 127.0.0.1 \\\n  --port 8777 \\\n" in serve
  assert evaluation.startswith("# On the evaluation machine")
  assert evaluation.endswith(
      "curl -s http://127.0.0.1:8777/v1/models\n"
      "multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_models"
      f" {FULL_ALIAS}"
  )
  assert "ssh " not in result.output
  assert "LOCAL_VLLM_API_BASE" not in result.output


def test_gpu_host_adds_the_port_forward_between_the_two_blocks():
  result = _invoke(FULL_ALIAS, "--gpu_host", "root@203.0.113.5:15909")

  assert result.exit_code == 0, result.output
  assert result.output == (
      render_commands(FULL_ALIAS, gpu_host="root@203.0.113.5:15909") + "\n"
  )
  serve, forward, evaluation = result.output.rstrip("\n").split("\n\n")
  assert serve.startswith("# On the GPU machine (root@203.0.113.5)")
  assert forward.split("\n")[1] == (
      "ssh -NT -L 8777:127.0.0.1:8777 -p 15909 root@203.0.113.5"
  )
  assert evaluation.startswith("# On the evaluation machine:")


def test_another_port_exports_the_local_endpoint_before_the_evaluation():
  result = _invoke(
      FULL_ALIAS, "--gpu_host", "user@gpu.example", "--port", "18777"
  )

  assert result.exit_code == 0, result.output
  lines = result.output.rstrip("\n").split("\n")
  assert "ssh -NT -L 18777:127.0.0.1:18777 user@gpu.example" in lines
  assert lines[-3:] == [
      "curl -s http://127.0.0.1:18777/v1/models",
      "export LOCAL_VLLM_API_BASE=http://127.0.0.1:18777/v1",
      (
          "multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_models"
          f" {FULL_ALIAS}"
      ),
  ]
  default = _invoke(FULL_ALIAS, "--port", str(DEFAULT_LOCAL_VLLM_PORT))
  assert default.output == _invoke(FULL_ALIAS).output


@pytest.mark.parametrize(
    ("model", "fragments"),
    [
        (
            "gemini_3_1_pro_high",
            ["'gemini_3_1_pro_high' is not a vLLM model", "provider 'google'"],
        ),
        (
            "vllm_qwen3_1_7b_e2e",
            [
                "'vllm_qwen3_1_7b_e2e' has no deployment section",
                "multiverse/model_registry/configs/vllm-qwen3-1.7b-e2e.json",
                '"repository": "<owner>/<model>"',
                '"max_model_len": <context length in tokens>',
            ],
        ),
        ("no_such_model", ["'no_such_model' is not the alias of a model file"]),
        (
            "vllm/no-such-model",
            ["no model file has provider \"vllm\" and name 'no-such-model'"],
        ),
    ],
)
def test_a_model_without_a_server_command_exits_with_what_to_add(
    model, fragments
):
  result = _invoke(model)

  assert result.exit_code == 1, result.output
  assert result.output.startswith("Error: ")
  for fragment in fragments:
    assert fragment in result.output
  assert EXAMPLE_CONFIG in result.output
  assert "vllm serve" not in result.output


@pytest.mark.parametrize(
    "arguments",
    [
        (FULL_ALIAS, "--gpu_host", "-oProxyCommand=id@host"),
        (FULL_ALIAS, "--gpu_host", "user@host:notaport"),
    ],
)
def test_an_unusable_gpu_host_exits_without_printing_commands(arguments):
  result = _invoke(*arguments)

  assert result.exit_code == 1, result.output
  assert "--gpu_host must be USER@HOST or USER@HOST:PORT" in result.output
  assert "ssh " not in result.output


@pytest.mark.parametrize("port", ["0", "65536", "http"])
def test_an_invalid_port_is_a_usage_error(port):
  result = _invoke(FULL_ALIAS, "--port", port)

  assert result.exit_code == 2, result.output
  assert "--port" in result.output


def test_help_names_the_arguments_and_the_default_port():
  result = _invoke("--help")

  assert result.exit_code == 0
  help_text = " ".join(result.output.split())
  assert "vllm_commands [OPTIONS] MODEL" in help_text
  assert "--gpu_host USER@HOST[:PORT]" in help_text
  assert f"(default: {DEFAULT_LOCAL_VLLM_PORT}" in help_text
  assert "Nothing is started" in help_text
  listed = CliRunner().invoke(multiverse_cli.cli, ["--help"]).output
  assert "vllm_commands" in listed


def test_command_runs_from_any_directory_without_the_checkout_on_the_path(
    tmp_path,
):
  """Only the CLI package is on the path; the command finds the checkout."""
  completed = subprocess.run(
      [
          sys.executable,
          "-m",
          "multiverse_cli.main",
          "vllm_commands",
          FULL_ALIAS,
      ],
      cwd=tmp_path,
      env={**os.environ, "PYTHONPATH": str(CLI_DIRECTORY)},
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr
  assert completed.stdout == render_commands(FULL_ALIAS) + "\n"


def test_cli_module_does_not_import_the_evaluation_package_at_import():
  """The command imports `multiverse` only when it runs."""
  script = (
      "import importlib.abc, sys\n"
      "class Block(importlib.abc.MetaPathFinder):\n"
      "  def find_spec(self, fullname, path, target=None):\n"
      "    if fullname == 'multiverse' or fullname.startswith('multiverse.'):\n"
      "      raise AssertionError('CLI imported the evaluation package')\n"
      "sys.meta_path.insert(0, Block())\n"
      "from click.testing import CliRunner\n"
      "from multiverse_cli.main import cli\n"
      "result = CliRunner().invoke(cli, ['vllm_commands', '--help'])\n"
      "assert result.exit_code == 0, result.output\n"
      "assert 'USER@HOST[:PORT]' in result.output\n"
  )
  completed = subprocess.run(
      [sys.executable, "-c", script],
      env={**os.environ, "PYTHONPATH": str(CLI_DIRECTORY)},
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr
