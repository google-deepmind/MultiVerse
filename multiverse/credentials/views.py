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

"""One-run credential resolution for evaluator and harness processes.

Resolve the selected model credentials once so key rotation or environment
edits cannot change credentials independently across action agents, embedding
helpers, and host-side verifiers during a run. Store immutable strings and
write one private evaluator env file plus immutable per-model views for the
lifetime of the run.
"""

from __future__ import annotations

import atexit
from contextlib import contextmanager
import dataclasses
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from types import MappingProxyType
from typing import Mapping
from urllib.parse import urlsplit

from dotenv import dotenv_values
from multiverse_cli.route_policy import PRIVATE_PROVIDER_SETTINGS
from multiverse_cli.route_policy import UNSUPPORTED_PROVIDER_SETTINGS

from multiverse.credentials.environment import require_vertex_disabled
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.environment import VLLM_UPSTREAM_KEY_NAMES

_ENV_NAME = re.compile(r"^[A-Z][A-Z0-9_]{0,127}$")
_PROVIDER_KEY_NAMES = {
    "anthropic": "ANTHROPIC_API_KEY",
    "google": "GEMINI_API_KEY",
    "gemini": "GEMINI_API_KEY",
    "openai": "OPENAI_API_KEY",
    "openrouter": "OPENROUTER_API_KEY",
}
_PROVIDER_BASE_NAMES = {
    # The native Anthropic SDK reads this setting when no explicit base URL is
    # supplied. Freeze it with the selected model so a later environment edit
    # cannot move inference or verification to an unrecorded endpoint.
    "anthropic": "ANTHROPIC_BASE_URL",
    # OpenAI runtime paths honor this standard override even when a built-in
    # ModelInfo does not declare api_base_env.
    # Record the setting as the model's effective route so inference identity
    # changes when the selected endpoint changes.
    "openai": "OPENAI_BASE_URL",
}
_SHARED_RUNTIME_SETTING_NAMES = (
    "KEY_ROTATION_COOLDOWN_SECONDS",
    "LOG_LEVEL",
)
_ANTHROPIC_RUNTIME_SETTING_NAMES = (
    # LiteLLM checks ANTHROPIC_API_BASE before ANTHROPIC_BASE_URL, while the
    # native Anthropic SDK reads only ANTHROPIC_BASE_URL. Scrub both for every
    # run and preserve both only when a selected LiteLLM Anthropic model can
    # actually consume them.
    "ANTHROPIC_API_BASE",
    "ANTHROPIC_BASE_URL",
)
_UNSUPPORTED_AMBIENT_RUNTIME_SETTING_NAMES = (
    # Vertex AI routing is not supported. These names are in the scrub set so
    # a public Gemini client cannot inherit SDK routing, project, location,
    # or ADC state from the runner environment.
    *VERTEX_RUNTIME_SETTING_NAMES,
    # LiteLLM captures these values into module globals/constants at import.
    # MultiVerse pins their behavior in code instead of treating ambient
    # process state as a supported model configuration.
    "DEFAULT_ANTHROPIC_CHAT_MAX_TOKENS",
    "LITELLM_DROP_PARAMS",
    "LITELLM_MODE",
    "LITELLM_MODIFY_PARAMS",
    # MultiVerse always uses LiteLLM's canonical Anthropic `/v1/messages`
    # request route. Never inherit the LiteLLM escape hatch that suppresses
    # that suffix, because it would change the effective verifier endpoint
    # without a model-scoped configuration or identity field.
    "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX",
)
_OPENAI_RUNTIME_SETTING_NAMES = ("OPENAI_BASE_URL",)
_HOSTED_VLLM_RUNTIME_SETTING_NAMES = (
    "HOSTED_VLLM_API_BASE",
    "MULTIVERSE_VLLM_DEPLOYMENT_REPORT",
)
# The name under which a run's frozen settings carry the address of the
# user's own vLLM server to its workers and containers. It is not a setting
# that a user writes: the address comes from `--vllm_host` and `--vllm_port`
# of `multiverse eval`, is given to `create_credential_snapshot` as an
# argument, and is never read from `.env` or the shell.
LOCAL_VLLM_BASE_SETTING = "MULTIVERSE_LOCAL_VLLM_BASE"
# The address when neither option is given: `vllm serve --host 127.0.0.1
# --port 8777` on this machine. The hosted profile has no default.
DEFAULT_LOCAL_VLLM_HOST = "127.0.0.1"
DEFAULT_LOCAL_VLLM_PORT = 8777
DEFAULT_LOCAL_VLLM_BASE = (
    f"http://{DEFAULT_LOCAL_VLLM_HOST}:{DEFAULT_LOCAL_VLLM_PORT}/v1"
)
_LOCAL_VLLM_RUNTIME_SETTING_NAMES = (LOCAL_VLLM_BASE_SETTING,)
_VLLM_PROFILE_SETTING_NAME = "MULTIVERSE_VLLM_PROFILE"
_RUNTIME_SETTING_NAMES = (
    *_SHARED_RUNTIME_SETTING_NAMES,
    *_UNSUPPORTED_AMBIENT_RUNTIME_SETTING_NAMES,
    *UNSUPPORTED_PROVIDER_SETTINGS,
    *PRIVATE_PROVIDER_SETTINGS,
    *_HOSTED_VLLM_RUNTIME_SETTING_NAMES,
    *_LOCAL_VLLM_RUNTIME_SETTING_NAMES,
    _VLLM_PROFILE_SETTING_NAME,
)
_GEMINI_ALIASES = (
    "GOOGLE_API_KEY",
    "GOOGLE_GENERATIVE_AI_API_KEY",
)

