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

"""Constrained container lifecycle operations for the vLLM boundary.

This module intentionally does not accept HTTP payloads or untyped mappings.  A
trusted controller translates validated, server-owned configuration into a
``ContainerDeploymentSpec`` and a reviewed Docker or Podman adapter turns that
spec into direct argv.  No command string or shell is involved.
"""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Mapping
from collections.abc import Sequence
import copy
from dataclasses import dataclass
from enum import StrEnum
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import tempfile
from types import MappingProxyType
from typing import Any
from typing import Protocol
import uuid

_DOCKER_ID_RE = re.compile(r"[0-9a-f]{64}\Z")
_SHA256_RE = re.compile(r"[0-9a-f]{64}\Z")
_PROFILE_ID_RE = re.compile(r"[a-z0-9](?:[a-z0-9_.-]{0,63})\Z")
_SERVED_NAME_RE = re.compile(r"[a-z0-9](?:[a-z0-9_.-]{0,127})\Z")
_PARSER_RE = re.compile(r"[a-z0-9](?:[a-z0-9_.-]{0,63})\Z")
_GPU_ID_RE = re.compile(
    r"(?:[0-9]{1,3}|GPU-[A-Fa-f0-9-]{16,80}|" r"MIG-[A-Za-z0-9_./-]{16,120})\Z"
)
_DOCKER_SIZE_RE = re.compile(r"([1-9][0-9]*)([kKmMgG]?)\Z")
_CONTAINER_NAME_PREFIX = "multiverse-vllm-"
_LABEL_PREFIX = "com.multiverse.vllm."
_POLICY_VERSION = "1"
_DOCKER_LOG_MAX_FILES = 3
_MODEL_CONTAINER_PATH = "/models/model"
_RUNTIME_CACHE_CONTAINER_PATH = "/var/cache/multiverse-vllm"
_INFERENCE_DIGEST_ENV = "MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256"
_INFERENCE_DIGEST_ENV_PREFIX = _INFERENCE_DIGEST_ENV + "="
_MAX_BODY_ENV = "MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES"
_MAX_BODY_ENV_PREFIX = _MAX_BODY_ENV + "="
_DEPLOYMENT_ID_ENV = "MULTIVERSE_VLLM_DEPLOYMENT_ID"
_DEPLOYMENT_ID_ENV_PREFIX = _DEPLOYMENT_ID_ENV + "="
_PROFILE_HASH_ENV = "MULTIVERSE_VLLM_PROFILE_HASH"
_PROFILE_HASH_ENV_PREFIX = _PROFILE_HASH_ENV + "="
_IMAGE_DIGEST_ENV = "MULTIVERSE_VLLM_IMAGE_DIGEST"
_IMAGE_DIGEST_ENV_PREFIX = _IMAGE_DIGEST_ENV + "="
_PYTORCH_ALLOC_ENV = "PYTORCH_CUDA_ALLOC_CONF"
_PYTORCH_ALLOC_ENV_PREFIX = _PYTORCH_ALLOC_ENV + "="
_DEFAULT_MIDDLEWARE = (
    "multiverse.vllm_deployment.inference_guard.InferenceGuard"
)
_MAX_LOG_TAIL_BYTES = 64 * 1024
_LOG_TAIL_LINES = 400
_FIXED_CACHE_ENV: Mapping[str, str] = MappingProxyType({
    "HOME": f"{_RUNTIME_CACHE_CONTAINER_PATH}/home",
    "XDG_CACHE_HOME": f"{_RUNTIME_CACHE_CONTAINER_PATH}/xdg",
    "HF_HOME": f"{_RUNTIME_CACHE_CONTAINER_PATH}/huggingface",
    "VLLM_CACHE_ROOT": f"{_RUNTIME_CACHE_CONTAINER_PATH}/vllm",
    "TRITON_CACHE_DIR": f"{_RUNTIME_CACHE_CONTAINER_PATH}/triton",
    "TORCHINDUCTOR_CACHE_DIR": f"{_RUNTIME_CACHE_CONTAINER_PATH}/torchinductor",
})
_FIXED_SECURITY_ENV: Mapping[str, str] = MappingProxyType({
    # vLLM enables usage-statistics reporting unless the operator opts out.
    # Serving is intentionally offline after the separately authenticated
    # prefetch phase, so both the vLLM-specific and ecosystem-wide controls are
    # fixed policy rather than inherited operator environment.
    "VLLM_NO_USAGE_STATS": "1",
    "VLLM_DO_NOT_TRACK": "1",
    "DO_NOT_TRACK": "1",
    "HF_HUB_OFFLINE": "1",
    "TRANSFORMERS_OFFLINE": "1",
})

MANAGED_LABEL = _LABEL_PREFIX + "managed"
CONTROLLER_LABEL = _LABEL_PREFIX + "controller"
INSTANCE_LABEL = _LABEL_PREFIX + "instance"
PROFILE_LABEL = _LABEL_PREFIX + "profile"
PROFILE_HASH_LABEL = _LABEL_PREFIX + "profile-hash"
POLICY_LABEL = _LABEL_PREFIX + "policy-version"

_OWNERSHIP_LABEL_KEYS = frozenset({
    MANAGED_LABEL,
    CONTROLLER_LABEL,
    INSTANCE_LABEL,
    PROFILE_LABEL,
    PROFILE_HASH_LABEL,
    POLICY_LABEL,
})

# The container engine needs no benchmark/provider credentials.  Do not inherit
# the controller process environment; a fixed PATH is enough to launch the
# pinned binary and a deterministic locale keeps diagnostics parseable.
MINIMAL_CONTAINER_ENV: Mapping[str, str] = MappingProxyType({
    "PATH": "/usr/bin:/bin",
    "LANG": "C.UTF-8",
    "LC_ALL": "C.UTF-8",
})


class ContainerRuntimeErrorCode(StrEnum):
  """Stable error classes safe for a controller to map to API errors."""

  UNAVAILABLE = "container_runtime_unavailable"
  TIMEOUT = "operation_timeout"
  COMMAND_FAILED = "container_runtime_command_failed"
  INVALID_RESPONSE = "container_runtime_invalid_response"
  CONTRACT_MISMATCH = "container_contract_mismatch"
  OWNERSHIP_CONFLICT = "ownership_conflict"
  NOT_FOUND = "container_not_found"
  AMBIGUOUS = "container_ambiguous"


class ContainerRuntimeError(RuntimeError):
  """A typed, bounded, redacted container-runtime failure."""

  def __init__(
      self,
      code: ContainerRuntimeErrorCode,
      operation: str,
      *,
      diagnostic: str = "",
      exit_code: int | None = None,
  ) -> None:
    self.code = code
    self.operation = operation
    self.diagnostic = _sanitize_diagnostic(diagnostic)
    self.exit_code = exit_code
    detail = f"{code.value}: {operation}"
    if self.diagnostic:
      detail += f": {self.diagnostic}"
    super().__init__(detail)


@dataclass(frozen=True, slots=True)
class ContainerTimeouts:
  create: float = 60.0
  inspect: float = 15.0
  start: float = 30.0
  stop: float = 45.0
  remove: float = 30.0
  discover: float = 15.0

  def __post_init__(self) -> None:
    for name in self.__dataclass_fields__:
      value = getattr(self, name)
      if not isinstance(value, (int, float)) or not (0 < value <= 300):
        raise ValueError(f"{name} timeout must be in (0, 300] seconds")


