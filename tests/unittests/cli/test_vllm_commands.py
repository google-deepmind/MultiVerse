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
import shlex
import subprocess
import sys

import click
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
      "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
      f" {FULL_ALIAS} --max_retries 5"
  )
  # One machine: no host is named, nothing is exported, nothing is forwarded.
  assert "--vllm_host" not in result.output
  assert "--vllm_port" not in result.output
  assert "0.0.0.0" not in result.output
  assert "export " not in result.output
  assert "ssh " not in result.output


EVALUATE = (
    "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
    f" {FULL_ALIAS} --max_retries 5"
)
ANOTHER_MACHINE_SERVE_COMMENT = [
    (
        "# On the GPU machine: start the vLLM server and leave it running. It"
        " listens on"
    ),
    (
        "# every interface, so add `--api-key KEY` and set"
        " LOCAL_VLLM_API_KEY=KEY in .env"
    ),
    "# on the evaluation machine.",
]
EVALUATION_COMMENT = (
    "# On the evaluation machine: check that the server answers, then evaluate."
)


def test_vllm_host_makes_the_server_listen_for_the_evaluation_machine():
  result = _invoke(FULL_ALIAS, "--vllm_host", "203.0.113.5")

  assert result.exit_code == 0, result.output
  assert result.output == (
      render_commands(FULL_ALIAS, vllm_host="203.0.113.5") + "\n"
  )
  # Two blocks as on one machine: no block forwards a port.
  serve, evaluation = result.output.rstrip("\n").split("\n\n")
  serve_lines = serve.split("\n")
  assert serve_lines[:3] == ANOTHER_MACHINE_SERVE_COMMENT
  assert "vllm serve Qwen/Qwen3.6-35B-A3B-FP8 \\" in serve_lines[3]
  assert "  --host 0.0.0.0 \\\n  --port 8777 \\\n" in serve
  assert "127.0.0.1" not in result.output
  assert evaluation.split("\n") == [
      EVALUATION_COMMENT,
      "curl -s http://203.0.113.5:8777/v1/models",
      f"{EVALUATE} --vllm_host 203.0.113.5",
  ]
  assert "ssh " not in result.output
  assert "export " not in result.output


def test_vllm_port_is_the_port_that_the_evaluation_machine_dials():
  """A rented machine maps the server's port 8777 to another public port."""
  result = _invoke(
      FULL_ALIAS, "--vllm_host", "203.0.113.5", "--vllm_port", "31255"
  )

  assert result.exit_code == 0, result.output
  assert result.output == (
      render_commands(FULL_ALIAS, vllm_host="203.0.113.5", vllm_port=31255)
      + "\n"
  )
  serve, evaluation = result.output.rstrip("\n").split("\n\n")
  # The server is the one of `--vllm_host` alone: it keeps its own port.
  same_port = _invoke(FULL_ALIAS, "--vllm_host", "203.0.113.5")
  assert serve == same_port.output.split("\n\n")[0]
  assert "  --host 0.0.0.0 \\\n  --port 8777 \\\n" in serve
  assert evaluation.split("\n") == [
      EVALUATION_COMMENT,
      "curl -s http://203.0.113.5:31255/v1/models",
      f"{EVALUATE} --vllm_host 203.0.113.5 --vllm_port 31255",
  ]