# These are the only native OpenAI bases whose endpoint difference has been
# reviewed as a regional routing choice rather than a different deployment.
# Unknown hosts, paths, query strings, and every other override retain their
# exact (hashed) identity and therefore cannot reuse a verifier score that
# was recorded under another base.
_APPROVED_OPENAI_SCORING_BASE_EQUIVALENCE = frozenset({
    "https://api.openai.com/v1",
    "https://us.api.openai.com/v1",
})
_OPENAI_OFFICIAL_SCORING_ROUTE = "openai_official_v1"
_APPROVED_ANTHROPIC_SCORING_BASE_EQUIVALENCE = frozenset({
    "https://api.anthropic.com",
})


def _normalize_api_base_url(value: str) -> str:
  """Match the explicit route passed to the provider SDK."""
  value = value.strip()
  return value.rstrip("/") if value else ""


def _split_key_pool(raw: str | None) -> tuple[str, ...]:
  if not raw:
    return ()
  return tuple(value.strip() for value in raw.split(",") if value.strip())


def _validate_env_value(name: str, value: str) -> None:
  if not _ENV_NAME.fullmatch(name):
    raise ValueError(f"invalid credential environment name: {name!r}")
  if "\x00" in value or "\n" in value or "\r" in value:
    raise ValueError(f"environment value for {name} contains a line break")


def _gemini_transport_route_settings() -> dict[str, str]:
  """Return the stable identity of the sole supported Gemini transport."""
  return {"gemini_transport": "public_api"}


def _route_settings_fingerprint(route_settings: Mapping[str, str]) -> str:
  canonical_route = json.dumps(
      dict(route_settings),
      ensure_ascii=False,
      separators=(",", ":"),
      sort_keys=True,
  ).encode("utf-8")
  return hashlib.sha256(canonical_route).hexdigest()


def _validate_vllm_loopback_base(value: str, setting_name: str) -> None:
  """Require the route of the hosted profile to use an explicit loopback port."""
  try:
    parsed = urlsplit(value)
    address = ipaddress.ip_address(parsed.hostname or "")
    port = parsed.port
  except (ValueError, TypeError) as error:
    raise ValueError(f"{setting_name} must be a loopback HTTP URL") from error
  if (
      parsed.scheme != "http"
      or not address.is_loopback
      or port is None
      or port == 0
      or parsed.username is not None
      or parsed.password is not None
      or parsed.query
      or parsed.fragment
      or parsed.path.rstrip("/") != "/v1"
  ):
    raise ValueError(
        f"{setting_name} must be an explicit loopback HTTP /v1 URL"
    )


_VLLM_HOST_RE = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]{0,251}[A-Za-z0-9])?")