@dataclass(frozen=True, slots=True)
class ProcessResult:
  """Bounded output from one direct subprocess invocation."""

  returncode: int
  stdout: str = ""
  stderr: str = ""
  timed_out: bool = False
  output_truncated: bool = False


class CommandExecutor(Protocol):
  """Injection point used by no-GPU tests."""

  def run(
      self,
      argv: Sequence[str],
      *,
      env: Mapping[str, str],
      timeout: float,
  ) -> ProcessResult:
    ...


class SubprocessCommandExecutor:
  """Run direct argv with bounded returned diagnostics and no inherited env."""

  def __init__(self, *, capture_limit: int = 256 * 1024) -> None:
    if capture_limit < 4096 or capture_limit > 4 * 1024 * 1024:
      raise ValueError("capture_limit must be between 4 KiB and 4 MiB")
    self._capture_limit = capture_limit

  def run(
      self,
      argv: Sequence[str],
      *,
      env: Mapping[str, str],
      timeout: float,
  ) -> ProcessResult:
    if not argv or not all(isinstance(item, str) and item for item in argv):
      raise ValueError("argv must be a non-empty sequence of non-empty strings")

    # Files, rather than PIPEs, prevent a verbose child from deadlocking or
    # forcing unbounded buffering in the controller process.  Only a bounded
    # tail is returned to callers.
    with (
        tempfile.TemporaryFile() as stdout_file,
        tempfile.TemporaryFile() as stderr_file,
    ):
      try:
        process = subprocess.Popen(
            tuple(argv),
            stdin=subprocess.DEVNULL,
            stdout=stdout_file,
            stderr=stderr_file,
            cwd="/",
            env=dict(env),
            close_fds=True,
            start_new_session=True,
            shell=False,
        )
      except OSError as exc:
        raise ContainerRuntimeError(
            ContainerRuntimeErrorCode.UNAVAILABLE,
            "launch",
            diagnostic=str(exc),
        ) from None

      timed_out = False
      try:
        returncode = process.wait(timeout=timeout)
      except subprocess.TimeoutExpired:
        timed_out = True
        _terminate_process_group(process)
        returncode = process.returncode
        if returncode is None:
          returncode = -signal.SIGKILL

      stdout, stdout_truncated = _read_bounded_tail(
          stdout_file, self._capture_limit
      )
      stderr, stderr_truncated = _read_bounded_tail(
          stderr_file, self._capture_limit
      )
      return ProcessResult(
          returncode=returncode,
          stdout=stdout,
          stderr=stderr,
          timed_out=timed_out,
          output_truncated=stdout_truncated or stderr_truncated,
      )


@dataclass(frozen=True, slots=True)
class ContainerDeploymentSpec:
  """Fully resolved, server-owned inputs for one immutable deployment."""

  controller_id: str
  profile_id: str
  profile_hash: str
  image_ref: str
  image_id: str
  expected_platform: str
  snapshot_path: Path
  runtime_cache_path: Path
  runtime_cache_container_path: str
  gpu_ids: tuple[str, ...]
  host_port: int
  served_model_name: str
  tensor_parallel_size: int
  max_model_len: int
  gpu_memory_utilization: float
  max_num_seqs: int
  max_num_batched_tokens: int
  dtype: str
  quantization: str | None
  disable_custom_all_reduce: bool
  enable_prefix_caching: bool
  stream_interval: int
  language_model_only: bool
  inference_token_sha256: str
  inference_max_body_bytes: int
  shm_size: str
  tmpfs_size: str
  pids_limit: int
  log_max_size: str
  container_port: int = 8000
  user: str = "2000:0"
  enable_auto_tool_choice: bool = False
  tool_call_parser: str | None = None
  reasoning_parser: str | None = None
  pytorch_cuda_alloc_conf: str | None = None
  middleware: str = _DEFAULT_MIDDLEWARE

  def __post_init__(self) -> None:
    _validate_uuid(self.controller_id, "controller_id")
    _validate_identifier(self.profile_id, "profile_id", _PROFILE_ID_RE)
    _validate_identifier(
        self.served_model_name, "served_model_name", _SERVED_NAME_RE
    )
    _validate_digest(self.profile_hash, "profile_hash")
    _validate_image_reference(self.image_ref)
    _validate_image_id(self.image_id)
    if self.expected_platform not in {"linux/amd64", "linux/arm64"}:
      raise ValueError("expected_platform must be a reviewed Linux platform")
    _validate_directory(self.snapshot_path, "snapshot_path")
    _validate_directory(self.runtime_cache_path, "runtime_cache_path")
    _validate_container_path(
        self.runtime_cache_container_path, "runtime_cache_container_path"
    )
    if self.runtime_cache_container_path in (_MODEL_CONTAINER_PATH, "/tmp"):
      raise ValueError("runtime cache destination overlaps a protected mount")
    if not self.gpu_ids:
      raise ValueError("at least one explicit GPU ID is required")
    if len(set(self.gpu_ids)) != len(self.gpu_ids):
      raise ValueError("GPU IDs must be unique")
    for gpu_id in self.gpu_ids:
      if gpu_id.lower() == "all" or not _GPU_ID_RE.fullmatch(gpu_id):
        raise ValueError(f"invalid explicit GPU ID: {gpu_id!r}")
    _validate_port(self.host_port, "host_port")
    _validate_port(self.container_port, "container_port")
    if self.container_port == self.host_port and self.host_port < 1024:
      raise ValueError("privileged port publication is not supported")
    if (
        not isinstance(self.tensor_parallel_size, int)
        or isinstance(self.tensor_parallel_size, bool)
        or self.tensor_parallel_size != len(self.gpu_ids)
    ):
      raise ValueError(
          "tensor_parallel_size must equal the number of explicit GPU IDs"
      )
    for name, value, maximum in (
        ("max_model_len", self.max_model_len, 10_000_000),
        ("max_num_seqs", self.max_num_seqs, 1_000_000),
        (
            "max_num_batched_tokens",
            self.max_num_batched_tokens,
            10_000_000,
        ),
        ("stream_interval", self.stream_interval, 10_000),
    ):
      if (
          not isinstance(value, int)
          or isinstance(value, bool)
          or not (1 <= value <= maximum)
      ):
        raise ValueError(f"{name} must be an integer in [1, {maximum}]")
    if self.max_num_batched_tokens > self.max_model_len:
      raise ValueError("max_num_batched_tokens must not exceed max_model_len")
    if not isinstance(self.gpu_memory_utilization, float) or not (
        0.0 < self.gpu_memory_utilization <= 1.0
    ):
      raise ValueError("gpu_memory_utilization must be a float in (0, 1]")
    if self.dtype != "auto":
      raise ValueError("only the reviewed dtype='auto' profile is supported")
    if self.quantization not in (None, "fp8"):
      raise ValueError("unsupported reviewed quantization mode")
    for name, value in (
        ("disable_custom_all_reduce", self.disable_custom_all_reduce),
        ("enable_prefix_caching", self.enable_prefix_caching),
        ("language_model_only", self.language_model_only),
        ("enable_auto_tool_choice", self.enable_auto_tool_choice),
    ):
      if not isinstance(value, bool):
        raise TypeError(f"{name} must be a boolean")
    _validate_digest(self.inference_token_sha256, "inference_token_sha256")
    if (
        not isinstance(self.inference_max_body_bytes, int)
        or isinstance(self.inference_max_body_bytes, bool)
        or not (384 * 1024 <= self.inference_max_body_bytes <= 1024**3)
    ):
      raise ValueError(
          "inference_max_body_bytes must be between 384 KiB and 1 GiB"
      )
    shm_bytes = _parse_docker_size(self.shm_size, "shm_size")
    tmpfs_bytes = _parse_docker_size(self.tmpfs_size, "tmpfs_size")
    log_bytes = _parse_docker_size(self.log_max_size, "log_max_size")
    if not (64 * 1024 * 1024 <= shm_bytes <= 1024**4):
      raise ValueError("shm_size must be between 64 MiB and 1 TiB")
    if not (1024 * 1024 <= tmpfs_bytes <= 64 * 1024**3):
      raise ValueError("tmpfs_size must be between 1 MiB and 64 GiB")
    if not (64 * 1024 <= log_bytes <= 1024**3):
      raise ValueError("log_max_size must be between 64 KiB and 1 GiB")
    if (
        not isinstance(self.pids_limit, int)
        or isinstance(self.pids_limit, bool)
        or not (32 <= self.pids_limit <= 65535)
    ):
      raise ValueError("pids_limit must be between 32 and 65535")
    if not isinstance(self.user, str) or not re.fullmatch(
        r"[0-9]{1,10}:[0-9]{1,10}", self.user
    ):
      raise ValueError("vLLM user must be an explicit numeric UID:GID")
    uid_text, gid_text = self.user.split(":", 1)
    uid = int(uid_text)
    gid = int(gid_text)
    if uid == 0 or uid > 2**32 - 2 or gid > 2**32 - 2:
      raise ValueError("vLLM must run with a valid non-root UID and GID")
    if self.runtime_cache_container_path != _RUNTIME_CACHE_CONTAINER_PATH:
      raise ValueError("runtime cache container path is fixed by policy")
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", self.middleware):
      raise ValueError("middleware must be an import path")
    if self.tool_call_parser is not None:
      _validate_identifier(
          self.tool_call_parser, "tool_call_parser", _PARSER_RE
      )
    if self.reasoning_parser is not None:
      _validate_identifier(
          self.reasoning_parser, "reasoning_parser", _PARSER_RE
      )
    if self.enable_auto_tool_choice and self.tool_call_parser is None:
      raise ValueError(
          "tool_call_parser is required when auto tool choice is enabled"
      )
    if self.pytorch_cuda_alloc_conf not in (None, "expandable_segments:True"):
      raise ValueError("unsupported PyTorch CUDA allocator configuration")


