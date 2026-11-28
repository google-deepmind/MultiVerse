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

"""Tests for multiverse.vllm_deployment.self_hosted."""

from __future__ import annotations

import json
import shlex

import pytest

from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_BASE
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
from multiverse.credentials.views import local_vllm_api_base
from multiverse.credentials.views import validate_vllm_base
from multiverse.model_registry import model_config
from multiverse.model_registry.model_documents import model_document_paths
from multiverse.vllm_deployment import self_hosted
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import ModelProfile
from multiverse.vllm_deployment.self_hosted import eval_name_for
from multiverse.vllm_deployment.self_hosted import EXAMPLE_CONFIG
from multiverse.vllm_deployment.self_hosted import render_commands
from multiverse.vllm_deployment.self_hosted import render_serve_command
from multiverse.vllm_deployment.self_hosted import resolve_self_hosted_model
from multiverse.vllm_deployment.self_hosted import SelfHostedCommandError
from multiverse.vllm_deployment.self_hosted import serve_command_groups
from multiverse.vllm_deployment.self_hosted import serve_environment

REPOSITORY_ROOT = model_config.MODEL_CONFIG_DIR.parents[2]
FULL_ALIAS = "vllm_qwen3_6_35b_a3b_fp8_a40"
SHORT_ALIAS = "example_self_hosted_model"

FULL_SERVE = """\
PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True vllm serve Qwen/Qwen3.6-35B-A3B-FP8 \\
  --revision 95a723d08a9490559dae23d0cff1d9466213d989 \\
  --host 127.0.0.1 \\
  --port 8777 \\
  --served-model-name qwen3.6-35b-a3b-fp8 \\
  --max-model-len 262144 \\
  --tensor-parallel-size 1 \\
  --dtype auto \\
  --gpu-memory-utilization 0.94 \\
  --max-num-seqs 4 \\
  --max-num-batched-tokens 8192 \\
  --quantization fp8 \\
  --disable-custom-all-reduce \\
  --enable-prefix-caching \\
  --stream-interval 20 \\
  --language-model-only \\
  --enable-auto-tool-choice \\
  --tool-call-parser qwen3_coder \\
  --reasoning-parser qwen3"""

SHORT_SERVE = """\
vllm serve Qwen/Qwen3.6-35B-A3B-FP8 \\
  --host 127.0.0.1 \\
  --port 8777 \\
  --served-model-name example-self-hosted-model \\
  --max-model-len 262144 \\
  --enable-auto-tool-choice \\
  --tool-call-parser qwen3_coder \\
  --reasoning-parser qwen3"""

# With --vllm_host the evaluation runs on another machine: the server listens
# on every interface, and the block says what that asks of the user.
LOOPBACK_BIND = "  --host 127.0.0.1 \\\n"
EVERY_INTERFACE_BIND = "  --host 0.0.0.0 \\\n"
FULL_SERVE_ON_EVERY_INTERFACE = FULL_SERVE.replace(
    LOOPBACK_BIND, EVERY_INTERFACE_BIND
)
SHORT_SERVE_ON_EVERY_INTERFACE = SHORT_SERVE.replace(
    LOOPBACK_BIND, EVERY_INTERFACE_BIND
)
ANOTHER_MACHINE_SERVE_COMMENT = (
    "# On the GPU machine: start the vLLM server and leave it running. It"
    " listens on\n"
    "# every interface, so add `--api-key KEY` and set LOCAL_VLLM_API_KEY=KEY"
    " in .env\n"
    "# on the evaluation machine.\n"
)


@pytest.fixture
def with_short_example(tmp_path, monkeypatch):
  """Register the self-hosted example as a user would: copy it in."""
  directory = tmp_path / "configs"
  directory.mkdir()
  for path in model_document_paths(model_config.MODEL_CONFIG_DIR):
    (directory / path.name).write_bytes(path.read_bytes())
  example = REPOSITORY_ROOT / EXAMPLE_CONFIG
  (directory / "my-model.json").write_bytes(example.read_bytes())
  monkeypatch.setattr(model_config, "MODEL_CONFIG_DIR", directory)
  return directory


def _argv(command: str) -> list[str]:
  """Split a printed command the way a shell does, joining continued lines."""
  return shlex.split(command.replace(" \\\n", " "))


