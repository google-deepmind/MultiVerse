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

"""Commands of the multiverse command-line interface."""

import importlib.util
import ipaddress
import json
import os
from pathlib import Path
import re
import shlex
import signal
import subprocess
import sys
import tempfile

import click
from dotenv import dotenv_values
from multiverse_cli import env_setup as _env_setup
from multiverse_cli import notify as _notify
from multiverse_cli import viewer_process as _viewer_process
from multiverse_cli import visualizer as _visualizer
from multiverse_cli.display import console_log_path as _console_log_path
from multiverse_cli.display import evaluation_display as _evaluation_display
from multiverse_cli.display import submission_display as _submission_display
from multiverse_cli.eval_settings import eval_environment
from multiverse_cli.eval_settings import write_eval_settings
from multiverse_cli.release import DEFAULT_API_VERSION
from multiverse_cli.release import DEFAULT_USER_SIMULATOR_MODEL
from multiverse_cli.release import DEFAULT_VERIFIER_MODEL
from multiverse_cli.release import DEFAULT_VERIFIER_VOTES
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_verifier_votes
from multiverse_cli.route_policy import is_vertex_provider
from multiverse_cli.route_policy import VERTEX_RUNTIME_SETTING_NAMES as _VERTEX_CONFIG_NAMES
from multiverse_cli.route_policy import VERTEX_SELECTOR_NAMES as _VERTEX_SELECTOR_NAMES
from multiverse_cli.runtime import APPROVED_TOOL_VERSION
from multiverse_cli.runtime import BARE_HARNESS
from multiverse_cli.runtime import build_docker_image as _build_docker_image
from multiverse_cli.runtime import check_uv_installed
from multiverse_cli.runtime import DEFAULT_DATA_VERSION as _DEFAULT_DATA_VERSION
from multiverse_cli.runtime import END_USER_HARNESS_NAMES
from multiverse_cli.runtime import generated_eval_name as _generated_eval_name
from multiverse_cli.runtime import HUB_REFERENCE_PREFIX as _HUB_REFERENCE_PREFIX
from multiverse_cli.runtime import INPUT_HELP as _INPUT_HELP
from multiverse_cli.runtime import inspect_docker_image_id as _inspect_docker_image_id
from multiverse_cli.runtime import MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE as _MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE
from multiverse_cli.runtime import normalize_data_version as _normalize_data_version
from multiverse_cli.runtime import normalize_input_reference as _normalize_input_reference
from multiverse_cli.runtime import parse_task_settings as _parse_task_settings
from multiverse_cli.runtime import preflight_dataset_or_exit as _preflight_dataset_or_exit
from multiverse_cli.runtime import preflight_evaluation_model_or_exit as _preflight_evaluation_model_or_exit
from multiverse_cli.runtime import preflight_samples_or_exit as _preflight_samples_or_exit
from multiverse_cli.runtime import PROGRAM as _PROGRAM
from multiverse_cli.runtime import read_model_files as _read_model_files
from multiverse_cli.runtime import released_dataset_reference as _released_dataset_reference
from multiverse_cli.runtime import require_docker_image_id as _require_docker_image_id
from multiverse_cli.runtime import require_explicit_input as _require_explicit_input
from multiverse_cli.runtime import resolve_api_source_root
from multiverse_cli.runtime import resolve_content_tar
from multiverse_cli.runtime import resolve_docker_image_id as _resolve_docker_image_id
from multiverse_cli.runtime import sync_host_environment as _sync_host_environment
from multiverse_cli.runtime import TASK_SETTINGS as _TASK_SETTINGS
from multiverse_cli.runtime import validate_input_reference as _validate_input_reference


class _SpaceSeparatedLists(click.Command):
  """A command whose list options take values separated by spaces."""

  def __init__(self, *args, list_options=(), **kwargs):
    super().__init__(*args, **kwargs)
    self.list_options = tuple(list_options)

  def parse_args(self, ctx, args):
    return super().parse_args(
        ctx, _visualizer.spread_list_options(args, self.list_options)
    )


def _task_settings_option(ctx, param, value):
  if not value:
    return None
  try:
    return _parse_task_settings(value)
  except ValueError as error:
    raise click.BadParameter(str(error)) from error


def _data_version_option(ctx, param, value):
  if value is None:
    return None
  try:
    return _normalize_data_version(value)
  except ValueError as error:
    raise click.BadParameter(str(error)) from error


def _verifier_votes_option(ctx, param, value):
  try:
    return validate_verifier_votes(value)
  except ValueError as error:
    raise click.BadParameter(str(error)) from error


def _evaluation_runs(eval_name, input_path, settings, data_version, samples):
  """The runs of one `multiverse eval` call: (setting, dataset, run name).

  `--input` names one dataset, which is one run under `--eval_name`. Without
  it, each selected task setting of the released dataset is a run of its own
  with its own results folder inside the folder of the evaluation,
  `<eval_name>/<SETTING>`. The name always has the setting, so a later call
  for some of the settings continues the same runs.
  """
  if input_path:
    if settings is not None or data_version is not None:
      raise click.UsageError(
          "--input names the dataset itself; it is not combined with"
          " --settings or --data_version"
      )
    return [(None, input_path, eval_name)]
  if "/" in eval_name or "\\" in eval_name:
    # The runner accepts at most the two components <eval_name>/<SETTING>.
    raise click.UsageError(
        "--eval_name names one folder and has no path separator; each task"
        " setting is saved inside it as <eval_name>/<SETTING>"
    )
  settings = settings or _TASK_SETTINGS
  if samples and len(settings) != 1:
    raise click.UsageError(
        "--samples names tasks of one task setting; select that setting with"
        " --settings"
    )
  version = data_version or _DEFAULT_DATA_VERSION
  return [
      (
          setting,
          _released_dataset_reference(setting, version),
          f"{eval_name}/{setting}",
      )
      for setting in settings
  ]


def _input_dataset_name(input_path) -> str | None:
  """The short name of an --input dataset, or None without --input."""
  if not input_path:
    return None
  from multiverse.benchmark.tasks import dataset_name

  return dataset_name(_normalize_input_reference(input_path))


# Name under which the run receives what the check request found; the same
# as multiverse.model_registry.model_config.RESOLVED_DEFAULT_SETTINGS_ENV, which this
# dependency-free module cannot import.
_RESOLVED_DEFAULT_SETTINGS_ENV = "MULTIVERSE_RESOLVED_DEFAULT_SETTINGS"

# Prefixes of a `provider/model` reference that goes to the provider's own
# client. Only such a reference can be without a configuration file.
_PROVIDER_REFERENCE_PREFIXES = (
    "openai/",
    "anthropic/",
    "google/",
    "gemini/",
    "openrouter/",
)


def _uses_gemini(model_names) -> bool:
  """Returns whether one of the models of a run is a Gemini model.

  A Gemini model is named by an alias that starts with `gemini`, as the
  default user simulator and verifier are, or by a `google/` or `gemini/`
  reference.
  """
  return any(
      str(name).lower().startswith(("gemini", "google/"))
      for name in model_names
  )