@dataclass(frozen=True, slots=True)
class DeploymentHandle:
  """Immutable identity required for all subsequent mutations."""

  container_id: str
  instance_id: str
  container_name: str
  controller_id: str
  profile_id: str
  profile_hash: str
  image_ref: str
  image_id: str


@dataclass(frozen=True, slots=True)
class DiscoveredDeployment:
  """Label-derived identity returned by exact-label discovery."""

  container_id: str
  instance_id: str
  container_name: str
  controller_id: str
  profile_id: str
  profile_hash: str
  image_ref: str
  image_id: str
  running: bool


def new_instance_id() -> str:
  """Return a server-generated, non-user-selectable deployment identity."""

  return uuid.uuid4().hex


class DockerRuntime:
  """Create and mutate only completely verified MultiVerse vLLM containers."""

  def __init__(
      self,
      *,
      executor: CommandExecutor | None = None,
      docker_binary: str = "/usr/bin/docker",
      timeouts: ContainerTimeouts | None = None,
      id_factory: Callable[[], str] = new_instance_id,
  ) -> None:
    binary = Path(docker_binary)
    if not binary.is_absolute() or "\x00" in docker_binary:
      raise ValueError("docker_binary must be an absolute path")
    self._docker_binary = str(binary)
    self._executor = executor or SubprocessCommandExecutor()
    self._timeouts = timeouts or ContainerTimeouts()
    self._id_factory = id_factory
    self._subprocess_environment = MINIMAL_CONTAINER_ENV

  @property
  def subprocess_environment(self) -> Mapping[str, str]:
    return self._subprocess_environment

  def _validate_create_spec(self, spec: ContainerDeploymentSpec) -> None:
    del spec

  def _gpu_create_args(self, spec: ContainerDeploymentSpec) -> tuple[str, ...]:
    # Docker's --gpus value is itself parsed as CSV.  Multiple device IDs
    # therefore require literal nested quotes in this argv element; shell
    # quoting is not involved because subprocess receives direct argv.
    return ("--gpus", '"device=' + ",".join(spec.gpu_ids) + '"')

  def _userns_create_args(self) -> tuple[str, ...]:
    return ()

  def _security_opt_arg(self) -> str:
    return "no-new-privileges=true"

  def _log_create_args(self, spec: ContainerDeploymentSpec) -> tuple[str, ...]:
    return (
        "--log-driver",
        "json-file",
        "--log-opt",
        f"max-size={spec.log_max_size}",
        "--log-opt",
        f"max-file={_DOCKER_LOG_MAX_FILES}",
    )

  def build_create_argv(
      self, spec: ContainerDeploymentSpec, instance_id: str
  ) -> tuple[str, ...]:
    """Build direct container-engine argv; useful for review and snapshot tests."""

    _validate_instance_id(instance_id)
    self._validate_create_spec(spec)
    name = _container_name(instance_id)
    labels = _expected_labels(spec, instance_id)
    argv: list[str] = [
        self._docker_binary,
        "create",
        "--pull=never",
        "--name",
        name,
    ]
    for key in sorted(labels):
      argv.extend(("--label", f"{key}={labels[key]}"))
    argv.extend(self._gpu_create_args(spec))
    argv.extend((
        "--network",
        "bridge",
        "--ipc",
        "private",
        "--publish",
        f"127.0.0.1:{spec.host_port}:{spec.container_port}",
        "--shm-size",
        spec.shm_size,
        *self._userns_create_args(),
        "--user",
        spec.user,
        "--workdir",
        spec.runtime_cache_container_path,
        "--cap-drop",
        "ALL",
        "--security-opt",
        self._security_opt_arg(),
        "--read-only",
        "--tmpfs",
        f"/tmp:rw,nosuid,nodev,size={spec.tmpfs_size}",
        "--pids-limit",
        str(spec.pids_limit),
        *self._log_create_args(spec),
        "--restart",
        "no",
        "--mount",
        _mount_arg(spec.snapshot_path, _MODEL_CONTAINER_PATH, readonly=True),
        "--mount",
        _mount_arg(
            spec.runtime_cache_path,
            spec.runtime_cache_container_path,
            readonly=False,
        ),
        "--env",
        f"{_INFERENCE_DIGEST_ENV}={spec.inference_token_sha256}",
        "--env",
        f"{_MAX_BODY_ENV}={spec.inference_max_body_bytes}",
        "--env",
        f"{_DEPLOYMENT_ID_ENV}={instance_id}",
        "--env",
        f"{_PROFILE_HASH_ENV}={spec.profile_hash}",
        "--env",
        f"{_IMAGE_DIGEST_ENV}={spec.image_id}",
    ))
    for name, value in _FIXED_CACHE_ENV.items():
      argv.extend(("--env", f"{name}={value}"))
    for name, value in _FIXED_SECURITY_ENV.items():
      argv.extend(("--env", f"{name}={value}"))
    if spec.pytorch_cuda_alloc_conf is not None:
      argv.extend((
          "--env",
          f"{_PYTORCH_ALLOC_ENV}={spec.pytorch_cuda_alloc_conf}",
      ))
    argv.extend((spec.image_ref, *_server_args(spec)))
    return tuple(argv)

  def create_and_start(self, spec: ContainerDeploymentSpec) -> DeploymentHandle:
    """Create, fully inspect, and only then start one owned container."""

    instance_id = self._id_factory()
    _validate_instance_id(instance_id)
    self._verify_image_contract(spec)
    name = _container_name(instance_id)
    create_result = self._run(
        "create",
        self.build_create_argv(spec, instance_id),
        timeout=self._timeouts.create,
    )
    container_id = create_result.stdout.strip()
    if not _DOCKER_ID_RE.fullmatch(container_id):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "create",
          diagnostic="Docker returned an invalid container ID",
      )

    handle = DeploymentHandle(
        container_id=container_id,
        instance_id=instance_id,
        container_name=name,
        controller_id=spec.controller_id,
        profile_id=spec.profile_id,
        profile_hash=spec.profile_hash,
        image_ref=spec.image_ref,
        image_id=spec.image_id,
    )
    try:
      inspected = self._inspect_json(container_id)
      self._verify_complete_contract(inspected, handle, spec)
    except ContainerRuntimeError:
      # A malformed or foreign object must never be mutated.  If and only if
      # complete ownership labels survived creation, remove the partial object.
      self._remove_failed_create_if_owned(handle)
      raise

    try:
      self._run(
          "start",
          (self._docker_binary, "start", container_id),
          timeout=self._timeouts.start,
      )
    except ContainerRuntimeError:
      self._remove_failed_create_if_owned(handle)
      raise
    return handle

  def inspect_owned(
      self,
      handle: DeploymentHandle,
      spec: ContainerDeploymentSpec | None = None,
  ) -> Mapping[str, Any]:
    """Inspect an immutable ID and verify ownership (and optionally policy)."""

    _validate_handle(handle)
    if spec is not None:
      self._verify_image_contract(spec)
    inspected = self._inspect_json(handle.container_id)
    self._verify_ownership(inspected, handle)
    if spec is not None:
      self._verify_complete_contract(inspected, handle, spec)
    return inspected

  def stop_and_remove(self, handle: DeploymentHandle) -> None:
    """Stop/remove only the immutable ID after verification before each step."""

    inspected = self.inspect_owned(handle)
    running = _running_from_inspect(inspected)
    if running:
      self._run(
          "stop",
          (self._docker_binary, "stop", handle.container_id),
          timeout=self._timeouts.stop,
      )
    # Container configuration is immutable, but inspecting again makes the
    # precondition for *each* destructive Docker operation explicit.
    self.inspect_owned(handle)
    self._run(
        "remove",
        (self._docker_binary, "rm", handle.container_id),
        timeout=self._timeouts.remove,
    )

  def capture_log_tail(self, handle: DeploymentHandle) -> str:
    """Return a bounded redacted tail only after exact ownership validation."""
    self.inspect_owned(handle)
    argv = (
        self._docker_binary,
        "logs",
        "--tail",
        str(_LOG_TAIL_LINES),
        handle.container_id,
    )
    try:
      result = self._executor.run(
          argv,
          env=self._subprocess_environment,
          timeout=self._timeouts.inspect,
      )
    except OSError as exc:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.UNAVAILABLE,
          "logs",
          diagnostic=str(exc),
      ) from None
    if result.timed_out:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.TIMEOUT,
          "logs",
          diagnostic=result.stderr,
          exit_code=result.returncode,
      )
    if result.returncode != 0:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.COMMAND_FAILED,
          "logs",
          diagnostic=result.stderr,
          exit_code=result.returncode,
      )
    combined = result.stdout
    if result.stderr:
      combined = combined + ("\n" if combined else "") + result.stderr
    return _sanitize_diagnostic(combined, limit=_MAX_LOG_TAIL_BYTES)

  def discover_owned(
      self, controller_id: str
  ) -> tuple[DiscoveredDeployment, ...]:
    """Discover by exact labels, then validate every returned full label set."""

    _validate_uuid(controller_id, "controller_id")
    result = self._run(
        "discover",
        (
            self._docker_binary,
            "ps",
            "--all",
            "--no-trunc",
            "--filter",
            f"label={MANAGED_LABEL}=true",
            "--filter",
            f"label={CONTROLLER_LABEL}={controller_id}",
            "--format",
            "{{.ID}}",
        ),
        timeout=self._timeouts.discover,
    )
    ids = tuple(
        line.strip() for line in result.stdout.splitlines() if line.strip()
    )
    if len(ids) != len(set(ids)):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.AMBIGUOUS,
          "discover",
          diagnostic="Docker returned duplicate container IDs",
      )
    deployments: list[DiscoveredDeployment] = []
    for container_id in ids:
      if not _DOCKER_ID_RE.fullmatch(container_id):
        raise ContainerRuntimeError(
            ContainerRuntimeErrorCode.INVALID_RESPONSE,
            "discover",
            diagnostic="Docker returned an invalid container ID",
        )
      inspected = self._inspect_json(container_id)
      deployments.append(
          self._discovered_from_inspect(inspected, controller_id)
      )
    return tuple(deployments)

  def _run(
      self, operation: str, argv: Sequence[str], *, timeout: float
  ) -> ProcessResult:
    if not argv or argv[0] != self._docker_binary:
      raise ValueError("Docker operation must use the configured binary")
    try:
      result = self._executor.run(
          tuple(argv), env=self._subprocess_environment, timeout=timeout
      )
    except ContainerRuntimeError:
      raise
    except OSError as exc:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.UNAVAILABLE,
          operation,
          diagnostic=str(exc),
      ) from None
    if result.timed_out:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.TIMEOUT,
          operation,
          diagnostic=result.stderr,
          exit_code=result.returncode,
      )
    if result.output_truncated:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          operation,
          diagnostic="Docker output exceeded the configured capture bound",
          exit_code=result.returncode,
      )
    if result.returncode != 0:
      code = ContainerRuntimeErrorCode.COMMAND_FAILED
      if operation == "inspect" and self._is_exact_not_found(result.stderr):
        code = ContainerRuntimeErrorCode.NOT_FOUND
      raise ContainerRuntimeError(
          code,
          operation,
          diagnostic=result.stderr,
          exit_code=result.returncode,
      )
    return result

  def _is_exact_not_found(self, stderr: str) -> bool:
    return _is_exact_not_found(stderr)

  def _inspect_json(self, container_id: str) -> Mapping[str, Any]:
    if not _DOCKER_ID_RE.fullmatch(container_id):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "inspect",
          diagnostic="Invalid immutable container ID",
      )
    result = self._run(
        "inspect",
        (self._docker_binary, "inspect", "--type", "container", container_id),
        timeout=self._timeouts.inspect,
    )
    try:
      payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "inspect",
          diagnostic="Docker returned malformed inspect JSON",
      ) from None
    if not isinstance(payload, list) or len(payload) != 1:
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "inspect",
          diagnostic="Docker inspect did not return exactly one object",
      )
    inspected = payload[0]
    if not isinstance(inspected, dict):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "inspect",
          diagnostic="Docker inspect object has the wrong type",
      )
    return self._normalize_inspect(inspected)

  def _verify_image_contract(self, spec: ContainerDeploymentSpec) -> None:
    result = self._run(
        "image_inspect",
        (self._docker_binary, "image", "inspect", spec.image_ref),
        timeout=self._timeouts.inspect,
    )
    try:
      payload = json.loads(result.stdout)
    except (json.JSONDecodeError, TypeError):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "image_inspect",
          diagnostic="Container engine returned malformed image inspect JSON",
      ) from None
    if (
        not isinstance(payload, list)
        or len(payload) != 1
        or not isinstance(payload[0], dict)
    ):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.INVALID_RESPONSE,
          "image_inspect",
          diagnostic="Image inspect did not return exactly one object",
      )
    image = payload[0]
    image_id = image.get("Id")
    if isinstance(image_id, str) and _DOCKER_ID_RE.fullmatch(image_id):
      image_id = "sha256:" + image_id
    expected_os, separator, expected_arch = spec.expected_platform.partition(
        "/"
    )
    if (
        not separator
        or image_id != spec.image_id
        or image.get("Os") != expected_os
        or image.get("Architecture") != expected_arch
    ):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.CONTRACT_MISMATCH,
          "image_contract_check",
          diagnostic="Container image identity or platform does not match",
      )

  def _normalize_inspect(
      self, inspected: Mapping[str, Any]
  ) -> Mapping[str, Any]:
    return inspected

  def _discovered_from_inspect(
      self, inspected: Mapping[str, Any], controller_id: str
  ) -> DiscoveredDeployment:
    return _discovered_from_inspect(inspected, controller_id)

  def _verify_ownership(
      self, inspected: Mapping[str, Any], handle: DeploymentHandle
  ) -> None:
    labels = _labels_from_inspect(inspected)
    expected = {
        MANAGED_LABEL: "true",
        CONTROLLER_LABEL: handle.controller_id,
        INSTANCE_LABEL: handle.instance_id,
        PROFILE_LABEL: handle.profile_id,
        PROFILE_HASH_LABEL: handle.profile_hash,
        POLICY_LABEL: _POLICY_VERSION,
    }
    managed_labels = {
        key: value
        for key, value in labels.items()
        if key.startswith(_LABEL_PREFIX)
    }
    checks = (
        inspected.get("Id") == handle.container_id,
        inspected.get("Name") == "/" + handle.container_name,
        managed_labels == expected,
        inspected.get("Image") == handle.image_id,
        _nested(inspected, "Config", "Image") == handle.image_ref,
    )
    if not all(checks):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
          "ownership_check",
          diagnostic="Container identity or ownership labels do not match",
      )

  def _verify_engine_top_level_contract(
      self,
      inspected: Mapping[str, Any],
      handle: DeploymentHandle,
      spec: ContainerDeploymentSpec,
      mismatches: list[str],
  ) -> None:
    del inspected, handle, spec, mismatches

  def _verify_engine_host_config(
      self,
      host_config: Mapping[str, Any],
      spec: ContainerDeploymentSpec,
      mismatches: list[str],
  ) -> None:
    if _normalized_strings(host_config.get("CapDrop")) != ("ALL",):
      mismatches.append("capabilities")
    if _normalized_strings(host_config.get("SecurityOpt")) not in (
        ("no-new-privileges=true",),
        ("no-new-privileges",),
    ):
      mismatches.append("security_options")
    if host_config.get("Tmpfs") != {
        "/tmp": f"rw,nosuid,nodev,size={spec.tmpfs_size}"
    }:
      mismatches.append("tmpfs")
    if host_config.get("LogConfig") != {
        "Type": "json-file",
        "Config": {
            "max-size": spec.log_max_size,
            "max-file": str(_DOCKER_LOG_MAX_FILES),
        },
    }:
      mismatches.append("logs")
    if not _valid_device_requests(
        host_config.get("DeviceRequests"), spec.gpu_ids
    ):
      mismatches.append("gpus")
    if host_config.get("Binds") not in (None, []):
      # ``--mount`` is represented only in the top-level Mounts list.  An
      # additional ``Binds`` entry here means the exact contract changed.
      mismatches.append("mounts")
    if host_config.get("Devices") not in (None, []):
      mismatches.append("devices")

  def _verify_complete_contract(
      self,
      inspected: Mapping[str, Any],
      handle: DeploymentHandle,
      spec: ContainerDeploymentSpec,
  ) -> None:
    self._verify_ownership(inspected, handle)
    mismatches: list[str] = []
    expected_os = spec.expected_platform.partition("/")[0]
    if inspected.get("Platform") not in {expected_os, spec.expected_platform}:
      mismatches.append("platform")
    self._verify_engine_top_level_contract(inspected, handle, spec, mismatches)

    expected_mounts = {
        (
            str(spec.snapshot_path.resolve(strict=True)),
            _MODEL_CONTAINER_PATH,
            False,
        ),
        (
            str(spec.runtime_cache_path.resolve(strict=True)),
            spec.runtime_cache_container_path,
            True,
        ),
    }
    actual_mounts: set[tuple[str, str, bool]] = set()
    raw_mounts = inspected.get("Mounts")
    if isinstance(raw_mounts, list):
      for mount in raw_mounts:
        if not isinstance(mount, dict) or mount.get("Type") != "bind":
          mismatches.append("mounts")
          continue
        actual_mounts.add(
            (mount.get("Source"), mount.get("Destination"), mount.get("RW"))
        )
    else:
      mismatches.append("mounts")
    if actual_mounts != expected_mounts:
      mismatches.append("mounts")

    host_config = inspected.get("HostConfig")
    config = inspected.get("Config")
    if not isinstance(host_config, dict) or not isinstance(config, dict):
      mismatches.append("inspect_shape")
    else:
      expected_ports = {
          f"{spec.container_port}/tcp": [
              {"HostIp": "127.0.0.1", "HostPort": str(spec.host_port)}
          ]
      }
      if host_config.get("PortBindings") != expected_ports:
        mismatches.append("port_binding")
      if host_config.get("NetworkMode") != "bridge":
        mismatches.append("network")
      if host_config.get("IpcMode") != "private":
        mismatches.append("ipc")
      if host_config.get("Privileged") is not False:
        mismatches.append("privileged")
      if host_config.get("ReadonlyRootfs") is not True:
        mismatches.append("rootfs")
      if host_config.get("CapAdd") not in (None, []):
        mismatches.append("capabilities")
      if host_config.get("PidsLimit") != spec.pids_limit:
        mismatches.append("pids")
      if host_config.get("ShmSize") != _parse_docker_size(
          spec.shm_size, "shm_size"
      ):
        mismatches.append("shm")
      if host_config.get("PublishAllPorts") is not False:
        mismatches.append("port_binding")
      if host_config.get("AutoRemove") is not False:
        mismatches.append("auto_remove")
      restart_policy = host_config.get("RestartPolicy")
      if not isinstance(restart_policy, dict) or restart_policy.get(
          "Name"
      ) not in ("", "no"):
        mismatches.append("restart_policy")
      self._verify_engine_host_config(host_config, spec, mismatches)

      if config.get("User") != spec.user:
        mismatches.append("user")
      if config.get("WorkingDir") != spec.runtime_cache_container_path:
        mismatches.append("working_directory")
      if config.get("Cmd") != list(_server_args(spec)):
        mismatches.append("command")
      if not _valid_container_env(
          config.get("Env"),
          spec.inference_token_sha256,
          spec.inference_max_body_bytes,
          spec.pytorch_cuda_alloc_conf,
          handle.instance_id,
          spec.profile_hash,
          spec.image_id,
      ):
        mismatches.append("environment")

    if mismatches:
      names = ",".join(sorted(set(mismatches)))
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.CONTRACT_MISMATCH,
          "contract_check",
          diagnostic=f"Container contract differs in: {names}",
      )

  def _remove_failed_create_if_owned(self, handle: DeploymentHandle) -> None:
    try:
      inspected = self._inspect_json(handle.container_id)
      self._verify_ownership(inspected, handle)
    except ContainerRuntimeError:
      return
    try:
      self._run(
          "remove",
          (self._docker_binary, "rm", "--force", handle.container_id),
          timeout=self._timeouts.remove,
      )
    except ContainerRuntimeError:
      # Preserve the primary create/start failure.  Reconciliation discovers
      # the exact owned labels on the next controller operation.
      return