def test_full_profile_commands_on_one_machine():
  assert render_commands(FULL_ALIAS) == (
      "# On the GPU machine (this machine): start the vLLM server and leave it"
      " running.\n"
      + FULL_SERVE
      + "\n\n"
      "# On the evaluation machine (this machine, another terminal): check"
      " that the server answers, then evaluate.\n"
      "curl -s http://127.0.0.1:8777/v1/models\n"
      "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
      " vllm_qwen3_6_35b_a3b_fp8_a40 --max_retries 5"
  )


def test_serve_text_of_another_machine_differs_only_in_the_bound_address():
  for loopback, every_interface in (
      (FULL_SERVE, FULL_SERVE_ON_EVERY_INTERFACE),
      (SHORT_SERVE, SHORT_SERVE_ON_EVERY_INTERFACE),
  ):
    assert loopback.count(LOOPBACK_BIND) == 1
    assert every_interface.count(EVERY_INTERFACE_BIND) == 1
    assert LOOPBACK_BIND not in every_interface
    assert every_interface.replace("0.0.0.0", "127.0.0.1") == loopback


def test_full_profile_commands_with_another_host():
  assert render_commands(FULL_ALIAS, vllm_host="203.0.113.5") == (
      ANOTHER_MACHINE_SERVE_COMMENT
      + FULL_SERVE_ON_EVERY_INTERFACE
      + "\n\n"
      "# On the evaluation machine: check that the server answers, then"
      " evaluate.\n"
      "curl -s http://203.0.113.5:8777/v1/models\n"
      "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
      " vllm_qwen3_6_35b_a3b_fp8_a40 --max_retries 5 --vllm_host 203.0.113.5"
  )


def test_full_profile_commands_with_another_host_and_a_mapped_port():
  """A rented machine maps the server's port 8777 to another public port."""
  assert render_commands(
      FULL_ALIAS, vllm_host="203.0.113.5", vllm_port=31255
  ) == (
      ANOTHER_MACHINE_SERVE_COMMENT
      + FULL_SERVE_ON_EVERY_INTERFACE
      + "\n\n"
      "# On the evaluation machine: check that the server answers, then"
      " evaluate.\n"
      "curl -s http://203.0.113.5:31255/v1/models\n"
      "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
      " vllm_qwen3_6_35b_a3b_fp8_a40 --max_retries 5 --vllm_host 203.0.113.5"
      " --vllm_port 31255"
  )
  # The server still listens on its own port.
  assert "  --port 8777 \\\n" in FULL_SERVE_ON_EVERY_INTERFACE


def test_full_profile_commands_with_a_custom_server_port_on_one_machine():
  assert render_commands(FULL_ALIAS, port=18777) == (
      "# On the GPU machine (this machine): start the vLLM server and leave it"
      " running.\n"
      + FULL_SERVE.replace("  --port 8777 \\\n", "  --port 18777 \\\n")
      + "\n\n"
      "# On the evaluation machine (this machine, another terminal): check"
      " that the server answers, then evaluate.\n"
      "curl -s http://127.0.0.1:18777/v1/models\n"
      "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
      " vllm_qwen3_6_35b_a3b_fp8_a40 --max_retries 5 --vllm_port 18777"
  )


def test_short_profile_commands_on_one_machine(with_short_example):
  assert render_commands(SHORT_ALIAS) == (
      "# On the GPU machine (this machine): start the vLLM server and leave it"
      " running.\n"
      + SHORT_SERVE
      + "\n\n# On the evaluation machine (this machine, another terminal):"
      " check that the server answers, then evaluate.\ncurl -s"
      " http://127.0.0.1:8777/v1/models\nuv run multiverse eval --eval_name"
      " example-self-hosted-model --action_model example_self_hosted_model"
      " --max_retries 5"
  )


def test_short_profile_commands_with_another_host(with_short_example):
  assert render_commands(SHORT_ALIAS, vllm_host="203.0.113.5") == (
      ANOTHER_MACHINE_SERVE_COMMENT
      + SHORT_SERVE_ON_EVERY_INTERFACE
      + "\n\n# On the evaluation machine: check that the server answers, then"
      " evaluate.\ncurl -s http://203.0.113.5:8777/v1/models\nuv run"
      " multiverse eval --eval_name example-self-hosted-model --action_model"
      " example_self_hosted_model --max_retries 5 --vllm_host 203.0.113.5"
  )


