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

"""Tests for multiverse.vllm_deployment.container_runtime."""

from __future__ import annotations

from collections.abc import Mapping
from collections.abc import Sequence
from dataclasses import replace
import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from multiverse.vllm_deployment.container_runtime import ContainerDeploymentSpec
from multiverse.vllm_deployment.container_runtime import ContainerRuntimeError
from multiverse.vllm_deployment.container_runtime import ContainerRuntimeErrorCode
from multiverse.vllm_deployment.container_runtime import CONTROLLER_LABEL
from multiverse.vllm_deployment.container_runtime import DeploymentHandle
from multiverse.vllm_deployment.container_runtime import DockerRuntime
from multiverse.vllm_deployment.container_runtime import hash_inference_token
from multiverse.vllm_deployment.container_runtime import INSTANCE_LABEL
from multiverse.vllm_deployment.container_runtime import MANAGED_LABEL
from multiverse.vllm_deployment.container_runtime import MINIMAL_CONTAINER_ENV
from multiverse.vllm_deployment.container_runtime import PodmanRuntime
from multiverse.vllm_deployment.container_runtime import POLICY_LABEL
from multiverse.vllm_deployment.container_runtime import ProcessResult
from multiverse.vllm_deployment.container_runtime import PROFILE_HASH_LABEL
from multiverse.vllm_deployment.container_runtime import PROFILE_LABEL

_DOCKER = "/usr/bin/docker"
_CONTROLLER_ID = "32782b2f-17ef-4f39-8b46-365b0301f053"
_INSTANCE_ID = "0123456789abcdef0123456789abcdef"
_CONTAINER_ID = "a" * 64
_IMAGE_DIGEST = "1" * 64
_IMAGE_ID_DIGEST = "2" * 64
_PROFILE_HASH = "3" * 64
_TOKEN_DIGEST = "4" * 64


class FakeExecutor:

  def __init__(
      self,
      results: Sequence[ProcessResult],
      *,
      image_result: ProcessResult | None = None,
  ) -> None:
    self.results = list(results)
    self.calls: list[tuple[tuple[str, ...], Mapping[str, str], float]] = []
    self.image_result = image_result or ProcessResult(
        0,
        stdout=json.dumps([{
            "Id": f"sha256:{_IMAGE_ID_DIGEST}",
            "Os": "linux",
            "Architecture": "amd64",
        }]),
    )

  def run(
      self,
      argv: Sequence[str],
      *,
      env: Mapping[str, str],
      timeout: float,
  ) -> ProcessResult:
    self.calls.append((tuple(argv), dict(env), timeout))
    if tuple(argv[1:3]) == ("image", "inspect"):
      return self.image_result
    if not self.results:
      raise AssertionError(f"unexpected Docker command: {argv!r}")
    return self.results.pop(0)


@pytest.fixture
def deployment_spec(tmp_path: Path) -> ContainerDeploymentSpec:
  snapshot = tmp_path / "model snapshot"
  cache = tmp_path / "runtime cache"
  snapshot.mkdir()
  cache.mkdir()
  return ContainerDeploymentSpec(
      controller_id=_CONTROLLER_ID,
      profile_id="qwen3-8b",
      profile_hash=_PROFILE_HASH,
      image_ref=f"registry.example:5443/multiverse/vllm@sha256:{_IMAGE_DIGEST}",
      image_id=f"sha256:{_IMAGE_ID_DIGEST}",
      expected_platform="linux/amd64",
      snapshot_path=snapshot,
      runtime_cache_path=cache,
      runtime_cache_container_path="/var/cache/multiverse-vllm",
      gpu_ids=("0",),
      host_port=8777,
      served_model_name="qwen3-8b",
      tensor_parallel_size=1,
      max_model_len=262144,
      gpu_memory_utilization=0.9,
      max_num_seqs=16,
      max_num_batched_tokens=65536,
      dtype="auto",
      quantization="fp8",
      disable_custom_all_reduce=True,
      enable_prefix_caching=True,
      stream_interval=20,
      language_model_only=True,
      inference_token_sha256=_TOKEN_DIGEST,
      inference_max_body_bytes=4 * 1024 * 1024,
      shm_size="16g",
      tmpfs_size="1g",
      pids_limit=4096,
      log_max_size="10m",
      enable_auto_tool_choice=True,
      tool_call_parser="hermes",
      reasoning_parser="deepseek_r1",
      pytorch_cuda_alloc_conf="expandable_segments:True",
  )