class PodmanRuntime(DockerRuntime):
  """Podman/CDI adapter sharing the same ownership lifecycle as Docker.

  Podman is intentionally a second reviewed contract, not a caller-selectable
  binary.  Its environment is derived solely from server-owned service paths,
  and its GPU, logging, user-namespace, and inspect semantics are verified
  separately from Docker's.
  """

  def __init__(
      self,
      *,
      home: Path,
      runtime_dir: Path,
      executor: CommandExecutor | None = None,
      podman_binary: str = "/usr/bin/podman",
      timeouts: ContainerTimeouts | None = None,
      id_factory: Callable[[], str] = new_instance_id,
  ) -> None:
    home = _validate_service_directory(home, "podman_home")
    runtime_dir = _validate_service_directory(runtime_dir, "podman_runtime_dir")
    if home == runtime_dir:
      raise ValueError("Podman home and runtime directories must be distinct")
    super().__init__(
        executor=executor,
        docker_binary=podman_binary,
        timeouts=timeouts,
        id_factory=id_factory,
    )
    self._subprocess_environment = MappingProxyType({
        "PATH": "/usr/bin:/bin",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": os.fspath(home),
        "XDG_RUNTIME_DIR": os.fspath(runtime_dir),
    })

  def _validate_create_spec(self, spec: ContainerDeploymentSpec) -> None:
    if spec.user != "2000:0":
      raise ValueError(
          "Podman keep-id deployments require container user 2000:0"
      )

  def _gpu_create_args(self, spec: ContainerDeploymentSpec) -> tuple[str, ...]:
    return tuple(
        arg
        for gpu_id in spec.gpu_ids
        for arg in ("--device", f"nvidia.com/gpu={gpu_id}")
    )

  def _userns_create_args(self) -> tuple[str, ...]:
    return ("--userns", "keep-id:uid=2000,gid=0")

  def _security_opt_arg(self) -> str:
    return "no-new-privileges"

  def _log_create_args(self, spec: ContainerDeploymentSpec) -> tuple[str, ...]:
    return (
        "--log-driver",
        "k8s-file",
        "--log-opt",
        f"max-size={spec.log_max_size}",
    )

  def _normalize_inspect(
      self, inspected: Mapping[str, Any]
  ) -> Mapping[str, Any]:
    normalized = copy.deepcopy(dict(inspected))
    name = normalized.get("Name")
    if isinstance(name, str) and name and not name.startswith("/"):
      normalized["Name"] = "/" + name
    image_id = normalized.get("Image")
    if isinstance(image_id, str) and re.fullmatch(r"[0-9a-f]{64}", image_id):
      normalized["Image"] = "sha256:" + image_id
    config = normalized.get("Config")
    image_name = normalized.get("ImageName")
    if isinstance(config, dict) and isinstance(image_name, str):
      config["Image"] = image_name
    return normalized

  def _is_exact_not_found(self, stderr: str) -> bool:
    return bool(
        re.fullmatch(
            r"Error: (?:no container with ID|no such container) "
            r"[0-9a-f]{64}(?: found)?: no such container\s*",
            stderr,
            flags=re.IGNORECASE,
        )
    )

  def _verify_engine_top_level_contract(
      self,
      inspected: Mapping[str, Any],
      handle: DeploymentHandle,
      spec: ContainerDeploymentSpec,
      mismatches: list[str],
  ) -> None:
    expected_create = self.build_create_argv(spec, handle.instance_id)
    create_command = _nested(inspected, "Config", "CreateCommand")
    if not _podman_create_command_matches(create_command, expected_create):
      mismatches.append("create_command")

  def _verify_engine_host_config(
      self,
      host_config: Mapping[str, Any],
      spec: ContainerDeploymentSpec,
      mismatches: list[str],
  ) -> None:
    cap_drop = set(_normalized_strings(host_config.get("CapDrop")))
    if cap_drop not in ({"ALL"}, {"CAP_ALL"}):
      mismatches.append("capabilities")
    security_options = set(_normalized_strings(host_config.get("SecurityOpt")))
    if security_options not in (
        {"no-new-privileges"},
        {"no-new-privileges=true"},
    ):
      mismatches.append("security_options")
    if not _podman_tmpfs_matches(host_config.get("Tmpfs"), spec.tmpfs_size):
      mismatches.append("tmpfs")
    if not _podman_log_config_matches(
        host_config.get("LogConfig"), spec.log_max_size
    ):
      mismatches.append("logs")