def _check_default_settings_or_exit(model_names, opencode_models=()):
  """Stop before the image build when a provider rejects the default settings.

  A `provider/model` reference without a configuration file runs with the
  default settings. One check request for each such model shows whether its
  provider accepts them; a rejection would otherwise fail every task in the
  same way. The check decides which references have no configuration, so
  nothing is started for a run that names aliases only.

  `opencode_models` holds the agent model of a run under OpenCode. OpenCode
  needs the limits of a model, which have no default, so an agent model
  without a configuration stops the command here as well.

  Returns what the check found that the run has to use (for example that a
  provider takes no temperature), as JSON text, or None when there is nothing.
  """
  references = [
      name
      for name in dict.fromkeys(model_names)
      if name.lower().startswith(_PROVIDER_REFERENCE_PREFIXES)
  ]
  if not references:
    return None
  opencode_references = [name for name in references if name in opencode_models]
  with tempfile.TemporaryDirectory() as directory:
    resolved_path = Path(directory) / "resolved.json"
    command = [
        sys.executable,
        "-m",
        "multiverse.providers.default_settings_check",
        "--resolved_out",
        str(resolved_path),
        *references,
    ]
    if opencode_references:
      command += ["--opencode_models", *opencode_references]
    completed = subprocess.run(command, check=False)
    if completed.returncode != 0:
      sys.exit(1)
    try:
      resolved = json.loads(resolved_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
      return None
  if not isinstance(resolved, dict) or not resolved:
    return None
  return json.dumps(resolved, sort_keys=True, separators=(",", ":"))


def _api_version_option(function):
  def parse_version(ctx, param, value):
    try:
      return normalize_api_version(value)
    except ValueError as error:
      raise click.BadParameter(str(error)) from error

  return click.option(
      "--api_version",
      default=DEFAULT_API_VERSION,
      envvar="MULTIVERSE_API_VERSION",
      callback=parse_version,
      show_default=True,
      help="API release matching the dataset: v1.0.0 or v1.1.0.",
  )(function)


_VLLM_HOST_NAME_RE = re.compile(
    r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
)


def _vllm_host(ctx, param, value):
  """Refuse a URL or a host with a port where a host alone is asked for."""
  if value is None:
    return None
  host = value.strip()
  if _VLLM_HOST_NAME_RE.fullmatch(host):
    return host
  # An IPv6 address has colons, which a host name cannot have, and may be in
  # brackets; nothing else may.
  bracketed = host.startswith("[") and host.endswith("]")
  try:
    address = ipaddress.ip_address(host[1:-1] if bracketed else host)
  except ValueError:
    address = None
  if address is None or address.version != 6:
    raise click.BadParameter(
        "a host name or an IP address, without a scheme, a port or a path;"
        " the port goes in --vllm_port"
    )
  return host


_UNSUPPORTED_VLLM_PREFIXES = frozenset({"local_vllm", "hosted_vllm"})
_DEFAULT_VLLM_PROFILE = "local"
_FALSE_ENV_VALUES = frozenset({"", "0", "false", "no", "off"})
_LAUNCHER_WATCHDOG_FD_ENV = "MULTIVERSE_LAUNCHER_WATCHDOG_FD"
_RUNTIME_BUILD_ATTESTATION_FD_ENV = "MULTIVERSE_RUNTIME_BUILD_ATTESTATION_FD"
_MAX_RUNTIME_BUILD_ATTESTATION_BYTES = 4096
# Name under which the runner receives the pipe for its progress events; the
# same as multiverse.benchmark.progress_events.PROGRESS_FD_ENV.
_PROGRESS_FD_ENV = "MULTIVERSE_PROGRESS_FD"
_OUTPUT_HELP = (
    "Output folder: results/, logs/, and the materialized tasks (samples/)."
    " Default: output/ in the repository. Give the same folder to eval, view,"
    " and submit."
)


def _output_folder(output) -> str | None:
  """Return the absolute path of an --output folder, or None without one."""
  return str(Path(output).expanduser().resolve()) if output else None


def _option_value(arguments, option: str) -> str | None:
  """Return the last value before `--`, as the submission parser does."""
  value = None
  for at, argument in enumerate(arguments):
    if argument == "--":
      break
    if argument == option and at + 1 < len(arguments):
      value = arguments[at + 1]
    elif argument.startswith(option + "="):
      value = argument[len(option) + 1 :]
  return value


class _LauncherTerminationSignal(BaseException):
  """A non-SIGINT launcher signal that must be forwarded to the runner."""

  def __init__(self, signum: int):
    super().__init__(signum)
    self.signum = signum


def _run_evaluation_process(
    command, *, env, runtime_build_attestation=None, progress_fd=None
) -> tuple[int, int | None]:
  """Run the benchmark child without letting the launcher kill its cleanup.

  The runner owns a separate process group. The launcher forwards the first
  SIGINT, SIGTERM, or SIGHUP to that group exactly once, then ignores repeated
  signals while cleanup finishes. A watchdog pipe is inherited by the runner;
  parent death closes its write end and makes the runner interrupt itself, so
  detaching signal ownership cannot create a live orphan.

  `progress_fd` is the write end of the pipe of a progress display. The runner
  inherits it and reports its progress events there; the caller keeps and
  closes its own copy.
  """
  attestation_payload = None
  if runtime_build_attestation is not None:
    attestation_payload = json.dumps(
        runtime_build_attestation,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    if not attestation_payload or (
        len(attestation_payload) > _MAX_RUNTIME_BUILD_ATTESTATION_BYTES
    ):
      raise RuntimeError("runtime build attestation is too large")
  watchdog_read_fd = -1
  watchdog_write_fd = -1
  attestation_read_fd = -1
  attestation_write_fd = -1
  prior_handlers = {}
  requested_signal = None
  wake_wait = False

  def request_termination(signum, _frame):
    nonlocal requested_signal
    if requested_signal is not None:
      return
    requested_signal = signum
    # During Popen setup, only latch the request. Returning lets Popen finish
    # and gives us a concrete process group to forward to and wait for. Once
    # setup is complete, raising is safe because the whole forward/wait state
    # machine below catches this private wake-up exception.
    if wake_wait:
      raise _LauncherTerminationSignal(signum)

  process = None
  try:
    # Install non-interactive termination handlers before starting the child.
    # If a signal lands anywhere in setup, the finally block still closes both
    # watchdog descriptors; a successfully-started child will therefore see
    # EOF and enter its own cooperative cleanup path.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
      prior_handlers[signum] = signal.getsignal(signum)
      signal.signal(signum, request_termination)

    watchdog_read_fd, watchdog_write_fd = os.pipe()
    if attestation_payload is not None:
      attestation_read_fd, attestation_write_fd = os.pipe()
      written = 0
      while written < len(attestation_payload):
        count = os.write(attestation_write_fd, attestation_payload[written:])
        if count <= 0:
          raise OSError("runtime build attestation pipe write made no progress")
        written += count
      os.close(attestation_write_fd)
      attestation_write_fd = -1

    child_env = dict(os.environ if env is None else env)
    child_env[_LAUNCHER_WATCHDOG_FD_ENV] = str(watchdog_read_fd)
    inherited_descriptors = [watchdog_read_fd]
    if attestation_read_fd >= 0:
      child_env[_RUNTIME_BUILD_ATTESTATION_FD_ENV] = str(attestation_read_fd)
      inherited_descriptors.append(attestation_read_fd)
    if progress_fd is not None:
      child_env[_PROGRESS_FD_ENV] = str(progress_fd)
      inherited_descriptors.append(progress_fd)
    process = subprocess.Popen(
        command,
        env=child_env,
        start_new_session=True,
        pass_fds=tuple(inherited_descriptors),
    )
    os.close(watchdog_read_fd)
    watchdog_read_fd = -1
    if attestation_read_fd >= 0:
      os.close(attestation_read_fd)
      attestation_read_fd = -1

    forwarded = False
    while True:
      try:
        wake_wait = True
        if requested_signal is not None and not forwarded:
          forwarded = True
          if process.poll() is None:
            try:
              os.killpg(process.pid, requested_signal)
            except ProcessLookupError:
              pass
        return_code = process.wait()
        # The child has completed cleanup. Keep latching a first late signal,
        # but stop raising the private wake-up exception while descriptors and
        # prior handlers are restored below. The return happens only after
        # finally so such a signal still determines the public exit status.
        wake_wait = False
        break
      except _LauncherTerminationSignal:
        # The handler already latched the first signal. Re-enter the protected
        # state machine to forward it once, then wait through all repeats.
        continue
  finally:
    for descriptor in (
        watchdog_read_fd,
        watchdog_write_fd,
        attestation_read_fd,
        attestation_write_fd,
    ):
      if descriptor >= 0:
        try:
          os.close(descriptor)
        except OSError:
          pass
    for signum, prior_handler in prior_handlers.items():
      signal.signal(signum, prior_handler)
  return return_code, requested_signal


def _reject_vertex_cli_raw_reference(model_name):
  parts = [part.strip().lower() for part in str(model_name).split("/")]
  first = parts[0] if parts else ""
  # A bare string is a model name or models.json alias. Only slash-delimited
  # provider/resource components are route selectors; configured aliases are
  # resolved and checked immediately below.
  is_vertex = len(parts) > 1 and (
      first == "projects" or is_vertex_provider(first)
  )
  if len(parts) == 1:
    is_vertex = is_vertex_provider(first)
  if first == "litellm" and len(parts) > 1:
    inner = parts[1]
    is_vertex = is_vertex or inner == "projects" or is_vertex_provider(inner)
    if inner in {"google", "gemini"} and len(parts) > 2:
      is_vertex = is_vertex or parts[2] == "projects"
  elif first in {"google", "gemini"} and len(parts) > 1:
    is_vertex = is_vertex or parts[1] == "projects"
  if is_vertex:
    raise click.UsageError(
        f"{model_name!r}: Vertex AI routing is unsupported; use a public"
        " Gemini model reference with GEMINI_API_KEY"
    )


def _reject_vertex_cli_model_reference(model_name):
  """Reject raw or models.json-resolved Vertex routes before image builds."""
  _reject_vertex_cli_raw_reference(model_name)

  models_path = os.path.join(os.getcwd(), "models.json")
  try:
    with open(models_path, encoding="utf-8") as stream:
      configured_models = json.load(stream)
  except FileNotFoundError:
    return
  except (OSError, ValueError) as error:
    raise click.UsageError(f"cannot validate {models_path}: {error}") from error
  configured = configured_models.get(str(model_name))
  if not isinstance(configured, dict):
    return
  for configured_ref in (
      configured.get("provider"),
      configured.get("name"),
      configured.get("litellm_model_name"),
  ):
    if configured_ref:
      _reject_vertex_cli_raw_reference(str(configured_ref))
  provider = configured.get("provider")
  name = configured.get("name")
  if provider and is_vertex_provider(provider):
    raise click.UsageError(
        f"{model_name!r} selects unsupported Vertex AI routing through"
        f" provider {provider!r}"
    )
  if provider and name:
    _reject_vertex_cli_raw_reference(f"{provider}/{name}")
  for field_name in ("api_key_env", "api_base_env"):
    setting_name = configured.get(field_name)
    normalized_setting_name = (
        setting_name.strip() if isinstance(setting_name, str) else setting_name
    )
    if (
        isinstance(normalized_setting_name, str)
        and normalized_setting_name in _VERTEX_CONFIG_NAMES
    ):
      raise click.UsageError(
          f"{model_name!r} configures"
          f" {field_name}={normalized_setting_name!r}: Vertex AI routing is"
          " unsupported"
      )


def _env_assignment(path, setting_name):
  try:
    return dotenv_values(path).get(setting_name)
  except OSError as error:
    raise click.UsageError(f"cannot read {path}: {error}") from error


def _reject_vertex_cli_environment():
  """Reject unsupported Vertex routing explicitly selected in the checkout."""
  env_file = _env_setup.env_file_path()
  for setting_name in _VERTEX_SELECTOR_NAMES:
    value = _env_assignment(env_file, setting_name)
    if str(value or "").strip().lower() not in _FALSE_ENV_VALUES:
      raise click.UsageError(
          f"{setting_name} requests unsupported Vertex AI routing; Gemini"
          " uses AI Studio with GEMINI_API_KEY"
      )


def _slack_webhook_url():
  """Returns the Slack webhook of the user, or None when there is none.

  The checkout configures notifications with `SLACK_WEBHOOK_URL` in .env.
  """
  env_file = _env_setup.env_file_path()
  value = _env_assignment(env_file, _notify.WEBHOOK_URL_ENV)
  url = str(value or "").strip()
  if not url:
    return None
  problem = _notify.webhook_url_problem(url)
  if problem is not None:
    # Said now, and not at the end of a run that took hours.
    raise click.UsageError(
        f"{_notify.WEBHOOK_URL_ENV} is not a Slack webhook URL: {problem}"
    )
  return url


def _load_model_documents(checkout: Path):
  """Load the dependency-free model document reader from ``checkout``.

  The reader lives in the core package; loading it by path keeps the CLI free
  of ``multiverse`` package imports.
  """
  path = checkout / "multiverse/model_registry/model_documents.py"
  if not path.is_file():
    raise click.UsageError(
        "run multiverse from a MultiVerse source checkout (missing"
        f" {path.relative_to(checkout)})"
    )
  spec = importlib.util.spec_from_file_location(
      "_multiverse_model_documents", path
  )
  module = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(module)
  return module


def _validate_vllm_cli_selection(model_names, profile):
  """Validate model syntax using only dependency-free document decoding.

  Returns the vLLM profile of the run: the given one, `local` when a vLLM
  model is selected and no profile is given, or None when no vLLM model is
  selected.
  """
  _reject_vertex_cli_environment()
  checkout = Path(__file__).resolve().parents[2]
  documents = _load_model_documents(checkout)
  aliases = set()
  for path in documents.model_document_paths(
      checkout / "multiverse/model_registry/configs"
  ):
    try:
      record = documents.read_model_document(path)
      if record.get("provider") == "vllm":
        aliases.add(record["alias"])
        aliases.update(record.get("variants", {}))
    except (OSError, ValueError, TypeError, KeyError) as error:
      raise click.UsageError(f"{path}: {error}") from error
  generic_refs = []
  for model_name in model_names:
    _reject_vertex_cli_model_reference(model_name)
    parts = str(model_name).split("/")
    provider = parts[0].lower()
    if provider in _UNSUPPORTED_VLLM_PREFIXES or (
        provider == "litellm"
        and len(parts) > 1
        and parts[1].lower() in _UNSUPPORTED_VLLM_PREFIXES
    ):
      raise click.UsageError(
          f"{model_name!r} uses an unsupported vLLM prefix; use"
          " 'vllm/<model> --vllm_profile local|hosted'"
      )
    if provider == "litellm" and len(parts) > 1 and parts[1].lower() == "vllm":
      raise click.UsageError(
          "vLLM cannot be selected through LiteLLM notation; use"
          " 'vllm/<model> --vllm_profile local|hosted'"
      )
    if provider == "vllm":
      served_name = "/".join(parts[1:])
      if len(parts) < 2 or not any(
          character != "/" and not character.isspace()
          for character in served_name
      ):
        raise click.UsageError("vLLM model references must be 'vllm/<model>'")
      generic_refs.append(model_name)
    elif model_name in aliases:
      generic_refs.append(model_name)
  if generic_refs and profile is None:
    # The same default as multiverse.model_registry.model_config.DEFAULT_VLLM_PROFILE:
    # the user's own endpoint. The attested deployment is asked for by name.
    return _DEFAULT_VLLM_PROFILE
  if profile is not None and not generic_refs:
    raise click.UsageError(
        "--vllm_profile requires at least one vllm/<model> reference"
    )
  return profile


class _Commands(click.Group):
  """The `multiverse` commands.

  A model file that cannot be used stops every command, because the model
  files are all read together. The command then ends with the message of the
  file, which names it and what is wrong with it, and with no traceback.
  """

  def invoke(self, ctx):
    try:
      return super().invoke(ctx)
    except ValueError as error:
      # The error of multiverse.model_registry.model_config, by its name: the
      # commands import the model registry only when they need it.
      if type(error).__name__ != "ModelFileError":
        raise
      raise click.ClickException(f"a model file cannot be used.\n{error}")


@click.group(cls=_Commands)
@click.pass_context
def cli(ctx):
  """MultiVerse CLI for running evaluations."""
  if ctx.invoked_subcommand == "eval":
    # .env.eval is read from the checkout, like .env, from any folder.
    ctx.with_resource(
        eval_environment(Path(_env_setup.checkout_dir()) / ".env.eval")
    )


@cli.command(cls=_SpaceSeparatedLists, list_options=("--settings",))
@click.option(
    "--eval_name",
    default=None,
    help=(
        "Name for the evaluation, which holds the results of one model. A"
        " task setting of the released dataset is saved as"
        " <eval_name>/<SETTING>. If omitted, the evaluation is named"
        " YYMMDD-{model}-{harness}, with the short name of the dataset after"
        " the date for --input, and the command says the name."
    ),
)
@click.option("--output", default=None, help=_OUTPUT_HELP)
@click.option(
    "--agent_model",
    required=True,
    help=(
        "The agent model to evaluate: a model alias such as 'gpt_5_6_sol',"
        " or a provider/model reference such as 'openai/gpt-5.6-sol'."
    ),
)
@click.option(
    "--vllm_profile",
    type=click.Choice(["local", "hosted"], case_sensitive=False),
    default=None,
    help=(
        "Routing/trust profile for every vLLM model in this run (agent, user"
        " simulator, or verifier). Default: local, your own vLLM server at"
        " --vllm_host and --vllm_port. hosted is the attested deployment and"
        " is used only when given."
    ),
)
@click.option(
    "--vllm_host",
    default="127.0.0.1",
    show_default=True,
    callback=_vllm_host,
    help=(
        "Host name or IP address of your own vLLM server, on this machine or"
        " on another one. The server is called over plain HTTP."
    ),
)
@click.option(
    "--vllm_port",
    type=click.IntRange(1, 65535),
    default=8777,
    show_default=True,
    help="Port under which this machine reaches your own vLLM server.",
)
@click.option(
    "--user_simulator_model",
    default=DEFAULT_USER_SIMULATOR_MODEL,
    show_default=True,
    help="The model that plays the user in multi-turn tasks.",
)
@click.option(
    "--verifier_model",
    default=DEFAULT_VERIFIER_MODEL,
    show_default=True,
    help=(
        "The model for the evaluation verifiers (database, instruction, and"
        " final response)."
    ),
)
@click.option(
    "--verifier_votes",
    envvar="MULTIVERSE_VERIFIER_VOTES",
    type=int,
    default=DEFAULT_VERIFIER_VOTES,
    show_default=True,
    callback=_verifier_votes_option,
    help="Votes per applicable verifier per task. Choose 1 or 3.",
)
@click.option(
    "--force",
    is_flag=True,
    help=(
        "Force re-run of inference AND scoring for every sample."
        " DESTRUCTIVE: deletes all existing result files for the targeted"
        " samples up front. If interrupted, rerun the same --force command;"
        " a plain rerun may reuse targeted old results that survived the"
        " interrupted wipe."
    ),
)
@click.option(
    "--force_score",
    is_flag=True,
    help=(
        "Copy each sample's newest result to a new timestamped result, run"
        " the current final assertion against its recorded final database"
        " state, and rerun the verifiers. Does not rerun inference or modify"
        " the original result."
    ),
)
@click.option(
    "--limit",
    type=int,
    default=None,
    help="Limit the number of samples to evaluate (default: no limit).",
)
@click.option(
    "--samples",
    type=str,
    default=None,
    help=(
        "Comma-separated task IDs to evaluate: the task_id values of the"
        " dataset, or the names the results give the tasks"
        " (00051_<task_id>). They belong to one task setting, selected with"
        " --settings, or to the dataset of --input. Default: every task."
    ),
)
@click.option(
    "--harness",
    type=click.Choice([BARE_HARNESS, *END_USER_HARNESS_NAMES]),
    default=BARE_HARNESS,
    show_default=True,
    help=(
        "The harness that runs the agent model: the bare harness, a plain"
        " loop of model calls and tool calls, or an end-user harness, whose"
        " lifecycle is managed automatically."
    ),
)
@click.option(
    "--developer_instruction_placement",
    "developer_instruction_placement",
    envvar="MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT",
    type=click.Choice(["system", "user"], case_sensitive=False),
    default=None,
    help=(
        "Where a task's developer instructions go, under every harness:"
        " 'system' (default) puts them in the system prompt, which under an"
        " end-user harness is the harness's own system prompt channel, and"
        " 'user' concatenates them onto the first user turn."
    ),
)
@click.option(
    "--settings",
    multiple=True,
    metavar="SETTING...",
    callback=_task_settings_option,
    help=(
        "Task settings of the released dataset to evaluate, separated by"
        f" spaces: {', '.join(_TASK_SETTINGS)} (default: all of them). Each"
        " setting is a run of its own, one after another."
    ),
)
@click.option(
    "--data_version",
    callback=_data_version_option,
    default=None,
    help=(
        "Data release of the released dataset to evaluate (default:"
        f" {_DEFAULT_DATA_VERSION}). It is selected independently of"
        " --api_version."
    ),
)
@click.option(
    "--input",
    "input_path",
    callback=_validate_input_reference,
    default=None,
    help=(
        "A dataset to evaluate in place of the released dataset, as one run"
        " named --eval_name. Not combined with --settings or --data_version."
        f" {_INPUT_HELP}"
    ),
)
@click.option(
    "--full_output",
    is_flag=True,
    help=(
        "Print the full output of the evaluation in place of the progress"
        " display. This is also what happens when the output is not a"
        " terminal."
    ),
)
@click.option(
    "--viewer_host",
    default=_viewer_process.DEFAULT_HOST,
    show_default=True,
    help=(
        "Address on which the result viewer of this evaluation listens. The"
        " default is reachable from this machine only; use 0.0.0.0 to open"
        " the results from other machines."
    ),
)
@click.option(
    "--viewer_port",
    type=click.IntRange(1, 65535),
    default=_viewer_process.DEFAULT_PORT,
    show_default=True,
    help=(
        "Port of the result viewer of this evaluation. If the port is taken,"
        " the next free one is used."
    ),
)
@click.option(
    "--max_retries",
    type=click.IntRange(min=0),
    default=0,
    help=(
        "Number of times a run is started again while it has cases that are"
        " not scored, for example cases skipped for an infrastructure"
        " failure (default: 0). A retry is the same command run again:"
        " scored cases are reused. It ends early when every case is scored."
    ),
)
@click.option(
    "--max_concurrency",
    type=click.IntRange(min=1),
    default=None,
    help=(
        "Number of tasks to run at once (default: 4). The tasks that run at"
        " once share the model server, so a self-hosted model with a small"
        " cache may need fewer."
    ),
)
@click.option(
    "--model_call_timeout_seconds",
    envvar="MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS",
    type=click.IntRange(1, 3600),
    default=None,
    help=(
        "Limit on one request to a model, in seconds (default: 240). A request"
        " that runs past it is retried and then ends the case as skipped, so a"
        " slow self-hosted model may need a longer limit. The limit is"
        " recorded in the run metadata and in every result file."
    ),
)
@click.option(
    "--no_sync",
    is_flag=True,
    help="Skip host dependency synchronization for this launch.",
)
@click.option(
    "--no_model_check",
    is_flag=True,
    help=(
        "Skip the check request for a provider/model reference without a"
        " configuration file. The request is sent once, before the image"
        " build, with the default settings that such a model runs with."
    ),
)
@click.option(
    "--hermes_self_improving",
    is_flag=True,
    help=(
        "Hermes only: enable `skill_manage` so the agent can save procedural"
        " memory between samples. Default OFF — the vanilla baseline is the"
        " fair comparator against OpenCode/OpenClaw/OpenHands."
    ),
)
@click.option(
    "--hermes_curator_cadence",
    type=str,
    default=None,
    help=(
        "Hermes only: when --hermes_self_improving is set, run the curator"
        " at this cadence. One of: off | per_eval | per_n_samples=N."
        " Defaults: off when --hermes_self_improving is absent; per_eval"
        " when present. Native idle-trigger stays disabled in both cases."
    ),
)
@click.option(
    "--hermes_persistent_skills",
    type=click.Path(file_okay=False, resolve_path=True),
    default=None,
    help=(
        "Hermes only: bind-mount this host directory as the per-worker"
        " skills root so saved skills survive across evals (enables pass@k"
        " style experiments). Default (when --hermes_self_improving is set):"
        " the eval's results dir (<results>/<eval_name>/hermes_skills)."
    ),
)
@_api_version_option
def eval(
    eval_name,
    agent_model,
    vllm_profile,
    vllm_host,
    vllm_port,
    user_simulator_model,
    verifier_model,
    verifier_votes,
    force,
    force_score,
    limit,
    samples,
    harness,
    developer_instruction_placement,
    settings,
    data_version,
    input_path,
    full_output,
    viewer_host,
    viewer_port,
    max_retries,
    max_concurrency,
    model_call_timeout_seconds,
    no_sync,
    no_model_check,
    hermes_self_improving,
    hermes_curator_cadence,
    hermes_persistent_skills,
    api_version=DEFAULT_API_VERSION,
    output=None,
):
  """Run a new evaluation.

  Without --input, the four task settings of the released dataset are
  evaluated one after another, each as a run of its own that is saved as
  <eval_name>/<SETTING>. --settings selects some of them, and --data_version
  the data release.
  """
  # In-process preflight and subprocesses use the same flag-over-file values.
  os.environ["MULTIVERSE_API_VERSION"] = api_version
  os.environ["MULTIVERSE_VERIFIER_VOTES"] = str(verifier_votes)
  if developer_instruction_placement:
    os.environ["MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT"] = (
        developer_instruction_placement
    )
  if model_call_timeout_seconds is not None:
    os.environ["MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"] = str(
        model_call_timeout_seconds
    )
  context = click.get_current_context()
  settings_dir = context.with_resource(
      tempfile.TemporaryDirectory(prefix="multiverse-eval-")
  )
  settings_file = write_eval_settings(Path(settings_dir))
  output = _output_folder(output)
  log_directory = os.path.join(output, "logs") if output else None
  if force and force_score:
    raise click.UsageError("--force and --force_score are mutually exclusive")
  if max_retries and force_score:
    raise click.UsageError(
        "--max_retries evaluates the cases that are not scored again, and"
        " --force_score evaluates no case; the two are not combined"
    )
  # From here on `harness` names an end-user harness, and is None for the bare
  # harness: the evaluation code and the result files name end-user harnesses
  # only.
  if harness == BARE_HARNESS:
    harness = None
  slack_webhook_url = _slack_webhook_url()
  vllm_profile = _validate_vllm_cli_selection(
      [agent_model, user_simulator_model, verifier_model], vllm_profile
  )
  if not eval_name:
    # An evaluation without a name gets one here, once for the call, so
    # that it is saved, shown and resumed like a named one.
    eval_name = _generated_eval_name(
        agent_model,
        harness,
        dataset=_input_dataset_name(input_path),
        vllm_profile=vllm_profile,
        instructions_in_user_turn=developer_instruction_placement == "user",
    )
    click.echo(f"### No --eval_name given: the evaluation is {eval_name} ###")
  runs = _evaluation_runs(
      eval_name, input_path, settings, data_version, samples
  )
  # A run with a Gemini model, which the default user simulator and verifiers
  # are, needs the Gemini key. In a terminal a missing one is asked for here,
  # with the keys of the other providers, and saved in .env. Elsewhere
  # nothing is asked, and the run says which key it misses.
  env_file = _env_setup.env_file_path()
  if (
      _uses_gemini([agent_model, user_simulator_model, verifier_model])
      and not _env_setup.is_set(env_file, _env_setup.GEMINI_KEY)
      and _env_setup.interactive()
  ):
    _env_setup.ask_for_api_keys(_env_setup.Terminal(), env_file)
  if not no_sync:
    check_uv_installed()

  content_tar = resolve_content_tar(api_version=api_version)

  # A model file that cannot be used stops the command here, with its own
  # message, and not in the image build.
  _read_model_files()

  # Preflight --samples before the (slow) Docker build, using the same
  # side-effect-free resolver the runner uses, so a typo fails in seconds
  # instead of building an image and then "succeeding" with zero tasks. A
  # setting of the released dataset is read first for the same reason: a data
  # release that does not exist stops here, once, and not in every run.
  for setting, reference, _ in runs:
    if setting is not None:
      _preflight_dataset_or_exit(reference)
    _preflight_samples_or_exit(samples, reference)

  # An evaluation is tied to one model. The resolved name of a run with a
  # self-hosted model contains the fingerprint of its vLLM route, which the
  # runner computes, so the runner makes the check for such a run.
  if vllm_profile is None:
    _preflight_evaluation_model_or_exit(runs[0][2], agent_model, output)

  # The check asks the provider itself, so it also holds for a model that a
  # harness calls: the harness reads the same default settings.
  resolved_default_settings = None
  if not no_model_check:
    resolved_default_settings = _check_default_settings_or_exit(
        [agent_model, user_simulator_model, verifier_model],
        opencode_models=[agent_model] if harness == "opencode" else (),
    )

  # The result viewer of the evaluation runs beside it and stops when this
  # command ends. A viewer that cannot start never stops the evaluation.
  viewer = click.get_current_context().with_resource(
      _viewer_process.ResultViewer(
          eval_name,
          host=viewer_host,
          port=viewer_port,
          log_path=_console_log_path("viewer", log_directory),
          output=output,
      )
  )
  if viewer.address is None:
    click.echo(f"The result viewer was not started: {viewer.problem}", err=True)

  # With a Slack webhook, one message says that this call started and one how
  # it ended. The notification is entered before the display, while a webhook
  # that does not work can still be said on the terminal, and so it is left
  # after the display, when the summary is printed and the state of the call
  # is final.
  notification = None
  if slack_webhook_url:
    notification = context.with_resource(
        _notify.EvaluationNotification(
            slack_webhook_url,
            eval_name=eval_name,
            action_model=agent_model,
            harness=harness,
            settings=[setting for setting, _, _ in runs if setting],
            viewer_address=viewer.address,
        )
    )

  # In a terminal the output from here on goes to a console log and the
  # progress display is shown; with --full_output, or without a terminal,
  # nothing is drawn and everything is printed.
  display = context.with_resource(
      _evaluation_display(
          runs,
          eval_name=eval_name,
          action_model=agent_model,
          harness=harness,
          full_output=full_output,
          viewer_address=viewer.address,
          max_retries=max_retries,
          output=output,
      )
  )
  if viewer.address:
    # The display shows the address in its header; this line is for the
    # output without a display, and for the console log.
    click.echo(
        f"### Result viewer: {viewer.address} (it stops when this command"
        " ends) ###"
    )
  if notification is not None:
    notification.watch(display)

  click.echo(f"### Building Docker image (content: {content_tar})... ###")
  try:
    eval_image_id = _build_docker_image([
        "-f",
        "docker/eval.Dockerfile",
        "-t",
        "multiverse-eval",
        "--build-arg",
        f"APP_UID={os.getuid()}",
        "--build-arg",
        f"APP_GID={os.getgid()}",
        "--build-arg",
        f"CONTENT_TAR={content_tar}",
        "--build-arg",
        f"API_VERSION={api_version}",
        ".",
    ])
  except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
    click.echo(f"Error building Docker image: {e}", err=True)
    sys.exit(1)

  # Build harness Docker image if needed
  harness_image_id = None
  if harness:
    click.echo("### Building Harness Docker image... ###")
    try:
      harness_image_id = _build_docker_image([
          "-f",
          "docker/harness.Dockerfile",
          "-t",
          "multiverse-harness",
          "--build-arg",
          f"APP_GID={os.getgid()}",
          "--build-arg",
          f"CONTENT_TAR={content_tar}",
          "--build-arg",
          f"API_VERSION={api_version}",
          ".",
      ])
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
      click.echo(f"Error building Harness Docker image: {e}", err=True)
      sys.exit(1)

  # The benchmark carries a narrow OpenCode source patch that preserves
  # structured HTTP status from unwrapped stream errors. Build that pinned
  # runtime eagerly unless the caller explicitly owns OPENCODE_IMAGE.
  opencode_image_id = None
  opencode_image_built = False
  if harness == "opencode":
    click.echo("### Resolving OpenCode Docker image... ###")
    try:
      configured_opencode_image = os.environ.get("OPENCODE_IMAGE")
      if configured_opencode_image:
        opencode_image_id = _resolve_docker_image_id(configured_opencode_image)
      else:
        opencode_image_id = _build_docker_image([
            "-f",
            "docker/opencode.Dockerfile",
            "-t",
            "multiverse-opencode:dev",
            "docker",
        ])
        opencode_image_built = True
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
      click.echo(f"Error resolving OpenCode Docker image: {e}", err=True)
      sys.exit(1)

  # Hermes is also built locally so bridge and source patches cannot drift
  # from the repository. Skip the build when $HERMES_IMAGE pins a prebuilt
  # tag; in that case the caller owns the image lifecycle.
  hermes_image_id = None
  hermes_image_built = False
  if harness == "hermes":
    click.echo("### Resolving Hermes Docker image... ###")
    try:
      configured_hermes_image = os.environ.get("HERMES_IMAGE")
      if configured_hermes_image:
        hermes_image_id = _resolve_docker_image_id(configured_hermes_image)
      else:
        hermes_image_id = _build_docker_image([
            "-f",
            "docker/hermes.Dockerfile",
            "-t",
            "multiverse-hermes",
            ".",
        ])
        hermes_image_built = True
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
      click.echo(f"Error resolving Hermes Docker image: {e}", err=True)
      sys.exit(1)

  display.images_built()
  if no_sync:
    click.echo("### Skipping host dependency synchronization. ###")
  else:
    click.echo("### Checking host dependencies... ###")
    try:
      synchronized = _sync_host_environment()
      if synchronized:
        click.echo("### Synchronized host dependencies with uv. ###")
      else:
        click.echo("### Host dependencies are already synchronized. ###")
      click.echo("Using the locked task-schema runtime")
    except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
      click.echo(f"Error syncing dependencies: {e}", err=True)
      sys.exit(1)

  def runner_command(run_eval_name, reference, wipe):
    """The runner invocation of one run: one dataset, one results folder.

    `wipe` says whether this start of the run has --force.
    """
    # Use sys.executable to run with the current Python interpreter (from activated venv)
    command = [
        sys.executable,
        "-m",
        "multiverse.benchmark.runner",
        "--image_name",
        eval_image_id,
        "--api_version",
        api_version,
    ]
    command += [
        "--eval_settings_file",
        str(settings_file),
        "--eval_name",
        run_eval_name,
        "--user_simulator_model",
        user_simulator_model,
        "--agent_model",
        agent_model,
    ]

    if vllm_profile:
      command.extend(["--vllm_profile", vllm_profile])
    if vllm_profile == "local":
      command.extend(["--vllm_host", vllm_host, "--vllm_port", str(vllm_port)])

    command.extend(["--verifier_model", verifier_model])
    command.extend(["--verifier_votes", str(verifier_votes)])
    if output:
      command.extend(["--output", output])

    if wipe:
      command.append("--force")

    if force_score:
      command.append("--force_score")

    if limit is not None:
      command.extend(["--limit", str(limit)])

    if samples is not None:
      command.extend(["--samples", samples])

    if max_concurrency is not None:
      command.extend(["--max_concurrency", str(max_concurrency)])

    if harness:
      command.extend(["--harness", harness])

    command.extend(["--input", _normalize_input_reference(reference)])

    if hermes_self_improving:
      command.append("--hermes_self_improving")
    if hermes_curator_cadence:
      command.extend(["--hermes_curator_cadence", hermes_curator_cadence])
    if hermes_persistent_skills:
      command.extend(["--hermes_persistent_skills", hermes_persistent_skills])
    return command

  # Pass the user-facing `multiverse eval ...` invocation to the benchmark runner so it can
  # record the friendly, re-runnable form in run_metadata.json.
  run_env = {
      **os.environ,
      "MULTIVERSE_EVAL_COMMAND": shlex.join([*_PROGRAM, *sys.argv[1:]]),
      "MULTIVERSE_API_VERSION": api_version,
  }
  # Every request of the run uses what the check request found. The value is
  # set by this command only, never taken from the shell.
  run_env.pop(_RESOLVED_DEFAULT_SETTINGS_ENV, None)
  # The webhook is used by this command alone; the runner and what it starts
  # do not get it.
  run_env.pop(_notify.WEBHOOK_URL_ENV, None)
  if resolved_default_settings:
    run_env[_RESOLVED_DEFAULT_SETTINGS_ENV] = resolved_default_settings
  if harness_image_id:
    run_env["MULTIVERSE_HARNESS_IMAGE"] = harness_image_id
  if opencode_image_id:
    run_env["OPENCODE_IMAGE"] = opencode_image_id
  if hermes_image_id:
    run_env["HERMES_IMAGE"] = hermes_image_id
  runtime_build_attestation = {
      "schema_version": 1,
      "evaluation_runtime_image_id": eval_image_id,
      "harness_server_runtime_image_id": harness_image_id,
      "cli_built_runtime_image_ids": {
          **({"opencode": opencode_image_id} if opencode_image_built else {}),
          **({"hermes": hermes_image_id} if hermes_image_built else {}),
      },
  }
  # The runs share the images built above. A run that ends with an error does
  # not stop the task settings after it; an interrupt stops everything, and so
  # does a model endpoint that stopped answering.
  #
  # With --max_retries, a run that ended with cases that are not scored is
  # started again before the next task setting, until every case is scored or
  # the retries are used up. A retry is the same runner call, which reuses the
  # scored cases and evaluates the others.
  failed_settings = []
  for position, (setting, reference, run_eval_name) in enumerate(runs, 1):
    if setting is not None:
      click.echo(
          f"### Task setting {setting} ({position} of {len(runs)}):"
          f" {reference} ###"
      )
    retry = 0
    while True:
      # --force deletes the results of the run, so only its first start has
      # it; a retry with it would delete what the start before it scored.
      command = runner_command(
          run_eval_name, reference, wipe=force and not retry
      )
      click.echo(f"### Running evaluation: {' '.join(command)} ###")
      progress_fd = display.run_started(position)
      return_code, requested_signal = _run_evaluation_process(
          command,
          env=run_env,
          runtime_build_attestation=runtime_build_attestation,
          progress_fd=progress_fd,
      )
      display.run_finished(return_code, requested_signal)
      if requested_signal is not None:
        raise click.exceptions.Exit(128 + requested_signal)
      if return_code == _MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE:
        # The runner has said why and how to continue. The task settings
        # after this one would fail the same endpoint check, and so would a
        # retry, so nothing more is run.
        not_started = [
            later_setting
            for later_setting, _, _ in runs[position:]
            if later_setting is not None
        ]
        if not_started:
          click.echo(
              f"The task settings {', '.join(not_started)} were not started,"
              " because the model endpoint stopped answering.",
              err=True,
          )
        sys.exit(_MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE)
      if retry >= max_retries:
        break
      progress = display.progress
      run = None if progress is None else progress.runs[position - 1]
      if run is None or not run.retry_evaluates_cases:
        break
      retry += 1
      unscored = run.totals["declared"] - run.totals["scored"]
      click.echo(
          f"### {run.label}: {unscored} of {run.totals['declared']} cases are"
          f" not scored. Retry {retry} of {max_retries}. ###"
      )
    if return_code != 0:
      click.echo(
          "Evaluation script failed: "
          + str(subprocess.CalledProcessError(return_code, command)),
          err=True,
      )
      if len(runs) == 1:
        sys.exit(1)
      failed_settings.append(setting)
  if failed_settings:
    click.echo(
        "The evaluation of"
        f" {', '.join(failed_settings)} ended with an error; see the messages"
        " above. Run the same command again to resume: finished cases are"
        " reused.",
        err=True,
    )
    sys.exit(1)


@cli.command()
def slack():
  """Set up the Slack messages of `multiverse eval`: at its start and its end.

  Shows how to create a Slack incoming webhook, asks for its URL, sends a
  test message to it, and saves it in .env as SLACK_WEBHOOK_URL.
  """
  if not _env_setup.interactive():
    raise click.UsageError(
        "multiverse slack asks for the webhook on a terminal. Without one,"
        " put SLACK_WEBHOOK_URL=<webhook URL> in .env."
    )
  _env_setup.set_up_slack(_env_setup.Terminal(), _env_setup.env_file_path())


@cli.command()
@click.argument("evaluations", nargs=-1, required=True, metavar="EVAL...")
@click.option("--port", default=5000, help="Port to serve the results view on.")
@click.option(
    "--host",
    default="127.0.0.1",
    help=(
        "Host to bind to. The default is reachable from this machine only;"
        " use 0.0.0.0 to serve other machines."
    ),
)
@click.option(
    "--regenerate",
    is_flag=True,
    help="Force-regenerate each eval's result_summary.csv even if up to date.",
)
@click.option("--output", default=None, help=_OUTPUT_HELP)
def view(evaluations, port, host, regenerate, output=None):
  """View evaluation results in a web interface.

  Each EVAL is an evaluation name (e.g., 'eval-run-1') or a direct path to
  its results directory. The name of an evaluation of the released dataset
  (e.g., 'inkling-2-mini') stands for the runs of its task settings, and one of
  them is named with its setting (e.g., 'inkling-2-mini/ST'). Name several,
  separated by spaces, to view them together in one view (e.g. 'run-a run-b'
  or 'run-a /abs/path/to/run-b'); their columns are lumped into the same UI,
  conflicting parameters and all.

  A run with cases that are not scored opens as well, also while it is going:
  its result files are shown, a case it has not finished is marked as not
  finished, and no summary is written. A run that has not started may be
  named next to runs that have; it is shown as not started and loaded when it
  starts. So is a task setting that its evaluation has not started yet.
  """
  # Use sys.executable to run with the current Python interpreter
  command = [
      sys.executable,
      "-m",
      "multiverse.results.viewer",
      *evaluations,
      "--port",
      str(port),
      "--host",
      host,
  ]
  if regenerate:
    command.append("--regenerate")
  if output:
    command.extend(["--output", _output_folder(output)])

  click.echo(
      f"### Launching Result Viewer for {', '.join(evaluations)} on"
      f" {host}:{port}... ###"
  )
  try:
    subprocess.run(command, check=True)
  except subprocess.CalledProcessError as e:
    click.echo(f"Viewer failed: {e}", err=True)
    sys.exit(1)


@cli.command()
@click.option(
    "--toolset",
    help="Specific toolset(s) to load (comma separated).",
)
@click.option("--port", default=8000, help="Port to serve the playground on.")
@_api_version_option
def playground(toolset, port, api_version=DEFAULT_API_VERSION):
  """Launch the MultiVerse API Playground."""

  content_tar = resolve_content_tar(api_version=api_version)

  click.echo(
      f"### Building Playground Docker image (content: {content_tar})... ###"
  )
  try:
    playground_image_id = _build_docker_image([
        "-f",
        "docker/playground.Dockerfile",
        "-t",
        "multiverse-playground",
        "--build-arg",
        f"APP_GID={os.getgid()}",
        "--build-arg",
        f"CONTENT_TAR={content_tar}",
        "--build-arg",
        f"API_VERSION={api_version}",
        ".",
    ])
  except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
    click.echo(f"Error building Docker image: {e}", err=True)
    sys.exit(1)

  command = [
      "docker",
      "run",
      "-p",
      f"{port}:8000",
      # The server listens on 8000 inside the container; its banner names the
      # port it is published on.
      "-e",
      f"MULTIVERSE_PLAYGROUND_PORT={port}",
      playground_image_id,
  ]

  if toolset:
    # Forward the optional toolset filter to the playground server.
    command.extend(["--toolset", toolset])

  click.echo(
      f"### Launching Playground: http://localhost:{port}/playground"
      " (ready when the banner appears) ###"
  )
  try:
    subprocess.run(command, check=True)
  except subprocess.CalledProcessError as e:
    click.echo(f"Playground failed: {e}", err=True)
    sys.exit(1)


def _visualizer_references(inputs, settings, data_version):
  """The dataset references that one `multiverse visualize` call shows.

  `--input` names the references themselves. Without it, they are the
  selected task settings of a data release of the released dataset. The order
  does not depend on the order of the command line, so the same tasks are
  always kept under the same name.
  """
  if inputs:
    if settings is not None or data_version is not None:
      raise click.UsageError(
          "--input names the dataset itself; it is not combined with"
          " --settings or --data_version"
      )
    for reference in inputs:
      if not reference.startswith(_HUB_REFERENCE_PREFIX):
        raise click.UsageError(
            f"--input takes Hugging Face dataset references; {reference!r}"
            " is not one."
        )
    if len(set(inputs)) != len(inputs):
      raise click.UsageError("a dataset reference is named more than once")
    return sorted(inputs)
  settings = settings or _TASK_SETTINGS
  version = data_version or _DEFAULT_DATA_VERSION
  return [
      _released_dataset_reference(setting, version)
      for setting in _TASK_SETTINGS
      if setting in settings
  ]


@cli.command(cls=_SpaceSeparatedLists, list_options=("--settings", "--input"))
@click.option(
    "--settings",
    multiple=True,
    metavar="SETTING...",
    callback=_task_settings_option,
    help=(
        "Task settings of the released dataset to show, separated by spaces:"
        f" {', '.join(_TASK_SETTINGS)} (default: all of them)."
    ),
)
@click.option(
    "--data_version",
    callback=_data_version_option,
    default=None,
    help=(
        "Data release of the released dataset to show (default:"
        f" {_DEFAULT_DATA_VERSION}). It is selected independently of"
        " --api_version."
    ),
)
@click.option(
    "--input",
    "inputs",
    multiple=True,
    metavar="REFERENCE...",
    help=(
        "Another dataset to show in place of the released dataset: Hugging"
        " Face references"
        " hf://datasets/<repository>[@<revision>]/data/<SETTING> of one"
        " repository and revision, separated by spaces. Not combined with"
        " --settings or --data_version."
    ),
)
@_api_version_option
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=_visualizer.CONTAINER_PORT,
    show_default=True,
    help="Port of this machine to serve the visualizer on.",
)
@click.option(
    "--refresh",
    is_flag=True,
    help=(
        "Import the tasks again, in place of the copy kept from an earlier"
        " call."
    ),
)
def visualize(
    settings,
    data_version,
    inputs,
    port,
    refresh,
    api_version=DEFAULT_API_VERSION,
):
  """Open the task visualizer on the tasks of a dataset.

  Without options it shows the validation tasks of the released dataset in
  all four task settings: the gold trajectory of a task, the state of
  each service before and after it, and a playground with a desktop GUI of
  the services.

  The visualizer runs in Docker and is reachable from this machine only. The
  first call builds its image, and the tasks are imported once and kept in a
  Docker volume.
  """
  references = _visualizer_references(inputs, settings, data_version)

  click.echo("### Building the task visualizer Docker image... ###")
  try:
    image = _build_docker_image(
        ["-f", _visualizer.DOCKERFILE, "-t", _visualizer.IMAGE_TAG, "."]
    )
  except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
    click.echo(f"Error building Docker image: {e}", err=True)
    sys.exit(1)

  volume = _visualizer.data_volume(references)
  if refresh:
    removed = subprocess.run(
        ["docker", "volume", "rm", "--force", volume],
        capture_output=True,
        text=True,
        check=False,
    )
    if removed.returncode != 0:
      click.echo(
          f"Error: the kept tasks ({volume}) were not removed:"
          f" {removed.stderr.strip()}",
          err=True,
      )
      sys.exit(1)

  manifest = _visualizer.read_manifest(image, volume)
  if manifest is None:
    click.echo(
        f"### Importing {' '.join(references)} (once; kept in the Docker"
        f" volume {volume})... ###"
    )
    imported = subprocess.run(
        _visualizer.import_command(
            image,
            volume,
            references,
            pass_token=bool(os.environ.get(_visualizer.HUB_TOKEN_ENV)),
        ),
        check=False,
    )
    manifest = _visualizer.read_manifest(image, volume)
    if imported.returncode != 0 or manifest is None:
      click.echo(
          "Error: the tasks were not imported; the importer's message is"
          " above.",
          err=True,
      )
      sys.exit(1)
  click.echo(f"### Tasks: {_visualizer.describe_manifest(manifest)} ###")

  click.echo(f"### Starting the task visualizer on port {port}... ###")
  process = subprocess.Popen(
      _visualizer.serve_command(image, volume, port, api_version)
  )
  try:
    if _visualizer.wait_until_ready(process, port):
      click.echo(
          f"### Task visualizer is ready: http://localhost:{port} (Ctrl+C"
          " stops it) ###"
      )
    returncode = process.wait()
  except KeyboardInterrupt:
    # Docker passes the terminal's interrupt on to the container.
    try:
      process.wait(timeout=15)
    except subprocess.TimeoutExpired:
      process.terminate()
      process.wait()
    return
  if returncode != 0:
    click.echo(
        f"Error: the task visualizer stopped with exit status {returncode};"
        " Docker's message is above.",
        err=True,
    )
    sys.exit(1)


@cli.command(
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
        "help_option_names": [],
    }
)
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED)
def submit(arguments):
  """Check finished evaluations and submit them to the leaderboard.

  Takes the four finished evaluations of one model on the validation set, one
  per task setting, given by the one name they were saved under or folder by
  folder, checks that they can be compared with the leaderboard's entries,
  and writes a score file and a trajectory archive. With --publish it opens
  the pull request that adds the two files to the leaderboard.
  Run `uv run multiverse submit --help` for the options.
  """
  # The options are defined once, by the module that runs the command.
  command = [sys.executable, "-m", "multiverse.leaderboard.submit", *arguments]
  # --publish needs a GitHub token; in a terminal, one that is found nowhere is
  # asked for here, before the evaluations are checked.
  token = _publish_token_environment(arguments)
  output = _output_folder(_option_value(arguments, "--output"))
  shown = _submission_display(
      arguments, log_directory=os.path.join(output, "logs") if output else None
  )
  if shown is None:
    options = {"env": {**os.environ, **token}} if token else {}
    sys.exit(subprocess.run(command, check=False, **options).returncode)
  # In a terminal the module reports to the display, and what it prints goes
  # to a console log.
  with shown:
    options = {"env": {**os.environ, **token}} if token else {}
    if shown.progress_fd is not None:
      options = {
          "env": {
              **os.environ,
              **token,
              _PROGRESS_FD_ENV: str(shown.progress_fd),
              # The log keeps the lines in the order they were printed.
              "PYTHONUNBUFFERED": "1",
          },
          "pass_fds": (shown.progress_fd,),
      }
    return_code = subprocess.run(command, check=False, **options).returncode
    shown.finished(return_code)
  sys.exit(return_code)