def local_vllm_api_base(host: str | None, port: int | str | None) -> str:
  """The address of the user's own vLLM server, from a host and a port.

  `host` is a host name or an IP address, on this machine or on another one,
  and `port` the port that `vllm serve` listens on. Either may be None for
  its default. The server is called over plain HTTP at `/v1`.
  """
  host = DEFAULT_LOCAL_VLLM_HOST if host is None else str(host).strip()
  port = DEFAULT_LOCAL_VLLM_PORT if port is None else port
  if isinstance(port, bool) or (
      not isinstance(port, int) and not str(port).strip().isdigit()
  ):
    raise ValueError("the vLLM port must be a number")
  port = int(port)
  if not 1 <= port <= 65535:
    raise ValueError("the vLLM port must be between 1 and 65535")
  host = vllm_host_for_address(host)
  return f"http://{host}:{port}/v1"


def vllm_host_for_address(host: str) -> str:
  """Return `host` as it is written in an address, or raise ValueError.

  A host is a host name, an IPv4 address, or an IPv6 address with or without
  its brackets; the result has the brackets that an address needs. Anything
  else is refused, so a URL or a host with a port cannot pass as a host.
  """
  problem = ValueError(
      "the vLLM host must be a host name or an IP address, without a scheme,"
      " a port or a path"
  )
  host = host.strip()
  bracketed = host.startswith("[") and host.endswith("]")
  if not bracketed and ("[" in host or "]" in host):
    raise problem
  try:
    address = ipaddress.ip_address(host[1:-1] if bracketed else host)
  except ValueError:
    address = None
  if address is not None and address.version == 6:
    return f"[{address.compressed}]"
  if bracketed or (address is None and not _VLLM_HOST_RE.fullmatch(host)):
    raise problem
  return host


def _validate_local_vllm_base(value: str) -> None:
  """Require the address form that `local_vllm_api_base` builds.

  The user's own server may be on this machine or on another one, so the host
  is not restricted. The rest of the form is: plain HTTP, an explicit port,
  the path `/v1`, and no credentials, query or fragment in the address.
  """
  try:
    parsed = urlsplit(value)
    port = parsed.port
  except (ValueError, TypeError) as error:
    raise ValueError("the vLLM server address must be an HTTP URL") from error
  if (
      parsed.scheme != "http"
      or not parsed.hostname
      or port is None
      or port == 0
      or parsed.username is not None
      or parsed.password is not None
      or parsed.query
      or parsed.fragment
      or parsed.path.rstrip("/") != "/v1"
  ):
    raise ValueError(
        "the vLLM server address must be http://HOST:PORT/v1, as --vllm_host"
        " and --vllm_port give it"
    )


def validate_vllm_base(value: str, profile: str | None) -> None:
  """Validate the endpoint of the selected vLLM profile.

  The local profile is the user's own server, on any host. The hosted profile
  is the attested deployment, which is reached on a loopback port only.
  """
  if profile not in {"local", "hosted"}:
    raise ValueError("vLLM profile must be 'local' or 'hosted'")
  if profile == "local":
    _validate_local_vllm_base(value)
  else:
    _validate_vllm_loopback_base(value, "HOSTED_VLLM_API_BASE")


def resolve_vllm_api_base(
    profile: str | None, setting_name: str | None, configured: str | None
) -> str:
  """Return the endpoint a vLLM model uses: the configured one, or a default.

  `configured` is the value carried under `setting_name`, read by the caller
  from its own source (the frozen settings of a run, or the environment that
  a run gave its worker). A non-empty value is returned unchanged. Only the
  local profile has a default, `DEFAULT_LOCAL_VLLM_BASE`; every other
  unset endpoint stays empty, so the caller reports it as missing. Pure:
  nothing is read, written or printed.
  """
  if configured is not None and configured.strip():
    return configured
  if profile == "local" and setting_name == LOCAL_VLLM_BASE_SETTING:
    return DEFAULT_LOCAL_VLLM_BASE
  return ""


def _write_environment_file(
    private_dir: str, filename: str, environment: Mapping[str, str]
) -> str:
  path = os.path.join(private_dir, filename)
  descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
  try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
      for name in sorted(environment):
        file.write(f"{name}={environment[name]}\n")
  except Exception:
    try:
      os.unlink(path)
    except OSError:
      pass
    raise
  return path