def _server_args(spec: ContainerDeploymentSpec) -> tuple[str, ...]:
  args: list[str] = [
      _MODEL_CONTAINER_PATH,
      "--served-model-name",
      spec.served_model_name,
      "--host",
      "0.0.0.0",
      "--port",
      str(spec.container_port),
      "--tensor-parallel-size",
      str(spec.tensor_parallel_size),
      "--dtype",
      spec.dtype,
      "--max-model-len",
      str(spec.max_model_len),
      "--gpu-memory-utilization",
      str(spec.gpu_memory_utilization),
      "--max-num-seqs",
      str(spec.max_num_seqs),
      "--max-num-batched-tokens",
      str(spec.max_num_batched_tokens),
  ]
  if spec.quantization is not None:
    args.extend(("--quantization", spec.quantization))
  if spec.disable_custom_all_reduce:
    args.append("--disable-custom-all-reduce")
  if spec.enable_prefix_caching:
    args.append("--enable-prefix-caching")
  args.extend(("--stream-interval", str(spec.stream_interval)))
  if spec.language_model_only:
    args.append("--language-model-only")
  if spec.enable_auto_tool_choice:
    args.append("--enable-auto-tool-choice")
  if spec.tool_call_parser is not None:
    args.extend(("--tool-call-parser", spec.tool_call_parser))
  if spec.reasoning_parser is not None:
    args.extend(("--reasoning-parser", spec.reasoning_parser))
  args.extend((
      "--middleware",
      spec.middleware,
      "--disable-fastapi-docs",
  ))
  return tuple(args)