def _publish_token_environment(arguments) -> dict[str, str]:
  """Returns the GitHub token that `submit --publish` is run with, if any.

  A token in GITHUB_TOKEN or GH_TOKEN, or that of a logged-in GitHub CLI, is
  found by the submission itself. One saved in the .env file is passed on.
  With none of them, a terminal asks for one and saves it in the .env file;
  elsewhere nothing is asked, and the submission says how to add its files
  by hand.
  """
  if "--publish" not in arguments or {"--help", "-h"} & set(arguments):
    return {}
  if os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"):
    return {}
  env_file = _env_setup.env_file_path()
  saved = _env_setup.read_setting(env_file, _env_setup.GITHUB_TOKEN)
  if saved:
    return {_env_setup.GITHUB_TOKEN: saved}
  from multiverse.leaderboard import publish

  if publish.github_token() or not _env_setup.interactive():
    return {}
  return {
      _env_setup.GITHUB_TOKEN: _env_setup.ask_for_github_token(
          _env_setup.Terminal(), env_file
      )
  }


def _resolve_sample_path(sample_id, input_path):
  """Load a sample by task_id, write it to a temp file, return the path."""
  import json
  import tempfile

  from multiverse.benchmark import tasks as sample_extraction
  from multiverse.schema.task_schema import normalize_task

  reference = _normalize_input_reference(input_path)
  click.echo(f"### Loading samples from {reference}... ###")
  try:
    tasks = sample_extraction.parse_samples(reference)
  except FileNotFoundError as error:
    click.echo(f"Error: {error}", err=True)
    sys.exit(1)

  sample = None
  for task in tasks:
    task = normalize_task(task)
    if task.get("task_id") == sample_id:
      sample = task
      break

  if sample is None:
    click.echo(
        f"Error: sample '{sample_id}' not found in {reference}",
        err=True,
    )
    sys.exit(1)

  tmp = tempfile.NamedTemporaryFile(
      mode="w", suffix=".json", prefix=f"harness_{sample_id}_", delete=False
  )
  json.dump(sample, tmp, indent=2)
  tmp.close()

  click.echo(
      f"### Sample '{sample_id}' found. Tools:"
      f" {[t.get('connector','') for t in sample.get('environment_config',{}).get('available_services',[])]} ###"
  )
  return os.path.abspath(tmp.name)


