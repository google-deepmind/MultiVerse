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

"""Authenticated, profile-only controller for one local vLLM deployment.

The HTTP layer deliberately accepts only a committed profile identifier.  All
container, model, filesystem, GPU, port, and resource values are resolved from
server-owned configuration before they reach the injected runtime.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
import fcntl
import hmac
import json
import os
from pathlib import Path
import re
import stat
import threading
import time
from typing import Any
from typing import Protocol
import uuid

from flask import Flask
from flask import jsonify
from flask import request
import requests
from werkzeug.exceptions import HTTPException
from werkzeug.exceptions import RequestEntityTooLarge

from multiverse.vllm_deployment.config import DEFAULT_PROFILES_PATH
from multiverse.vllm_deployment.config import load_profile_registry
from multiverse.vllm_deployment.config import load_server_config
from multiverse.vllm_deployment.config import load_server_tokens
from multiverse.vllm_deployment.config import LoadedServerTokens
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import ProfileRuntime
from multiverse.vllm_deployment.config import resolve_profile_runtime
from multiverse.vllm_deployment.config import ServerConfig

POLICY_VERSION = "1"
CONTROLLER_MAX_BODY_BYTES = 16 * 1024
READINESS_MAX_RESPONSE_BYTES = 64 * 1024
DIAGNOSTIC_MAX_BYTES = 64 * 1024
DIAGNOSTICS_DIRECTORY_NAME = "diagnostics"
_INSTANCE_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_BEARER_RE = re.compile(r"Bearer ([A-Za-z0-9._~+/-]+={0,})\Z")
_DIAGNOSTIC_SECRET_PATTERNS = (
    re.compile(r"(?i)(authorization\s*:\s*bearer\s+)[^\s,;]+"),
    re.compile(
        r"(?i)((?:api[_-]?key|token|password|secret|credential)"
        r"\s*[=:]\s*)[^\s,;]+"
    ),
    re.compile(r"(?i)(https?://)[^/@\s:]+:[^/@\s]+@"),
)


class ControllerInitializationError(RuntimeError):
  """Raised when local controller state cannot be trusted at startup."""


class ControllerError(RuntimeError):
  """A stable public error with no runtime diagnostic or secret material."""

  def __init__(self, code: str, http_status: int) -> None:
    self.code = code
    self.http_status = http_status
    super().__init__(code)


class ReadinessKind(StrEnum):
  READY = "ready"
  NOT_READY = "not_ready"
  IDENTITY_MISMATCH = "identity_mismatch"
  UNAUTHORIZED = "unauthorized"


class ReadinessProbe(Protocol):

  def check(
      self,
      *,
      url: str,
      token: str,
      expected_model: str,
      timeout_seconds: float,
  ) -> ReadinessKind:
    ...


class ContainerRuntime(Protocol):

  def create_and_start(self, spec: Any) -> Any:
    ...

  def inspect_owned(
      self, handle: Any, spec: Any | None = None
  ) -> Mapping[str, Any]:
    ...

  def stop_and_remove(self, handle: Any) -> None:
    ...

  def capture_log_tail(self, handle: Any) -> str:
    ...

  def discover_owned(self, controller_id: str) -> tuple[Any, ...]:
    ...


SpecFactory = Callable[
    [ProfileRuntime, ServerConfig, str, str],
    Any,
]
HandleFactory = Callable[[Any], Any]


class RequestsReadinessProbe:
  """Bounded, proxy-free identity probe for the guarded inference plane."""

  def __init__(self, session: requests.Session | None = None) -> None:
    self._session = session or requests.Session()
    self._session.trust_env = False

  def check(
      self,
      *,
      url: str,
      token: str,
      expected_model: str,
      timeout_seconds: float,
  ) -> ReadinessKind:
    try:
      response = self._session.get(
          url,
          headers={"Authorization": f"Bearer {token}"},
          timeout=(min(2.0, timeout_seconds), timeout_seconds),
          allow_redirects=False,
          stream=True,
      )
    except requests.RequestException:
      return ReadinessKind.NOT_READY
    try:
      if response.status_code in (401, 403):
        return ReadinessKind.UNAUTHORIZED
      if response.status_code != 200:
        return ReadinessKind.NOT_READY
      raw = _read_bounded_response(response, READINESS_MAX_RESPONSE_BYTES)
      payload = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
    except (ValueError, UnicodeError):
      return ReadinessKind.NOT_READY
    finally:
      response.close()
    if type(payload) is not dict or type(payload.get("data")) is not list:
      return ReadinessKind.NOT_READY
    identities: list[str] = []
    for item in payload["data"]:
      if type(item) is not dict or type(item.get("id")) is not str:
        return ReadinessKind.NOT_READY
      identities.append(item["id"])
    if identities == [expected_model]:
      return ReadinessKind.READY
    return ReadinessKind.IDENTITY_MISMATCH


@dataclass(slots=True)
class _ActiveDeployment:
  handle: Any
  spec: Any
  profile: ProfileRuntime
  state: str
  started_at_epoch: float
  started_at_monotonic: float
  failure_code: str | None = None
  exit_code: int | None = None
  oom_killed: bool | None = None
  diagnostic_captured: bool = False


def _read_bounded_response(response: requests.Response, limit: int) -> bytes:
  header = response.headers.get("Content-Length")
  if header is not None:
    try:
      length = int(header)
      if length < 0 or length > limit:
        raise ValueError("response_too_large")
    except ValueError as exc:
      raise ValueError("invalid_content_length") from exc
  data = bytearray()
  for chunk in response.iter_content(chunk_size=8192):
    data.extend(chunk)
    if len(data) > limit:
      raise ValueError("response_too_large")
  return bytes(data)


def _reject_duplicate_pairs(
    pairs: list[tuple[str, Any]],
) -> dict[str, Any]:
  value: dict[str, Any] = {}
  for key, item in pairs:
    if key in value:
      raise ValueError("duplicate_field")
    value[key] = item
  return value


def _require_secure_state_directory(config: ServerConfig) -> Path:
  directory = config.state_dir
  try:
    metadata = directory.lstat()
    resolved = directory.resolve(strict=True)
  except OSError as exc:
    raise ControllerInitializationError("state_directory_unavailable") from exc
  if (
      resolved != directory
      or not stat.S_ISDIR(metadata.st_mode)
      or metadata.st_uid != os.geteuid()
      or stat.S_IMODE(metadata.st_mode) & 0o022
  ):
    raise ControllerInitializationError("state_directory_insecure")
  for path in (
      config.controller_id_file,
      config.state_file,
      config.lock_file,
  ):
    if path.parent != directory:
      raise ControllerInitializationError("state_path_outside_state_directory")
  return directory


def _open_owner_file(
    path: Path,
    *,
    flags: int,
    mode: int = 0o600,
) -> int:
  try:
    fd = os.open(
        path,
        flags | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOFOLLOW", 0),
        mode,
    )
  except OSError as exc:
    raise ControllerInitializationError("state_file_unavailable") from exc
  try:
    metadata = os.fstat(fd)
    if (
        not stat.S_ISREG(metadata.st_mode)
        or metadata.st_uid != os.geteuid()
        or stat.S_IMODE(metadata.st_mode) & 0o077
    ):
      raise ControllerInitializationError("state_file_insecure")
  except Exception:
    os.close(fd)
    raise
  return fd


def _write_all(fd: int, payload: bytes) -> None:
  offset = 0
  while offset < len(payload):
    written = os.write(fd, payload[offset:])
    if written <= 0:
      raise ControllerInitializationError("state_write_failed")
    offset += written


def _fsync_directory(directory: Path) -> None:
  fd = os.open(
      directory,
      os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0),
  )
  try:
    os.fsync(fd)
  finally:
    os.close(fd)


def _read_small_owner_file(path: Path, *, limit: int) -> bytes:
  fd = _open_owner_file(path, flags=os.O_RDONLY)
  try:
    metadata = os.fstat(fd)
    if metadata.st_size > limit:
      raise ControllerInitializationError("state_file_too_large")
    payload = os.read(fd, limit + 1)
  finally:
    os.close(fd)
  if len(payload) > limit:
    raise ControllerInitializationError("state_file_too_large")
  return payload


def _load_or_create_controller_id(path: Path) -> str:
  if path.exists() or path.is_symlink():
    raw = _read_small_owner_file(path, limit=128)
    return _parse_controller_id(raw)

  value = str(uuid.uuid4())
  temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
  fd = _open_owner_file(
      temporary,
      flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL,
  )
  try:
    _write_all(fd, (value + "\n").encode("ascii"))
    os.fsync(fd)
  finally:
    os.close(fd)
  try:
    try:
      os.link(temporary, path, follow_symlinks=False)
      _fsync_directory(path.parent)
      return value
    except FileExistsError:
      raw = _read_small_owner_file(path, limit=128)
      return _parse_controller_id(raw)
  finally:
    try:
      temporary.unlink()
    except FileNotFoundError:
      pass


def _parse_controller_id(raw: bytes) -> str:
  try:
    value = raw.decode("ascii").strip()
    parsed = uuid.UUID(value)
  except (UnicodeError, ValueError, AttributeError) as exc:
    raise ControllerInitializationError("controller_id_invalid") from exc
  if str(parsed) != value:
    raise ControllerInitializationError("controller_id_invalid")
  return value


def _open_controller_lock(path: Path) -> int:
  fd = _open_owner_file(path, flags=os.O_RDWR | os.O_CREAT)
  try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except BlockingIOError as exc:
    os.close(fd)
    raise ControllerInitializationError("controller_already_running") from exc
  return fd


def _atomic_write_state(path: Path, payload: Mapping[str, Any]) -> None:
  encoded = (
      json.dumps(
          payload,
          ensure_ascii=True,
          allow_nan=False,
          separators=(",", ":"),
          sort_keys=True,
      )
      + "\n"
  ).encode("ascii")
  if len(encoded) > 64 * 1024:
    raise ControllerInitializationError("state_payload_too_large")
  if path.exists() or path.is_symlink():
    fd = _open_owner_file(path, flags=os.O_RDONLY)
    os.close(fd)
  temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
  fd = _open_owner_file(
      temporary,
      flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL,
  )
  try:
    _write_all(fd, encoded)
    os.fsync(fd)
  finally:
    os.close(fd)
  try:
    os.replace(temporary, path)
    _fsync_directory(path.parent)
  finally:
    try:
      temporary.unlink()
    except FileNotFoundError:
      pass


def _require_secure_diagnostics_directory(state_directory: Path) -> Path:
  directory = state_directory / DIAGNOSTICS_DIRECTORY_NAME
  try:
    directory.mkdir(mode=0o700, exist_ok=True)
    metadata = directory.lstat()
    resolved = directory.resolve(strict=True)
  except OSError as exc:
    raise ControllerInitializationError(
        "diagnostics_directory_unavailable"
    ) from exc
  if (
      resolved != directory
      or directory.parent != state_directory
      or not stat.S_ISDIR(metadata.st_mode)
      or metadata.st_uid != os.geteuid()
      or stat.S_IMODE(metadata.st_mode) & 0o077
  ):
    raise ControllerInitializationError("diagnostics_directory_insecure")
  return directory


def _write_new_diagnostic(path: Path, payload: str) -> None:
  encoded = payload.encode("utf-8", errors="replace")
  if len(encoded) > DIAGNOSTIC_MAX_BYTES:
    encoded = encoded[-DIAGNOSTIC_MAX_BYTES:]
  if not encoded.endswith(b"\n"):
    encoded += b"\n"
  if len(encoded) > DIAGNOSTIC_MAX_BYTES:
    encoded = encoded[-DIAGNOSTIC_MAX_BYTES:]

  if path.exists() or path.is_symlink():
    _read_small_owner_file(path, limit=DIAGNOSTIC_MAX_BYTES)
    return

  temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
  fd = _open_owner_file(
      temporary,
      flags=os.O_WRONLY | os.O_CREAT | os.O_EXCL,
  )
  try:
    _write_all(fd, encoded)
    os.fsync(fd)
  finally:
    os.close(fd)
  try:
    try:
      os.link(temporary, path, follow_symlinks=False)
      _fsync_directory(path.parent)
    except FileExistsError:
      _read_small_owner_file(path, limit=DIAGNOSTIC_MAX_BYTES)
  finally:
    try:
      temporary.unlink()
    except FileNotFoundError:
      pass


def _sanitize_operator_diagnostic(raw: str, tokens: tuple[str, ...]) -> str:
  text = raw.replace("\x00", "�")
  for token in tokens:
    if token:
      text = text.replace(token, "<redacted>")
  for pattern in _DIAGNOSTIC_SECRET_PATTERNS:
    text = pattern.sub(r"\1<redacted>", text)
  encoded = text.encode("utf-8", errors="replace")
  if len(encoded) > DIAGNOSTIC_MAX_BYTES:
    encoded = encoded[-DIAGNOSTIC_MAX_BYTES:]
    text = "…" + encoded.decode("utf-8", errors="replace")
  return text.strip()


def _image_digest(image_id: str) -> str:
  if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
    raise ControllerInitializationError("image_digest_invalid")
  return image_id


def _default_spec_factory(
    resolved: ProfileRuntime,
    config: ServerConfig,
    controller_id: str,
    inference_token: str,
) -> Any:
  # Imports remain local so the controller can be tested with a narrow runtime
  # protocol and the concrete Docker/Podman implementation can be renamed
  # without changing the HTTP boundary.
  from multiverse.vllm_deployment.container_runtime import ContainerDeploymentSpec
  from multiverse.vllm_deployment.container_runtime import hash_inference_token
  from multiverse.vllm_deployment.prefetch import _require_secure_directory
  from multiverse.vllm_deployment.prefetch import _validate_existing_snapshot
  from multiverse.vllm_deployment.prefetch import snapshot_destination

  if os.geteuid() == 0:
    raise ControllerInitializationError("root_service_user_forbidden")
  model_root = _require_secure_directory(
      config.model_root, label="configured model root"
  )
  destination = snapshot_destination(
      resolved.profile_id, _registry_for(resolved), config
  )
  _validate_existing_snapshot(
      destination,
      resolved.profile_id,
      _registry_for(resolved),
      model_root,
  )
  cache_root = _require_secure_directory(
      config.runtime_cache_root, label="configured runtime-cache root"
  )
  cache_path = cache_root / resolved.profile_id
  try:
    cache_path.mkdir(mode=0o700, exist_ok=True)
  except OSError as exc:
    raise ControllerInitializationError("runtime_cache_unavailable") from exc
  _require_secure_directory(cache_path, label="profile runtime cache")

  model = resolved.model
  runtime = resolved.runtime
  container_user = (
      f"{os.geteuid()}:{os.getegid()}"
      if config.container_engine == "docker"
      else "2000:0"
  )
  return ContainerDeploymentSpec(
      controller_id=controller_id,
      profile_id=resolved.profile_id,
      profile_hash=resolved.profile_hash,
      image_ref=config.image_ref,
      image_id=config.expected_image_id,
      expected_platform=config.expected_platform,
      snapshot_path=destination,
      runtime_cache_path=cache_path,
      runtime_cache_container_path="/var/cache/multiverse-vllm",
      gpu_ids=runtime.gpu_ids,
      host_port=config.inference_port,
      container_port=config.container_port,
      served_model_name=model.served_model_name,
      tensor_parallel_size=model.tensor_parallel_size,
      inference_token_sha256=hash_inference_token(
          inference_token.encode("ascii")
      ),
      inference_max_body_bytes=runtime.inference_max_body_bytes,
      shm_size=str(runtime.shared_memory_bytes),
      tmpfs_size=str(runtime.tmpfs_bytes),
      pids_limit=runtime.pids_limit,
      log_max_size=str(runtime.log_max_size_bytes),
      enable_auto_tool_choice=model.enable_auto_tool_choice,
      tool_call_parser=model.tool_call_parser,
      reasoning_parser=model.reasoning_parser,
      max_model_len=model.max_model_len,
      gpu_memory_utilization=model.gpu_memory_utilization,
      max_num_seqs=model.max_num_seqs,
      max_num_batched_tokens=model.max_num_batched_tokens,
      dtype=model.dtype,
      quantization=model.quantization,
      disable_custom_all_reduce=model.disable_custom_all_reduce,
      enable_prefix_caching=model.enable_prefix_caching,
      stream_interval=model.stream_interval,
      language_model_only=model.language_model_only,
      pytorch_cuda_alloc_conf=model.pytorch_cuda_alloc_conf,
      user=container_user,
  )


def _registry_for(resolved: ProfileRuntime) -> ProfileRegistry:
  # The snapshot verifier requires the registry to derive its deterministic
  # path and manifest.  Reconstructing this one-profile strict registry keeps
  # the resolved profile/hash binding explicit.
  registry = ProfileRegistry(
      schema_version=1,
      profiles={resolved.profile_id: resolved.model},
  )
  if not hmac.compare_digest(
      registry.profile_hash(resolved.profile_id), resolved.profile_hash
  ):
    raise ControllerInitializationError("profile_hash_mismatch")
  return registry


def _default_handle_factory(discovered: Any) -> Any:
  from multiverse.vllm_deployment.container_runtime import DeploymentHandle

  return DeploymentHandle(
      container_id=discovered.container_id,
      instance_id=discovered.instance_id,
      container_name=discovered.container_name,
      controller_id=discovered.controller_id,
      profile_id=discovered.profile_id,
      profile_hash=discovered.profile_hash,
      image_ref=discovered.image_ref,
      image_id=discovered.image_id,
  )


class DeploymentManager:
  """Single-deployment state and ownership coordinator."""

  def __init__(
      self,
      *,
      config: ServerConfig,
      registry: ProfileRegistry,
      tokens: LoadedServerTokens,
      runtime: ContainerRuntime,
      readiness_probe: ReadinessProbe | None = None,
      spec_factory: SpecFactory = _default_spec_factory,
      handle_factory: HandleFactory = _default_handle_factory,
      wall_clock: Callable[[], float] = time.time,
      monotonic_clock: Callable[[], float] = time.monotonic,
  ) -> None:
    state_directory = _require_secure_state_directory(config)
    diagnostics_directory = _require_secure_diagnostics_directory(
        state_directory
    )
    self._lock_fd = _open_controller_lock(config.lock_file)
    self._closed = False
    try:
      self.controller_id = _load_or_create_controller_id(
          config.controller_id_file
      )
      self._config = config
      self._diagnostics_directory = diagnostics_directory
      self._registry = registry
      self._tokens = tokens
      self._runtime = runtime
      self._probe = readiness_probe or RequestsReadinessProbe()
      self._spec_factory = spec_factory
      self._handle_factory = handle_factory
      self._wall_clock = wall_clock
      self._monotonic_clock = monotonic_clock
      self._mutation_lock = threading.RLock()
      self._active: _ActiveDeployment | None = None
      with self._mutation_lock:
        self._reconcile_locked()
    except Exception:
      self.close()
      raise

  def close(self) -> None:
    if getattr(self, "_closed", True):
      return
    self._closed = True
    try:
      fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
    finally:
      os.close(self._lock_fd)

  def _resolve(self, profile_id: str) -> ProfileRuntime:
    try:
      return resolve_profile_runtime(profile_id, self._registry, self._config)
    except Exception as exc:
      raise ControllerError("unknown_profile", 404) from exc

  def _make_spec(self, resolved: ProfileRuntime) -> Any:
    try:
      return self._spec_factory(
          resolved,
          self._config,
          self.controller_id,
          self._tokens.inference.get_secret_value(),
      )
    except ControllerInitializationError:
      raise
    except Exception as exc:
      raise ControllerError("deployment_configuration_invalid", 503) from exc

  def _reconcile_locked(self) -> None:
    try:
      discovered = self._runtime.discover_owned(self.controller_id)
    except Exception as exc:
      raise _public_runtime_error(exc) from exc
    if len(discovered) > 1:
      raise ControllerInitializationError("multiple_owned_deployments")
    if not discovered:
      self._active = None
      self._persist_locked()
      return

    item = discovered[0]
    try:
      resolved = resolve_profile_runtime(
          item.profile_id, self._registry, self._config
      )
    except Exception as exc:
      raise ControllerInitializationError("owned_profile_unknown") from exc
    if (
        item.controller_id != self.controller_id
        or item.profile_hash != resolved.profile_hash
        or item.image_ref != self._config.image_ref
        or item.image_id != self._config.expected_image_id
    ):
      raise ControllerInitializationError("owned_deployment_mismatch")
    spec = self._make_spec(resolved)
    handle = self._handle_factory(item)
    try:
      inspected = self._runtime.inspect_owned(handle, spec)
    except Exception as exc:
      raise ControllerInitializationError("owned_contract_mismatch") from exc
    running = _container_running(inspected)
    self._active = _ActiveDeployment(
        handle=handle,
        spec=spec,
        profile=resolved,
        state="starting" if running else "exited",
        started_at_epoch=self._wall_clock(),
        started_at_monotonic=self._monotonic_clock(),
    )
    if not running:
      _record_exit(self._active, inspected)
      self._capture_failure_diagnostic_locked(self._active)
    self._persist_locked()

  def start(self, profile_id: str) -> Mapping[str, Any]:
    with self._mutation_lock:
      if self._active is None:
        # Re-discover immediately before mutation so a container created by an
        # earlier timed-out process cannot be preempted or duplicated.
        self._reconcile_locked()
      if self._active is not None:
        raise ControllerError("active_deployment", 409)
      resolved = self._resolve(profile_id)
      spec = self._make_spec(resolved)
      try:
        handle = self._runtime.create_and_start(spec)
      except Exception as exc:
        # A create timeout may still have produced an owned container.  Exact
        # label reconciliation is the only safe way to decide what exists.
        reconciled = False
        try:
          self._reconcile_locked()
          reconciled = True
        except Exception:
          pass
        if (
            reconciled
            and self._active is not None
            and self._active.profile.profile_id == resolved.profile_id
            and hmac.compare_digest(
                self._active.profile.profile_hash, resolved.profile_hash
            )
        ):
          return self._public_active(self._active)
        raise _public_runtime_error(exc) from exc
      self._active = _ActiveDeployment(
          handle=handle,
          spec=spec,
          profile=resolved,
          state="starting",
          started_at_epoch=self._wall_clock(),
          started_at_monotonic=self._monotonic_clock(),
      )
      try:
        self._persist_locked()
      except ControllerError as state_error:
        # Never return an unrecorded deployment.  The handle came directly
        # from a completely verified create/start path, so exact cleanup is
        # safe and is preferable to an orphan the client cannot identify.
        try:
          self._runtime.stop_and_remove(handle)
          self._active = None
          self._persist_locked()
        except Exception:
          pass
        raise state_error
      return self._public_active(self._active)

  def status(self, instance_id: str) -> Mapping[str, Any]:
    _validate_instance_id(instance_id)
    with self._mutation_lock:
      active = self._matching_active(instance_id)
      try:
        inspected = self._runtime.inspect_owned(active.handle, active.spec)
      except Exception as exc:
        raise _public_runtime_error(exc) from exc
      if not _container_running(inspected):
        active.state = "exited"
        active.failure_code = "container_exited"
        _record_exit(active, inspected)
        self._capture_failure_diagnostic_locked(active)
      elif active.state == "starting":
        self._refresh_readiness_locked(active)
      self._persist_locked()
      return self._public_active(active)

  def delete(self, instance_id: str) -> None:
    _validate_instance_id(instance_id)
    with self._mutation_lock:
      active = self._matching_active(instance_id)
      if active.state in {"starting", "failed", "exited"}:
        self._capture_failure_diagnostic_locked(active)
      try:
        self._runtime.stop_and_remove(active.handle)
      except Exception as exc:
        raise _public_runtime_error(exc) from exc
      self._active = None
      self._persist_locked()

  def _refresh_readiness_locked(self, active: _ActiveDeployment) -> None:
    elapsed = max(0.0, self._monotonic_clock() - active.started_at_monotonic)
    deadline = float(active.profile.runtime.startup_timeout_seconds)
    if elapsed >= deadline:
      active.state = "failed"
      active.failure_code = "readiness_timeout"
      self._capture_failure_diagnostic_locked(active)
      return
    result = self._probe.check(
        url=(
            f"http://{self._config.inference_host}:"
            f"{self._config.inference_port}/v1/models"
        ),
        token=self._tokens.inference.get_secret_value(),
        expected_model=active.profile.model.served_model_name,
        timeout_seconds=max(0.1, min(5.0, deadline - elapsed)),
    )
    if result == ReadinessKind.READY:
      active.state = "ready"
      active.failure_code = None
    elif result == ReadinessKind.IDENTITY_MISMATCH:
      active.state = "failed"
      active.failure_code = "model_identity_mismatch"
      self._capture_failure_diagnostic_locked(active)
    elif result == ReadinessKind.UNAUTHORIZED:
      active.state = "failed"
      active.failure_code = "inference_unauthorized"
      self._capture_failure_diagnostic_locked(active)
    elif self._monotonic_clock() - active.started_at_monotonic >= deadline:
      active.state = "failed"
      active.failure_code = "readiness_timeout"
      self._capture_failure_diagnostic_locked(active)

  def _capture_failure_diagnostic_locked(
      self, active: _ActiveDeployment
  ) -> None:
    if active.diagnostic_captured:
      return
    instance_id = active.handle.instance_id
    if not _INSTANCE_ID_RE.fullmatch(instance_id):
      return
    path = self._diagnostics_directory / f"{instance_id}.log"
    try:
      raw = self._runtime.capture_log_tail(active.handle)
      if not isinstance(raw, str):
        raw = "diagnostic_capture_invalid"
      raw = _sanitize_operator_diagnostic(
          raw,
          (
              self._tokens.control.get_secret_value(),
              self._tokens.inference.get_secret_value(),
          ),
      )
      body = (
          f"state={active.state}\n"
          f"failure_code={active.failure_code or 'none'}\n"
          "--- bounded runtime log tail ---\n"
          f"{raw or 'no_runtime_output'}"
      )
      _write_new_diagnostic(path, body)
      active.diagnostic_captured = True
    except Exception:
      # Diagnostics must never replace the primary lifecycle result, and raw
      # exception text is not trusted to be secret-free.
      try:
        _write_new_diagnostic(path, "diagnostic_capture_failed")
        active.diagnostic_captured = True
      except Exception:
        pass

  def _matching_active(self, instance_id: str) -> _ActiveDeployment:
    if self._active is None or self._active.handle.instance_id != instance_id:
      raise ControllerError("deployment_not_found", 404)
    return self._active

  def _public_active(self, active: _ActiveDeployment) -> Mapping[str, Any]:
    payload: dict[str, Any] = {
        "instance_id": active.handle.instance_id,
        "profile_id": active.profile.profile_id,
        "profile_hash": active.profile.profile_hash,
        "served_model_name": active.profile.model.served_model_name,
        "model_revision": active.profile.model.revision,
        "image_digest": _image_digest(self._config.expected_image_id),
        "policy_version": POLICY_VERSION,
        "state": active.state,
    }
    if active.failure_code is not None:
      payload["failure_code"] = active.failure_code
    return payload

  def _persist_locked(self) -> None:
    active: Mapping[str, Any] | None = None
    if self._active is not None:
      active = {
          **self._public_active(self._active),
          "container_id": self._active.handle.container_id,
          "started_at_epoch": self._active.started_at_epoch,
          "exit_code": self._active.exit_code,
          "oom_killed": self._active.oom_killed,
      }
    try:
      _atomic_write_state(
          self._config.state_file,
          {
              "schema_version": 1,
              "policy_version": POLICY_VERSION,
              "controller_id": self.controller_id,
              "active": active,
          },
      )
    except ControllerInitializationError as exc:
      raise ControllerError("state_unavailable", 503) from exc


def _validate_instance_id(instance_id: str) -> None:
  if not isinstance(instance_id, str) or not _INSTANCE_ID_RE.fullmatch(
      instance_id
  ):
    raise ControllerError("deployment_not_found", 404)


def _container_running(inspected: Mapping[str, Any]) -> bool:
  state = inspected.get("State")
  if type(state) is not dict or type(state.get("Running")) is not bool:
    raise ControllerError("runtime_invalid_response", 502)
  return state["Running"]


def _record_exit(
    active: _ActiveDeployment, inspected: Mapping[str, Any]
) -> None:
  state = inspected.get("State")
  if type(state) is not dict:
    return
  exit_code = state.get("ExitCode")
  oom_killed = state.get("OOMKilled")
  if type(exit_code) is int:
    active.exit_code = exit_code
  if type(oom_killed) is bool:
    active.oom_killed = oom_killed


def _public_runtime_error(exc: Exception) -> ControllerError:
  raw_code = getattr(getattr(exc, "code", None), "value", None)
  if raw_code is None:
    raw_code = str(getattr(exc, "code", ""))
  mappings = {
      "docker_unavailable": ("runtime_unavailable", 503),
      "container_runtime_unavailable": ("runtime_unavailable", 503),
      "operation_timeout": ("operation_timeout", 504),
      "ownership_conflict": ("ownership_conflict", 409),
      "container_contract_mismatch": ("ownership_conflict", 409),
      "container_ambiguous": ("ownership_conflict", 409),
      "container_not_found": ("deployment_not_found", 404),
      "docker_command_failed": ("runtime_operation_failed", 502),
      "container_runtime_command_failed": ("runtime_operation_failed", 502),
      "docker_invalid_response": ("runtime_invalid_response", 502),
      "container_runtime_invalid_response": ("runtime_invalid_response", 502),
  }
  code, status = mappings.get(raw_code, ("runtime_operation_failed", 502))
  return ControllerError(code, status)


def _parse_start_payload() -> str:
  if (
      request.content_length is not None
      and request.content_length > CONTROLLER_MAX_BODY_BYTES
  ):
    raise ControllerError("request_too_large", 413)
  if request.mimetype != "application/json":
    raise ControllerError("invalid_request", 400)
  try:
    raw = request.get_data(cache=False)
  except RequestEntityTooLarge as exc:
    raise ControllerError("request_too_large", 413) from exc
  if len(raw) > CONTROLLER_MAX_BODY_BYTES:
    raise ControllerError("request_too_large", 413)

  def reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
      if key in value:
        raise ValueError("duplicate")
      value[key] = item
    return value

  try:
    payload = json.loads(raw, object_pairs_hook=reject_duplicates)
  except (json.JSONDecodeError, UnicodeError, ValueError) as exc:
    raise ControllerError("invalid_request", 400) from exc
  if type(payload) is not dict or set(payload) != {"profile_id"}:
    raise ControllerError("invalid_request", 400)
  profile_id = payload["profile_id"]
  if type(profile_id) is not str:
    raise ControllerError("invalid_request", 400)
  return profile_id


def _authorized(control_token: str) -> bool:
  values = request.headers.getlist("Authorization")
  if len(values) != 1:
    return False
  match = _BEARER_RE.fullmatch(values[0])
  return match is not None and hmac.compare_digest(
      match.group(1), control_token
  )


def _runtime_for_config(config: ServerConfig) -> ContainerRuntime:
  """Select one reviewed engine solely from trusted server configuration."""
  from multiverse.vllm_deployment.container_runtime import DockerRuntime
  from multiverse.vllm_deployment.container_runtime import PodmanRuntime

  if config.container_engine == "docker":
    return DockerRuntime()
  if config.container_engine == "podman":
    if config.podman_home is None or config.podman_runtime_dir is None:
      raise ControllerInitializationError("podman_configuration_invalid")
    return PodmanRuntime(
        home=config.podman_home,
        runtime_dir=config.podman_runtime_dir,
    )
  raise ControllerInitializationError("container_engine_invalid")


def create_app(
    *,
    config: ServerConfig,
    registry: ProfileRegistry,
    tokens: LoadedServerTokens | None = None,
    runtime: ContainerRuntime | None = None,
    readiness_probe: ReadinessProbe | None = None,
    spec_factory: SpecFactory = _default_spec_factory,
    handle_factory: HandleFactory = _default_handle_factory,
    manager: DeploymentManager | None = None,
) -> Flask:
  """Create the import-safe controller application with injected boundaries."""
  tokens = tokens or load_server_tokens(config)
  if manager is None:
    if runtime is None:
      runtime = _runtime_for_config(config)
    manager = DeploymentManager(
        config=config,
        registry=registry,
        tokens=tokens,
        runtime=runtime,
        readiness_probe=readiness_probe,
        spec_factory=spec_factory,
        handle_factory=handle_factory,
    )
  app = Flask(__name__)
  app.config.update(
      MAX_CONTENT_LENGTH=CONTROLLER_MAX_BODY_BYTES,
      JSON_SORT_KEYS=True,
  )
  app.extensions["multiverse_vllm_manager"] = manager
  control_token = tokens.control.get_secret_value()

  @app.before_request
  def authenticate_control_route() -> Any:
    if request.path.startswith("/v1/deployments") and not _authorized(
        control_token
    ):
      return jsonify({"error": {"code": "unauthorized"}}), 401
    return None

  @app.after_request
  def disable_control_caching(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store"
    return response

  @app.errorhandler(ControllerError)
  def controller_error(exc: ControllerError) -> Any:
    return jsonify({"error": {"code": exc.code}}), exc.http_status

  @app.errorhandler(RequestEntityTooLarge)
  def request_too_large(_exc: RequestEntityTooLarge) -> Any:
    return jsonify({"error": {"code": "request_too_large"}}), 413

  @app.errorhandler(Exception)
  def unexpected_error(exc: Exception) -> Any:
    if isinstance(exc, HTTPException):
      return exc
    if request.path.startswith("/v1/deployments"):
      return jsonify({"error": {"code": "internal_error"}}), 500
    return jsonify({"error": {"code": "internal_error"}}), 500

  @app.get("/healthz")
  def healthz() -> Any:
    return jsonify({"status": "ok"})

  @app.post("/v1/deployments")
  def start_deployment() -> Any:
    payload = manager.start(_parse_start_payload())
    return jsonify(payload), 201

  @app.get("/v1/deployments/<instance_id>")
  def deployment_status(instance_id: str) -> Any:
    return jsonify(manager.status(instance_id))

  @app.delete("/v1/deployments/<instance_id>")
  def delete_deployment(instance_id: str) -> Any:
    manager.delete(instance_id)
    return "", 204

  return app


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description="Run the loopback-only MultiVerse vLLM controller."
  )
  parser.add_argument("--server_config", type=Path, required=True)
  parser.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_PATH)
  return parser


def serve_controller(app: Flask, config: ServerConfig) -> None:
  """Run one loopback-only production ASGI/WSGI worker.

  A single process is part of the controller ownership contract. Requests may
  execute concurrently in Uvicorn's bounded worker pool, while the deployment
  manager serializes every state mutation with its process lock.
  """
  from starlette.middleware.wsgi import WSGIMiddleware
  import uvicorn

  uvicorn.run(
      WSGIMiddleware(app),
      host=config.controller_host,
      port=config.controller_port,
      workers=1,
      reload=False,
      proxy_headers=False,
      forwarded_allow_ips="",
      server_header=False,
      date_header=False,
      access_log=False,
      log_level="warning",
      lifespan="off",
      interface="asgi3",
      limit_concurrency=32,
      backlog=64,
      timeout_keep_alive=5,
      timeout_graceful_shutdown=30,
  )


def main(argv: list[str] | None = None) -> int:
  args = _build_parser().parse_args(argv)
  registry = load_profile_registry(args.profiles)
  config = load_server_config(args.server_config, registry)
  tokens = load_server_tokens(config)
  app = create_app(config=config, registry=registry, tokens=tokens)
  manager = app.extensions["multiverse_vllm_manager"]
  try:
    serve_controller(app, config)
  finally:
    manager.close()
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
