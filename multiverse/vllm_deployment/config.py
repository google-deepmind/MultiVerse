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

"""Strict configuration primitives for the secured vLLM deployment boundary."""

from __future__ import annotations

from datetime import datetime
from datetime import timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import stat
from typing import Any
from typing import Literal

from pydantic import BaseModel
from pydantic import ConfigDict
from pydantic import Field
from pydantic import field_validator
from pydantic import model_validator
from pydantic import SecretStr

from multiverse.models.model_documents import merge_variant_settings
from multiverse.models.model_documents import model_document_paths
from multiverse.models.model_documents import read_json_object
from multiverse.models.model_documents import read_model_document
from multiverse.models.model_documents import validate_model_document
from multiverse.models.shared_settings import ModelCapabilities
from multiverse.models.shared_settings import ModelGeneration
from multiverse.models.shared_settings import parse_section
from multiverse.models.shared_settings import project_runtime_fields
from multiverse.models.shared_settings import require_full_declaration

PACKAGE_ROOT = Path(__file__).resolve().parent
# API and managed vLLM declarations share the same document directory.
DEFAULT_PROFILES_PATH = PACKAGE_ROOT.parent / "models" / "configs"

_PROFILE_ID_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}\Z")
_SERVED_NAME_RE = re.compile(r"[a-z0-9][a-z0-9._-]{0,127}\Z")
_HF_REPOSITORY_RE = re.compile(
    r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}/" r"[A-Za-z0-9][A-Za-z0-9._-]{0,95}\Z"
)
_FULL_REVISION_RE = re.compile(r"[0-9a-f]{40}\Z")
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TOKEN_RE = re.compile(r"[A-Za-z0-9._~+/-]+={0,}\Z")
_GPU_ID_RE = re.compile(
    r"(?:[0-9]{1,3}|GPU-[A-Fa-f0-9-]{16,80}|" r"MIG-[A-Za-z0-9_./-]{16,120})\Z"
)

MIN_AUTH_TOKEN_CHARACTERS = 43
MAX_TOKEN_FILE_BYTES = 4096


class VllmConfigurationError(ValueError):
  """Raised when deployment configuration cannot be trusted."""


class _FrozenStrictModel(BaseModel):
  model_config = ConfigDict(
      extra="forbid", frozen=True, strict=True, validate_default=True
  )


def validate_profile_id(value: str) -> str:
  """Validate a stable profile identifier safe for labels and path segments."""
  if not isinstance(value, str) or not _PROFILE_ID_RE.fullmatch(value):
    raise ValueError(
        "profile IDs must be 1-64 lowercase ASCII letters, digits, '.', '_',"
        " or '-'"
    )
  if value in {".", ".."} or ".." in value:
    raise ValueError("profile IDs must not contain traversal-like '..'")
  return value


def _absolute_normal_path(value: Any, field_name: str) -> Path:
  if not isinstance(value, (str, Path)):
    raise TypeError(f"{field_name} must be a filesystem path")
  raw = os.fspath(value)
  if not raw or "\x00" in raw or raw.startswith("~"):
    raise ValueError(f"{field_name} must be a non-empty absolute path")
  if any(ord(char) < 32 for char in raw):
    raise ValueError(f"{field_name} contains control characters")
  path = Path(raw)
  if not path.is_absolute() or path == Path("/"):
    raise ValueError(f"{field_name} must be absolute and must not be '/' ")
  if any(part in {".", ".."} for part in path.parts):
    raise ValueError(f"{field_name} must not contain '.' or '..' components")
  if os.path.normpath(raw) != raw:
    raise ValueError(f"{field_name} must be normalized")
  return path


def _validate_image_name(name: str) -> None:
  if not name or name.startswith(("/", "-")) or name.endswith("/"):
    raise ValueError("image repository name is invalid")
  if any(ord(char) < 33 or ord(char) > 126 for char in name):
    raise ValueError("image repository name contains unsafe characters")
  if ".." in name or "//" in name or "@" in name:
    raise ValueError("image repository name contains unsafe separators")

  components = name.split("/")
  for index, component in enumerate(components):
    candidate = component
    if index == 0 and ":" in component:
      host, separator, port = component.rpartition(":")
      if not separator or not port.isdigit() or not (1 <= int(port) <= 65535):
        raise ValueError("image registry port is invalid")
      candidate = host
    if not re.fullmatch(r"[a-z0-9]+(?:[._-][a-z0-9]+)*", candidate):
      raise ValueError("image repository components must be lowercase ASCII")