def test_another_server_port_is_named_in_the_evaluation_command():
  result = _invoke(FULL_ALIAS, "--vllm_host", "gpu.example", "--port", "18777")

  assert result.exit_code == 0, result.output
  assert result.output == (
      render_commands(FULL_ALIAS, vllm_host="gpu.example", port=18777) + "\n"
  )
  lines = result.output.rstrip("\n").split("\n")
  assert "  --host 0.0.0.0 \\" in lines
  assert "  --port 18777 \\" in lines
  assert lines[-3:] == [
      EVALUATION_COMMENT,
      "curl -s http://gpu.example:18777/v1/models",
      f"{EVALUATE} --vllm_host gpu.example --vllm_port 18777",
  ]
  assert "export " not in result.output
  assert "ssh " not in result.output

  # On one machine the custom port is given to the evaluation as well, and
  # the server stays on loopback.
  local = _invoke(FULL_ALIAS, "--port", "18777")
  assert local.exit_code == 0, local.output
  assert local.output == render_commands(FULL_ALIAS, port=18777) + "\n"
  local_lines = local.output.rstrip("\n").split("\n")
  assert "  --host 127.0.0.1 \\" in local_lines
  assert "  --port 18777 \\" in local_lines
  assert local_lines[-2:] == [
      "curl -s http://127.0.0.1:18777/v1/models",
      f"{EVALUATE} --vllm_port 18777",
  ]

  # A server port that the machine maps to another one: each side has its own.
  mapped = _invoke(
      FULL_ALIAS,
      "--vllm_host",
      "gpu.example",
      "--port",
      "18777",
      "--vllm_port",
      "31255",
  )
  assert mapped.exit_code == 0, mapped.output
  mapped_lines = mapped.output.rstrip("\n").split("\n")
  assert "  --port 18777 \\" in mapped_lines
  assert mapped_lines[-2:] == [
      "curl -s http://gpu.example:31255/v1/models",
      f"{EVALUATE} --vllm_host gpu.example --vllm_port 31255",
  ]

  # The default port written out is the same as no port.
  default = _invoke(FULL_ALIAS, "--port", str(DEFAULT_LOCAL_VLLM_PORT))
  assert default.output == _invoke(FULL_ALIAS).output
  default_remote = _invoke(
      FULL_ALIAS,
      "--vllm_host",
      "gpu.example",
      "--port",
      str(DEFAULT_LOCAL_VLLM_PORT),
      "--vllm_port",
      str(DEFAULT_LOCAL_VLLM_PORT),
  )
  assert default_remote.exit_code == 0, default_remote.output
  assert default_remote.output == (
      _invoke(FULL_ALIAS, "--vllm_host", "gpu.example").output
  )
  assert "--vllm_port" not in default_remote.output


@pytest.mark.parametrize(
    ("given", "option_value", "url_host"),
    [
        ("gpu-host", "gpu-host", "gpu-host"),
        ("gpu-1.example.org", "gpu-1.example.org", "gpu-1.example.org"),
        ("  gpu-host  ", "gpu-host", "gpu-host"),
        ("10.0.0.5", "10.0.0.5", "10.0.0.5"),
        ("beef", "beef", "beef"),
        # An IPv6 address has brackets in the URL, and is otherwise as given.
        ("::1", "::1", "[::1]"),
        ("2001:db8::5", "2001:db8::5", "[2001:db8::5]"),
    ],
)
def test_vllm_host_is_a_host_name_or_an_ip_address(
    given, option_value, url_host
):
  result = _invoke(FULL_ALIAS, "--vllm_host", given)

  assert result.exit_code == 0, result.output
  assert result.output == (
      render_commands(FULL_ALIAS, vllm_host=option_value) + "\n"
  )
  check, evaluate = result.output.rstrip("\n").split("\n")[-2:]
  assert shlex.split(check) == [
      "curl",
      "-s",
      f"http://{url_host}:8777/v1/models",
  ]
  assert shlex.split(evaluate) == [
      *shlex.split(EVALUATE),
      "--vllm_host",
      option_value,
  ]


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


REFUSED_HOSTS = [
    # A URL, or a host with a port or a path: the port has its own option.
    "http://x",
    "http://203.0.113.5:8777/v1",
    "host:1",
    "beef:1",
    "10:8777",
    "203.0.113.5:8777",
    "[::1]:8777",
    "a/b",
    # An SSH destination is not a host.
    "user@h",
    "root@203.0.113.5:15909",
    # Nothing that a shell or a command could read as something else.
    "-oProxyCommand=id",
    "host name",
    "host;id",
    "$(id)",
    "gpu_box",
    "",
    "   ",
    ":::",
    "[abc",
]


@pytest.mark.parametrize("host", REFUSED_HOSTS)
def test_an_unusable_vllm_host_is_a_usage_error_and_prints_no_commands(host):
  result = _invoke(FULL_ALIAS, f"--vllm_host={host}")

  assert result.exit_code == 2, result.output
  assert (
      "Invalid value for '--vllm_host': a host name or an IP address, without"
      " a scheme, a port or a path; the port goes in --vllm_port"
  ) in " ".join(result.output.split())
  assert "vllm serve" not in result.output
  assert "curl " not in result.output
  assert "uv run multiverse eval" not in result.output