def test_short_profile_commands_with_another_host_and_a_mapped_port(
    with_short_example,
):
  assert render_commands(
      SHORT_ALIAS, vllm_host="gpu.example", vllm_port=31255
  ) == (
      ANOTHER_MACHINE_SERVE_COMMENT
      + SHORT_SERVE_ON_EVERY_INTERFACE
      + "\n\n# On the evaluation machine: check that the server answers, then"
      " evaluate.\ncurl -s http://gpu.example:31255/v1/models\nuv run"
      " multiverse eval --eval_name example-self-hosted-model --action_model"
      " example_self_hosted_model --max_retries 5 --vllm_host gpu.example"
      " --vllm_port 31255"
  )


EVALUATE = (
    "uv run multiverse eval --eval_name qwen3.6-35b-a3b-fp8 --action_model"
    " vllm_qwen3_6_35b_a3b_fp8_a40 --max_retries 5"
)


def test_another_port_is_used_everywhere_and_given_to_the_evaluation():
  default = render_commands(FULL_ALIAS, vllm_host="gpu.example")
  # The default port is not written out, no variable is exported, and no
  # port is forwarded.
  assert "--vllm_port" not in default
  assert "export " not in default
  assert "ssh " not in default
  assert default.endswith(
      "curl -s http://gpu.example:8777/v1/models\n"
      f"{EVALUATE} --vllm_host gpu.example"
  )
  for written_out in (
      {"port": DEFAULT_LOCAL_VLLM_PORT},
      {"vllm_port": DEFAULT_LOCAL_VLLM_PORT},
      {"port": DEFAULT_LOCAL_VLLM_PORT, "vllm_port": DEFAULT_LOCAL_VLLM_PORT},
  ):
    assert (
        render_commands(FULL_ALIAS, vllm_host="gpu.example", **written_out)
        == default
    )

  # Another server port is the port that the evaluation dials as well.
  moved = render_commands(FULL_ALIAS, vllm_host="gpu.example", port=18777)
  assert EVERY_INTERFACE_BIND + "  --port 18777 \\\n" in moved
  assert moved.endswith(
      "curl -s http://gpu.example:18777/v1/models\n"
      f"{EVALUATE} --vllm_host gpu.example --vllm_port 18777"
  )
  assert "--port 8777" not in moved
  assert ":8777/" not in moved
  assert "export " not in moved
  assert "ssh " not in moved

  # A mapped port is the one that the evaluation dials; the server keeps its
  # own port.
  mapped = render_commands(
      FULL_ALIAS, vllm_host="gpu.example", port=18777, vllm_port=31255
  )
  assert mapped.split("\n\n")[0] == moved.split("\n\n")[0]
  assert mapped.endswith(
      "curl -s http://gpu.example:31255/v1/models\n"
      f"{EVALUATE} --vllm_host gpu.example --vllm_port 31255"
  )
  # A server port that is mapped to the default one: the evaluation command
  # names the host and leaves the default port out.
  mapped_to_default = render_commands(
      FULL_ALIAS,
      vllm_host="gpu.example",
      port=18777,
      vllm_port=DEFAULT_LOCAL_VLLM_PORT,
  )
  assert mapped_to_default.split("\n\n")[0] == moved.split("\n\n")[0]
  assert mapped_to_default.endswith(
      "curl -s http://gpu.example:8777/v1/models\n"
      f"{EVALUATE} --vllm_host gpu.example"
  )

  # On one machine the server stays on loopback, and no host is named.
  local = render_commands(FULL_ALIAS, port=18777)
  assert LOOPBACK_BIND + "  --port 18777 \\\n" in local
  assert local.endswith(
      f"curl -s http://127.0.0.1:18777/v1/models\n{EVALUATE} --vllm_port 18777"
  )
  assert "--vllm_host" not in local
  assert "0.0.0.0" not in local
  # Every printed address is one the local profile accepts.
  for api_base in (
      "http://127.0.0.1:18777/v1",
      "http://gpu.example:8777/v1",
      "http://gpu.example:18777/v1",
      "http://gpu.example:31255/v1",
  ):
    validate_vllm_base(api_base, "local")
  assert DEFAULT_LOCAL_VLLM_BASE == (
      f"http://127.0.0.1:{DEFAULT_LOCAL_VLLM_PORT}/v1"
  )