def validate_immutable_image_ref(value: str) -> str:
  """Require a registry digest or an exact local content-addressed image ID."""
  if isinstance(value, str) and _IMAGE_ID_RE.fullmatch(value):
    return value
  if not isinstance(value, str) or value.count("@") != 1:
    raise ValueError(
        "image_ref must be 'name@sha256:<digest>' or 'sha256:<image-id>'"
    )
  name, digest = value.split("@", 1)
  _validate_image_name(name)
  if not _IMAGE_ID_RE.fullmatch(digest):
    raise ValueError("image_ref must use a full lowercase sha256 digest")
  return value


class ModelProfile(_FrozenStrictModel):
  """Reviewed, non-secret vLLM behavior for one immutable model snapshot."""

  repository: str
  revision: str
  served_model_name: str
  tensor_parallel_size: int = Field(ge=1, le=64)
  max_model_len: int = Field(ge=1, le=10_000_000)
  gpu_memory_utilization: float = Field(gt=0.0, le=1.0)
  max_num_seqs: int = Field(ge=1, le=1_000_000)
  max_num_batched_tokens: int = Field(ge=1, le=10_000_000)
  dtype: Literal["auto"]
  quantization: Literal["fp8"] | None = None
  disable_custom_all_reduce: bool
  enable_prefix_caching: bool
  stream_interval: int = Field(ge=1, le=10_000)
  language_model_only: bool
  enable_auto_tool_choice: bool
  tool_call_parser: Literal["hermes", "qwen3_xml", "qwen3_coder"] | None = None
  reasoning_parser: Literal["deepseek_r1", "qwen3"] | None = None
  pytorch_cuda_alloc_conf: Literal["expandable_segments:True"] | None = None

  @field_validator("repository")
  @classmethod
  def _repository_is_safe(cls, value: str) -> str:
    if not _HF_REPOSITORY_RE.fullmatch(value):
      raise ValueError("repository must be an exact 'owner/model' identifier")
    if ".." in value:
      raise ValueError("repository must not contain traversal-like '..'")
    return value

  @field_validator("revision")
  @classmethod
  def _revision_is_full_commit(cls, value: str) -> str:
    if not _FULL_REVISION_RE.fullmatch(value):
      raise ValueError("revision must be a full 40-character lowercase commit")
    return value

  @field_validator("served_model_name")
  @classmethod
  def _served_name_is_safe(cls, value: str) -> str:
    if not _SERVED_NAME_RE.fullmatch(value) or ".." in value:
      raise ValueError("served_model_name contains unsafe characters")
    return value

  @model_validator(mode="after")
  def _parser_contract_is_coherent(self) -> "ModelProfile":
    if self.enable_auto_tool_choice and self.tool_call_parser is None:
      raise ValueError(
          "tool_call_parser is required when auto tool choice is enabled"
      )
    if not self.enable_auto_tool_choice and self.tool_call_parser is not None:
      raise ValueError(
          "tool_call_parser must be absent when auto tool choice is disabled"
      )
    if self.max_num_batched_tokens > self.max_model_len:
      raise ValueError("max_num_batched_tokens must not exceed max_model_len")
    return self


