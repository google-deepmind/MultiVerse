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

"""The commands that serve a vLLM model yourself and evaluate it.

Everything here builds text from a model file's `deployment` section. Nothing
is started: the server and the evaluation stay separate commands that the
user runs.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
import shlex

from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
from multiverse.credentials.views import LOCAL_VLLM_API_BASE_ENV
from multiverse.vllm_deployment.config import ModelProfile
from multiverse.vllm_deployment.config import parse_deployment
from multiverse.vllm_deployment.server_options import PYTORCH_CUDA_ALLOC_CONF_ENV
from multiverse.vllm_deployment.server_options import SERVER_OPTION_FIELDS
from multiverse.vllm_deployment.server_options import server_option_groups

EXAMPLE_CONFIG = (
    "multiverse/model_registry/configs/examples/vllm-self-hosted.json"
)
LOOPBACK_HOST = "127.0.0.1"

# The parts of USER@HOST[:PORT]. Neither can start with "-", so ssh can never
# read one as an option, and neither holds whitespace or a shell character.
_SSH_USER_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._-]{0,63}\Z")
_SSH_HOST_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
_EVAL_NAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SelfHostedCommandError(ValueError):
  """The commands of a model cannot be printed; the message says why."""


@dataclass(frozen=True)
class GpuHost:
  """The SSH destination of a GPU machine that is not this machine."""

  user: str | None
  host: str
  port: int | None

  @property
  def destination(self) -> str:
    return self.host if self.user is None else f"{self.user}@{self.host}"


def parse_gpu_host(value: str) -> GpuHost:
  """Parse `USER@HOST[:PORT]`, the SSH destination of the GPU machine."""
  problem = SelfHostedCommandError(
      "--gpu_host must be USER@HOST or USER@HOST:PORT (the user may be left"
      f" out), not {value!r}"
  )
  if not isinstance(value, str):
    raise problem
  user, separator, rest = value.rpartition("@")
  if separator and not _SSH_USER_RE.fullmatch(user):
    raise problem
  host, separator, port_text = rest.partition(":")
  port = None
  if separator:
    if not port_text.isascii() or not port_text.isdigit():
      raise problem
    port = int(port_text)
    if not 1 <= port <= 65535:
      raise problem
  if not _SSH_HOST_RE.fullmatch(host):
    raise problem
  return GpuHost(user=user or None, host=host, port=port)


def _validate_port(port: int) -> int:
  if (
      isinstance(port, bool)
      or not isinstance(port, int)
      or not 1 <= port <= 65535
  ):
    raise SelfHostedCommandError("--port must be a port number from 1 to 65535")
  return port


def serve_command_groups(
    profile: ModelProfile, *, port: int = DEFAULT_LOCAL_VLLM_PORT
) -> tuple[tuple[str, ...], ...]:
  """Return the `vllm serve` command of a model, one flag per group.

  The model options come from the mapping that the secured container runtime
  uses, so a deployment field is the same flag in both. The command has none
  of the container's own arguments: it names the repository, binds loopback,
  and has no inference guard.
  """
  port = _validate_port(port)
  groups: list[tuple[str, ...]] = [("vllm", "serve", profile.repository)]
  if profile.revision is not None:
    groups.append(("--revision", profile.revision))
  groups.extend((
      ("--host", LOOPBACK_HOST),
      ("--port", str(port)),
      ("--served-model-name", profile.served_model_name),
  ))
  # The required context length first, then every optional field that is
  # present, in the fixed order of the mapping.
  groups.extend(server_option_groups(profile, ("max_model_len",)))
  groups.extend(
      server_option_groups(
          profile,
          tuple(
              field
              for field in SERVER_OPTION_FIELDS
              if field != "max_model_len"
          ),
      )
  )
  return tuple(groups)


def serve_environment(profile: ModelProfile) -> dict[str, str]:
  """Return the environment variables that the server process needs."""
  if profile.pytorch_cuda_alloc_conf is None:
    return {}
  return {PYTORCH_CUDA_ALLOC_CONF_ENV: profile.pytorch_cuda_alloc_conf}


def render_serve_command(
    profile: ModelProfile, *, port: int = DEFAULT_LOCAL_VLLM_PORT
) -> str:
  """Return the `vllm serve` command as shell text, one flag per line."""
  lines = [
      shlex.join(group) for group in serve_command_groups(profile, port=port)
  ]
  assignments = [
      f"{name}={shlex.quote(value)}"
      for name, value in serve_environment(profile).items()
  ]
  lines[0] = " ".join((*assignments, lines[0]))
  return " \\\n  ".join(lines)


def render_forward_command(gpu_host: GpuHost, *, port: int) -> str:
  """Return the SSH command that forwards the server's port to this machine."""
  argv = ["ssh", "-NT", "-L", f"{port}:{LOOPBACK_HOST}:{port}"]
  if gpu_host.port is not None:
    argv.extend(("-p", str(gpu_host.port)))
  argv.append(gpu_host.destination)
  return shlex.join(argv)