@cli.command("harness_serve")
@click.argument("sample_id", required=False)
@click.option("--port", default=8000, help="Port to serve REST tool APIs on.")
@click.option("--mcp_port", default=9000, help="Port to serve MCP (SSE) on.")
@click.option(
    "--docker/--no_docker",
    default=True,
    help="Run inside Docker (default) or locally.",
)
@click.option(
    "--image_name",
    default="multiverse-harness",
    help="Docker image name.",
)
@click.option(
    "--input",
    "input_path",
    callback=_validate_input_reference,
    default=None,
    help=f"Dataset to load. {_INPUT_HELP}",
)
@_api_version_option
def harness_serve(
    sample_id,
    port,
    mcp_port,
    docker,
    image_name,
    input_path,
    api_version=DEFAULT_API_VERSION,
):
  """Serve MultiVerse APIs for a single sample (harness mode).

  SAMPLE_ID is the task_id of the sample (e.g., 'e4c374bd-3cd4-42f3-9728-8af730c8f933').
  Omit it to serve ALL tools across all modules (no DB init) — useful for
  dumping the full harness schema via GET /_control/tools/mcp.

  Loads the sample from the dataset, initializes its DB state, and starts
  an HTTP server with tool call logging + an MCP server (SSE transport).

  \b
  REST Endpoints (--port):
    POST /<toolset>/<tool>     - Call a tool
    GET  /_control/call_log    - Retrieve tool call log
    DELETE /_control/call_log  - Clear tool call log
    GET  /_control/tools       - List tools (OpenAI format)
    GET  /_control/tools/mcp   - List tools (MCP format)
    GET  /<toolset>/_db_state  - View database state

  \b
  MCP Endpoint (--mcp_port):
    SSE at http://localhost:<mcp-port>/sse
  """

  if sample_id:
    _require_explicit_input(input_path)
    sample_path = _resolve_sample_path(sample_id, input_path)
  else:
    sample_path = None
    click.echo("### No sample specified — serving ALL tools (all modules). ###")

  try:
    if docker:
      content_tar = resolve_content_tar(api_version=api_version)
      click.echo(
          f"### Building Harness Docker image (content: {content_tar})... ###"
      )
      try:
        harness_image_id = _build_docker_image([
            "-f",
            "docker/harness.Dockerfile",
            "-t",
            image_name,
            "--build-arg",
            f"APP_GID={os.getgid()}",
            "--build-arg",
            f"CONTENT_TAR={content_tar}",
            "--build-arg",
            f"API_VERSION={api_version}",
            ".",
        ])
      except (OSError, RuntimeError, subprocess.CalledProcessError) as e:
        click.echo(f"Error building Docker image: {e}", err=True)
        sys.exit(1)

      import signal

      container_name = f"harness-{(sample_id or 'all-tools')[:12]}"

      # Stop any existing container on these ports
      subprocess.run(
          ["docker", "rm", "-f", container_name],
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
      )

      click.echo(
          f"### Launching Harness Server (REST :{port}, MCP :{mcp_port})... ###"
      )
      cmd = [
          "docker",
          "run",
          "--rm",
          "--name",
          container_name,
          "-p",
          f"{port}:8000",
          "-p",
          f"{mcp_port}:9000",
      ]
      if sample_path:
        cmd += ["-v", f"{sample_path}:/content/tool_use_metadata.json:ro"]
      cmd += [harness_image_id]
      cmd += ["--api-root", "/content/APIs"]
      if sample_path:
        cmd += ["--sample", "/content/tool_use_metadata.json"]
      cmd += ["--port", "8000", "--mcp-port", "9000"]

      proc = None
      try:
        proc = subprocess.Popen(cmd)

        def _stop(sig, frame):
          click.echo("\n### Stopping harness server... ###")
          subprocess.run(
              ["docker", "rm", "-f", container_name],
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
          )
          sys.exit(0)

        signal.signal(signal.SIGINT, _stop)
        signal.signal(signal.SIGTERM, _stop)
        rc = proc.wait()
        if rc != 0:
          click.echo(f"Harness server exited with code {rc}", err=True)
          sys.exit(1)
      except Exception as e:
        if proc:
          subprocess.run(
              ["docker", "rm", "-f", container_name],
              stdout=subprocess.DEVNULL,
              stderr=subprocess.DEVNULL,
          )
        click.echo(f"Harness server failed: {e}", err=True)
        sys.exit(1)
    else:
      click.echo(
          f"### Launching Harness Server locally (REST :{port}, MCP"
          f" :{mcp_port})... ###"
      )
      cmd = [
          sys.executable,
          "-m",
          "multiverse.tool_server.harness_server",
          "--api-root",
          resolve_api_source_root(api_version=api_version),
      ]
      if sample_path:
        cmd += ["--sample", sample_path]
      cmd += ["--port", str(port), "--mcp-port", str(mcp_port)]
      try:
        subprocess.run(
            cmd,
            check=True,
            env={**os.environ, "MULTIVERSE_API_VERSION": api_version},
        )
      except subprocess.CalledProcessError as e:
        click.echo(f"Harness server failed: {e}", err=True)
        sys.exit(1)
  finally:
    # Clean up temp file
    if sample_path:
      try:
        os.unlink(sample_path)
      except OSError:
        pass