class ProfileRegistry(_FrozenStrictModel):
  """Deployment-only projection; client settings belong to model generation."""

  schema_version: Literal[1]
  profiles: dict[str, ModelProfile]

  @field_validator("profiles", mode="before")
  @classmethod
  def _profiles_are_a_mapping(cls, value: Any) -> Any:
    if type(value) is not dict:
      raise ValueError("profiles must be a JSON object")
    return value

  @model_validator(mode="after")
  def _profiles_are_unique(self) -> "ProfileRegistry":
    served_names: set[str] = set()
    for profile_id, profile in self.profiles.items():
      validate_profile_id(profile_id)
      if profile.served_model_name in served_names:
        raise ValueError("served_model_name values must be unique")
      served_names.add(profile.served_model_name)
    return self

  def profile_hash(self, profile_id: str) -> str:
    """Return the canonical SHA-256 identity of one named profile."""
    validate_profile_id(profile_id)
    try:
      profile = self.profiles[profile_id]
    except KeyError as exc:
      raise VllmConfigurationError(f"unknown profile: {profile_id}") from exc
    canonical = json.dumps(
        {
            "profile_id": profile_id,
            "profile": profile.model_dump(mode="json"),
            "schema_version": self.schema_version,
        },
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("ascii")
    return hashlib.sha256(canonical).hexdigest()


class ServerProfileRuntime(_FrozenStrictModel):
  """GPU-host-owned runtime and resource choices for one model profile."""

  gpu_ids: tuple[str, ...]
  shared_memory_bytes: int = Field(ge=64 * 1024 * 1024, le=1024**4)
  tmpfs_bytes: int = Field(ge=1024 * 1024, le=64 * 1024**3)
  pids_limit: int = Field(ge=32, le=65535)
  log_max_size_bytes: int = Field(ge=64 * 1024, le=1024**3)
  inference_max_body_bytes: int = Field(ge=384 * 1024, le=1024**3)
  startup_timeout_seconds: int = Field(ge=30, le=7200)

  @field_validator("gpu_ids", mode="before")
  @classmethod
  def _gpu_ids_are_an_array(cls, value: Any) -> tuple[Any, ...]:
    if not isinstance(value, (list, tuple)) or not value:
      raise ValueError("gpu_ids must be a non-empty array")
    return tuple(value)

  @field_validator("gpu_ids")
  @classmethod
  def _gpu_ids_are_explicit(cls, value: tuple[str, ...]) -> tuple[str, ...]:
    if len(set(value)) != len(value):
      raise ValueError("gpu_ids must be unique")
    for gpu_id in value:
      if not _GPU_ID_RE.fullmatch(gpu_id) or gpu_id.lower() == "all":
        raise ValueError(f"invalid explicit GPU ID: {gpu_id!r}")
    return value


class ServerConfig(_FrozenStrictModel):
  """Trusted GPU-host configuration.  No field is accepted from HTTP."""

  schema_version: Literal[1]
  container_engine: Literal["docker", "podman"]
  image_ref: str
  expected_image_id: str
  expected_platform: Literal["linux/amd64", "linux/arm64"]
  model_root: Path
  runtime_cache_root: Path
  state_dir: Path
  controller_id_file: Path
  state_file: Path
  lock_file: Path
  control_token_file: Path
  inference_token_file: Path
  hf_token_file: Path | None = None
  podman_home: Path | None = None
  podman_runtime_dir: Path | None = None
  controller_host: Literal["127.0.0.1"]
  controller_port: int = Field(ge=1024, le=65535)
  inference_host: Literal["127.0.0.1"]
  inference_port: int = Field(ge=1024, le=65535)
  container_port: int = Field(ge=1024, le=65535)
  profiles: dict[str, ServerProfileRuntime]

  @field_validator("image_ref")
  @classmethod
  def _image_ref_is_immutable(cls, value: str) -> str:
    return validate_immutable_image_ref(value)

  @field_validator("expected_image_id")
  @classmethod
  def _image_id_is_full_digest(cls, value: str) -> str:
    if not _IMAGE_ID_RE.fullmatch(value):
      raise ValueError("expected_image_id must be a full sha256 image ID")
    return value

  @field_validator(
      "model_root",
      "runtime_cache_root",
      "state_dir",
      "controller_id_file",
      "state_file",
      "lock_file",
      "control_token_file",
      "inference_token_file",
      "hf_token_file",
      "podman_home",
      "podman_runtime_dir",
      mode="before",
  )
  @classmethod
  def _paths_are_absolute_and_normal(cls, value: Any, info: Any) -> Path | None:
    if value is None and info.field_name in {
        "hf_token_file",
        "podman_home",
        "podman_runtime_dir",
    }:
      return None
    return _absolute_normal_path(value, info.field_name)

  @field_validator("profiles", mode="before")
  @classmethod
  def _runtime_profiles_are_a_mapping(cls, value: Any) -> Any:
    if type(value) is not dict or not value:
      raise ValueError("profiles must be a non-empty JSON object")
    for profile_id in value:
      validate_profile_id(profile_id)
    return value

  @model_validator(mode="after")
  def _server_values_do_not_alias(self) -> "ServerConfig":
    if self.image_ref.startswith("sha256:") and not hmac.compare_digest(
        self.image_ref, self.expected_image_id
    ):
      raise ValueError(
          "a local image_ref must equal the expected local image ID"
      )
    if self.controller_port == self.inference_port:
      raise ValueError("controller and inference host ports must differ")

    identity_paths = {
        self.controller_id_file,
        self.state_file,
        self.lock_file,
        self.control_token_file,
        self.inference_token_file,
    }
    if len(identity_paths) != 5:
      raise ValueError(
          "state, lock, identity, and token paths must be distinct"
      )
    if self.hf_token_file is not None and self.hf_token_file in identity_paths:
      raise ValueError("the Hugging Face token path must be separate")

    if self.container_engine == "podman":
      if self.podman_home is None or self.podman_runtime_dir is None:
        raise ValueError(
            "podman_home and podman_runtime_dir are required for Podman"
        )
    elif self.podman_home is not None or self.podman_runtime_dir is not None:
      raise ValueError("Podman paths must be absent when Docker is selected")

    state_files = (
        self.controller_id_file,
        self.state_file,
        self.lock_file,
    )
    if any(path.parent != self.state_dir for path in state_files):
      raise ValueError(
          "controller identity, state, and lock files must be direct children"
          " of state_dir"
      )

    roots = tuple(
        path
        for path in (
            self.model_root,
            self.runtime_cache_root,
            self.state_dir,
            self.podman_home,
            self.podman_runtime_dir,
        )
        if path is not None
    )
    for index, root in enumerate(roots):
      for other in roots[index + 1 :]:
        if root.is_relative_to(other) or other.is_relative_to(root):
          raise ValueError(
              "model, runtime-cache, state, and Podman roots must not overlap"
          )
    for token_path in (
        self.control_token_file,
        self.inference_token_file,
        self.hf_token_file,
    ):
      if token_path is None:
        continue
      for protected_root in roots:
        if token_path.is_relative_to(protected_root):
          raise ValueError(
              "token files must not be beneath runtime service roots"
          )
    podman_paths = tuple(
        path
        for path in (self.podman_home, self.podman_runtime_dir)
        if path is not None
    )
    for podman_path in podman_paths:
      if podman_path in identity_paths:
        raise ValueError("Podman paths must not alias controller state files")
    return self


class LoadedServerTokens(_FrozenStrictModel):
  """In-memory control-plane tokens whose repr never exposes their values."""

  control: SecretStr
  inference: SecretStr


class ProfileRuntime(_FrozenStrictModel):
  """A model profile paired with its trusted server-owned resource profile."""

  profile_id: str
  profile_hash: str
  model: ModelProfile
  runtime: ServerProfileRuntime

  @field_validator("profile_id")
  @classmethod
  def _profile_id_is_safe(cls, value: str) -> str:
    return validate_profile_id(value)

  @field_validator("profile_hash")
  @classmethod
  def _profile_hash_is_sha256(cls, value: str) -> str:
    if not re.fullmatch(r"[0-9a-f]{64}", value):
      raise ValueError("profile_hash must be a lowercase SHA-256 digest")
    return value


def _load_json(path: Path) -> dict[str, Any]:
  try:
    return read_json_object(path)
  except (OSError, ValueError) as exc:
    raise VllmConfigurationError(f"{path}: {exc}") from exc


def validate_vllm_client_settings(
    generation: ModelGeneration, capabilities: ModelCapabilities
) -> None:
  """Reject request settings the OpenAI-compatible vLLM client cannot use."""
  if (
      generation.default_temperature is not None
      and not 0 <= generation.default_temperature <= 2
  ):
    raise ValueError("generation.default_temperature must be between 0 and 2")
  if generation.thinking_level is not None and not (
      capabilities.supports_thinking
  ):
    raise ValueError(
        "generation.thinking_level requires capabilities.supports_thinking"
    )
  # A thinking model declares how much it thinks (there is no default).
  supported = {"thinking_level", "default_temperature"}
  for field, definition in ModelGeneration.__dataclass_fields__.items():
    if (
        field not in supported
        and getattr(generation, field) != definition.default
    ):
      raise ValueError(
          f"generation.{field}: not supported by the vllm transport"
      )
  # The Anthropic thinking request shapes do not exist on this transport.
  for field in (
      "thinking_contract",
      "thinking_effort_with_manual_budget",
      "adaptive_thinking_required",
  ):
    definition = ModelCapabilities.__dataclass_fields__[field]
    if getattr(capabilities, field) != definition.default:
      raise ValueError(
          f"capabilities.{field}: not supported by the vllm transport"
      )


def validate_model_deployment(
    deployment: dict | None,
    name: str,
    generation: ModelGeneration,
    capabilities: ModelCapabilities,
) -> tuple[str, ModelProfile]:
  """Check deployment and transport limits after shared section validation."""
  if not isinstance(deployment, dict):
    raise ValueError("deployment: vllm registrations require an object")
  deployment = dict(deployment)
  profile_id = validate_profile_id(deployment.pop("profile_id", None))
  if "served_model_name" in deployment:
    raise ValueError("deployment.served_model_name: use the model's name field")
  try:
    profile = ModelProfile.model_validate(
        {**deployment, "served_model_name": name}
    )
  except ValueError as exc:
    raise ValueError(f"deployment: {exc}") from exc
  validate_vllm_client_settings(generation, capabilities)
  for field in ("context_window", "max_input_tokens", "max_output_tokens"):
    value = getattr(capabilities, field)
    if value is not None and value > profile.max_model_len:
      raise ValueError(
          f"capabilities.{field} must not exceed deployment.max_model_len"
      )
  if profile.language_model_only and any(
      mode != "text" for mode in capabilities.input_modalities or ()
  ):
    raise ValueError(
        "capabilities.input_modalities conflicts with"
        " deployment.language_model_only"
    )
  return profile_id, profile


def model_deployment(data: dict) -> tuple[str, ModelProfile]:
  """Project a decoded document without importing the evaluation registry."""
  generation = parse_section("generation", data.get("generation", {}))
  # Same explicit-declaration contract as the evaluation registry's reader.
  require_full_declaration(data)
  capabilities = parse_section("capabilities", data.get("capabilities", {}))
  project_runtime_fields(
      capabilities,
      generation,
      parse_section("pricing", data["pricing"]) if "pricing" in data else None,
      parse_section("metadata", data.get("metadata", {})),
      parse_section("advanced", data.get("advanced", {})),
      provider="vllm",
      name=data.get("name"),
  )
  profile_id, profile = validate_model_deployment(
      data.get("deployment"), data["name"], generation, capabilities
  )
  variants = data.get("variants", {})
  if not isinstance(variants, dict):
    raise ValueError("variants: expected an object")
  for alias, overrides in variants.items():
    if not isinstance(overrides, dict):
      raise ValueError(f"variants.{alias}: expected an object")
    if set(overrides) & {
        "deployment",
        "alias",
        "name",
        "provider",
    }:
      raise ValueError(
          f"variants.{alias}: cannot override deployment or identity fields"
      )
    merged = merge_variant_settings(data, overrides)
    merged["variants"] = {}
    try:
      model_deployment(validate_model_document(merged))
    except (ValueError, TypeError) as exc:
      raise ValueError(f"variants.{alias}: {exc}") from exc
  return profile_id, profile


def load_profile_registry(
    path: Path = DEFAULT_PROFILES_PATH,
) -> ProfileRegistry:
  """Project managed deployments from the common model directory."""
  path = _absolute_normal_path(path, "profiles_path")
  profiles = {}
  sources = {}
  try:
    for model_path in model_document_paths(path):
      try:
        data = read_model_document(model_path)
        if "provider" not in data and "profile_id" in data:
          raise ValueError(
              "a flat vLLM profile is not supported; declare it as a model"
              ' file with provider "vllm" and a deployment section'
          )
        if data.get("provider") != "vllm" or "deployment" not in data:
          continue
        profile_id, profile = model_deployment(data)
        if profile_id in profiles:
          raise ValueError(
              "duplicate deployment.profile_id; also defined in"
              f" {sources[profile_id]}"
          )
        profiles[profile_id] = profile
        sources[profile_id] = model_path
      except (OSError, ValueError, TypeError) as exc:
        raise ValueError(f"{model_path}: {exc}") from exc
    return ProfileRegistry(schema_version=1, profiles=profiles)
  except (OSError, ValueError, TypeError) as exc:
    raise VllmConfigurationError(str(exc)) from exc


def load_server_config(
    path: Path, registry: ProfileRegistry | None = None
) -> ServerConfig:
  """Load server-owned configuration and optionally bind it to profiles."""
  path = _absolute_normal_path(path, "server_config_path")
  try:
    config = ServerConfig.model_validate(_load_json(path))
    if registry is not None:
      validate_server_config_profiles(config, registry)
    return config
  except VllmConfigurationError:
    raise
  except Exception as exc:
    raise VllmConfigurationError("invalid vLLM server configuration") from exc


def validate_server_config_profiles(
    config: ServerConfig, registry: ProfileRegistry
) -> None:
  """Require configured profiles to be known with coherent GPU topology."""
  configured = set(config.profiles)
  committed = set(registry.profiles)
  if not configured.issubset(committed):
    unknown = sorted(configured - committed)
    raise VllmConfigurationError(
        f"server configuration contains unknown profiles: {unknown}"
    )
  for profile_id, runtime in config.profiles.items():
    required = registry.profiles[profile_id].tensor_parallel_size
    if len(runtime.gpu_ids) != required:
      raise VllmConfigurationError(
          f"{profile_id} requires exactly {required} explicit GPU ID(s)"
      )


def resolve_profile_runtime(
    profile_id: str,
    registry: ProfileRegistry,
    config: ServerConfig,
) -> ProfileRuntime:
  """Resolve one known HTTP profile ID into server-owned immutable settings."""
  validate_profile_id(profile_id)
  validate_server_config_profiles(config, registry)
  try:
    profile = registry.profiles[profile_id]
    runtime = config.profiles[profile_id]
  except KeyError as exc:
    raise VllmConfigurationError(f"unknown profile: {profile_id}") from exc
  return ProfileRuntime(
      profile_id=profile_id,
      profile_hash=registry.profile_hash(profile_id),
      model=profile,
      runtime=runtime,
  )


def _open_no_symlink(path: Path) -> int:
  """Open an absolute file while refusing symlinks in every path component."""
  if not path.is_absolute() or path.name in {"", ".", ".."}:
    raise VllmConfigurationError("secret path must be an absolute file path")
  flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
  nofollow = getattr(os, "O_NOFOLLOW", 0)
  directory = getattr(os, "O_DIRECTORY", 0)
  parent_fd = os.open("/", flags | directory)
  try:
    for component in path.parts[1:-1]:
      next_fd = os.open(
          component, flags | directory | nofollow, dir_fd=parent_fd
      )
      os.close(parent_fd)
      parent_fd = next_fd
    return os.open(path.name, flags | nofollow, dir_fd=parent_fd)
  except OSError as exc:
    raise VllmConfigurationError("cannot securely open secret file") from exc
  finally:
    os.close(parent_fd)


def read_token_file(
    path: Path, *, minimum_characters: int = MIN_AUTH_TOKEN_CHARACTERS
) -> SecretStr:
  """Read a protected regular token file without following any symlink."""
  path = _absolute_normal_path(path, "token_file")
  fd = _open_no_symlink(path)
  try:
    metadata = os.fstat(fd)
    if not stat.S_ISREG(metadata.st_mode):
      raise VllmConfigurationError("token file must be a regular file")
    if metadata.st_uid != os.geteuid():
      raise VllmConfigurationError(
          "token file must be owned by the service user"
      )
    if stat.S_IMODE(metadata.st_mode) & 0o077:
      raise VllmConfigurationError(
          "token file must have owner-only permissions"
      )
    if metadata.st_size > MAX_TOKEN_FILE_BYTES:
      raise VllmConfigurationError("token file is unexpectedly large")
    value = os.read(fd, MAX_TOKEN_FILE_BYTES + 1)
  finally:
    os.close(fd)

  value = value.rstrip(b"\r\n")
  if len(value) < minimum_characters:
    raise VllmConfigurationError(
        f"token must contain at least {minimum_characters} characters"
    )
  try:
    decoded = value.decode("ascii")
  except UnicodeDecodeError as exc:
    raise VllmConfigurationError("token must contain printable ASCII") from exc
  if not _TOKEN_RE.fullmatch(decoded):
    raise VllmConfigurationError(
        "token contains characters unsafe for bearer auth"
    )
  return SecretStr(decoded)


def load_server_tokens(config: ServerConfig) -> LoadedServerTokens:
  """Load distinct, protected control and inference credentials."""
  control = read_token_file(config.control_token_file)
  inference = read_token_file(config.inference_token_file)
  if hmac.compare_digest(
      control.get_secret_value(), inference.get_secret_value()
  ):
    raise VllmConfigurationError(
        "control and inference credentials must be distinct"
    )
  return LoadedServerTokens(control=control, inference=inference)


def utc_now_iso() -> str:
  """Return a canonical UTC timestamp for non-secret deployment manifests."""
  return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