def test_printed_commands_are_valid_shell_words():
  output = render_commands(
      FULL_ALIAS, vllm_host="203.0.113.5", port=18777, vllm_port=31255
  )
  serve, evaluation = output.split("\n\n")
  for block in (serve, evaluation):
    assert block.startswith("# On the ")
  # The server block has three comment lines when the evaluation runs on
  # another machine, and every one of them is a comment.
  assert serve.startswith(ANOTHER_MACHINE_SERVE_COMMENT)
  serve_comment_lines = ANOTHER_MACHINE_SERVE_COMMENT.count("\n")
  assert serve_comment_lines == 3
  assert all(
      line.startswith("# ") for line in serve.split("\n")[:serve_comment_lines]
  )
  serve_argv = _argv(
      serve.split("\n", serve_comment_lines)[serve_comment_lines]
  )
  assert serve_argv[:4] == [
      "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True",
      "vllm",
      "serve",
      "Qwen/Qwen3.6-35B-A3B-FP8",
  ]
  profile = load_profile_registry().profiles["qwen3.6-35b-a3b-fp8-a40"]
  assert tuple(serve_argv[1:]) == tuple(
      argument
      for group in serve_command_groups(profile, port=18777, bind="0.0.0.0")
      for argument in group
  )
  assert serve_argv[serve_argv.index("--host") + 1] == "0.0.0.0"
  assert serve_argv[serve_argv.index("--port") + 1] == "18777"
  check, evaluate = evaluation.split("\n")[1:]
  assert _argv(check) == ["curl", "-s", "http://203.0.113.5:31255/v1/models"]
  assert _argv(evaluate) == [
      "uv",
      "run",
      "multiverse",
      "eval",
      "--eval_name",
      "qwen3.6-35b-a3b-fp8",
      "--action_model",
      "vllm_qwen3_6_35b_a3b_fp8_a40",
      "--max_retries",
      "5",
      "--vllm_host",
      "203.0.113.5",
      "--vllm_port",
      "31255",
  ]


@pytest.mark.parametrize(
    ("vllm_host", "url_host"),
    [
        ("203.0.113.5", "203.0.113.5"),
        ("gpu-box", "gpu-box"),
        ("gpu-box.example.org", "gpu-box.example.org"),
        ("localhost", "localhost"),
        # An IPv6 address has brackets in the URL and none as an option value.
        ("2001:db8::5", "[2001:db8::5]"),
    ],
)
def test_vllm_host_is_the_host_of_the_check_and_of_the_evaluation(
    vllm_host, url_host
):
  output = render_commands(FULL_ALIAS, vllm_host=vllm_host)
  serve, evaluation = output.split("\n\n")
  assert serve == ANOTHER_MACHINE_SERVE_COMMENT + FULL_SERVE_ON_EVERY_INTERFACE
  heading, check, evaluate = evaluation.split("\n")
  assert heading == (
      "# On the evaluation machine: check that the server answers, then"
      " evaluate."
  )
  assert _argv(check) == ["curl", "-s", f"http://{url_host}:8777/v1/models"]
  assert _argv(evaluate) == [*_argv(EVALUATE), "--vllm_host", vllm_host]
  # The address is used as it is given: no SSH destination, no forward.
  assert "ssh" not in output
  assert "@" not in output


@pytest.mark.parametrize(
    ("arguments", "host", "port"),
    [
        ({}, "127.0.0.1", 8777),
        ({"port": 18777}, "127.0.0.1", 18777),
        ({"vllm_host": "203.0.113.5"}, "203.0.113.5", 8777),
        ({"vllm_host": "gpu.example", "port": 18777}, "gpu.example", 18777),
        (
            {"vllm_host": "203.0.113.5", "vllm_port": 31255},
            "203.0.113.5",
            31255,
        ),
        (
            {"vllm_host": "gpu.example", "port": 18777, "vllm_port": 8777},
            "gpu.example",
            8777,
        ),
        ({"vllm_host": "2001:db8::5"}, "2001:db8::5", 8777),
    ],
)
def test_evaluation_line_is_accepted_by_multiverse_eval(arguments, host, port):
  """The printed evaluation command parses with the options it uses, and
  dials the address that the printed check asks."""
  import click
  from multiverse_cli import commands as cli_commands

  check, evaluate = map(
      _argv, render_commands(FULL_ALIAS, **arguments).split("\n")[-2:]
  )
  assert evaluate[:4] == ["uv", "run", "multiverse", "eval"]
  context = cli_commands.eval.make_context(
      "eval", evaluate[4:], resilient_parsing=False
  )
  assert isinstance(context, click.Context)
  assert context.params["eval_name"] == "qwen3.6-35b-a3b-fp8"
  assert context.params["action_model"] == FULL_ALIAS
  # No profile and no dataset are named: local, and the four task settings.
  assert context.params["vllm_profile"] is None
  assert context.params["input_path"] is None
  assert (
      cli_commands._validate_vllm_cli_selection(
          [context.params["action_model"]], context.params["vllm_profile"]
      )
      == "local"
  )
  # The address of the run is the one that the check line asks.
  assert context.params["vllm_host"] == host
  assert context.params["vllm_port"] == port
  api_base = local_vllm_api_base(
      context.params["vllm_host"], context.params["vllm_port"]
  )
  assert check == ["curl", "-s", f"{api_base}/models"]
  validate_vllm_base(api_base, "local")