@cli.command("vllm_commands")
@click.argument("model")
@click.option(
    "--port",
    type=click.IntRange(1, 65535),
    default=None,
    help="Port that the vLLM server listens on (default: 8777).",
)
@click.option(
    "--vllm_host",
    default=None,
    callback=_vllm_host,
    help=(
        "Host name or IP address of the GPU machine, when it is not this"
        " machine. The server then listens on every interface, and the"
        " evaluation command names the host."
    ),
)
@click.option(
    "--vllm_port",
    type=click.IntRange(1, 65535),
    default=None,
    help=(
        "Port under which the evaluation machine reaches the server, when it"
        " differs from --port: a rented machine may map the server's port to"
        " another one."
    ),
)
def vllm_commands(model, port, vllm_host, vllm_port):
  """Print the commands that serve a vLLM model yourself and evaluate it.

  MODEL is the alias of a vLLM model file that has a deployment section, or
  vllm/<name>. The output is two blocks to copy: the `vllm serve` command for
  the GPU machine, and the check and `multiverse eval` command for the
  evaluation machine. With --vllm_host the two are different machines.

  Nothing is started. The server and the evaluation stay separate commands
  that you run.
  """
  # The evaluation package is imported here, not at the top of the module:
  # the CLI package stays importable without the repository on the path. It
  # is found in the checkout that holds this file, whatever the directory
  # the command is run from.
  checkout = str(Path(__file__).resolve().parents[2])
  if checkout not in sys.path:
    sys.path.append(checkout)
  try:
    from multiverse.vllm_deployment.self_hosted import render_commands
    from multiverse.vllm_deployment.self_hosted import SelfHostedCommandError
  except ImportError as error:
    raise click.ClickException(
        "run multiverse from a MultiVerse source checkout with its"
        f" dependencies installed ({error})"
    ) from error
  try:
    click.echo(
        render_commands(
            model, port=port, vllm_host=vllm_host, vllm_port=vllm_port
        )
    )
  except SelfHostedCommandError as error:
    raise click.ClickException(str(error)) from error


if __name__ == "__main__":
  cli()