@pytest.mark.parametrize("host", REFUSED_HOSTS)
def test_the_host_callback_refuses_what_is_more_than_a_host(host):
  """`multiverse eval` and `multiverse vllm_commands` share this callback."""
  with pytest.raises(click.BadParameter) as refusal:
    multiverse_cli._vllm_host(None, None, host)
  assert refusal.value.message == (
      "a host name or an IP address, without a scheme, a port or a path;"
      " the port goes in --vllm_port"
  )


@pytest.mark.parametrize(
    ("given", "expected"),
    [
        (None, None),
        ("gpu-host", "gpu-host"),
        ("gpu-1.example.org", "gpu-1.example.org"),
        ("localhost", "localhost"),
        ("beef", "beef"),
        ("10.0.0.5", "10.0.0.5"),
        ("127.0.0.1", "127.0.0.1"),
        ("::1", "::1"),
        ("[::1]", "[::1]"),
        ("2001:db8::5", "2001:db8::5"),
        # Surrounding spaces are not part of a host.
        ("  gpu-host ", "gpu-host"),
        (" 10.0.0.5\t", "10.0.0.5"),
        (" ::1 ", "::1"),
    ],
)
def test_the_host_callback_returns_a_host_without_surrounding_spaces(
    given, expected
):
  from multiverse.credentials.views import local_vllm_api_base
  from multiverse.credentials.views import validate_vllm_base

  assert multiverse_cli._vllm_host(None, None, given) == expected
  if expected is not None:
    # What the callback lets through, the evaluation package builds an
    # address from that the local profile accepts: the two do not disagree
    # about what a host is.
    validate_vllm_base(
        local_vllm_api_base(expected, DEFAULT_LOCAL_VLLM_PORT), "local"
    )


@pytest.mark.parametrize("option", ["--port", "--vllm_port"])
@pytest.mark.parametrize("port", ["0", "65536", "-1", "http", "8777/v1", ""])
def test_an_invalid_port_is_a_usage_error(option, port):
  result = _invoke(FULL_ALIAS, f"{option}={port}")

  assert result.exit_code == 2, result.output
  assert f"Invalid value for '{option}'" in result.output
  assert "vllm serve" not in result.output


def test_help_names_the_arguments_and_the_default_port():
  result = _invoke("--help")

  assert result.exit_code == 0
  help_text = " ".join(result.output.split())
  assert "vllm_commands [OPTIONS] MODEL" in help_text
  assert "--port INTEGER RANGE" in help_text
  assert "--vllm_host TEXT" in help_text
  assert "--vllm_port INTEGER RANGE" in help_text
  assert f"(default: {DEFAULT_LOCAL_VLLM_PORT})" in help_text
  assert "Nothing is started" in help_text
  # The address of the server is a host and a port: no SSH destination, no
  # forwarded port.
  assert "USER@HOST" not in help_text
  assert "SSH" not in help_text
  assert "forward" not in help_text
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
      "assert '--vllm_host' in result.output\n"
      "assert '--vllm_port' in result.output\n"
      # A refused host is refused by the CLI itself, before the evaluation
      # package would be needed.
      "refused = CliRunner().invoke(\n"
      "    cli, ['vllm_commands', 'any_model', '--vllm_host', 'host:1'])\n"
      "assert refused.exit_code == 2, refused.output\n"
      "assert \"Invalid value for '--vllm_host'\" in refused.output\n"
  )
  completed = subprocess.run(
      [sys.executable, "-c", script],
      env={**os.environ, "PYTHONPATH": str(CLI_DIRECTORY)},
      capture_output=True,
      text=True,
      check=False,
  )

  assert completed.returncode == 0, completed.stderr


@pytest.mark.parametrize(
    "host", ("[127.0.0.1]", "[gpu.example]", "[::1", "::1]")
)
def test_cli_refuses_brackets_around_anything_but_ipv6(host):
  with pytest.raises(click.BadParameter):
    multiverse_cli._vllm_host(None, None, host)