@pytest.mark.parametrize(
    "profile_id", ["qwen3.6-35b-a3b", "qwen3.6-35b-a3b-fp8-a40"]
)
def test_serve_command_and_secured_container_use_the_same_model_flags(
    tmp_path, profile_id
):
  """A deployment field is the same flag for a self-hosted and a secured
  server; only the container's own arguments differ."""
  from multiverse.vllm_deployment import container_runtime

  profile = load_profile_registry().profiles[profile_id]
  (tmp_path / "snapshot").mkdir()
  (tmp_path / "cache").mkdir()
  spec = container_runtime.ContainerDeploymentSpec(
      controller_id="32782b2f-17ef-4f39-8b46-365b0301f053",
      profile_id=profile_id,
      profile_hash="3" * 64,
      image_ref="sha256:" + "2" * 64,
      image_id="sha256:" + "2" * 64,
      expected_platform="linux/amd64",
      snapshot_path=tmp_path / "snapshot",
      runtime_cache_path=tmp_path / "cache",
      runtime_cache_container_path="/var/cache/multiverse-vllm",
      gpu_ids=tuple(str(i) for i in range(profile.tensor_parallel_size)),
      host_port=8777,
      served_model_name=profile.served_model_name,
      inference_token_sha256="4" * 64,
      inference_max_body_bytes=4 * 1024 * 1024,
      shm_size="16g",
      tmpfs_size="1g",
      pids_limit=4096,
      log_max_size="10m",
      **{
          field: getattr(profile, field)
          for field in (
              "tensor_parallel_size",
              "max_model_len",
              "gpu_memory_utilization",
              "max_num_seqs",
              "max_num_batched_tokens",
              "dtype",
              "quantization",
              "disable_custom_all_reduce",
              "enable_prefix_caching",
              "stream_interval",
              "language_model_only",
              "enable_auto_tool_choice",
              "tool_call_parser",
              "reasoning_parser",
              "pytorch_cuda_alloc_conf",
          )
      },
  )
  secured = list(container_runtime._server_args(spec))
  printed = [
      argument for group in serve_command_groups(profile) for argument in group
  ]

  def model_flags(arguments, own):
    """Flag groups, without the arguments only one of the two sides has."""
    groups, index = [], 0
    while index < len(arguments):
      width = (
          2
          if index + 1 < len(arguments)
          and arguments[index].startswith("--")
          and not arguments[index + 1].startswith("--")
          else 1
      )
      group = tuple(arguments[index : index + width])
      if group[0] not in own:
        groups.append(group)
      index += width
    return groups

  secured_flags = model_flags(
      secured[1:],
      {"--host", "--port", "--middleware", "--disable-fastapi-docs"},
  )
  printed_flags = model_flags(printed[3:], {"--host", "--port", "--revision"})
  assert sorted(printed_flags) == sorted(secured_flags)
  # The printed command names the repository and binds loopback; it has none
  # of the container's own arguments.
  assert printed[:3] == ["vllm", "serve", profile.repository]
  assert printed[printed.index("--host") + 1] == "127.0.0.1"
  assert printed[printed.index("--revision") + 1] == profile.revision
  for container_only in (
      "/models/model",
      "0.0.0.0",
      "--middleware",
      "--disable-fastapi-docs",
  ):
    assert container_only in secured
    assert container_only not in printed
  assert serve_environment(profile) == {
      "PYTORCH_CUDA_ALLOC_CONF": profile.pytorch_cuda_alloc_conf
  }