def _labels(
    spec: ContainerDeploymentSpec, instance_id: str = _INSTANCE_ID
) -> dict[str, str]:
  return {
      MANAGED_LABEL: "true",
      CONTROLLER_LABEL: spec.controller_id,
      INSTANCE_LABEL: instance_id,
      PROFILE_LABEL: spec.profile_id,
      PROFILE_HASH_LABEL: spec.profile_hash,
      POLICY_LABEL: "1",
  }


def _server_args(spec: ContainerDeploymentSpec) -> list[str]:
  result = [
      "/models/model",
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
  if spec.quantization:
    result += ["--quantization", spec.quantization]
  if spec.disable_custom_all_reduce:
    result.append("--disable-custom-all-reduce")
  if spec.enable_prefix_caching:
    result.append("--enable-prefix-caching")
  result += ["--stream-interval", str(spec.stream_interval)]
  if spec.language_model_only:
    result.append("--language-model-only")
  if spec.enable_auto_tool_choice:
    result.append("--enable-auto-tool-choice")
  if spec.tool_call_parser:
    result += ["--tool-call-parser", spec.tool_call_parser]
  if spec.reasoning_parser:
    result += ["--reasoning-parser", spec.reasoning_parser]
  result += [
      "--middleware",
      spec.middleware,
      "--disable-fastapi-docs",
  ]
  return result


def _inspect_object(
    spec: ContainerDeploymentSpec,
    *,
    instance_id: str = _INSTANCE_ID,
    container_id: str = _CONTAINER_ID,
    running: bool = False,
) -> dict[str, Any]:
  return {
      "Id": container_id,
      "Name": f"/multiverse-vllm-{instance_id}",
      "Image": spec.image_id,
      "Platform": spec.expected_platform,
      "State": {"Running": running},
      "Config": {
          "Image": spec.image_ref,
          "Labels": _labels(spec, instance_id),
          "User": spec.user,
          "WorkingDir": spec.runtime_cache_container_path,
          "Cmd": _server_args(spec),
          "Env": [
              "PATH=/usr/local/bin:/usr/bin:/bin",
              f"MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256={spec.inference_token_sha256}",
              f"MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES={spec.inference_max_body_bytes}",
              f"MULTIVERSE_VLLM_DEPLOYMENT_ID={instance_id}",
              f"MULTIVERSE_VLLM_PROFILE_HASH={spec.profile_hash}",
              f"MULTIVERSE_VLLM_IMAGE_DIGEST={spec.image_id}",
              "HOME=/var/cache/multiverse-vllm/home",
              "XDG_CACHE_HOME=/var/cache/multiverse-vllm/xdg",
              "HF_HOME=/var/cache/multiverse-vllm/huggingface",
              "VLLM_CACHE_ROOT=/var/cache/multiverse-vllm/vllm",
              "TRITON_CACHE_DIR=/var/cache/multiverse-vllm/triton",
              "TORCHINDUCTOR_CACHE_DIR=/var/cache/multiverse-vllm/torchinductor",
              "VLLM_NO_USAGE_STATS=1",
              "VLLM_DO_NOT_TRACK=1",
              "DO_NOT_TRACK=1",
              "HF_HUB_OFFLINE=1",
              "TRANSFORMERS_OFFLINE=1",
              "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True",
          ],
      },
      "HostConfig": {
          "PortBindings": {
              f"{spec.container_port}/tcp": [
                  {"HostIp": "127.0.0.1", "HostPort": str(spec.host_port)}
              ]
          },
          "NetworkMode": "bridge",
          "IpcMode": "private",
          "Privileged": False,
          "ReadonlyRootfs": True,
          "CapDrop": ["ALL"],
          "CapAdd": None,
          "SecurityOpt": ["no-new-privileges=true"],
          "Tmpfs": {"/tmp": f"rw,nosuid,nodev,size={spec.tmpfs_size}"},
          "PidsLimit": spec.pids_limit,
          "ShmSize": 16 * 1024**3,
          "PublishAllPorts": False,
          "AutoRemove": False,
          "RestartPolicy": {"Name": "no", "MaximumRetryCount": 0},
          "LogConfig": {
              "Type": "json-file",
              "Config": {
                  "max-size": spec.log_max_size,
                  "max-file": "3",
              },
          },
          "DeviceRequests": [{
              "Driver": "",
              "Count": 0,
              "DeviceIDs": list(spec.gpu_ids),
              "Capabilities": [["gpu"]],
              "Options": {},
          }],
          "Binds": None,
          "Devices": None,
      },
      "Mounts": [
          {
              "Type": "bind",
              "Source": str(spec.snapshot_path.resolve()),
              "Destination": "/models/model",
              "RW": False,
          },
          {
              "Type": "bind",
              "Source": str(spec.runtime_cache_path.resolve()),
              "Destination": spec.runtime_cache_container_path,
              "RW": True,
          },
      ],
  }


def _inspect_result(value: Mapping[str, Any]) -> ProcessResult:
  return ProcessResult(0, stdout=json.dumps([value]))


def _runtime(executor: FakeExecutor) -> DockerRuntime:
  return DockerRuntime(
      executor=executor,
      docker_binary=_DOCKER,
      id_factory=lambda: _INSTANCE_ID,
  )


def _podman_runtime(executor: FakeExecutor, tmp_path: Path) -> PodmanRuntime:
  home = tmp_path / "podman-home"
  runtime_dir = tmp_path / "podman-runtime"
  home.mkdir(mode=0o700, exist_ok=True)
  runtime_dir.mkdir(mode=0o700, exist_ok=True)
  return PodmanRuntime(
      executor=executor,
      podman_binary="/usr/bin/podman",
      home=home,
      runtime_dir=runtime_dir,
      id_factory=lambda: _INSTANCE_ID,
  )


def _podman_inspect_object(
    spec: ContainerDeploymentSpec,
    runtime: PodmanRuntime,
    *,
    running: bool = False,
) -> dict[str, Any]:
  inspected = _inspect_object(spec, running=running)
  inspected["Name"] = inspected["Name"].removeprefix("/")
  inspected["Image"] = spec.image_id.removeprefix("sha256:")
  inspected["ImageName"] = spec.image_ref
  inspected["Config"]["CreateCommand"] = list(
      runtime.build_create_argv(spec, _INSTANCE_ID)
  )
  inspected["HostConfig"]["CapDrop"] = ["CAP_ALL"]
  inspected["HostConfig"]["SecurityOpt"] = ["no-new-privileges"]
  inspected["HostConfig"]["LogConfig"] = {
      "Type": "k8s-file",
      "Config": {"max-size": spec.log_max_size},
  }
  inspected["HostConfig"].pop("DeviceRequests")
  inspected["HostConfig"]["Devices"] = [
      {"PathOnHost": "/dev/nvidia2", "PathInContainer": "/dev/nvidia2"}
  ]
  return inspected


def _handle(spec: ContainerDeploymentSpec) -> DeploymentHandle:
  return DeploymentHandle(
      container_id=_CONTAINER_ID,
      instance_id=_INSTANCE_ID,
      container_name=f"multiverse-vllm-{_INSTANCE_ID}",
      controller_id=spec.controller_id,
      profile_id=spec.profile_id,
      profile_hash=spec.profile_hash,
      image_ref=spec.image_ref,
      image_id=spec.image_id,
  )


def test_create_argv_is_shell_free_and_fully_constrained(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  runtime = _runtime(FakeExecutor([]))
  argv = runtime.build_create_argv(deployment_spec, _INSTANCE_ID)

  assert isinstance(argv, tuple)
  assert argv[:3] == (_DOCKER, "create", "--pull=never")
  assert "bash" not in argv
  assert "sh" not in argv
  assert "-c" not in argv
  assert "--entrypoint" not in argv
  assert "--network" in argv
  assert argv[argv.index("--network") + 1] == "bridge"
  assert "host" not in argv
  assert argv[argv.index("--publish") + 1] == "127.0.0.1:8777:8000"
  assert argv[argv.index("--gpus") + 1] == '"device=0"'
  assert "all" not in argv
  assert "--read-only" in argv
  assert "ALL" in argv
  assert "no-new-privileges=true" in argv
  assert "2000:0" in argv
  assert deployment_spec.image_ref in argv
  assert not any("latest" in item for item in argv)
  assert not any("pip install" in item for item in argv)
  assert f"MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256={_TOKEN_DIGEST}" in argv
  assert "MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES=4194304" in argv
  assert f"MULTIVERSE_VLLM_DEPLOYMENT_ID={_INSTANCE_ID}" in argv
  assert f"MULTIVERSE_VLLM_PROFILE_HASH={_PROFILE_HASH}" in argv
  assert f"MULTIVERSE_VLLM_IMAGE_DIGEST={deployment_spec.image_id}" in argv
  assert "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True" in argv
  assert argv[argv.index("--workdir") + 1] == "/var/cache/multiverse-vllm"
  assert "--language-model-only" in argv
  assert "HOME=/var/cache/multiverse-vllm/home" in argv
  assert "VLLM_CACHE_ROOT=/var/cache/multiverse-vllm/vllm" in argv
  assert "VLLM_NO_USAGE_STATS=1" in argv
  assert "VLLM_DO_NOT_TRACK=1" in argv
  assert "DO_NOT_TRACK=1" in argv
  assert "HF_HUB_OFFLINE=1" in argv
  assert "TRANSFORMERS_OFFLINE=1" in argv
  assert "--max-model-len" in argv
  assert argv[argv.index("--max-model-len") + 1] == "262144"
  assert "--gpu-memory-utilization" in argv
  assert "--max-num-seqs" in argv
  assert "--max-num-batched-tokens" in argv
  assert argv[argv.index("--quantization") + 1] == "fp8"
  assert "--disable-custom-all-reduce" in argv
  assert "--enable-prefix-caching" in argv
  assert argv[argv.index("--stream-interval") + 1] == "20"
  assert not any("HF_TOKEN" in item or "API_KEY" in item for item in argv)


def test_operator_path_shell_metacharacters_remain_one_inert_argv_element(
    deployment_spec: ContainerDeploymentSpec, tmp_path: Path
) -> None:
  snapshot = tmp_path / "snapshot; touch SHOULD_NOT_EXIST && $(id)"
  snapshot.mkdir()
  spec = replace(deployment_spec, snapshot_path=snapshot)
  argv = _runtime(FakeExecutor([])).build_create_argv(spec, _INSTANCE_ID)

  mount = next(item for item in argv if f"src={snapshot}" in item)
  assert mount == f"type=bind,src={snapshot},dst=/models/model,readonly"
  assert "touch" not in argv
  assert "$(id)" not in argv


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("profile_id", "qwen; touch /tmp/pwn"),
        ("served_model_name", "qwen && id"),
        ("image_ref", "vllm/vllm-openai:latest"),
        ("image_ref", "vllm/vllm@sha256:" + "a" * 63 + ";"),
        ("gpu_ids", ("all",)),
        ("gpu_ids", ("0;id",)),
        ("runtime_cache_container_path", "/tmp/../etc"),
        ("middleware", "safe.middleware;id"),
    ],
)
def test_untrusted_or_unsafe_runtime_values_are_rejected(
    deployment_spec: ContainerDeploymentSpec, field: str, value: Any
) -> None:
  with pytest.raises((TypeError, ValueError)):
    replace(deployment_spec, **{field: value})