def _validate_service_directory(path: Path, name: str) -> Path:
  if not isinstance(path, Path) or not path.is_absolute():
    raise ValueError(f"{name} must be an absolute pathlib.Path")
  try:
    resolved = path.resolve(strict=True)
    metadata = path.stat(follow_symlinks=False)
  except OSError:
    raise ValueError(f"{name} must be an existing service directory") from None
  if resolved != path or not stat.S_ISDIR(metadata.st_mode):
    raise ValueError(f"{name} must not contain symlinks")
  if metadata.st_uid != os.geteuid():
    raise ValueError(f"{name} must be owned by the service user")
  if stat.S_IMODE(metadata.st_mode) & 0o022:
    raise ValueError(f"{name} must not be group- or world-writable")
  return resolved


def _podman_create_command_matches(
    value: Any, expected: tuple[str, ...]
) -> bool:
  if not isinstance(value, list) or not all(
      isinstance(item, str) for item in value
  ):
    return False
  if len(value) != len(expected) or value[1:] != list(expected[1:]):
    return False
  return value[0] in {expected[0], Path(expected[0]).name}


def _podman_tmpfs_matches(value: Any, expected_size: str) -> bool:
  if not isinstance(value, dict) or set(value) != {"/tmp"}:
    return False
  options = value["/tmp"]
  if not isinstance(options, str):
    return False
  normalized = set(options.split(","))
  if not {"rw", "nosuid", "nodev"}.issubset(normalized):
    return False
  sizes = [
      item.partition("=")[2] for item in normalized if item.startswith("size=")
  ]
  if len(sizes) != 1:
    return False
  return sizes[0] in {
      expected_size,
      str(_parse_docker_size(expected_size, "tmpfs_size")),
  }