def _profile(**fields):
  return ModelProfile.model_validate({
      "repository": "Example/Model-8B",
      "max_model_len": 32768,
      "served_model_name": "example-8b",
      **fields,
  })


def test_serve_command_of_the_two_required_fields():
  profile = _profile()
  assert serve_command_groups(profile) == (
      ("vllm", "serve", "Example/Model-8B"),
      ("--host", "127.0.0.1"),
      ("--port", "8777"),
      ("--served-model-name", "example-8b"),
      ("--max-model-len", "32768"),
  )
  assert serve_environment(profile) == {}
  assert render_serve_command(profile) == (
      "vllm serve Example/Model-8B \\\n"
      "  --host 127.0.0.1 \\\n"
      "  --port 8777 \\\n"
      "  --served-model-name example-8b \\\n"
      "  --max-model-len 32768"
  )


@pytest.mark.parametrize(
    ("fields", "added"),
    [
        ({"revision": "main"}, ("--revision", "main")),
        ({"tensor_parallel_size": 2}, ("--tensor-parallel-size", "2")),
        (
            {"gpu_memory_utilization": 0.85},
            ("--gpu-memory-utilization", "0.85"),
        ),
        ({"max_num_seqs": 8}, ("--max-num-seqs", "8")),
        (
            {"max_num_batched_tokens": 4096},
            ("--max-num-batched-tokens", "4096"),
        ),
        ({"dtype": "bfloat16"}, ("--dtype", "bfloat16")),
        ({"quantization": "awq"}, ("--quantization", "awq")),
        (
            {"disable_custom_all_reduce": True},
            ("--disable-custom-all-reduce",),
        ),
        ({"enable_prefix_caching": True}, ("--enable-prefix-caching",)),
        ({"stream_interval": 5}, ("--stream-interval", "5")),
        ({"language_model_only": True}, ("--language-model-only",)),
        (
            {"reasoning_parser": "deepseek_r1"},
            ("--reasoning-parser", "deepseek_r1"),
        ),
    ],
)
def test_each_optional_field_adds_exactly_its_flag(fields, added):
  base = serve_command_groups(_profile())
  groups = serve_command_groups(_profile(**fields))
  assert [group for group in groups if group not in base] == [added]
  assert [group for group in base if group not in groups] == []


def test_a_tool_call_parser_also_enables_auto_tool_choice():
  groups = serve_command_groups(_profile(tool_call_parser="llama3_json"))
  assert groups[-2:] == (
      ("--enable-auto-tool-choice",),
      ("--tool-call-parser", "llama3_json"),
  )
  assert ("--enable-auto-tool-choice",) not in serve_command_groups(_profile())


def test_false_switches_and_the_allocator_setting_add_no_flag():
  base = serve_command_groups(_profile())
  assert (
      serve_command_groups(
          _profile(
              disable_custom_all_reduce=False,
              enable_prefix_caching=False,
              language_model_only=False,
              pytorch_cuda_alloc_conf="max_split_size_mb:128",
          )
      )
      == base
  )
  assert render_serve_command(
      _profile(pytorch_cuda_alloc_conf="max_split_size_mb:128")
  ).startswith("PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:128 vllm serve ")