@dataclasses.dataclass(frozen=True)
class CredentialView:
  """Frozen environment exposed to one selected model runtime."""

  environment: Mapping[str, str] = dataclasses.field(repr=False)
  env_file: str = dataclasses.field(repr=False)

  def value(self, name: str, default: str = "") -> str:
    return self.environment.get(name, default)


@dataclasses.dataclass(frozen=True)
class CredentialSnapshot:
  """Immutable credential material selected for one runner invocation."""

  environment: Mapping[str, str] = dataclasses.field(repr=False)
  credential_names: tuple[str, ...]
  credential_values: tuple[str, ...] = dataclasses.field(repr=False)
  model_key_names: Mapping[str, str] = dataclasses.field(repr=False)
  model_base_names: Mapping[str, str] = dataclasses.field(repr=False)
  model_providers: Mapping[str, str] = dataclasses.field(repr=False)
  model_transports: Mapping[str, str] = dataclasses.field(repr=False)
  runtime_setting_names: tuple[str, ...]
  model_views: Mapping[str, CredentialView] = dataclasses.field(repr=False)
  source_path: str
  _private_dir: str = dataclasses.field(repr=False, compare=False)
  env_file: str = dataclasses.field(repr=False, compare=False)

  def value(self, name: str, default: str = "") -> str:
    return self.environment.get(name, default)

  def primary_key(self, name: str) -> str:
    pool = self.key_pool(name)
    return pool[0] if pool else ""

  def key_pool(self, name: str) -> tuple[str, ...]:
    """Return the complete frozen rotation pool for one credential name."""
    if not name:
      return ()
    pool = _split_key_pool(self.environment.get(name + "S"))
    if pool:
      return pool
    single = self.environment.get(name, "")
    return (single,) if single else ()

  def primary_key_for_model(self, model_name: str) -> str:
    key_name = self.model_key_names.get(model_name, "")
    return self.primary_key(key_name) if key_name else ""

  def key_pool_for_model(self, model_name: str) -> tuple[str, ...]:
    """Return every frozen key available to the selected model."""
    key_name = self.model_key_names.get(model_name, "")
    return self.key_pool(key_name) if key_name else ()

  def api_base_for_model(self, model_name: str) -> str:
    base_name = self.model_base_names.get(model_name, "")
    return self.environment.get(base_name, "") if base_name else ""

  def _is_local_vllm(self, model_name: str) -> bool:
    """Whether the model is served by the user's own vLLM server."""
    return (
        self.model_transports.get(model_name) == "vllm"
        and self.environment.get(_VLLM_PROFILE_SETTING_NAME) == "local"
    )

  def route_fingerprint_for_model(self, model_name: str) -> str | None:
    """Hash effective non-secret routing selected for one model.

    API keys and credential locators are intentionally absent. So is the
    address of the user's own vLLM server: a rented machine gets a new one
    each time, and a resumed evaluation must still find its stored results.
    What that server serves is recorded with each run.
    """
    route_settings = {}
    api_base = self.api_base_for_model(model_name)
    if self._is_local_vllm(model_name):
      route_settings["vllm_profile"] = "local"
    elif api_base:
      route_settings["api_base"] = api_base.rstrip("/")

    if not route_settings:
      return None
    return _route_settings_fingerprint(route_settings)

  def scoring_route_fingerprint_for_model(self, model_name: str) -> str | None:
    """Hash verifier routing with only reviewed equivalences normalized."""
    try:
      provider = self.model_providers[model_name]
    except KeyError as error:
      raise ValueError(
          f"model was not selected in this credential snapshot: {model_name}"
      ) from error

    route_settings = {}
    api_base = self.api_base_for_model(model_name).rstrip("/")
    if provider == "openai":
      effective_base = api_base or "https://api.openai.com/v1"
      if effective_base in _APPROVED_OPENAI_SCORING_BASE_EQUIVALENCE:
        route_settings["api_base_equivalence"] = _OPENAI_OFFICIAL_SCORING_ROUTE
      else:
        route_settings["api_base"] = effective_base
    elif provider == "anthropic":
      # The default route has no route settings (identity None), and an
      # explicit spelling of the SDK default is equivalent to it. Every other
      # effective base stays exact, so a score recorded under a different
      # base is not reused.
      effective_base = api_base or "https://api.anthropic.com"
      if effective_base not in _APPROVED_ANTHROPIC_SCORING_BASE_EQUIVALENCE:
        route_settings["api_base"] = effective_base
    elif self._is_local_vllm(model_name):
      # As for inference: the address of the user's own server is not part
      # of the route.
      route_settings["vllm_profile"] = "local"
    elif api_base:
      route_settings["api_base"] = api_base

    if provider in {"google", "gemini"}:
      # The public Gemini API is the only Gemini transport. A Vertex AI route
      # is rejected before a snapshot is created, so the verifier identity
      # records this one transport.
      route_settings.update(_gemini_transport_route_settings())

    if not route_settings:
      return None
    return _route_settings_fingerprint(route_settings)

  def view_for_model(self, model_name: str) -> CredentialView:
    try:
      return self.model_views[model_name]
    except KeyError as error:
      raise ValueError(
          f"model was not selected in this credential snapshot: {model_name}"
      ) from error

  def env_files_for_models(
      self,
      model_names: tuple[str, ...] | list[str],
  ) -> tuple[str, ...]:
    """Return immutable env files for the roles hosted by one runtime.

    A Docker runtime can accept more than one ``--env-file``. Keeping the
    already-frozen views separate avoids creating mutable combined files while
    preventing one sample from receiving credentials selected only for other
    cells in the run.
    """
    views = list(
        self.view_for_model(model_name)
        for model_name in dict.fromkeys(model_names)
    )

    env_files = []
    seen_environments = set()
    for view in views:
      environment_identity = tuple(sorted(view.environment.items()))
      if environment_identity in seen_environments:
        continue
      seen_environments.add(environment_identity)
      env_files.append(view.env_file)
    return tuple(env_files)

  def cleanup(self) -> None:
    global _ACTIVE_SNAPSHOT
    if _ACTIVE_SNAPSHOT is self:
      _ACTIVE_SNAPSHOT = None
    shutil.rmtree(self._private_dir, ignore_errors=True)