def _podman_log_config_matches(value: Any, expected_size: str) -> bool:
  if not isinstance(value, dict) or value.get("Type") != "k8s-file":
    return False
  config = value.get("Config")
  if not isinstance(config, dict):
    return False
  if set(config) != {"max-size"}:
    return False
  return config["max-size"] in {
      expected_size,
      str(_parse_docker_size(expected_size, "log_max_size")),
  }


def _expected_labels(
    spec: ContainerDeploymentSpec, instance_id: str
) -> dict[str, str]:
  return {
      MANAGED_LABEL: "true",
      CONTROLLER_LABEL: spec.controller_id,
      INSTANCE_LABEL: instance_id,
      PROFILE_LABEL: spec.profile_id,
      PROFILE_HASH_LABEL: spec.profile_hash,
      POLICY_LABEL: _POLICY_VERSION,
  }


def _container_name(instance_id: str) -> str:
  _validate_instance_id(instance_id)
  return _CONTAINER_NAME_PREFIX + instance_id


def _mount_arg(source: Path, destination: str, *, readonly: bool) -> str:
  resolved = str(source.resolve(strict=True))
  # Docker's --mount syntax is comma-delimited and has no portable escaping for
  # commas in source paths.  Reject that operator configuration explicitly.
  if "," in resolved:
    raise ValueError("Docker bind source paths cannot contain commas")
  suffix = ",readonly" if readonly else ""
  return f"type=bind,src={resolved},dst={destination}{suffix}"


def _labels_from_inspect(inspected: Mapping[str, Any]) -> Mapping[str, str]:
  labels = _nested(inspected, "Config", "Labels")
  if not isinstance(labels, dict) or not all(
      isinstance(key, str) and isinstance(value, str)
      for key, value in labels.items()
  ):
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
        "ownership_check",
        diagnostic="Container ownership labels are unavailable",
    )
  return labels


def _discovered_from_inspect(
    inspected: Mapping[str, Any], controller_id: str
) -> DiscoveredDeployment:
  labels = _labels_from_inspect(inspected)
  managed_labels = {
      key: value
      for key, value in labels.items()
      if key.startswith(_LABEL_PREFIX)
  }
  if set(managed_labels) != _OWNERSHIP_LABEL_KEYS:
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
        "discover",
        diagnostic=(
            "Container has an incomplete or extended ownership label set"
        ),
    )
  if (
      managed_labels[MANAGED_LABEL] != "true"
      or managed_labels[CONTROLLER_LABEL] != controller_id
      or managed_labels[POLICY_LABEL] != _POLICY_VERSION
  ):
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
        "discover",
        diagnostic="Container ownership labels do not match this controller",
    )
  container_id = inspected.get("Id")
  image_id = inspected.get("Image")
  image_ref = _nested(inspected, "Config", "Image")
  name = inspected.get("Name")
  instance_id = managed_labels[INSTANCE_LABEL]
  profile_id = managed_labels[PROFILE_LABEL]
  profile_hash = managed_labels[PROFILE_HASH_LABEL]
  try:
    _validate_instance_id(instance_id)
    _validate_identifier(profile_id, "profile_id", _PROFILE_ID_RE)
    _validate_digest(profile_hash, "profile_hash")
    _validate_image_id(image_id)
    _validate_image_reference(image_ref)
  except (TypeError, ValueError) as exc:
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
        "discover",
        diagnostic=str(exc),
    ) from None
  expected_name = _container_name(instance_id)
  if (
      not isinstance(container_id, str)
      or not _DOCKER_ID_RE.fullmatch(container_id)
      or name != "/" + expected_name
  ):
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT,
        "discover",
        diagnostic="Container identity does not match its ownership labels",
    )
  running = _running_from_inspect(inspected)
  return DiscoveredDeployment(
      container_id=container_id,
      instance_id=instance_id,
      container_name=expected_name,
      controller_id=controller_id,
      profile_id=profile_id,
      profile_hash=profile_hash,
      image_ref=image_ref,
      image_id=image_id,
      running=running,
  )


def _running_from_inspect(inspected: Mapping[str, Any]) -> bool:
  state = inspected.get("State")
  if not isinstance(state, dict) or not isinstance(state.get("Running"), bool):
    raise ContainerRuntimeError(
        ContainerRuntimeErrorCode.INVALID_RESPONSE,
        "inspect",
        diagnostic="Container running state is unavailable",
    )
  return state["Running"]


def _valid_device_requests(value: Any, gpu_ids: tuple[str, ...]) -> bool:
  if not isinstance(value, list) or len(value) != 1:
    return False
  request = value[0]
  if not isinstance(request, dict):
    return False
  allowed_keys = {"Driver", "Count", "DeviceIDs", "Capabilities", "Options"}
  if not set(request).issubset(allowed_keys):
    return False
  return (
      request.get("Driver", "") in ("", "nvidia")
      and request.get("Count") in (0, -1)
      and tuple(request.get("DeviceIDs") or ()) == gpu_ids
      and request.get("Capabilities") == [["gpu"]]
      and request.get("Options") in ({}, None)
  )


def _valid_container_env(
    value: Any,
    expected_digest: str,
    expected_max_body_bytes: int,
    expected_pytorch_cuda_alloc_conf: str | None,
    expected_deployment_id: str,
    expected_profile_hash: str,
    expected_image_digest: str,
) -> bool:
  if not isinstance(value, list) or not all(
      isinstance(item, str) for item in value
  ):
    return False
  digest_values = [
      item[len(_INFERENCE_DIGEST_ENV_PREFIX) :]
      for item in value
      if item.startswith(_INFERENCE_DIGEST_ENV_PREFIX)
  ]
  if digest_values != [expected_digest]:
    return False
  max_body_values = [
      item[len(_MAX_BODY_ENV_PREFIX) :]
      for item in value
      if item.startswith(_MAX_BODY_ENV_PREFIX)
  ]
  if max_body_values != [str(expected_max_body_bytes)]:
    return False
  deployment_values = [
      item[len(_DEPLOYMENT_ID_ENV_PREFIX) :]
      for item in value
      if item.startswith(_DEPLOYMENT_ID_ENV_PREFIX)
  ]
  if deployment_values != [expected_deployment_id]:
    return False
  profile_hash_values = [
      item[len(_PROFILE_HASH_ENV_PREFIX) :]
      for item in value
      if item.startswith(_PROFILE_HASH_ENV_PREFIX)
  ]
  if profile_hash_values != [expected_profile_hash]:
    return False
  image_digest_values = [
      item[len(_IMAGE_DIGEST_ENV_PREFIX) :]
      for item in value
      if item.startswith(_IMAGE_DIGEST_ENV_PREFIX)
  ]
  if image_digest_values != [expected_image_digest]:
    return False
  for name, expected in _FIXED_CACHE_ENV.items():
    values = [
        item.partition("=")[2] for item in value if item.startswith(name + "=")
    ]
    if values != [expected]:
      return False
  for name, expected in _FIXED_SECURITY_ENV.items():
    values = [
        item.partition("=")[2] for item in value if item.startswith(name + "=")
    ]
    if values != [expected]:
      return False
  allocator_values = [
      item[len(_PYTORCH_ALLOC_ENV_PREFIX) :]
      for item in value
      if item.startswith(_PYTORCH_ALLOC_ENV_PREFIX)
  ]
  expected_allocator_values = (
      []
      if expected_pytorch_cuda_alloc_conf is None
      else [expected_pytorch_cuda_alloc_conf]
  )
  if allocator_values != expected_allocator_values:
    return False
  secret_name_re = re.compile(
      r"(?:^|_)(?:API_KEY|TOKEN|PASSWORD|SECRET|CREDENTIAL)(?:=|_)", re.I
  )
  for item in value:
    name = item.partition("=")[0]
    if name in {
        _INFERENCE_DIGEST_ENV,
        _MAX_BODY_ENV,
        _DEPLOYMENT_ID_ENV,
        _PROFILE_HASH_ENV,
        _IMAGE_DIGEST_ENV,
        _PYTORCH_ALLOC_ENV,
    }:
      continue
    if secret_name_re.search(name + "="):
      return False
  return True