def test_variant_alias_and_served_name_select_the_same_server(
    tmp_path, monkeypatch
):
  directory = tmp_path / "configs"
  directory.mkdir()
  document = json.loads((REPOSITORY_ROOT / EXAMPLE_CONFIG).read_text())
  document["variants"] = {
      "example_self_hosted_low": {"generation": {"thinking_level": "low"}}
  }
  (directory / "my-model.json").write_text(json.dumps(document))
  monkeypatch.setattr(model_config, "MODEL_CONFIG_DIR", directory)

  primary = render_commands(SHORT_ALIAS)
  variant = render_commands("example_self_hosted_low")
  by_name = render_commands("vllm/example-self-hosted-model")
  uppercase_prefix = render_commands("VLLM/example-self-hosted-model")

  # One server; the evaluation line names the alias that was asked for, and
  # a vllm/<name> reference names the file's own alias.
  assert by_name == uppercase_prefix == primary
  assert variant.split("\n\n")[0] == primary.split("\n\n")[0]
  assert variant.endswith(
      "--action_model example_self_hosted_low --max_retries 5"
  )
  assert primary.endswith(
      "--action_model example_self_hosted_model --max_retries 5"
  )
  assert resolve_self_hosted_model("example_self_hosted_low")[1] == (
      resolve_self_hosted_model(SHORT_ALIAS)[1]
  )


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (
            "gpt_5_6_sol",
            [
                "'gpt_5_6_sol' is not a vLLM model",
                (
                    "multiverse/model_registry/configs/gpt-5.6-sol.json has"
                    " provider 'openai'"
                ),
            ],
        ),
        ("openai/gpt-5.6-sol", ["'openai/gpt-5.6-sol' is not a vLLM model"]),
        (
            "vllm_qwen3_1_7b_e2e",
            [
                "'vllm_qwen3_1_7b_e2e' has no deployment section",
                (
                    "Add one to"
                    " multiverse/model_registry/configs/vllm-qwen3-1.7b-e2e.json"
                ),
                '"repository": "<owner>/<model>"',
                '"max_model_len": <context length in tokens>',
                "These two fields are required",
                '"tool_call_parser"',
                '"reasoning_parser"',
            ],
        ),
        (
            "vllm/qwen3-1.7b-e2e",
            ["'vllm_qwen3_1_7b_e2e' has no deployment section"],
        ),
        (
            "no_such_alias",
            [
                "'no_such_alias' is not the alias of a model file",
                '"repository" and "max_model_len" are the required fields',
            ],
        ),
        (
            "vllm/not-registered",
            [
                "no model file has provider \"vllm\" and name 'not-registered'",
                '"repository" and "max_model_len" are the required fields',
            ],
        ),
    ],
)
def test_models_without_a_server_command_are_refused_with_what_to_add(
    model, expected
):
  with pytest.raises(SelfHostedCommandError) as error:
    render_commands(model)
  message = str(error.value)
  for fragment in expected:
    assert fragment in message
  # Every refusal points to the example file, which exists.
  assert EXAMPLE_CONFIG in message
  assert (REPOSITORY_ROOT / EXAMPLE_CONFIG).is_file()


@pytest.mark.parametrize(
    "model", ["no_such_alias", "vllm/not-registered", "gpt_5_6_sol"]
)
def test_a_refused_model_gets_the_list_of_the_models_that_can_be_served(model):
  with pytest.raises(SelfHostedCommandError) as error:
    render_commands(model)
  lines = str(error.value).splitlines()

  start = lines.index("The model files with a server command are:")
  listed = [line.split() for line in lines[start + 1 :]]
  aliases = [alias for alias, _ in listed]
  # Each line is an alias that the command accepts and the file it is in.
  assert aliases == sorted(aliases)
  assert "vllm_qwen3_6_35b_a3b" in aliases
  for alias, path in listed:
    assert (REPOSITORY_ROOT / path).is_file()
    assert render_commands(alias)
  # A vLLM model whose file has no deployment section cannot be served.
  assert "vllm_qwen3_1_7b_e2e" not in aliases


def test_no_model_file_with_a_server_command_is_said_so(monkeypatch):
  monkeypatch.setattr(self_hosted, "_registrations", lambda: ([], {}))

  with pytest.raises(SelfHostedCommandError) as error:
    render_commands("no_such_alias")

  assert str(error.value).endswith("No model file has a server command yet.")


@pytest.mark.parametrize(
    "value",
    [
        "",
        " ",
        # A URL, or a host with a port or a path: the port has its own option.
        "http://x",
        "http://203.0.113.5:8777/v1",
        "host:1",
        "203.0.113.5:8777",
        "[::1]:8777",
        "gpu.example/v1",
        # An SSH destination is not a host.
        "user@host",
        "root@203.0.113.5:15909",
        # Nothing that a shell or a command could read as something else.
        "-oProxyCommand=id",
        "host name",
        "host;id",
        "$(id)",
        "host`id`",
        "host&id",
        "host'",
    ],
)
def test_vllm_host_refuses_what_is_more_than_a_host(value):
  with pytest.raises(
      SelfHostedCommandError,
      match=(
          "the vLLM host must be a host name or an IP address, without a"
          " scheme, a port or a path"
      ),
  ):
    render_commands(FULL_ALIAS, vllm_host=value)
  # The host is checked before the model, so nothing of a model is printed
  # for a host that is refused.
  with pytest.raises(SelfHostedCommandError, match="the vLLM host must be"):
    render_commands("no_such_alias", vllm_host=value)


