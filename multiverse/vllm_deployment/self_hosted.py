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

from pathlib import Path
import re
import shlex

from multiverse_cli.runtime import PROGRAM

from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_HOST
from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_PORT
from multiverse.credentials.views import local_vllm_api_base
from multiverse.vllm_deployment.config import ModelProfile
from multiverse.vllm_deployment.config import parse_deployment
from multiverse.vllm_deployment.server_options import PYTORCH_CUDA_ALLOC_CONF_ENV
from multiverse.vllm_deployment.server_options import SERVER_OPTION_FIELDS
from multiverse.vllm_deployment.server_options import server_option_groups

EXAMPLE_CONFIG = (
    "multiverse/model_registry/configs/examples/vllm-self-hosted.json"
)
LOOPBACK_HOST = DEFAULT_LOCAL_VLLM_HOST
# The address that `vllm serve` binds when the evaluation runs on another
# machine: every interface, so that the other machine can reach the port.
ALL_INTERFACES = "0.0.0.0"

# The retries of the full evaluation that the docs and this command show.
FULL_EVALUATION_MAX_RETRIES = 5
_EVAL_NAME_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")


class SelfHostedCommandError(ValueError):
  """The commands of a model cannot be printed; the message says why."""


def _validate_port(port: int) -> int:
  if (
      isinstance(port, bool)
      or not isinstance(port, int)
      or not 1 <= port <= 65535
  ):
    raise SelfHostedCommandError("--port must be a port number from 1 to 65535")
  return port


def serve_command_groups(
    profile: ModelProfile,
    *,
    port: int = DEFAULT_LOCAL_VLLM_PORT,
    bind: str = LOOPBACK_HOST,
) -> tuple[tuple[str, ...], ...]:
  """Return the `vllm serve` command of a model, one flag per group.

  The model options come from the mapping that the secured container runtime
  uses, so a deployment field is the same flag in both. The command has none
  of the container's own arguments: it names the repository, binds `bind`
  (loopback unless the evaluation runs on another machine), and has no
  inference guard.
  """
  port = _validate_port(port)
  groups: list[tuple[str, ...]] = [("vllm", "serve", profile.repository)]
  if profile.revision is not None:
    groups.append(("--revision", profile.revision))
  groups.extend((
      ("--host", bind),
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
    profile: ModelProfile,
    *,
    port: int = DEFAULT_LOCAL_VLLM_PORT,
    bind: str = LOOPBACK_HOST,
) -> str:
  """Return the `vllm serve` command as shell text, one flag per line."""
  lines = [
      shlex.join(group)
      for group in serve_command_groups(profile, port=port, bind=bind)
  ]
  assignments = [
      f"{name}={shlex.quote(value)}"
      for name, value in serve_environment(profile).items()
  ]
  lines[0] = " ".join((*assignments, lines[0]))
  return " \\\n  ".join(lines)


def _registrations():
  """Return the models of the model files and the file of each alias."""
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
  return registrations, sources


def _models_with_a_server_command() -> str:
  """Return a sentence that lists the models this command can be given."""
  registrations, sources = _registrations()
  served = sorted(
      (registration.alias, _relative(sources[registration.alias]))
      for registration in registrations
      if registration.provider == "vllm" and registration.deployment is not None
  )
  if not served:
    return "No model file has a server command yet."
  width = max(len(alias) for alias, _ in served)
  return "The model files with a server command are:\n" + "\n".join(
      f"  {alias:<{width}}  {path}" for alias, path in served
  )


def _find_registration(model: str):
  """Return (registration, source path) of a model, or (None, None)."""
  registrations, sources = _registrations()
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
          f" {EXAMPLE_CONFIG}\n{_models_with_a_server_command()}"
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
        f" {EXAMPLE_CONFIG}\n{_models_with_a_server_command()}"
    )
  if registration.provider != "vllm":
    raise SelfHostedCommandError(
        f"{registration.alias!r} is not a vLLM model: {_relative(source)} has"
        f" provider {registration.provider!r}. Only a model file with provider"
        ' "vllm" and a deployment section has a server command; see'
        f" {EXAMPLE_CONFIG}\n{_models_with_a_server_command()}"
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
    model: str,
    *,
    port: int | None = None,
    vllm_host: str | None = None,
    vllm_port: int | None = None,
) -> str:
  """Return the labelled commands that serve `model` and evaluate it.

  The first block starts the server on the GPU machine, on `port`. The second
  checks the server and starts the evaluation. `vllm_host` and `vllm_port`
  are the address and the port under which the evaluation machine reaches the
  server. Without `vllm_host` the two machines are one, and the port is the
  server's. With it, the server listens on every interface, and `vllm_port`
  is given on its own where the two numbers differ, as on a rented machine
  that maps the server's port to another one.
  """
  port = _validate_port(DEFAULT_LOCAL_VLLM_PORT if port is None else port)
  remote = vllm_host is not None
  try:
    api_base = local_vllm_api_base(
        vllm_host, port if vllm_port is None else vllm_port
    )
  except ValueError as error:
    raise SelfHostedCommandError(str(error)) from error
  if vllm_port is not None and not remote:
    raise SelfHostedCommandError(
        "--vllm_port is the port under which another machine reaches the"
        " server, so it needs --vllm_host; on one machine the evaluation"
        " uses the server's own port, --port"
    )
  dial_port = int(api_base.rsplit(":", 1)[1].split("/", 1)[0])
  alias, profile = resolve_self_hosted_model(model)

  if remote:
    blocks = [
        "# On the GPU machine: start the vLLM server and leave it running. It"
        " listens on\n# every interface, so add `--api-key KEY` and set"
        " LOCAL_VLLM_API_KEY=KEY in .env\n# on the evaluation machine.\n"
        + render_serve_command(profile, port=port, bind=ALL_INTERFACES)
    ]
    evaluation = "On the evaluation machine"
  else:
    blocks = [
        "# On the GPU machine (this machine): start the vLLM server and leave"
        " it running.\n"
        + render_serve_command(profile, port=port)
    ]
    evaluation = "On the evaluation machine (this machine, another terminal)"
  command = [
      *PROGRAM,
      "eval",
      "--eval_name",
      eval_name_for(profile),
      "--action_model",
      alias,
      # The command of a full evaluation, as the README has it: a task
      # setting that ends with cases that are not scored is run again.
      "--max_retries",
      str(FULL_EVALUATION_MAX_RETRIES),
  ]
  if remote:
    command += ["--vllm_host", vllm_host.strip()]
  if dial_port != DEFAULT_LOCAL_VLLM_PORT:
    command += ["--vllm_port", str(dial_port)]
  blocks.append(
      "\n".join((
          f"# {evaluation}: check that the server answers, then evaluate.",
          shlex.join(("curl", "-s", f"{api_base}/models")),
          shlex.join(command),
      ))
  )
  return "\n\n".join(blocks)
