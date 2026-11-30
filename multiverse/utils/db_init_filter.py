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

"""Shared classification of dataset db_init shell commands.

Dataset notebooks ship install commands (``pip install uv``, ``uv pip install
-r /content/APIs/requirements.txt``) that must never run against the locked
runtime environment: the image already bakes every dependency, so the only
safe responses are to skip the known bootstrap/reinstall commands and to
refuse anything else that would mutate the environment.
"""

import shlex
from typing import List
from typing import Optional

_BUNDLED_REQUIREMENTS_PATH = "/content/APIs/requirements.txt"

_INSTALL_COMMAND_PREFIXES = (
    ("pip", "install"),
    ("pip3", "install"),
    ("uv", "pip", "install"),
    ("uv", "add"),
    ("python", "-m", "pip", "install"),
    ("python3", "-m", "pip", "install"),
)


def _tokenize(command: str) -> Optional[List[str]]:
  try:
    tokens = shlex.split(command)
  except ValueError:
    return None
  return tokens or None


def is_bundled_api_requirements_install(command: str) -> bool:
  """Whether a command only reinstalls the API requirements in this image."""
  tokens = _tokenize(command)
  if tokens is None or tokens[:3] != ["uv", "pip", "install"]:
    return False

  requirement_targets = []
  positional = []
  index = 3
  while index < len(tokens):
    token = tokens[index]
    if token in {"-r", "--requirement"}:
      index += 1
      if index >= len(tokens):
        return False
      requirement_targets.append(tokens[index])
    elif token.startswith("--requirement="):
      requirement_targets.append(token.partition("=")[2])
    elif token.startswith("-r") and token != "-r":
      requirement_targets.append(token[2:])
    elif not token.startswith("-"):
      positional.append(token)
    index += 1
  return requirement_targets == [_BUNDLED_REQUIREMENTS_PATH] and not positional


def is_uv_bootstrap_install(command: str) -> bool:
  """Whether a command only installs the ``uv`` tool itself."""
  tokens = _tokenize(command)
  if tokens is None:
    return False
  if tokens[:2] in (["pip", "install"], ["pip3", "install"]):
    rest = tokens[2:]
  elif tokens[:4] in (
      ["python", "-m", "pip", "install"],
      ["python3", "-m", "pip", "install"],
  ):
    rest = tokens[4:]
  else:
    return False
  positional = [token for token in rest if not token.startswith("-")]
  return positional == ["uv"]


def classify_db_init_shell_command(command: str) -> str:
  """Classify one ``!``-prefixed db_init command against the locked env.

  Returns ``skip_bundled`` (the dataset's reinstall of the already-baked API
  requirements), ``skip_uv_bootstrap`` (``pip install uv``),
  ``forbidden_install`` (any other package-install attempt — the caller must
  fail loudly rather than mutate the locked environment), or ``run``.
  """
  if is_bundled_api_requirements_install(command):
    return "skip_bundled"
  if is_uv_bootstrap_install(command):
    return "skip_uv_bootstrap"
  tokens = _tokenize(command)
  if tokens is not None and any(
      tuple(tokens[: len(prefix)]) == prefix
      for prefix in _INSTALL_COMMAND_PREFIXES
  ):
    return "forbidden_install"
  return "run"