@pytest.mark.parametrize(
    ("vllm_port", "message"),
    [
        (0, "the vLLM port must be between 1 and 65535"),
        (-1, "the vLLM port must be between 1 and 65535"),
        (65536, "the vLLM port must be between 1 and 65535"),
        ("http", "the vLLM port must be a number"),
    ],
)
@pytest.mark.parametrize("vllm_host", [None, "gpu.example"])
def test_vllm_port_must_be_a_port_number(vllm_host, vllm_port, message):
  with pytest.raises(SelfHostedCommandError, match=message):
    render_commands(FULL_ALIAS, vllm_host=vllm_host, vllm_port=vllm_port)


@pytest.mark.parametrize("port", [0, -1, 65536, True, "8777", 8777.0])
@pytest.mark.parametrize(
    "address",
    [{}, {"vllm_host": "gpu.example"}, {"vllm_host": "g", "vllm_port": 31255}],
    ids=["one-machine", "another-host", "mapped-port"],
)
def test_port_must_be_a_port_number(port, address):
  with pytest.raises(SelfHostedCommandError, match="--port must be"):
    render_commands(FULL_ALIAS, port=port, **address)


def test_serve_command_binds_every_interface_only_when_asked():
  profile = _profile()
  loopback = serve_command_groups(profile, port=18777)
  every_interface = serve_command_groups(profile, port=18777, bind="0.0.0.0")
  assert ("--host", "127.0.0.1") in loopback
  assert [group for group in every_interface if group not in loopback] == [
      ("--host", "0.0.0.0")
  ]
  assert [group for group in loopback if group not in every_interface] == [
      ("--host", "127.0.0.1")
  ]
  assert render_serve_command(profile, port=18777, bind="0.0.0.0") == (
      "vllm serve Example/Model-8B \\\n"
      "  --host 0.0.0.0 \\\n"
      "  --port 18777 \\\n"
      "  --served-model-name example-8b \\\n"
      "  --max-model-len 32768"
  )
  assert render_serve_command(profile, port=18777) == (
      "vllm serve Example/Model-8B \\\n"
      "  --host 127.0.0.1 \\\n"
      "  --port 18777 \\\n"
      "  --served-model-name example-8b \\\n"
      "  --max-model-len 32768"
  )


def test_eval_name_is_one_safe_path_component():
  from multiverse.benchmark.run_plan import _validate_eval_name

  for alias in ("vllm_qwen3_6_35b_a3b", FULL_ALIAS):
    _, profile = resolve_self_hosted_model(alias)
    name = eval_name_for(profile)
    assert name == profile.served_model_name
    _validate_eval_name(name)
    # The name of a task setting that is saved under it.
    _validate_eval_name(f"{name}/MTIF")
    assert "/" not in name
  assert eval_name_for(_profile(served_model_name="a.b_c-1")) == "a.b_c-1"


def test_nothing_is_started_or_contacted(monkeypatch):
  """The command only builds text."""
  import socket
  import subprocess

  def refuse(*_args, **_kwargs):
    raise AssertionError("vllm_commands must not start or contact anything")

  monkeypatch.setattr(subprocess, "Popen", refuse)
  monkeypatch.setattr(subprocess, "run", refuse)
  monkeypatch.setattr(socket, "socket", refuse)
  monkeypatch.setattr(socket, "create_connection", refuse)
  assert "vllm serve" in render_commands(FULL_ALIAS)
  # A host name is printed as it is given; it is not looked up.
  assert "vllm serve" in render_commands(
      FULL_ALIAS, vllm_host="gpu-box.example.org", vllm_port=31255
  )


def test_vllm_port_alone_is_refused_with_the_reason():
  """On one machine the evaluation reaches the server on the server's own
  port, so a second port has no meaning without another host."""
  with pytest.raises(SelfHostedCommandError, match="it needs --vllm_host"):
    render_commands(SHORT_ALIAS, vllm_port=9000)


@pytest.mark.parametrize("host", ("[127.0.0.1]", "[gpu.example]", "[::1"))
def test_a_bracketed_host_that_is_not_ipv6_is_refused(host):
  with pytest.raises(
      SelfHostedCommandError, match="host name or an IP address"
  ):
    render_commands(SHORT_ALIAS, vllm_host=host)