def _validate_handle(handle: DeploymentHandle) -> None:
  if not isinstance(handle, DeploymentHandle):
    raise TypeError("handle must be a DeploymentHandle")
  if not _DOCKER_ID_RE.fullmatch(handle.container_id):
    raise ValueError("handle contains an invalid container ID")
  _validate_instance_id(handle.instance_id)
  if handle.container_name != _container_name(handle.instance_id):
    raise ValueError("handle contains an invalid container name")
  _validate_uuid(handle.controller_id, "controller_id")
  _validate_identifier(handle.profile_id, "profile_id", _PROFILE_ID_RE)
  _validate_digest(handle.profile_hash, "profile_hash")
  _validate_image_reference(handle.image_ref)
  _validate_image_id(handle.image_id)


def _validate_instance_id(value: str) -> None:
  if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{32}", value):
    raise ValueError("instance_id must be a server-generated UUID hex string")


def _validate_uuid(value: str, name: str) -> None:
  if not isinstance(value, str):
    raise TypeError(f"{name} must be a string")
  try:
    parsed = uuid.UUID(value)
  except (ValueError, AttributeError):
    raise ValueError(f"{name} must be a UUID") from None
  if str(parsed) != value:
    raise ValueError(f"{name} must use canonical UUID form")


def _validate_identifier(
    value: str, name: str, pattern: re.Pattern[str]
) -> None:
  if (
      not isinstance(value, str)
      or not pattern.fullmatch(value)
      or ".." in value
  ):
    raise ValueError(f"{name} is not a safe identifier")


def _validate_digest(value: str, name: str) -> None:
  if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
    raise ValueError(f"{name} must be a lowercase SHA-256 digest")


def _validate_image_reference(value: Any) -> None:
  if not isinstance(value, str):
    raise ValueError("image_ref must be a lowercase digest-pinned reference")
  # Keep runtime validation identical to the strict configuration model,
  # including its support for an explicit registry port.
  from multiverse.vllm_deployment.config import validate_immutable_image_ref

  validate_immutable_image_ref(value)


def _validate_image_id(value: Any) -> None:
  if not isinstance(value, str) or not re.fullmatch(
      r"sha256:[0-9a-f]{64}", value
  ):
    raise ValueError("image_id must be an exact sha256 image ID")


def _validate_directory(value: Path, name: str) -> None:
  if not isinstance(value, Path):
    raise TypeError(f"{name} must be a pathlib.Path")
  raw = str(value)
  if (
      "\x00" in raw
      or "," in raw
      or any(ord(character) < 32 for character in raw)
      or not value.is_absolute()
  ):
    raise ValueError(f"{name} must be an absolute Docker-safe path")
  if not value.is_dir():
    raise ValueError(f"{name} must be an existing directory")
  try:
    value.resolve(strict=True)
  except OSError:
    raise ValueError(f"{name} cannot be resolved") from None


def _validate_container_path(value: str, name: str) -> None:
  if (
      not isinstance(value, str)
      or not value.startswith("/")
      or "\x00" in value
      or "," in value
      or ".." in Path(value).parts
      or value == "/"
  ):
    raise ValueError(f"{name} must be a safe absolute path")


def _validate_port(value: int, name: str) -> None:
  if (
      not isinstance(value, int)
      or isinstance(value, bool)
      or not (1024 <= value <= 65535)
  ):
    raise ValueError(f"{name} must be an unprivileged TCP port")


def _parse_docker_size(value: str, name: str) -> int:
  if not isinstance(value, str):
    raise TypeError(f"{name} must be a string")
  match = _DOCKER_SIZE_RE.fullmatch(value)
  if match is None:
    raise ValueError(f"{name} must be a positive Docker byte size")
  amount = int(match.group(1))
  multiplier = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[
      match.group(2).lower()
  ]
  size = amount * multiplier
  if size > 1024**4:
    raise ValueError(f"{name} is unreasonably large")
  return size


def _normalized_strings(value: Any) -> tuple[str, ...]:
  if value is None:
    return ()
  if not isinstance(value, list) or not all(
      isinstance(item, str) for item in value
  ):
    return ("<invalid>",)
  return tuple(sorted(value))


def _nested(value: Any, *keys: str) -> Any:
  current = value
  for key in keys:
    if not isinstance(current, Mapping):
      return None
    current = current.get(key)
  return current


def _is_exact_not_found(stderr: str) -> bool:
  # This is operation-scoped and deliberately narrow; never use generic
  # substring matching to classify unrelated Docker failures.
  return bool(
      re.fullmatch(
          r"Error: No such (?:object|container): [0-9a-f]{64}\s*",
          stderr,
      )
  )


def _sanitize_diagnostic(value: str, *, limit: int = 2048) -> str:
  if not isinstance(value, str):
    return "invalid diagnostic"
  text = value.replace("\x00", "�")
  patterns = (
      re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;]+"),
      re.compile(
          r"(?i)((?:api[_-]?key|token|password|secret|credential)\s*[=:]\s*)[^\s,;]+"
      ),
      re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@"),
  )
  for pattern in patterns:
    text = pattern.sub(r"\1<redacted>", text)
  encoded = text.encode("utf-8", errors="replace")
  if len(encoded) > limit:
    encoded = encoded[-limit:]
    text = "…" + encoded.decode("utf-8", errors="replace")
  return text.strip()


def _read_bounded_tail(file: Any, limit: int) -> tuple[str, bool]:
  file.seek(0, os.SEEK_END)
  size = file.tell()
  truncated = size > limit
  file.seek(max(0, size - limit))
  data = file.read(limit)
  return data.decode("utf-8", errors="replace"), truncated


def _terminate_process_group(process: subprocess.Popen[Any]) -> None:
  try:
    os.killpg(process.pid, signal.SIGTERM)
  except ProcessLookupError:
    pass
  try:
    process.wait(timeout=2)
    return
  except subprocess.TimeoutExpired:
    pass
  try:
    os.killpg(process.pid, signal.SIGKILL)
  except ProcessLookupError:
    pass
  process.wait()


def hash_inference_token(token: bytes) -> str:
  """Hash a random inference token without retaining it in runtime config."""

  if not isinstance(token, bytes) or len(token) < 32:
    raise ValueError("inference token must contain at least 256 bits")
  return hashlib.sha256(token).hexdigest()
