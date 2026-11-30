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

"""Tests for multiverse.vllm_deployment.server_options."""

from __future__ import annotations

import ast
from pathlib import Path
import shlex
import sys
from types import SimpleNamespace

import pytest

from multiverse.vllm_deployment import server_options
from multiverse.vllm_deployment.config import ModelProfile
from multiverse.vllm_deployment.server_options import OPTION_VALUE_FIELDS
from multiverse.vllm_deployment.server_options import server_option_args
from multiverse.vllm_deployment.server_options import SERVER_OPTION_FIELDS
from multiverse.vllm_deployment.server_options import validate_option_value
from multiverse.vllm_deployment.server_options import validate_revision


def _settings(**values):
  return SimpleNamespace(**{**dict.fromkeys(SERVER_OPTION_FIELDS), **values})


def _complete():
  return _settings(
      tensor_parallel_size=2,
      dtype="auto",
      max_model_len=262144,
      gpu_memory_utilization=0.9,
      max_num_seqs=16,
      max_num_batched_tokens=65536,
      quantization="fp8",
      disable_custom_all_reduce=True,
      enable_prefix_caching=True,
      stream_interval=20,
      language_model_only=True,
      enable_auto_tool_choice=True,
      tool_call_parser="qwen3_xml",
      reasoning_parser="qwen3",
  )


def test_every_present_field_is_one_flag_in_the_fixed_order():
  assert server_option_args(_complete()) == (
      "--tensor-parallel-size",
      "2",
      "--dtype",
      "auto",
      "--max-model-len",
      "262144",
      "--gpu-memory-utilization",
      "0.9",
      "--max-num-seqs",
      "16",
      "--max-num-batched-tokens",
      "65536",
      "--quantization",
      "fp8",
      "--disable-custom-all-reduce",
      "--enable-prefix-caching",
      "--stream-interval",
      "20",
      "--language-model-only",
      "--enable-auto-tool-choice",
      "--tool-call-parser",
      "qwen3_xml",
      "--reasoning-parser",
      "qwen3",
  )


def test_absent_fields_pass_no_flag():
  assert server_option_args(_settings()) == ()
  assert server_option_args(_settings(max_model_len=32768)) == (
      "--max-model-len",
      "32768",
  )


@pytest.mark.parametrize("field", SERVER_OPTION_FIELDS)
def test_removing_one_field_removes_exactly_its_flag(field):
  complete = _complete()
  flags = {name: flag for name, flag, _ in server_options._SERVER_OPTIONS}
  without = _settings(**{**vars(complete), field: None})

  expected = list(server_option_args(complete))
  index = expected.index(flags[field])
  takes_value = dict(
      (name, takes) for name, _, takes in server_options._SERVER_OPTIONS
  )[field]
  del expected[index : index + (2 if takes_value else 1)]

  assert list(server_option_args(without)) == expected
  assert flags[field] not in server_option_args(without)


@pytest.mark.parametrize(
    "field",
    [
        "disable_custom_all_reduce",
        "enable_prefix_caching",
        "language_model_only",
        "enable_auto_tool_choice",
    ],
)
def test_a_switch_is_added_only_when_its_field_is_true(field):
  flag = "--" + field.replace("_", "-")
  assert server_option_args(_settings(**{field: True})) == (flag,)
  assert server_option_args(_settings(**{field: False})) == ()
  assert server_option_args(_settings(**{field: None})) == ()


def test_fields_limits_the_result_and_keeps_the_fixed_order():
  complete = _complete()
  assert server_option_args(complete, ("max_model_len",)) == (
      "--max-model-len",
      "262144",
  )
  rest = [field for field in SERVER_OPTION_FIELDS if field != "max_model_len"]
  assert (
      server_option_args(complete, rest)
      == server_option_args(complete)[:4] + server_option_args(complete)[6:]
  )
  assert server_option_args(
      complete, list(reversed(rest))
  ) == server_option_args(complete, rest)
  assert server_option_args(complete, ()) == ()


def test_mapping_covers_the_profile_fields_that_are_vllm_flags():
  """A new deployment field must be given a flag, or be listed here."""
  not_flags = {
      # The positional model argument, its own flag and name of the command.
      "repository",
      "revision",
      "served_model_name",
      # An environment variable of the server process, not a flag.
      "pytorch_cuda_alloc_conf",
  }
  assert set(SERVER_OPTION_FIELDS) == set(ModelProfile.model_fields) - not_flags
  assert len(set(SERVER_OPTION_FIELDS)) == len(SERVER_OPTION_FIELDS)
  assert set(OPTION_VALUE_FIELDS) <= set(ModelProfile.model_fields)
  for field, flag, _ in server_options._SERVER_OPTIONS:
    assert flag == "--" + field.replace("_", "-")


@pytest.mark.parametrize(
    "value",
    [
        "auto",
        "fp8",
        "qwen3_xml",
        "llama3_json",
        "Mistral.v11",
        "deepseek-r1",
        "expandable_segments:True",
        "expandable_segments:True,max_split_size_mb:128",
        "a=b",
        "7",
        "a" * 128,
    ],
)
def test_safe_text_values_are_accepted_and_need_no_quoting(value):
  assert validate_option_value(value, "field") == value
  assert shlex.quote(value) == value
  assert shlex.split(f"--flag {value}") == ["--flag", value]


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-x",
        "--trust-remote-code",
        "_private",
        ".hidden",
        "two words",
        "tab\tseparated",
        "line\nbreak",
        "semi;colon",
        "pipe|sh",
        "amp&",
        "$(id)",
        "`id`",
        "quote'",
        'quote"',
        "back\\slash",
        "glob*",
        "redirect>file",
        "paren(",
        "brace{a,b}",
        "tilde~",
        "hash#",
        "bang!",
        "slash/path",
        "unicode-é",
        "a" * 129,
        None,
        7,
        True,
    ],
)
def test_unsafe_text_values_are_rejected(value):
  with pytest.raises(ValueError, match="tool_call_parser must start with"):
    validate_option_value(value, "tool_call_parser")


@pytest.mark.parametrize(
    "value",
    [
        "a" * 40,
        "995ad96",
        "main",
        "v1.0.0",
        "release/2026-01",
        "refs/pr/12",
        "feature_branch-2",
    ],
)
def test_revision_accepts_commits_tags_and_branches(value):
  assert validate_revision(value) == value
  assert shlex.quote(value) == value


@pytest.mark.parametrize(
    "value",
    [
        "",
        "-main",
        "--upload-pack=id",
        "/absolute",
        "a..b",
        "main; id",
        "main branch",
        "tag$(id)",
        "a" * 129,
        None,
    ],
)
def test_revision_rejects_unsafe_references(value):
  with pytest.raises(ValueError, match="revision must be a commit, tag or"):
    validate_revision(value)


def test_module_uses_the_standard_library_only():
  """The container runtime imports this module and stays dependency-free."""
  source = Path(server_options.__file__).read_text(encoding="utf-8")
  imported = set()
  for node in ast.walk(ast.parse(source)):
    if isinstance(node, ast.Import):
      imported.update(alias.name.split(".")[0] for alias in node.names)
    elif isinstance(node, ast.ImportFrom):
      imported.add((node.module or "").split(".")[0])
  assert imported <= set(sys.stdlib_module_names), imported
