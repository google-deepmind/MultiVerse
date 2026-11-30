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

"""vLLM server options of a model: one field-to-flag mapping, one value check.

The secured container runtime and the printed `vllm serve` command of a
self-hosted model read the same mapping, so a deployment field means the same
flag in both. This module uses the standard library only.
"""

from __future__ import annotations

from collections.abc import Collection
import re
from typing import Any

# A text value becomes one command-line word, or the value of one environment
# variable. The check has one purpose: the value can never be read as another
# flag (it starts with a letter or digit) and holds no whitespace, quote or
# shell metacharacter. It is not a list of allowed values; the vLLM server
# decides which parser, dtype or quantization it supports.
_OPTION_VALUE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:=,-]{0,127}\Z")
# A git reference of the model repository: a commit, a tag, or a branch such
# as `main` or `refs/pr/1`.
_REVISION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,127}\Z")

# Deployment fields whose values are free text checked by
# `validate_option_value`.
OPTION_VALUE_FIELDS = (
    "dtype",
    "quantization",
    "tool_call_parser",
    "reasoning_parser",
    "pytorch_cuda_alloc_conf",
)

# The environment variable that carries `pytorch_cuda_alloc_conf`; it is not a
# vLLM flag.
PYTORCH_CUDA_ALLOC_CONF_ENV = "PYTORCH_CUDA_ALLOC_CONF"

# (deployment field, vLLM flag, whether the flag takes the field's value).
# The order is the order of the arguments on the command line. A flag that
# takes no value is a switch, added when its field is true.
_SERVER_OPTIONS: tuple[tuple[str, str, bool], ...] = (
    ("tensor_parallel_size", "--tensor-parallel-size", True),
    ("dtype", "--dtype", True),
    ("max_model_len", "--max-model-len", True),
    ("gpu_memory_utilization", "--gpu-memory-utilization", True),
    ("max_num_seqs", "--max-num-seqs", True),
    ("max_num_batched_tokens", "--max-num-batched-tokens", True),
    ("quantization", "--quantization", True),
    ("disable_custom_all_reduce", "--disable-custom-all-reduce", False),
    ("enable_prefix_caching", "--enable-prefix-caching", False),
    ("stream_interval", "--stream-interval", True),
    ("language_model_only", "--language-model-only", False),
    ("enable_auto_tool_choice", "--enable-auto-tool-choice", False),
    ("tool_call_parser", "--tool-call-parser", True),
    ("reasoning_parser", "--reasoning-parser", True),
)
SERVER_OPTION_FIELDS = tuple(field for field, _, _ in _SERVER_OPTIONS)


def validate_option_value(value: Any, field_name: str) -> str:
  """Require a text value that is one inert command-line word."""
  if not isinstance(value, str) or not _OPTION_VALUE_RE.fullmatch(value):
    raise ValueError(
        f"{field_name} must start with a letter or digit and contain only"
        " letters, digits, '_', '.', ':', '=', ',' and '-' (at most 128"
        " characters)"
    )
  return value


def validate_revision(value: Any) -> str:
  """Require a git reference made of safe characters: commit, tag or branch."""
  if (
      not isinstance(value, str)
      or not _REVISION_RE.fullmatch(value)
      or ".." in value
  ):
    raise ValueError(
        "revision must be a commit, tag or branch name: it starts with a"
        " letter or digit and contains only letters, digits, '.', '_', '/'"
        " and '-', with no '..' (at most 128 characters)"
    )
  return value


def server_option_groups(
    settings: Any, fields: Collection[str] | None = None
) -> tuple[tuple[str, ...], ...]:
  """Return the vLLM flags of the settings that are present, one per group.

  `settings` is any object with the deployment fields as attributes. A group
  is a flag with its value, or a switch alone. A field that is None adds
  nothing, so the server's own default applies. A boolean field adds its
  switch when it is true and nothing when it is false. `fields` limits the
  result to some of the fields; the order stays the fixed one.
  """
  groups: list[tuple[str, ...]] = []
  for field, flag, takes_value in _SERVER_OPTIONS:
    if fields is not None and field not in fields:
      continue
    value = getattr(settings, field)
    if value is None:
      continue
    if takes_value:
      groups.append((flag, str(value)))
    elif value:
      groups.append((flag,))
  return tuple(groups)


def server_option_args(
    settings: Any, fields: Collection[str] | None = None
) -> tuple[str, ...]:
  """Return `server_option_groups` as one flat argument list."""
  return tuple(
      argument
      for group in server_option_groups(settings, fields)
      for argument in group
  )