_ACTIVE_SNAPSHOT: CredentialSnapshot | None = None


def get_active_credential_snapshot() -> CredentialSnapshot | None:
  return _ACTIVE_SNAPSHOT


@contextmanager
def credential_snapshot_scope():
  """Own one runner's snapshot and restore its caller's provider settings.

  The scope must outlive workers and interrupt finalization: their clients
  and containers still depend on the frozen credential files.
  """
  from multiverse.credentials.environment import EnvConfig
  from multiverse.model_registry.model_config import ModelConfig

  global _ACTIVE_SNAPSHOT
  previous = _ACTIVE_SNAPSHOT
  env_loaded = ModelConfig._env_loaded
  environment = dict(os.environ)
  config = {
      name: getattr(EnvConfig, name) for name in EnvConfig.__annotations__
  }
  # A nested invocation must not delete its caller's snapshot on installation.
  _ACTIVE_SNAPSHOT = None
  try:
    for name in VERTEX_RUNTIME_SETTING_NAMES:
      os.environ.pop(name, None)
    yield
  finally:
    current = _ACTIVE_SNAPSHOT
    names = set(_RUNTIME_SETTING_NAMES)
    if current is not None:
      names.update(current.credential_names)
      names.update(current.runtime_setting_names)
      current.cleanup()
    _ACTIVE_SNAPSHOT = previous
    for name in names:
      if name in environment:
        os.environ[name] = environment[name]
      else:
        os.environ.pop(name, None)
    for name, value in config.items():
      setattr(EnvConfig, name, value)
    ModelConfig._env_loaded = env_loaded