def test_config_supported_gpu_and_image_forms_are_accepted(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  mig = "MIG-GPU-12345678-1234-1234-1234-123456789abc/1/0"
  spec = replace(
      deployment_spec,
      profile_id="p" * 64,
      served_model_name="m" * 128,
      gpu_ids=(mig,),
  )
  assert spec.gpu_ids == (mig,)
  assert ":5443/" in spec.image_ref


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("tensor_parallel_size", True),
        ("tensor_parallel_size", 2),
        ("pids_limit", True),
        ("profile_id", "p" * 65),
        ("served_model_name", "m" * 129),
    ],
)
def test_runtime_validation_matches_strict_config_bounds(
    deployment_spec: ContainerDeploymentSpec, field: str, value: Any
) -> None:
  with pytest.raises(ValueError):
    replace(deployment_spec, **{field: value})


@pytest.mark.parametrize(
    ("field", "value", "argument"),
    [
        # The container has no list of allowed values: the model file decides
        # and the vLLM server accepts or refuses.
        ("dtype", "bfloat16", "bfloat16"),
        ("quantization", "awq", "awq"),
        ("tool_call_parser", "llama3_json", "llama3_json"),
        ("tool_call_parser", "Mistral.v11", "Mistral.v11"),
        ("reasoning_parser", "openai_gptoss", "openai_gptoss"),
        (
            "pytorch_cuda_alloc_conf",
            "max_split_size_mb:128",
            "PYTORCH_CUDA_ALLOC_CONF=max_split_size_mb:128",
        ),
        (
            "pytorch_cuda_alloc_conf",
            "expandable_segments:True,max_split_size_mb:128",
            (
                "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True,"
                "max_split_size_mb:128"
            ),
        ),
    ],
)
def test_container_accepts_any_safely_spelled_option_value(
    deployment_spec: ContainerDeploymentSpec,
    field: str,
    value: str,
    argument: str,
) -> None:
  spec = replace(deployment_spec, **{field: value})
  argv = _runtime(FakeExecutor([])).build_create_argv(spec, _INSTANCE_ID)
  assert argv.count(argument) == 1


