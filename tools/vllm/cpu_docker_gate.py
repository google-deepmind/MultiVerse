#!/usr/bin/env python3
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

"""Fail-loud CPU Docker release gate for the secured vLLM boundary.

This gate deliberately does not add a CPU mode to the production runtime. It
uses the production Docker argv builder, verifies and removes only its GPU
request, and then exercises every remaining isolation and ownership control
against a real local Docker daemon and the real inference guard.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping
import copy
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import socket
import sys
import tempfile
import time
from typing import Any
import uuid

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT))

from multiverse.vllm_deployment.container_runtime import ContainerDeploymentSpec
from multiverse.vllm_deployment.container_runtime import ContainerRuntimeError
from multiverse.vllm_deployment.container_runtime import ContainerRuntimeErrorCode
from multiverse.vllm_deployment.container_runtime import DeploymentHandle
from multiverse.vllm_deployment.container_runtime import DockerRuntime
from multiverse.vllm_deployment.container_runtime import MINIMAL_CONTAINER_ENV
from multiverse.vllm_deployment.container_runtime import ProcessResult
from multiverse.vllm_deployment.container_runtime import SubprocessCommandExecutor

DOCKER_BINARY = "/usr/bin/docker"
DOCKERFILE = REPOSITORY_ROOT / "docker" / "vllm-cpu-test.Dockerfile"
IMAGE_NONCE_LABEL = "org.multiverse.vllm.cpu-test-nonce"
PROFILE_ID = "cpu-docker-probe"
SERVED_MODEL = "cpu-docker-probe"
REQUEST_BODY_LIMIT = 384 * 1024
_IMAGE_ID_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")


class GateError(RuntimeError):
  """A deterministic release-gate failure."""


def cpu_create_argv(production_argv: tuple[str, ...]) -> tuple[str, ...]:
  """Remove exactly the one GPU pair from a production Docker create argv."""
  positions = [
      index for index, value in enumerate(production_argv) if value == "--gpus"
  ]
  if len(positions) != 1:
    raise GateError("production argv must contain exactly one GPU request")
  position = positions[0]
  if position + 1 >= len(production_argv):
    raise GateError("production GPU request has no value")
  value = production_argv[position + 1]
  if not re.fullmatch(r'"device=[A-Za-z0-9_./,-]+"', value):
    raise GateError("production GPU request has an unexpected shape")
  result = production_argv[:position] + production_argv[position + 2 :]
  if "--gpus" in result or value in result:
    raise GateError("CPU argv retained production GPU material")
  return result


class _CpuGateDockerRuntime(DockerRuntime):
  """Production Docker runtime with exactly one gate-only CPU deviation."""

  def build_create_argv(
      self, spec: ContainerDeploymentSpec, instance_id: str
  ) -> tuple[str, ...]:
    if spec.gpu_ids != ("0",):
      raise GateError("CPU gate requires its single sentinel GPU profile")
    return cpu_create_argv(super().build_create_argv(spec, instance_id))

  def _normalize_inspect(
      self, inspected: Mapping[str, Any]
  ) -> Mapping[str, Any]:
    host_config = inspected.get("HostConfig")
    if not isinstance(host_config, Mapping) or host_config.get(
        "DeviceRequests"
    ) not in (None, []):
      raise ContainerRuntimeError(
          ContainerRuntimeErrorCode.CONTRACT_MISMATCH,
          "cpu_gate_contract_check",
          diagnostic="CPU gate container contains device requests",
      )
    normalized = copy.deepcopy(inspected)
    normalized["HostConfig"]["DeviceRequests"] = [{
        "Driver": "",
        "Count": 0,
        "DeviceIDs": ["0"],
        "Capabilities": [["gpu"]],
        "Options": {},
    }]
    return normalized


def _run(
    executor: SubprocessCommandExecutor,
    argv: tuple[str, ...],
    *,
    operation: str,
    timeout: float = 60.0,
) -> ProcessResult:
  result = executor.run(argv, env=MINIMAL_CONTAINER_ENV, timeout=timeout)
  if result.timed_out:
    raise GateError(f"{operation} timed out")
  if result.output_truncated:
    raise GateError(f"{operation} output exceeded its bound")
  if result.returncode != 0:
    diagnostic = result.stderr.strip().splitlines()
    suffix = diagnostic[-1][:500] if diagnostic else "no diagnostic"
    raise GateError(f"{operation} failed: {suffix}")
  return result


def _optional_run(
    executor: SubprocessCommandExecutor,
    argv: tuple[str, ...],
    *,
    timeout: float = 30.0,
) -> ProcessResult:
  return executor.run(argv, env=MINIMAL_CONTAINER_ENV, timeout=timeout)


def _is_exact_image_not_found(result: ProcessResult, reference: str) -> bool:
  return (
      not result.timed_out
      and not result.output_truncated
      and result.returncode == 1
      and result.stdout == "[]\n"
      and result.stderr
      == f"Error response from daemon: No such image: {reference}\n"
  )


def _is_exact_container_not_found(
    result: ProcessResult, container_id: str
) -> bool:
  return (
      not result.timed_out
      and not result.output_truncated
      and result.returncode == 1
      and result.stdout == "[]\n"
      and result.stderr == f"error: no such object: {container_id}\n"
  )


def _require_image_absent(
    result: ProcessResult, reference: str, *, operation: str
) -> None:
  if not _is_exact_image_not_found(result, reference):
    raise GateError(f"{operation} did not prove exact image absence")


def _require_container_absent(
    result: ProcessResult, container_id: str, *, operation: str
) -> None:
  if not _is_exact_container_not_found(result, container_id):
    raise GateError(f"{operation} did not prove exact container absence")


def _decode_single_object(
    result: ProcessResult, operation: str
) -> dict[str, Any]:
  try:
    payload = json.loads(result.stdout)
  except json.JSONDecodeError:
    raise GateError(f"{operation} returned malformed JSON") from None
  if (
      type(payload) is not list
      or len(payload) != 1
      or type(payload[0]) is not dict
  ):
    raise GateError(f"{operation} did not return exactly one object")
  return payload[0]


def _inspect_image(
    executor: SubprocessCommandExecutor, image_id: str
) -> dict[str, Any]:
  result = _run(
      executor,
      (DOCKER_BINARY, "image", "inspect", image_id),
      operation="image_inspect",
  )
  return _decode_single_object(result, "image_inspect")


def _validated_layers(
    inspected: Mapping[str, Any], label: str
) -> tuple[str, ...]:
  layers = _nested(inspected, "RootFS", "Layers")
  if not isinstance(layers, list) or not all(
      isinstance(item, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", item)
      for item in layers
  ):
    raise GateError(f"{label} has an invalid rootfs layer list")
  return tuple(layers)


def _validate_base_alias(
    inspected: Mapping[str, Any], *, expected_image_id: str
) -> None:
  if inspected.get("Id") != expected_image_id:
    raise GateError(
        "ephemeral base alias does not resolve to the exact base ID"
    )


def _validate_child_base_layers(
    base: Mapping[str, Any], child: Mapping[str, Any]
) -> None:
  base_layers = _validated_layers(base, "base image")
  child_layers = _validated_layers(child, "probe image")
  if child_layers[: len(base_layers)] != base_layers:
    raise GateError("probe image does not have the exact base rootfs prefix")


def _cleanup_base_alias(
    executor: SubprocessCommandExecutor,
    *,
    alias: str,
    expected_image_id: str,
    required: bool,
) -> None:
  result = _optional_run(executor, (DOCKER_BINARY, "image", "inspect", alias))
  if result.timed_out or result.output_truncated:
    raise GateError("ephemeral base alias inspection failed")
  if result.returncode != 0:
    if _is_exact_image_not_found(result, alias):
      if required:
        raise GateError("ephemeral base alias disappeared before cleanup")
      return
    raise GateError("ephemeral base alias inspection did not prove absence")
  inspected = _decode_single_object(result, "base_alias_cleanup_inspect")
  _validate_base_alias(inspected, expected_image_id=expected_image_id)
  _run(
      executor,
      (DOCKER_BINARY, "image", "rm", alias),
      operation="base_alias_cleanup",
  )
  remaining = _optional_run(
      executor, (DOCKER_BINARY, "image", "inspect", alias)
  )
  _require_image_absent(
      remaining, alias, operation="ephemeral base alias cleanup"
  )
  _validate_base_alias(
      _inspect_image(executor, expected_image_id),
      expected_image_id=expected_image_id,
  )


def _stage_build_context(context: Path) -> None:
  sources = (
      "multiverse/__init__.py",
      "multiverse/vllm_deployment/__init__.py",
      "multiverse/vllm_deployment/inference_guard.py",
      "tools/vllm/cpu_dummy_server.py",
  )
  for relative in sources:
    source = REPOSITORY_ROOT / relative
    destination = context / relative
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, destination)


def _runtime_identity() -> tuple[int, int]:
  uid = os.geteuid()
  gid = os.getegid()
  if uid == 0 or uid > 2**32 - 2 or gid > 2**32 - 2:
    raise GateError("CPU Docker gate requires a valid non-root host UID:GID")
  return uid, gid


def _build_probe_image(
    executor: SubprocessCommandExecutor,
    *,
    base_image_reference: str,
    base_inspect: Mapping[str, Any],
    nonce: str,
    temporary_root: Path,
    uid: int,
    gid: int,
) -> str:
  context = temporary_root / "build-context"
  context.mkdir()
  _stage_build_context(context)
  iid_file = temporary_root / "probe-image.iid"
  _run(
      executor,
      (
          DOCKER_BINARY,
          "build",
          "--pull=false",
          "--no-cache",
          "--network=none",
          "--iidfile",
          str(iid_file),
          "--build-arg",
          f"CPU_TEST_BASE_IMAGE={base_image_reference}",
          "--build-arg",
          f"CPU_TEST_NONCE={nonce}",
          "--build-arg",
          f"CPU_TEST_UID={uid}",
          "--build-arg",
          f"CPU_TEST_GID={gid}",
          "--file",
          str(DOCKERFILE),
          str(context),
      ),
      operation="probe_image_build",
      timeout=300.0,
  )
  try:
    image_id = iid_file.read_text(encoding="ascii").strip()
  except OSError:
    raise GateError("probe image build did not write its image ID") from None
  if not _IMAGE_ID_RE.fullmatch(image_id):
    raise GateError("probe image build returned an invalid image ID")
  inspected = _inspect_image(executor, image_id)
  labels = inspected.get("Config", {}).get("Labels", {})
  if inspected.get("Id") != image_id or labels.get(IMAGE_NONCE_LABEL) != nonce:
    raise GateError("probe image identity or ownership label does not match")
  _validate_child_base_layers(base_inspect, inspected)
  return image_id


def _reserve_loopback_port() -> int:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
    reservation.bind(("127.0.0.1", 0))
    return int(reservation.getsockname()[1])


def _profile_hash(nonce: str) -> str:
  return hashlib.sha256(f"cpu-docker-gate:{nonce}".encode("ascii")).hexdigest()


def _deployment_spec(
    *,
    controller_id: str,
    profile_hash: str,
    image_id: str,
    snapshot: Path,
    cache: Path,
    port: int,
    token_digest: str,
    platform: str,
    uid: int,
    gid: int,
) -> ContainerDeploymentSpec:
  return ContainerDeploymentSpec(
      controller_id=controller_id,
      profile_id=PROFILE_ID,
      profile_hash=profile_hash,
      image_ref=image_id,
      image_id=image_id,
      expected_platform=platform,
      snapshot_path=snapshot,
      runtime_cache_path=cache,
      runtime_cache_container_path="/var/cache/multiverse-vllm",
      gpu_ids=("0",),
      host_port=port,
      served_model_name=SERVED_MODEL,
      tensor_parallel_size=1,
      max_model_len=4096,
      gpu_memory_utilization=0.5,
      max_num_seqs=1,
      max_num_batched_tokens=1024,
      dtype="auto",
      quantization=None,
      disable_custom_all_reduce=True,
      enable_prefix_caching=True,
      stream_interval=20,
      language_model_only=True,
      inference_token_sha256=token_digest,
      inference_max_body_bytes=REQUEST_BODY_LIMIT,
      shm_size="64m",
      tmpfs_size="1m",
      pids_limit=32,
      log_max_size="64k",
      enable_auto_tool_choice=False,
      tool_call_parser=None,
      reasoning_parser=None,
      pytorch_cuda_alloc_conf=None,
      user=f"{uid}:{gid}",
  )


def _require(condition: bool, message: str) -> None:
  if not condition:
    raise GateError(message)


def _nested(value: Mapping[str, Any], *keys: str) -> Any:
  current: Any = value
  for key in keys:
    if not isinstance(current, Mapping):
      return None
    current = current.get(key)
  return current


def _assert_cpu_specific_contract(
    inspected: Mapping[str, Any],
    *,
    raw_token: str,
    inherited_canary: str,
) -> None:
  config = _nested(inspected, "Config")
  _require(isinstance(config, Mapping), "container Config is unavailable")
  _require(
      config.get("Entrypoint")
      == ["python3", "-B", "/opt/multiverse/cpu_dummy_server.py"],
      "CPU probe entrypoint drift",
  )
  serialized = json.dumps(inspected, ensure_ascii=True, sort_keys=True)
  _require(raw_token not in serialized, "raw inference token reached inspect")
  _require(
      inherited_canary not in serialized, "host credential reached inspect"
  )


def _request(
    port: int,
    method: str,
    path: str,
    *,
    token: str | None = None,
    payload: Mapping[str, Any] | None = None,
    raw_body: bytes | None = None,
) -> tuple[int, dict[str, str], bytes]:
  if payload is not None and raw_body is not None:
    raise GateError("HTTP probe cannot use both structured and raw bodies")
  headers: dict[str, str] = {"Accept": "application/json"}
  body = raw_body
  if token is not None:
    headers["Authorization"] = f"Bearer {token}"
  if payload is not None:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
  if body is not None:
    headers["Content-Type"] = "application/json"
  connection = HTTPConnection("127.0.0.1", port, timeout=3.0)
  try:
    connection.request(method, path, body=body, headers=headers)
    response = connection.getresponse()
    data = response.read(2 * 1024 * 1024 + 1)
    if len(data) > 2 * 1024 * 1024:
      raise GateError("probe HTTP response exceeded its bound")
    response_headers = {
        name.lower(): value for name, value in response.getheaders()
    }
    return response.status, response_headers, data
  finally:
    connection.close()


def _wait_until_ready(port: int, token: str, timeout: float = 30.0) -> None:
  deadline = time.monotonic() + timeout
  last_status: int | None = None
  while time.monotonic() < deadline:
    try:
      status, _headers, _body = _request(port, "GET", "/v1/models", token=token)
      last_status = status
      if status == 200:
        return
    except OSError:
      pass
    time.sleep(0.1)
  suffix = "unreachable" if last_status is None else f"HTTP {last_status}"
  raise GateError(f"dummy guarded endpoint did not become ready: {suffix}")


def _assert_unreachable(port: int) -> None:
  try:
    _request(port, "GET", "/v1/models")
  except OSError:
    return
  raise GateError("loopback endpoint remained reachable while stopped")


def _assert_probe_files_clean(snapshot: Path, cache: Path) -> None:
  _require(
      not (snapshot / ".cpu-write-probe").exists(),
      "model write probe left an unexpected host artifact",
  )
  _require(
      not (cache / ".cpu-write-probe").exists(),
      "cache write probe left an unexpected host artifact",
  )


def _assert_http_boundary(
    *,
    port: int,
    token: str,
    handle: DeploymentHandle,
    spec: ContainerDeploymentSpec,
) -> None:
  status, _headers, _body = _request(port, "GET", "/v1/models")
  _require(status == 401, "missing inference token was not rejected")
  status, _headers, _body = _request(
      port, "GET", "/v1/models", token="wrong-" + "x" * 48
  )
  _require(status == 401, "wrong inference token was not rejected")

  status, headers, body = _request(port, "GET", "/v1/models", token=token)
  _require(status == 200, "authenticated model-list request failed")
  try:
    payload = json.loads(body)
  except json.JSONDecodeError:
    raise GateError("model-list response was not JSON") from None
  identities = [
      item.get("id")
      for item in payload.get("data", ())
      if isinstance(item, Mapping)
  ]
  _require(identities == [SERVED_MODEL], "served model identity drift")
  expected_headers = {
      "x-multiverse-deployment-id": handle.instance_id,
      "x-multiverse-profile-hash": spec.profile_hash,
      "x-multiverse-image-digest": spec.image_id,
      "x-multiverse-policy-version": "1",
  }
  for name, expected in expected_headers.items():
    _require(headers.get(name) == expected, f"attestation header drift: {name}")
  _require(
      headers.get("x-cpu-probe-authorization-present") == "false",
      "authorization header reached the downstream app",
  )
  expected_uid = spec.user.partition(":")[0]
  _require(
      headers.get("x-cpu-probe-euid") == expected_uid,
      "actual EUID is wrong",
  )
  try:
    capabilities = int(headers.get("x-cpu-probe-cap-eff", "invalid"), 16)
  except ValueError:
    raise GateError("actual capability evidence is invalid") from None
  _require(capabilities == 0, "effective capabilities were not fully dropped")
  _require(
      headers.get("x-cpu-probe-no-new-privs") == "1",
      "actual no-new-privileges state is wrong",
  )
  _require(
      headers.get("x-cpu-probe-cache-write") == "ok",
      "runtime cache is not writable by the actual service user",
  )
  _require(
      headers.get("x-cpu-probe-model-write") == "erofs",
      "model snapshot did not reject writes with EROFS",
  )
  _require(
      headers.get("x-cpu-probe-rootfs-write") == "erofs",
      "container rootfs did not reject writes with EROFS",
  )

  status, _headers, _body = _request(
      port, "POST", "/v1/models", token=token, payload={}
  )
  _require(status == 405, "wrong method was not rejected")
  for path in ("/metrics", "/docs", "/openapi.json", "/tokenize", "/other"):
    status, _headers, _body = _request(port, "GET", path, token=token)
    _require(status == 404, f"blocked endpoint became reachable: {path}")

  status, headers, _body = _request(
      port,
      "POST",
      "/v1/chat/completions",
      token=token,
      payload={
          "model": SERVED_MODEL,
          "messages": [{"role": "user", "content": "CPU Docker probe"}],
      },
  )
  _require(status == 200, "allowed chat request did not pass")
  _require(
      headers.get("x-cpu-probe-authorization-present") == "false",
      "chat authorization header reached the downstream app",
  )

  status, _headers, _body = _request(
      port,
      "POST",
      "/v1/chat/completions",
      token=token,
      payload={
          "model": SERVED_MODEL,
          "messages": [{
              "role": "user",
              "content": [{
                  "type": "image_url",
                  "image_url": {"url": "https://invalid.example/image.png"},
              }],
          }],
      },
  )
  _require(status == 400, "explicit media input was not rejected")

  prefix = b'{"messages":[],"padding":"'
  suffix = b'"}'
  oversized = (
      prefix
      + (b"x" * (REQUEST_BODY_LIMIT + 1 - len(prefix) - len(suffix)))
      + suffix
  )
  _require(
      len(oversized) == REQUEST_BODY_LIMIT + 1,
      "oversized request fixture length drift",
  )
  status, _headers, response_body = _request(
      port,
      "POST",
      "/v1/chat/completions",
      token=token,
      raw_body=oversized,
  )
  _require(status == 413, "configured request-body cap was not enforced")
  _require(
      len(response_body) <= 1024,
      "request-too-large response was unexpectedly large",
  )


def _assert_raw_logs_clean(
    *,
    runtime: _CpuGateDockerRuntime,
    log_executor: SubprocessCommandExecutor,
    handle: DeploymentHandle,
    spec: ContainerDeploymentSpec,
    raw_token: str,
    inherited_canary: str,
) -> None:
  runtime.inspect_owned(handle, spec)
  result = log_executor.run(
      (DOCKER_BINARY, "logs", handle.container_id),
      env=MINIMAL_CONTAINER_ENV,
      timeout=15.0,
  )
  if result.timed_out:
    raise GateError("raw container log inspection timed out")
  if result.output_truncated:
    raise GateError("raw container log inspection exceeded its bound")
  if result.returncode != 0:
    raise GateError("raw container log inspection failed")
  raw_logs = result.stdout + result.stderr
  if raw_token in raw_logs:
    raise GateError("raw inference token reached container logs")
  if inherited_canary in raw_logs:
    raise GateError("host credential reached container logs")


def _capture_redacted_failure_log(
    *,
    runtime: _CpuGateDockerRuntime,
    handle: DeploymentHandle,
    spec: ContainerDeploymentSpec,
    raw_token: str,
    inherited_canary: str,
) -> str:
  runtime.inspect_owned(handle, spec)
  redacted = runtime.capture_log_tail(handle)
  redacted = redacted.replace(raw_token, "<redacted-inference-token>")
  redacted = redacted.replace(inherited_canary, "<redacted-host-canary>")
  return redacted[-4096:] if redacted else "<empty>"


def _handle_from_discovery(item: Any) -> DeploymentHandle:
  return DeploymentHandle(
      container_id=item.container_id,
      instance_id=item.instance_id,
      container_name=item.container_name,
      controller_id=item.controller_id,
      profile_id=item.profile_id,
      profile_hash=item.profile_hash,
      image_ref=item.image_ref,
      image_id=item.image_id,
  )


def _cleanup_container(
    runtime: DockerRuntime,
    *,
    controller_id: str,
    expected_instance_id: str,
    expected_image_id: str,
) -> None:
  discovered = runtime.discover_owned(controller_id)
  if not discovered:
    return
  if len(discovered) != 1:
    raise GateError("cleanup found multiple gate-owned containers")
  item = discovered[0]
  if (
      item.instance_id != expected_instance_id
      or item.image_id != expected_image_id
  ):
    raise GateError("cleanup ownership identity did not match")
  runtime.stop_and_remove(_handle_from_discovery(item))
  if runtime.discover_owned(controller_id):
    raise GateError("gate-owned container remained after cleanup")


def _remove_running_container(
    runtime: _CpuGateDockerRuntime,
    *,
    controller_id: str,
    handle: DeploymentHandle,
) -> None:
  discovered = runtime.discover_owned(controller_id)
  if (
      len(discovered) != 1
      or discovered[0].container_id != handle.container_id
      or discovered[0].running is not True
  ):
    raise GateError("production stop/remove target is not exactly running")
  runtime.stop_and_remove(handle)
  if runtime.discover_owned(controller_id):
    raise GateError("production stop/remove left an owned container")


def _discover_probe_images(
    executor: SubprocessCommandExecutor, *, nonce: str
) -> tuple[str, ...]:
  result = _run(
      executor,
      (
          DOCKER_BINARY,
          "image",
          "ls",
          "--all",
          "--no-trunc",
          "--quiet",
          "--filter",
          f"label={IMAGE_NONCE_LABEL}={nonce}",
      ),
      operation="probe_image_discovery",
  )
  image_ids = tuple(
      line.strip() for line in result.stdout.splitlines() if line.strip()
  )
  if len(image_ids) != len(set(image_ids)) or not all(
      _IMAGE_ID_RE.fullmatch(image_id) for image_id in image_ids
  ):
    raise GateError("probe image discovery returned ambiguous image IDs")
  for image_id in image_ids:
    inspected = _inspect_image(executor, image_id)
    labels = _nested(inspected, "Config", "Labels")
    if (
        inspected.get("Id") != image_id
        or not isinstance(labels, Mapping)
        or labels.get(IMAGE_NONCE_LABEL) != nonce
    ):
      raise GateError("probe image discovery returned foreign ownership")
  return image_ids


def _cleanup_probe_images(
    executor: SubprocessCommandExecutor,
    *,
    nonce: str,
    expected_image_id: str | None,
) -> None:
  image_ids = _discover_probe_images(executor, nonce=nonce)
  if expected_image_id is not None and image_ids != (expected_image_id,):
    raise GateError("expected gate-owned probe image set is not exact")
  for image_id in image_ids:
    _run(
        executor,
        (DOCKER_BINARY, "image", "rm", image_id),
        operation="probe_image_cleanup",
    )
    remaining = _optional_run(
        executor, (DOCKER_BINARY, "image", "inspect", image_id)
    )
    _require_image_absent(remaining, image_id, operation="probe image cleanup")
  if _discover_probe_images(executor, nonce=nonce):
    raise GateError("gate-owned probe images remained after cleanup")


def run_gate(base_image_id: str) -> dict[str, Any]:
  if not _IMAGE_ID_RE.fullmatch(base_image_id):
    raise GateError("--base_image must be an exact local sha256 image ID")
  uid, gid = _runtime_identity()
  executor = SubprocessCommandExecutor(capture_limit=4 * 1024 * 1024)
  raw_log_executor = SubprocessCommandExecutor(capture_limit=256 * 1024)
  base = _inspect_image(executor, base_image_id)
  _validate_base_alias(base, expected_image_id=base_image_id)
  initial_base_tags = frozenset(base.get("RepoTags") or ())
  initial_base_digests = frozenset(base.get("RepoDigests") or ())
  platform = f"{base.get('Os')}/{base.get('Architecture')}"
  if platform != "linux/amd64":
    raise GateError("CPU Docker gate currently requires linux/amd64")

  version = _run(
      executor,
      (DOCKER_BINARY, "version", "--format", "{{.Server.Version}}"),
      operation="docker_version",
  ).stdout.strip()
  nonce = secrets.token_hex(16)
  base_alias = f"multiverse-vllm-cpu-base-{nonce}:local"
  base_alias_created = False
  controller_id = str(uuid.uuid4())
  instance_id = uuid.uuid4().hex
  raw_token = secrets.token_urlsafe(48)
  token_digest = hashlib.sha256(raw_token.encode("ascii")).hexdigest()
  inherited_canary = "cpu-gate-canary-" + secrets.token_hex(16)
  previous_canary = os.environ.get("OPENAI_API_KEY")
  image_id: str | None = None
  handle: DeploymentHandle | None = None
  spec: ContainerDeploymentSpec | None = None
  cleanup_errors: list[str] = []
  primary_error: Exception | None = None
  result: dict[str, Any] | None = None

  with tempfile.TemporaryDirectory(
      prefix="multiverse-vllm-cpu-gate-"
  ) as raw_root:
    temporary_root = Path(raw_root)
    temporary_root.chmod(0o755)
    snapshot = temporary_root / "model"
    cache = temporary_root / "cache"
    snapshot.mkdir(mode=0o755)
    cache.mkdir(mode=0o700)
    port = _reserve_loopback_port()
    runtime = _CpuGateDockerRuntime(
        executor=executor,
        docker_binary=DOCKER_BINARY,
        id_factory=lambda: instance_id,
    )
    production_runtime = DockerRuntime(
        executor=executor,
        docker_binary=DOCKER_BINARY,
        id_factory=lambda: instance_id,
    )
    os.environ["OPENAI_API_KEY"] = inherited_canary
    try:
      _run(
          executor,
          (DOCKER_BINARY, "image", "tag", base_image_id, base_alias),
          operation="base_alias_create",
      )
      base_alias_created = True
      _validate_base_alias(
          _inspect_image(executor, base_alias),
          expected_image_id=base_image_id,
      )
      image_id = _build_probe_image(
          executor,
          base_image_reference=base_alias,
          base_inspect=base,
          nonce=nonce,
          temporary_root=temporary_root,
          uid=uid,
          gid=gid,
      )
      spec = _deployment_spec(
          controller_id=controller_id,
          profile_hash=_profile_hash(nonce),
          image_id=image_id,
          snapshot=snapshot,
          cache=cache,
          port=port,
          token_digest=token_digest,
          platform=platform,
          uid=uid,
          gid=gid,
      )
      production_argv = production_runtime.build_create_argv(spec, instance_id)
      cpu_argv = runtime.build_create_argv(spec, instance_id)
      _require(
          cpu_argv == cpu_create_argv(production_argv)
          and len(production_argv) == len(cpu_argv) + 2,
          "CPU argv changed more than the GPU pair",
      )
      _assert_unreachable(port)
      handle = runtime.create_and_start(spec)
      inspected = runtime.inspect_owned(handle, spec)
      _assert_cpu_specific_contract(
          inspected,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )
      _wait_until_ready(port, raw_token)
      _assert_http_boundary(
          port=port, token=raw_token, handle=handle, spec=spec
      )
      _assert_probe_files_clean(snapshot, cache)
      discovered = runtime.discover_owned(controller_id)
      _require(
          len(discovered) == 1
          and discovered[0].container_id == handle.container_id
          and discovered[0].running is True,
          "running ownership discovery failed",
      )
      _assert_raw_logs_clean(
          runtime=runtime,
          log_executor=raw_log_executor,
          handle=handle,
          spec=spec,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )

      _run(
          executor,
          (DOCKER_BINARY, "stop", "--timeout", "5", handle.container_id),
          operation="cpu_probe_container_stop",
      )
      _assert_unreachable(port)
      discovered = runtime.discover_owned(controller_id)
      _require(
          len(discovered) == 1 and discovered[0].running is False,
          "stopped ownership discovery failed",
      )
      _assert_raw_logs_clean(
          runtime=runtime,
          log_executor=raw_log_executor,
          handle=handle,
          spec=spec,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )

      _run(
          executor,
          (DOCKER_BINARY, "start", handle.container_id),
          operation="cpu_probe_container_restart",
      )
      _wait_until_ready(port, raw_token)
      _assert_http_boundary(
          port=port, token=raw_token, handle=handle, spec=spec
      )
      _assert_probe_files_clean(snapshot, cache)
      _assert_raw_logs_clean(
          runtime=runtime,
          log_executor=raw_log_executor,
          handle=handle,
          spec=spec,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )
      _run(
          executor,
          (DOCKER_BINARY, "kill", "--signal", "KILL", handle.container_id),
          operation="cpu_probe_container_kill",
      )
      _assert_unreachable(port)
      discovered = runtime.discover_owned(controller_id)
      _require(
          len(discovered) == 1 and discovered[0].running is False,
          "terminated ownership discovery failed",
      )
      _assert_raw_logs_clean(
          runtime=runtime,
          log_executor=raw_log_executor,
          handle=handle,
          spec=spec,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )

      _run(
          executor,
          (DOCKER_BINARY, "start", handle.container_id),
          operation="cpu_probe_container_final_restart",
      )
      _wait_until_ready(port, raw_token)
      _assert_http_boundary(
          port=port, token=raw_token, handle=handle, spec=spec
      )
      _assert_probe_files_clean(snapshot, cache)
      _assert_raw_logs_clean(
          runtime=runtime,
          log_executor=raw_log_executor,
          handle=handle,
          spec=spec,
          raw_token=raw_token,
          inherited_canary=inherited_canary,
      )
      _remove_running_container(
          runtime,
          controller_id=controller_id,
          handle=handle,
      )
      missing = _optional_run(
          executor, (DOCKER_BINARY, "inspect", handle.container_id)
      )
      _require_container_absent(
          missing,
          handle.container_id,
          operation="exact owned container cleanup",
      )
      result = {
          "assertions": [
              "immutable_image_identity",
              "generated_ownership_identity",
              "common_container_isolation_contract",
              "credential_non_inheritance",
              "loopback_only_publication",
              "inference_guard_authentication_and_routes",
              "attestation_headers",
              "actual_uid_cache_and_readonly_filesystem",
              "actual_caps_and_no_new_privileges",
              "raw_log_credential_absence_each_transition",
              "stop_restart_forced_exit",
              "running_production_stop_remove",
              "exact_owned_cleanup",
          ],
          "base_image_id": base_image_id,
          "container_id": handle.container_id,
          "docker_server_version": version,
          "instance_id": instance_id,
          "platform": platform,
          "probe_image_id": image_id,
          "status": "passed",
      }
    except Exception as error:
      safe_error = str(error).replace(raw_token, "<redacted-inference-token>")
      safe_error = safe_error.replace(
          inherited_canary, "<redacted-host-canary>"
      )
      primary_error = GateError(safe_error)
      if handle is not None and spec is not None:
        try:
          failure_log = _capture_redacted_failure_log(
              runtime=runtime,
              handle=handle,
              spec=spec,
              raw_token=raw_token,
              inherited_canary=inherited_canary,
          )
        except Exception:
          primary_error = GateError(
              f"{safe_error}; redacted failure log capture unavailable"
          )
        else:
          primary_error = GateError(
              f"{safe_error}; redacted failure log tail: {failure_log}"
          )
    finally:
      try:
        _cleanup_container(
            runtime,
            controller_id=controller_id,
            expected_instance_id=instance_id,
            expected_image_id=image_id or "",
        )
      except Exception as error:
        cleanup_errors.append(f"container cleanup: {error}")
      try:
        _cleanup_probe_images(
            executor,
            nonce=nonce,
            expected_image_id=image_id,
        )
      except Exception as error:
        cleanup_errors.append(f"image cleanup: {error}")
      try:
        _cleanup_base_alias(
            executor,
            alias=base_alias,
            expected_image_id=base_image_id,
            required=base_alias_created,
        )
      except Exception as error:
        cleanup_errors.append(f"base alias cleanup: {error}")
      try:
        final_base = _inspect_image(executor, base_image_id)
        _validate_base_alias(final_base, expected_image_id=base_image_id)
        if (
            frozenset(final_base.get("RepoTags") or ()) != initial_base_tags
            or frozenset(final_base.get("RepoDigests") or ())
            != initial_base_digests
        ):
          raise GateError("base image references changed after cleanup")
      except Exception as error:
        cleanup_errors.append(f"base identity cleanup check: {error}")
      if previous_canary is None:
        os.environ.pop("OPENAI_API_KEY", None)
      else:
        os.environ["OPENAI_API_KEY"] = previous_canary

  if primary_error is not None or cleanup_errors:
    pieces = []
    if primary_error is not None:
      pieces.append(str(primary_error))
    pieces.extend(cleanup_errors)
    raise GateError("; ".join(pieces))
  if result is None:
    raise GateError("CPU Docker gate produced no result")
  return result


def _build_parser() -> argparse.ArgumentParser:
  parser = argparse.ArgumentParser(
      description="Run the fail-loud MultiVerse vLLM CPU Docker release gate."
  )
  parser.add_argument(
      "--base_image",
      required=True,
      help="already-local immutable image ID (sha256:<64 lowercase hex>)",
  )
  return parser


def main() -> int:
  args = _build_parser().parse_args()
  try:
    result = run_gate(args.base_image)
  except Exception as error:
    print(
        json.dumps({"error": str(error), "status": "failed"}, sort_keys=True),
        file=sys.stderr,
    )
    return 1
  print(json.dumps(result, indent=2, sort_keys=True))
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