def install_credential_snapshot(snapshot: CredentialSnapshot) -> None:
  """Make host-side key resolvers use ``snapshot`` without later fallback."""
  global _ACTIVE_SNAPSHOT
  previous = _ACTIVE_SNAPSHOT
  _ACTIVE_SNAPSHOT = snapshot
  if previous is not None and previous is not snapshot:
    previous.cleanup()

  # Provider SDKs sometimes read process environment directly.  Export the
  # frozen values and remove selected names that were absent at freeze time;
  # this changes only this runner process and its future children.
  for name in snapshot.credential_names:
    if name in snapshot.environment:
      os.environ[name] = snapshot.environment[name]
    else:
      os.environ.pop(name, None)
  runtime_setting_names = set(snapshot.runtime_setting_names)
  if previous is not None:
    runtime_setting_names.update(previous.runtime_setting_names)
  for name in runtime_setting_names:
    if name in snapshot.environment:
      os.environ[name] = snapshot.environment[name]
    else:
      os.environ.pop(name, None)

  from multiverse.credentials.environment import EnvConfig

  EnvConfig.load(Path(snapshot.source_path))


def create_credential_snapshot(
    model_names: list[str] | tuple[str, ...],
    *,
    env_path: str | os.PathLike[str],
    environ: Mapping[str, str] | None = None,
    vllm_profile: str | None = None,
    local_vllm_base: str | None = None,
) -> CredentialSnapshot:
  """Resolve credentials for the selected models exactly once.

  Provider endpoints come from ``.env``. API keys missing from that file
  may come from the process environment.
  Custom model ``api_key_env`` names are accepted after strict
  environment-name validation. `local_vllm_base` is the address of the user's
  own vLLM server (see `local_vllm_api_base`); without it the default address
  is used. It is never read from ``.env`` or the process environment.
  """
  from multiverse.model_registry.model_config import get_model_configuration
  from multiverse.model_registry.model_config import validate_vllm_selection
  from multiverse.model_registry.model_config import VLLM_PROFILE_ENV
  from multiverse.model_registry.provider_contracts import api_provider

  source = Path(env_path).expanduser().resolve()
  file_values = dotenv_values(source) if source.is_file() else {}
  process_values = os.environ if environ is None else environ

  def read(name: str, *, file_only: bool = False) -> str:
    value = (
        file_values.get(name)
        if file_only or name in file_values
        else process_values.get(name, "")
    )
    if value is None:
      return ""
    value = str(value)
    _validate_env_value(name, value)
    return value

  require_vertex_disabled(read)

  # `read` carries the documented .env-over-process precedence, so it must be
  # the only policy input model validation sees; reading ambient state there
  # would reject an explicit `GEMINI_USE_VERTEX=false`.
  selected_vllm_profile = validate_vllm_selection(
      tuple(model_names), vllm_profile, value_for_name=read
  )

  model_key_names: dict[str, str] = {}
  model_base_names: dict[str, str] = {}
  model_providers: dict[str, str] = {}
  model_transports: dict[str, str] = {}
  model_runtime_setting_names: dict[str, set[str]] = {}
  vllm_base_values: dict[str, str] = {}
  normalized_base_names = set(_ANTHROPIC_RUNTIME_SETTING_NAMES)
  selected_key_names: set[str] = set()
  selected_runtime_setting_names = set(_SHARED_RUNTIME_SETTING_NAMES)
  # The CLI resolves operational settings from .env.eval or a CLI option.
  # Private credential files have no say over capacity or logging policy.
  from multiverse.providers.provider_capacity import is_capacity_policy_name

  capacity_policy_names = {
      name for name in process_values if is_capacity_policy_name(name)
  }
  operational_names = (
      set(_SHARED_RUNTIME_SETTING_NAMES)
      | capacity_policy_names
      | {"MULTIVERSE_VLLM_DEPLOYMENT_REPORT"}
  )
  selected_runtime_setting_names.update(capacity_policy_names)
  for model_name in dict.fromkeys(model_names):
    info = get_model_configuration(
        model_name, vllm_profile=selected_vllm_profile
    )
    provider = api_provider(info)
    transport = str(getattr(info, "transport", "native")).lower()
    model_providers[model_name] = provider
    model_transports[model_name] = transport
    is_vllm = transport == "vllm"
    is_litellm_anthropic = provider == "anthropic" and transport == "litellm"
    is_native_anthropic = provider == "anthropic" and transport == "native"
    route_profile = getattr(info, "vllm_profile", None) if is_vllm else None
    if is_vllm and route_profile != selected_vllm_profile:
      raise ValueError(
          f"vLLM profile mismatch for {model_name}: {route_profile!r}"
      )
    key_name = (info.api_key_env or "").strip()
    if not key_name or key_name == "not_needed":
      key_name = _PROVIDER_KEY_NAMES.get(provider, "")
    if key_name:
      if key_name in VERTEX_RUNTIME_SETTING_NAMES:
        raise VertexRoutingUnsupportedError(
            f"{model_name!r} configures api_key_env={key_name!r}: Vertex AI"
            " routing is unsupported"
        )
      _validate_env_value(key_name, "")
      selected_key_names.add(key_name)
      model_key_names[model_name] = key_name
    if provider in {"google", "gemini"}:
      if not key_name:
        raise ValueError(
            f"missing credential configuration for Gemini model: {model_name}"
        )
      if not (_split_key_pool(read(key_name + "S")) or read(key_name)):
        raise ValueError(f"missing credential for {model_name}: {key_name}")
    configured_base_name = getattr(info, "api_base_env", None)
    if isinstance(configured_base_name, str) and configured_base_name.strip():
      configured_base_name = configured_base_name.strip()
      if configured_base_name in VERTEX_RUNTIME_SETTING_NAMES:
        raise VertexRoutingUnsupportedError(
            f"{model_name!r} configures api_base_env={configured_base_name!r}:"
            " Vertex AI routing is unsupported"
        )
      _validate_env_value(configured_base_name, "")
    else:
      configured_base_name = None

    # Match each factory's custom > standard > official endpoint precedence
    # so resume identity describes the route that actually receives requests.
    if is_litellm_anthropic:
      fallback_names = _ANTHROPIC_RUNTIME_SETTING_NAMES
    elif is_native_anthropic or provider == "openai":
      fallback_names = (_PROVIDER_BASE_NAMES[provider],)
    else:
      fallback_names = ()
    if fallback_names:
      provider_base_names = tuple(
          dict.fromkeys((
              *((configured_base_name,) if configured_base_name else ()),
              *fallback_names,
          ))
      )
      normalized_base_names.update(provider_base_names)
      selected_runtime_setting_names.update(provider_base_names)
      base_name = next(
          (
              name
              for name in provider_base_names
              if _normalize_api_base_url(read(name, file_only=True))
          ),
          fallback_names[0],
      )
    else:
      provider_base_names = ()
      base_name = configured_base_name or _PROVIDER_BASE_NAMES.get(provider)
    if is_vllm and (not isinstance(base_name, str) or not base_name.strip()):
      raise ValueError(
          f"missing endpoint configuration for vLLM model: {model_name}"
      )
    if isinstance(base_name, str) and base_name.strip():
      base_name = base_name.strip()
      _validate_env_value(base_name, "")
      selected_runtime_setting_names.add(base_name)
      model_base_names[model_name] = base_name
      if is_vllm:
        base_value = (
            local_vllm_base or DEFAULT_LOCAL_VLLM_BASE
            if route_profile == "local"
            else resolve_vllm_api_base(
                route_profile, base_name, read(base_name, file_only=True)
            )
        )
        if not base_value:
          raise ValueError(
              f"missing runtime setting for {model_name}: {base_name}"
          )
        validate_vllm_base(base_value, route_profile)
        # Freeze the effective endpoint, so the route fingerprint, the
        # preflight, the host clients and the container env files all use
        # the same value whether it was set or defaulted.
        vllm_base_values[base_name] = base_value
    if is_vllm and route_profile == "hosted":
      if not key_name:
        raise ValueError(
            f"missing credential configuration for vLLM model: {model_name}"
        )
      if not (_split_key_pool(read(key_name + "S")) or read(key_name)):
        raise ValueError(f"missing credential for {model_name}: {key_name}")
      selected_runtime_setting_names.update(_HOSTED_VLLM_RUNTIME_SETTING_NAMES)
    elif is_vllm and route_profile == "local":
      selected_runtime_setting_names.update(_LOCAL_VLLM_RUNTIME_SETTING_NAMES)
    runtime_setting_names = set(_SHARED_RUNTIME_SETTING_NAMES)
    if provider == "openai" or key_name == "OPENAI_API_KEY":
      selected_runtime_setting_names.update(_OPENAI_RUNTIME_SETTING_NAMES)
      runtime_setting_names.update(_OPENAI_RUNTIME_SETTING_NAMES)
    if is_litellm_anthropic or is_native_anthropic:
      runtime_setting_names.update(provider_base_names)
    if model_name in model_base_names:
      runtime_setting_names.add(model_base_names[model_name])
    if is_vllm:
      selected_runtime_setting_names.add(VLLM_PROFILE_ENV)
      runtime_setting_names.add(VLLM_PROFILE_ENV)
    model_runtime_setting_names[model_name] = runtime_setting_names

  environment: dict[str, str] = {}
  # Installation must also unset standard-provider keys that were not
  # selected for this run. Otherwise a host SDK can bypass the frozen mapping
  # by reading an inherited process variable directly.
  credential_names: set[str] = set(_GEMINI_ALIASES)
  for standard_key_name in set(_PROVIDER_KEY_NAMES.values()) | set(
      VLLM_UPSTREAM_KEY_NAMES
  ):
    credential_names.update((standard_key_name, standard_key_name + "S"))
  credential_values: list[str] = []

  for key_name in sorted(selected_key_names):
    plural_name = key_name + "S"
    credential_names.update((key_name, plural_name))
    plural_value = read(plural_name)
    singular_value = read(key_name)
    pool = _split_key_pool(plural_value)
    if plural_value:
      environment[plural_name] = plural_value
    # Give SDKs that understand only the singular name the same primary key
    # selected by the benchmark's rotation-aware clients.
    effective_primary = pool[0] if pool else singular_value
    if effective_primary:
      environment[key_name] = effective_primary
    for value in pool or ((singular_value,) if singular_value else ()):
      if value not in credential_values:
        credential_values.append(value)

  gemini_primary = environment.get("GEMINI_API_KEY", "")
  for alias in _GEMINI_ALIASES:
    if gemini_primary:
      environment[alias] = gemini_primary

  for name in sorted(selected_runtime_setting_names):
    if name == VLLM_PROFILE_ENV:
      continue
    if name in operational_names:
      value = process_values.get(name, "")
      _validate_env_value(name, value)
    else:
      value = vllm_base_values.get(name) or read(name, file_only=True)
    if name in normalized_base_names:
      value = _normalize_api_base_url(value)
    if value:
      environment[name] = value
  if selected_vllm_profile is not None:
    environment[VLLM_PROFILE_ENV] = selected_vllm_profile

  private_dir = tempfile.mkdtemp(prefix="multiverse-credential-snapshot-")
  os.chmod(private_dir, 0o700)
  try:
    env_file = _write_environment_file(
        private_dir, "credentials.env", environment
    )
    model_views = {}
    for index, model_name in enumerate(dict.fromkeys(model_names)):
      names = set(model_runtime_setting_names[model_name])
      key_name = model_key_names.get(model_name)
      if key_name:
        names.update((key_name, key_name + "S"))
      if key_name == "GEMINI_API_KEY":
        names.update(_GEMINI_ALIASES)
      view_environment = {
          name: environment[name]
          for name in sorted(names)
          if name in environment
      }
      digest = hashlib.sha256(model_name.encode("utf-8")).hexdigest()[:12]
      view_file = _write_environment_file(
          private_dir,
          f"model-{index:03d}-{digest}.env",
          view_environment,
      )
      model_views[model_name] = CredentialView(
          environment=MappingProxyType(view_environment),
          env_file=view_file,
      )
  except Exception:
    shutil.rmtree(private_dir, ignore_errors=True)
    raise

  snapshot = CredentialSnapshot(
      environment=MappingProxyType(dict(environment)),
      credential_names=tuple(sorted(credential_names)),
      credential_values=tuple(credential_values),
      model_key_names=MappingProxyType(dict(model_key_names)),
      model_base_names=MappingProxyType(dict(model_base_names)),
      model_providers=MappingProxyType(dict(model_providers)),
      model_transports=MappingProxyType(dict(model_transports)),
      runtime_setting_names=tuple(
          sorted(set(_RUNTIME_SETTING_NAMES) | selected_runtime_setting_names)
      ),
      model_views=MappingProxyType(model_views),
      source_path=str(source),
      _private_dir=private_dir,
      env_file=env_file,
  )
  atexit.register(snapshot.cleanup)
  return snapshot