@pytest.mark.parametrize(
    "field",
    [
        "dtype",
        "quantization",
        "tool_call_parser",
        "reasoning_parser",
        "pytorch_cuda_alloc_conf",
    ],
)
@pytest.mark.parametrize(
    "value",
    ["--entrypoint", "-x", "two words", "a;b", "$(id)", "a'b", "", 7],
)
def test_container_rejects_option_values_that_are_not_one_inert_word(
    deployment_spec: ContainerDeploymentSpec, field: str, value: Any
) -> None:
  with pytest.raises(ValueError, match=f"{field} must start with"):
    replace(deployment_spec, **{field: value})


def test_container_passes_no_flag_for_an_absent_option(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  absent = dict.fromkeys((
      "gpu_memory_utilization",
      "max_num_seqs",
      "max_num_batched_tokens",
      "dtype",
      "quantization",
      "disable_custom_all_reduce",
      "enable_prefix_caching",
      "stream_interval",
      "language_model_only",
      "tool_call_parser",
      "reasoning_parser",
      "pytorch_cuda_alloc_conf",
  ))
  spec = replace(deployment_spec, enable_auto_tool_choice=False, **absent)
  argv = _runtime(FakeExecutor([])).build_create_argv(spec, _INSTANCE_ID)

  command = argv[argv.index(spec.image_ref) + 1 :]
  assert command == (
      "/models/model",
      "--served-model-name",
      "qwen3-8b",
      "--host",
      "0.0.0.0",
      "--port",
      "8000",
      "--tensor-parallel-size",
      "1",
      "--max-model-len",
      "262144",
      "--middleware",
      "multiverse.vllm_deployment.inference_guard.InferenceGuard",
      "--disable-fastapi-docs",
  )
  assert not any(item.startswith("PYTORCH_CUDA_ALLOC_CONF") for item in argv)
  # The created container is verified against the same shorter command.
  inspected = _inspect_object(spec)
  inspected["Config"]["Cmd"] = list(command)
  inspected["Config"]["Env"] = [
      item
      for item in inspected["Config"]["Env"]
      if not item.startswith("PYTORCH_CUDA_ALLOC_CONF")
  ]
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
      _inspect_result(inspected),
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
  ])
  assert _runtime(executor).create_and_start(spec) == _handle(spec)
  assert executor.results == []