def _find_registration(model: str):
  """Return (registration, source path) of a model, or (None, None)."""
  from multiverse.model_registry.model_config import _load_model_registrations
  from multiverse.model_registry.model_config import MODEL_CONFIG_DIR

  sources: dict[str, Path] = {}
  try:
    registrations = [
        registration
        for _, registration in _load_model_registrations(
            MODEL_CONFIG_DIR, sources=sources
        )
    ]
  except ValueError as error:
    raise SelfHostedCommandError(
        f"the model files could not be read: {error}"
    ) from error
  provider, separator, served_name = model.partition("/")
  for registration in registrations:
    # The loader lists a file's own alias before its variants, so a
    # vllm/<name> reference selects the primary declaration.
    if registration.alias == model or (
        separator
        and provider.lower() == "vllm"
        and registration.provider == "vllm"
        and registration.name == served_name
    ):
      return registration, sources[registration.alias]
  return None, None


def _relative(path: Path) -> str:
  from multiverse.model_registry.model_config import MODEL_CONFIG_DIR

  root = MODEL_CONFIG_DIR.parents[2]
  try:
    return str(path.relative_to(root))
  except ValueError:
    return str(path)


def resolve_self_hosted_model(model: str) -> tuple[str, ModelProfile]:
  """Return the alias and the server settings of a model that can be served.

  `model` is the alias of a vLLM model file, or `vllm/<name>`. A model that
  is not a vLLM model, or whose file has no `deployment` section, is refused
  with the fields to add.
  """
  registration, source = _find_registration(model)
  if registration is None:
    provider, separator, served_name = model.partition("/")
    if separator and provider.lower() != "vllm":
      raise SelfHostedCommandError(
          f"{model!r} is not a vLLM model. Only a model file with provider"
          ' "vllm" and a deployment section has a server command; see'
          f" {EXAMPLE_CONFIG}"
      )
    described = (
        f'no model file has provider "vllm" and name {served_name!r}'
        if separator
        else f"{model!r} is not the alias of a model file"
    )
    raise SelfHostedCommandError(
        f"{described}. To serve a model with vLLM yourself, add a model file"
        ' with provider "vllm" and a deployment section; "repository" and'
        ' "max_model_len" are the required fields of that section. Copy'
        f" {EXAMPLE_CONFIG}"
    )
  if registration.provider != "vllm":
    raise SelfHostedCommandError(
        f"{registration.alias!r} is not a vLLM model: {_relative(source)} has"
        f" provider {registration.provider!r}. Only a model file with provider"
        ' "vllm" and a deployment section has a server command; see'
        f" {EXAMPLE_CONFIG}"
    )
  if registration.deployment is None:
    raise SelfHostedCommandError(
        f"{registration.alias!r} has no deployment section, so how its server"
        f" is started is not known. Add one to {_relative(source)}:\n"
        '  "deployment": {\n'
        '    "repository": "<owner>/<model>",\n'
        '    "max_model_len": <context length in tokens>\n'
        "  }\n"
        'These two fields are required. Add "tool_call_parser" for tool'
        ' calls and "reasoning_parser" for a model that reasons; see'
        f" {EXAMPLE_CONFIG}"
    )
  _, profile = parse_deployment(registration.deployment, registration.name)
  return registration.alias, profile


def eval_name_for(profile: ModelProfile) -> str:
  """Return a results name taken from the model's served name."""
  return _EVAL_NAME_UNSAFE_RE.sub("-", profile.served_model_name).strip(".-")


def render_commands(
    model: str, *, gpu_host: str | None = None, port: int | None = None
) -> str:
  """Return the labelled commands that serve `model` and evaluate it.

  The first block starts the server on the GPU machine. With `gpu_host`, the
  second block forwards the server's port to the evaluation machine. The last
  block checks the endpoint and starts the evaluation; it sets
  LOCAL_VLLM_API_BASE only when `port` is not the default one.
  """
  port = _validate_port(DEFAULT_LOCAL_VLLM_PORT if port is None else port)
  remote = None if gpu_host is None else parse_gpu_host(gpu_host)
  alias, profile = resolve_self_hosted_model(model)
  api_base = f"http://{LOOPBACK_HOST}:{port}/v1"

  if remote is None:
    where = "On the GPU machine (this machine)"
    evaluation = "On the evaluation machine (this machine, another terminal)"
  else:
    where = f"On the GPU machine ({remote.destination})"
    evaluation = "On the evaluation machine"
  blocks = [
      f"# {where}: start the vLLM server and leave it running.\n"
      + render_serve_command(profile, port=port)
  ]
  if remote is not None:
    blocks.append(
        f"# {evaluation}: forward port {port} to the GPU machine and leave it"
        " running.\n"
        + render_forward_command(remote, port=port)
    )
  lines = [
      f"# {evaluation}: check that the server answers, then evaluate.",
      shlex.join(("curl", "-s", f"{api_base}/models")),
  ]
  if port != DEFAULT_LOCAL_VLLM_PORT:
    lines.append(f"export {LOCAL_VLLM_API_BASE_ENV}={shlex.quote(api_base)}")
  lines.append(
      shlex.join((
          "multiverse",
          "eval",
          "--eval_name",
          eval_name_for(profile),
          "--action_models",
          alias,
      ))
  )
  blocks.append("\n".join(lines))
  return "\n\n".join(blocks)