def test_container_names_the_gpu_count_it_needs(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  """The schema leaves tensor_parallel_size optional; a container cannot."""
  with pytest.raises(
      ValueError,
      match=(
          "tensor_parallel_size is required for a container deployment: the"
          " container is given exactly that many explicit GPU IDs"
      ),
  ):
    replace(deployment_spec, tensor_parallel_size=None)


def test_create_inspects_complete_contract_before_start(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
      _inspect_result(_inspect_object(deployment_spec)),
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
  ])
  runtime = _runtime(executor)

  handle = runtime.create_and_start(deployment_spec)

  assert handle == _handle(deployment_spec)
  commands = [call[0][1] for call in executor.calls]
  assert commands == ["image", "create", "inspect", "start"]
  for _, env, _ in executor.calls:
    assert env == dict(MINIMAL_CONTAINER_ENV)
    assert "HOME" not in env
    assert "HF_TOKEN" not in env
    assert "OPENAI_API_KEY" not in env
  assert executor.results == []


def test_contract_mismatch_never_starts_and_cleans_only_verified_owner(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  wrong_contract = _inspect_object(deployment_spec)
  wrong_contract["HostConfig"]["NetworkMode"] = "host"
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID),
      _inspect_result(wrong_contract),
      _inspect_result(wrong_contract),
      ProcessResult(0),
  ])
  runtime = _runtime(executor)

  with pytest.raises(ContainerRuntimeError) as raised:
    runtime.create_and_start(deployment_spec)

  assert raised.value.code == ContainerRuntimeErrorCode.CONTRACT_MISMATCH
  assert [call[0][1] for call in executor.calls] == [
      "image",
      "create",
      "inspect",
      "inspect",
      "rm",
  ]
  assert executor.calls[-1][0] == (
      _DOCKER,
      "rm",
      "--force",
      _CONTAINER_ID,
  )


def test_foreign_labels_prevent_start_stop_and_cleanup(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  foreign = _inspect_object(deployment_spec)
  foreign["Config"]["Labels"][
      CONTROLLER_LABEL
  ] = "9eaa925b-cd20-47ec-98ba-c8a58284874a"
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID),
      _inspect_result(foreign),
      _inspect_result(foreign),
  ])

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).create_and_start(deployment_spec)

  assert raised.value.code == ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT
  assert [call[0][1] for call in executor.calls] == [
      "image",
      "create",
      "inspect",
      "inspect",
  ]


def test_stop_and_remove_running_container_reverifies_before_each_mutation(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor([
      _inspect_result(_inspect_object(deployment_spec, running=True)),
      ProcessResult(0),
      _inspect_result(_inspect_object(deployment_spec, running=False)),
      ProcessResult(0),
  ])
  runtime = _runtime(executor)

  runtime.stop_and_remove(_handle(deployment_spec))

  assert [call[0][1] for call in executor.calls] == [
      "inspect",
      "stop",
      "inspect",
      "rm",
  ]
  assert executor.calls[1][0][-1] == _CONTAINER_ID
  assert executor.calls[-1][0][-1] == _CONTAINER_ID


def test_stop_and_remove_already_exited_container_skips_stop(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor([
      _inspect_result(_inspect_object(deployment_spec, running=False)),
      _inspect_result(_inspect_object(deployment_spec, running=False)),
      ProcessResult(0),
  ])

  _runtime(executor).stop_and_remove(_handle(deployment_spec))

  assert [call[0][1] for call in executor.calls] == [
      "inspect",
      "inspect",
      "rm",
  ]


def test_stop_refuses_forged_handle_without_any_mutation(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  foreign = _inspect_object(deployment_spec)
  foreign["Config"]["Labels"][PROFILE_HASH_LABEL] = "f" * 64
  executor = FakeExecutor([_inspect_result(foreign)])

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).stop_and_remove(_handle(deployment_spec))

  assert raised.value.code == ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT
  assert [call[0][1] for call in executor.calls] == ["inspect"]


def test_discovery_uses_exact_labels_and_validates_every_result(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
      _inspect_result(_inspect_object(deployment_spec, running=True)),
  ])
  runtime = _runtime(executor)

  found = runtime.discover_owned(_CONTROLLER_ID)

  assert len(found) == 1
  assert found[0].container_id == _CONTAINER_ID
  assert found[0].running is True
  discover_argv = executor.calls[0][0]
  assert discover_argv == (
      _DOCKER,
      "ps",
      "--all",
      "--no-trunc",
      "--filter",
      f"label={MANAGED_LABEL}=true",
      "--filter",
      f"label={CONTROLLER_LABEL}={_CONTROLLER_ID}",
      "--format",
      "{{.ID}}",
  )


def test_discovery_rejects_partial_or_extra_multiverse_labels(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  partial = _inspect_object(deployment_spec)
  del partial["Config"]["Labels"][PROFILE_HASH_LABEL]
  executor = FakeExecutor([
      ProcessResult(0, stdout=_CONTAINER_ID),
      _inspect_result(partial),
  ])

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).discover_owned(_CONTROLLER_ID)

  assert raised.value.code == ContainerRuntimeErrorCode.OWNERSHIP_CONFLICT


@pytest.mark.parametrize(
    ("section", "key", "value", "expected_name"),
    [
        ("HostConfig", "Privileged", True, "privileged"),
        ("HostConfig", "ReadonlyRootfs", False, "rootfs"),
        ("HostConfig", "CapDrop", [], "capabilities"),
        ("HostConfig", "NetworkMode", "host", "network"),
        ("HostConfig", "PidsLimit", 0, "pids"),
        ("Config", "User", "0:0", "user"),
        ("Config", "Env", ["HF_TOKEN=secret"], "environment"),
        (
            "Config",
            "Env",
            ["VLLM_NO_USAGE_STATS=0"],
            "environment",
        ),
    ],
)
def test_inspection_fails_closed_for_security_contract_drift(
    deployment_spec: ContainerDeploymentSpec,
    section: str,
    key: str,
    value: Any,
    expected_name: str,
) -> None:
  inspected = _inspect_object(deployment_spec)
  inspected[section][key] = value
  executor = FakeExecutor([_inspect_result(inspected)])

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).inspect_owned(_handle(deployment_spec), deployment_spec)

  assert raised.value.code == ContainerRuntimeErrorCode.CONTRACT_MISMATCH
  assert expected_name in raised.value.diagnostic


def test_errors_are_typed_bounded_and_redacted() -> None:
  secret = "do-not-print-me"
  executor = FakeExecutor([
      ProcessResult(
          1,
          stderr=("x" * 4000)
          + f" Authorization: Bearer {secret} API_KEY={secret}",
      )
  ])

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).discover_owned(_CONTROLLER_ID)

  error = raised.value
  assert error.code == ContainerRuntimeErrorCode.COMMAND_FAILED
  assert secret not in error.diagnostic
  assert secret not in str(error)
  assert "<redacted>" in error.diagnostic
  assert len(error.diagnostic.encode()) <= 2051  # optional UTF-8 ellipsis


def test_timeout_is_typed_and_does_not_expose_argv() -> None:
  executor = FakeExecutor(
      [ProcessResult(-9, stderr="token=secret-value", timed_out=True)]
  )

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).discover_owned(_CONTROLLER_ID)

  assert raised.value.code == ContainerRuntimeErrorCode.TIMEOUT
  assert "secret-value" not in str(raised.value)
  assert not hasattr(raised.value, "argv")


def test_exact_inspect_not_found_has_specific_type(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor(
      [ProcessResult(1, stderr=f"Error: No such container: {_CONTAINER_ID}\n")]
  )

  with pytest.raises(ContainerRuntimeError) as raised:
    _runtime(executor).inspect_owned(_handle(deployment_spec))

  assert raised.value.code == ContainerRuntimeErrorCode.NOT_FOUND


def test_invalid_generated_identity_reaches_no_docker(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  executor = FakeExecutor([])
  runtime = DockerRuntime(
      executor=executor,
      docker_binary=_DOCKER,
      id_factory=lambda: "caller-selected; docker rm important",
  )

  with pytest.raises(ValueError):
    runtime.create_and_start(deployment_spec)

  assert executor.calls == []


def test_hash_helper_does_not_accept_weak_tokens() -> None:
  with pytest.raises(ValueError):
    hash_inference_token(b"short")
  token = b"a" * 32
  digest = hashlib.sha256(token).hexdigest()
  assert hash_inference_token(token) == digest


def test_source_never_constructs_a_shell_command() -> None:
  source = (
      Path(__file__).parents[4]
      / "multiverse"
      / "vllm_deployment"
      / "container_runtime.py"
  ).read_text(encoding="utf-8")
  assert "shell=True" not in source
  assert '"bash"' not in source
  assert '"sh"' not in source
  assert "pip install" not in source
  assert ".join(argv)" not in source


def test_podman_uses_same_spec_with_cdi_and_no_docker_gpu_flag(
    deployment_spec: ContainerDeploymentSpec, tmp_path: Path
) -> None:
  runtime = _podman_runtime(FakeExecutor([]), tmp_path)
  spec = replace(
      deployment_spec,
      gpu_ids=("2", "7"),
      tensor_parallel_size=2,
  )

  argv = runtime.build_create_argv(spec, _INSTANCE_ID)

  assert argv[:3] == ("/usr/bin/podman", "create", "--pull=never")
  assert "--gpus" not in argv
  assert argv.count("--device") == 2
  assert "nvidia.com/gpu=2" in argv
  assert "nvidia.com/gpu=7" in argv
  assert "--userns" in argv
  assert argv[argv.index("--userns") + 1] == "keep-id:uid=2000,gid=0"
  assert argv[argv.index("--log-driver") + 1] == "k8s-file"
  assert not any(item.startswith("max-file=") for item in argv)
  assert argv[argv.index("--network") + 1] == "bridge"
  assert "host" not in argv


def test_docker_accepts_explicit_nonroot_host_identity(
    deployment_spec: ContainerDeploymentSpec,
) -> None:
  spec = replace(deployment_spec, user="1234:5678")

  argv = _runtime(FakeExecutor([])).build_create_argv(spec, _INSTANCE_ID)

  assert argv[argv.index("--user") + 1] == "1234:5678"


def test_podman_rejects_user_not_bound_by_keep_id(
    deployment_spec: ContainerDeploymentSpec, tmp_path: Path
) -> None:
  spec = replace(deployment_spec, user="1234:5678")

  with pytest.raises(ValueError, match="keep-id"):
    _podman_runtime(FakeExecutor([]), tmp_path).build_create_argv(
        spec, _INSTANCE_ID
    )


def test_podman_create_normalizes_inspect_and_uses_isolated_environment(
    deployment_spec: ContainerDeploymentSpec, tmp_path: Path
) -> None:
  executor = FakeExecutor([])
  runtime = _podman_runtime(executor, tmp_path)
  executor.results.extend([
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
      _inspect_result(_podman_inspect_object(deployment_spec, runtime)),
      ProcessResult(0, stdout=_CONTAINER_ID + "\n"),
  ])

  handle = runtime.create_and_start(deployment_spec)

  assert handle == _handle(deployment_spec)
  assert [call[0][1] for call in executor.calls] == [
      "image",
      "create",
      "inspect",
      "start",
  ]
  for _, env, _ in executor.calls:
    assert env["HOME"] == str(tmp_path / "podman-home")
    assert env["XDG_RUNTIME_DIR"] == str(tmp_path / "podman-runtime")
    assert "HF_TOKEN" not in env
    assert "CONTAINER_HOST" not in env
    assert "DOCKER_HOST" not in env


def test_podman_contract_drift_is_rejected_before_start(
    deployment_spec: ContainerDeploymentSpec, tmp_path: Path
) -> None:
  executor = FakeExecutor([])
  runtime = _podman_runtime(executor, tmp_path)
  inspected = _podman_inspect_object(deployment_spec, runtime)
  inspected["HostConfig"]["NetworkMode"] = "host"
  executor.results.extend([
      ProcessResult(0, stdout=_CONTAINER_ID),
      _inspect_result(inspected),
      _inspect_result(inspected),
      ProcessResult(0),
  ])

  with pytest.raises(ContainerRuntimeError) as raised:
    runtime.create_and_start(deployment_spec)

  assert raised.value.code == ContainerRuntimeErrorCode.CONTRACT_MISMATCH
  assert "network" in raised.value.diagnostic
  assert "start" not in [call[0][1] for call in executor.calls]
