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

"""Tests for multiverse.vllm_deployment.controller."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import stat
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock
from unittest.mock import patch

from pydantic import SecretStr
import pytest
from werkzeug.datastructures import Headers

from multiverse.vllm_deployment.config import LoadedServerTokens
from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.config import resolve_profile_runtime
from multiverse.vllm_deployment.config import ServerConfig
from multiverse.vllm_deployment.container_runtime import DockerRuntime
from multiverse.vllm_deployment.container_runtime import PodmanRuntime
from multiverse.vllm_deployment.controller import _default_spec_factory
from multiverse.vllm_deployment.controller import _runtime_for_config
from multiverse.vllm_deployment.controller import ControllerInitializationError
from multiverse.vllm_deployment.controller import create_app
from multiverse.vllm_deployment.controller import DeploymentManager
from multiverse.vllm_deployment.controller import ReadinessKind
from multiverse.vllm_deployment.controller import RequestsReadinessProbe
from multiverse.vllm_deployment.controller import serve_controller
from multiverse.vllm_deployment.prefetch import prefetch_profile

CONTROL_TOKEN = "control-" + "a" * 64
INFERENCE_TOKEN = "inference-" + "b" * 64
INSTANCE_ID = "0123456789abcdef0123456789abcdef"
CONTAINER_ID = "c" * 64
IMAGE_DIGEST = "1" * 64
IMAGE_ID = "sha256:" + "2" * 64


def _registry() -> ProfileRegistry:
  return ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          "example": {
              "repository": "Example/Model",
              "revision": "a" * 40,
              "served_model_name": "example-model",
              "tensor_parallel_size": 1,
              "max_model_len": 4096,
              "gpu_memory_utilization": 0.9,
              "max_num_seqs": 16,
              "max_num_batched_tokens": 4096,
              "dtype": "auto",
              "disable_custom_all_reduce": True,
              "enable_prefix_caching": True,
              "stream_interval": 20,
              "language_model_only": True,
              "enable_auto_tool_choice": True,
              "tool_call_parser": "hermes",
              "reasoning_parser": "qwen3",
          }
      },
  })


def _config(tmp_path: Path) -> ServerConfig:
  models = tmp_path / "models"
  cache = tmp_path / "cache"
  state = tmp_path / "state"
  secrets = tmp_path / "secrets"
  for directory in (models, cache, state, secrets):
    directory.mkdir(mode=0o700)
  return ServerConfig.model_validate({
      "schema_version": 1,
      "container_engine": "docker",
      "image_ref": "registry.example/multiverse/vllm@sha256:" + IMAGE_DIGEST,
      "expected_image_id": IMAGE_ID,
      "expected_platform": "linux/amd64",
      "model_root": str(models),
      "runtime_cache_root": str(cache),
      "state_dir": str(state),
      "controller_id_file": str(state / "controller-id"),
      "state_file": str(state / "deployment.json"),
      "lock_file": str(state / "controller.lock"),
      "control_token_file": str(secrets / "control.token"),
      "inference_token_file": str(secrets / "inference.token"),
      "hf_token_file": None,
      "podman_home": None,
      "podman_runtime_dir": None,
      "controller_host": "127.0.0.1",
      "controller_port": 8000,
      "inference_host": "127.0.0.1",
      "inference_port": 8777,
      "container_port": 8000,
      "profiles": {
          "example": {
              "gpu_ids": ["0"],
              "shared_memory_bytes": 64 * 1024 * 1024,
              "tmpfs_bytes": 1024 * 1024,
              "pids_limit": 32,
              "log_max_size_bytes": 64 * 1024,
              "inference_max_body_bytes": 384 * 1024,
              "startup_timeout_seconds": 30,
          }
      },
  })


def _tokens() -> LoadedServerTokens:
  return LoadedServerTokens(
      control=SecretStr(CONTROL_TOKEN),
      inference=SecretStr(INFERENCE_TOKEN),
  )


@dataclass
class FakeSpec:
  profile_id: str
  controller_id: str
  profile_hash: str


class FakeProbe:

  def __init__(self, *results: ReadinessKind) -> None:
    self.results = list(results)
    self.calls: list[dict[str, Any]] = []

  def check(self, **kwargs: Any) -> ReadinessKind:
    self.calls.append(kwargs)
    if not self.results:
      return ReadinessKind.NOT_READY
    return self.results.pop(0)


class FakeHttpResponse:

  def __init__(self, status: int, raw: bytes) -> None:
    self.status_code = status
    self.raw = raw
    self.headers = {"Content-Length": str(len(raw))}
    self.closed = False

  def iter_content(self, chunk_size: int):
    for offset in range(0, len(self.raw), chunk_size):
      yield self.raw[offset : offset + chunk_size]

  def close(self):
    self.closed = True


class FakeHttpSession:

  def __init__(self, response: FakeHttpResponse) -> None:
    self.response = response
    self.trust_env = True
    self.calls: list[tuple[str, dict[str, Any]]] = []

  def get(self, url: str, **kwargs: Any) -> FakeHttpResponse:
    self.calls.append((url, kwargs))
    return self.response


class FakeRuntime:

  def __init__(self) -> None:
    self.discovered: list[Any] = []
    self.handle = SimpleNamespace(
        instance_id=INSTANCE_ID,
        container_id=CONTAINER_ID,
        container_name="multiverse-vllm-" + INSTANCE_ID,
        controller_id="",
        profile_id="example",
        profile_hash="",
        image_ref=("registry.example/multiverse/vllm@sha256:" + IMAGE_DIGEST),
        image_id=IMAGE_ID,
    )
    self.running = True
    self.created: list[Any] = []
    self.removed: list[Any] = []
    self.log_tail = ""
    self.log_captures: list[Any] = []

  def discover_owned(self, controller_id: str) -> tuple[Any, ...]:
    return tuple(self.discovered)

  def create_and_start(self, spec: Any) -> Any:
    self.created.append(spec)
    self.handle.controller_id = getattr(spec, "controller_id", "controller")
    self.handle.profile_hash = getattr(spec, "profile_hash", "3" * 64)
    return self.handle

  def inspect_owned(
      self, handle: Any, spec: Any | None = None
  ) -> Mapping[str, Any]:
    return {
        "State": {
            "Running": self.running,
            "ExitCode": 137 if not self.running else 0,
            "OOMKilled": not self.running,
        }
    }

  def stop_and_remove(self, handle: Any) -> None:
    self.removed.append(handle)

  def capture_log_tail(self, handle: Any) -> str:
    self.log_captures.append(handle)
    return self.log_tail


def _spec_factory(resolved, _config, controller_id, _inference_token):
  return FakeSpec(
      profile_id=resolved.profile_id,
      controller_id=controller_id,
      profile_hash=resolved.profile_hash,
  )


@pytest.fixture
def controller(tmp_path: Path):
  config = _config(tmp_path)
  registry = _registry()
  runtime = FakeRuntime()
  probe = FakeProbe(ReadinessKind.READY)
  manager = DeploymentManager(
      config=config,
      registry=registry,
      tokens=_tokens(),
      runtime=runtime,
      readiness_probe=probe,
      spec_factory=_spec_factory,
  )
  app = create_app(
      config=config,
      registry=registry,
      tokens=_tokens(),
      manager=manager,
  )
  yield app.test_client(), manager, runtime, probe, config, registry
  manager.close()


def _auth() -> Mapping[str, str]:
  return {"Authorization": f"Bearer {CONTROL_TOKEN}"}


def test_health_is_minimal_and_unknown_routes_do_not_mutate(controller):
  client, _manager, runtime, _probe, _config_value, _registry_value = controller

  response = client.get("/healthz")
  assert response.status_code == 200
  assert response.get_json() == {"status": "ok"}
  assert response.headers["Cache-Control"] == "no-store"

  assert (
      client.post("/start_model", json={"profile_id": "example"}).status_code
      == 404
  )
  assert (
      client.post(
          "/stop_model", json={"container_name": "anything"}
      ).status_code
      == 404
  )
  assert runtime.created == []
  assert runtime.removed == []


def test_authentication_precedes_json_parsing_and_rejects_duplicate_headers(
    controller,
):
  client, _manager, runtime, _probe, _config_value, _registry_value = controller
  malformed = b"{" + b"x" * (20 * 1024)

  response = client.post(
      "/v1/deployments",
      data=malformed,
      content_type="application/json",
  )
  assert response.status_code == 401
  assert response.get_json() == {"error": {"code": "unauthorized"}}

  headers = Headers([
      ("Authorization", f"Bearer {CONTROL_TOKEN}"),
      ("Authorization", f"Bearer {CONTROL_TOKEN}"),
  ])
  response = client.post(
      "/v1/deployments", json={"profile_id": "example"}, headers=headers
  )
  assert response.status_code == 401
  assert runtime.created == []


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        {"profile_id": None},
        {"profile_id": "example", "container_name": "victim"},
    ],
)
def test_start_rejects_every_non_exact_payload(controller, payload):
  client, _manager, runtime, _probe, _config_value, _registry_value = controller
  response = client.post("/v1/deployments", json=payload, headers=_auth())
  assert response.status_code == 400
  assert response.get_json() == {"error": {"code": "invalid_request"}}
  assert runtime.created == []


def test_start_rejects_duplicate_json_keys_and_oversized_body(controller):
  client, _manager, runtime, _probe, _config_value, _registry_value = controller
  duplicate = b'{"profile_id":"example","profile_id":"example"}'
  response = client.post(
      "/v1/deployments",
      data=duplicate,
      content_type="application/json",
      headers=_auth(),
  )
  assert response.status_code == 400

  response = client.post(
      "/v1/deployments",
      data=json.dumps({"profile_id": "x" * (17 * 1024)}),
      content_type="application/json",
      headers=_auth(),
  )
  assert response.status_code == 413
  assert response.get_json() == {"error": {"code": "request_too_large"}}
  assert runtime.created == []


def test_full_lifecycle_uses_only_server_resolved_profile(controller):
  client, manager, runtime, probe, config, registry = controller
  response = client.post(
      "/v1/deployments", json={"profile_id": "example"}, headers=_auth()
  )
  assert response.status_code == 201
  started = response.get_json()
  assert started == {
      "image_digest": IMAGE_ID,
      "instance_id": INSTANCE_ID,
      "model_revision": "a" * 40,
      "policy_version": "1",
      "profile_hash": registry.profile_hash("example"),
      "profile_id": "example",
      "served_model_name": "example-model",
      "state": "starting",
  }
  assert len(runtime.created) == 1
  assert runtime.created[0].profile_id == "example"

  second = client.post(
      "/v1/deployments", json={"profile_id": "example"}, headers=_auth()
  )
  assert second.status_code == 409
  assert second.get_json() == {"error": {"code": "active_deployment"}}

  status_response = client.get(
      f"/v1/deployments/{INSTANCE_ID}", headers=_auth()
  )
  assert status_response.status_code == 200
  assert status_response.get_json()["state"] == "ready"
  assert probe.calls == [{
      "url": "http://127.0.0.1:8777/v1/models",
      "token": INFERENCE_TOKEN,
      "expected_model": "example-model",
      "timeout_seconds": 5.0,
  }]

  deletion = client.delete(f"/v1/deployments/{INSTANCE_ID}", headers=_auth())
  assert deletion.status_code == 204
  assert runtime.removed == [runtime.handle]
  state = json.loads(config.state_file.read_text(encoding="ascii"))
  assert state["active"] is None
  assert stat.S_IMODE(config.state_file.stat().st_mode) == 0o600
  assert stat.S_IMODE(config.controller_id_file.stat().st_mode) == 0o600
  assert CONTROL_TOKEN not in config.state_file.read_text(encoding="ascii")
  assert INFERENCE_TOKEN not in config.state_file.read_text(encoding="ascii")
  assert manager.controller_id == state["controller_id"]


def test_exited_and_readiness_timeout_remain_owned_until_exact_delete(tmp_path):
  config = _config(tmp_path)
  registry = _registry()
  runtime = FakeRuntime()
  clock = [100.0]
  manager = DeploymentManager(
      config=config,
      registry=registry,
      tokens=_tokens(),
      runtime=runtime,
      readiness_probe=FakeProbe(ReadinessKind.NOT_READY),
      spec_factory=_spec_factory,
      wall_clock=lambda: clock[0],
      monotonic_clock=lambda: clock[0],
  )
  try:
    started = manager.start("example")
    clock[0] += 31
    timed_out = manager.status(started["instance_id"])
    assert timed_out["state"] == "failed"
    assert timed_out["failure_code"] == "readiness_timeout"
    assert runtime.removed == []

    runtime.running = False
    exited = manager.status(started["instance_id"])
    assert exited["state"] == "exited"
    assert exited["failure_code"] == "container_exited"
    state = json.loads(config.state_file.read_text(encoding="ascii"))["active"]
    assert state["exit_code"] == 137
    assert state["oom_killed"] is True

    manager.delete(started["instance_id"])
    assert runtime.removed == [runtime.handle]
  finally:
    manager.close()


def test_failed_runtime_log_is_private_bounded_redacted_and_not_public(
    tmp_path: Path,
) -> None:
  config = _config(tmp_path)
  registry = _registry()
  runtime = FakeRuntime()
  runtime.log_tail = (
      "Authorization: Bearer "
      + CONTROL_TOKEN
      + "\nTOKEN="
      + INFERENCE_TOKEN
      + "\nAPI_KEY=third-party-secret\nstartup failed"
  )
  clock = [100.0]
  manager = DeploymentManager(
      config=config,
      registry=registry,
      tokens=_tokens(),
      runtime=runtime,
      readiness_probe=FakeProbe(ReadinessKind.NOT_READY),
      spec_factory=_spec_factory,
      wall_clock=lambda: clock[0],
      monotonic_clock=lambda: clock[0],
  )
  try:
    started = manager.start("example")
    clock[0] += 31
    failed = manager.status(started["instance_id"])
    assert failed["failure_code"] == "readiness_timeout"

    diagnostics = config.state_dir / "diagnostics"
    diagnostic = diagnostics / f"{INSTANCE_ID}.log"
    payload = diagnostic.read_text(encoding="utf-8")
    assert stat.S_IMODE(diagnostics.stat().st_mode) == 0o700
    assert stat.S_IMODE(diagnostic.stat().st_mode) == 0o600
    assert CONTROL_TOKEN not in payload
    assert INFERENCE_TOKEN not in payload
    assert "third-party-secret" not in payload
    assert payload.count("<redacted>") >= 3
    assert "startup failed" in payload
    assert len(payload.encode("utf-8")) <= 64 * 1024
    assert runtime.log_captures == [runtime.handle]

    public = json.dumps(failed)
    persisted = config.state_file.read_text(encoding="ascii")
    assert "diagnostics" not in public
    assert "startup failed" not in public
    assert "diagnostics" not in persisted
    assert "startup failed" not in persisted

    manager.delete(INSTANCE_ID)
    assert runtime.log_captures == [runtime.handle]
    assert runtime.removed == [runtime.handle]
  finally:
    manager.close()


def test_process_lock_refuses_second_controller(tmp_path):
  config = _config(tmp_path)
  runtime = FakeRuntime()
  first = DeploymentManager(
      config=config,
      registry=_registry(),
      tokens=_tokens(),
      runtime=runtime,
      spec_factory=_spec_factory,
  )
  try:
    with pytest.raises(
        ControllerInitializationError, match="controller_already_running"
    ):
      DeploymentManager(
          config=config,
          registry=_registry(),
          tokens=_tokens(),
          runtime=FakeRuntime(),
          spec_factory=_spec_factory,
      )
  finally:
    first.close()


def test_runtime_diagnostic_never_reaches_http_response(controller):
  client, _manager, runtime, _probe, _config_value, _registry_value = controller

  class RuntimeFailure(RuntimeError):
    code = SimpleNamespace(value="docker_command_failed")

  def fail(_spec):
    raise RuntimeFailure("Authorization: Bearer secret-do-not-leak /host/path")

  runtime.create_and_start = fail
  response = client.post(
      "/v1/deployments", json={"profile_id": "example"}, headers=_auth()
  )
  assert response.status_code == 502
  body = response.get_data(as_text=True)
  assert response.get_json() == {"error": {"code": "runtime_operation_failed"}}
  assert "secret-do-not-leak" not in body
  assert "/host/path" not in body


def test_default_spec_resolves_snapshot_resources_and_every_profile_flag(
    tmp_path: Path,
):
  config = _config(tmp_path)
  registry = _registry()

  def downloader(**kwargs):
    destination = Path(kwargs["local_dir"])
    (destination / "config.json").write_text("{}\n", encoding="ascii")
    return destination

  prefetch_profile("example", registry, config, downloader=downloader)
  resolved = resolve_profile_runtime("example", registry, config)
  spec = _default_spec_factory(
      resolved,
      config,
      "32782b2f-17ef-4f39-8b46-365b0301f053",
      INFERENCE_TOKEN,
  )

  assert spec.profile_id == "example"
  assert spec.profile_hash == registry.profile_hash("example")
  assert spec.expected_platform == "linux/amd64"
  assert spec.snapshot_path.name == "a" * 40
  assert spec.runtime_cache_path == config.runtime_cache_root / "example"
  assert spec.gpu_ids == ("0",)
  assert spec.max_model_len == 4096
  assert spec.gpu_memory_utilization == 0.9
  assert spec.max_num_seqs == 16
  assert spec.max_num_batched_tokens == 4096
  assert spec.dtype == "auto"
  assert spec.quantization is None
  assert spec.disable_custom_all_reduce is True
  assert spec.enable_prefix_caching is True
  assert spec.stream_interval == 20
  assert spec.language_model_only is True
  assert spec.pytorch_cuda_alloc_conf is None
  assert spec.user == f"{os.geteuid()}:{os.getegid()}"
  assert (
      spec.inference_token_sha256 == hashlib.sha256(
          INFERENCE_TOKEN.encode("ascii")
      ).hexdigest()
  )
  assert INFERENCE_TOKEN not in repr(spec)


def _fake_downloader(**kwargs):
  destination = Path(kwargs["local_dir"])
  (destination / "config.json").write_text("{}\n", encoding="ascii")
  return destination


def _config_for(tmp_path: Path, profile_id: str, gpu_ids: list[str]):
  """The test server configuration, enabling one other profile."""
  payload = _config(tmp_path).model_dump(mode="json")
  runtime = payload["profiles"].pop("example")
  payload["profiles"] = {profile_id: {**runtime, "gpu_ids": gpu_ids}}
  return ServerConfig.model_validate(payload)


# Recorded from origin/main c34c190, where the deployment section had to be
# complete and its values came from allow-lists. A complete profile must give
# the container exactly these arguments.
_RECORDED_QWEN_SERVER_ARGS = {
    "qwen3.6-35b-a3b": (
        "/models/model",
        "--served-model-name",
        "qwen3.6-35b-a3b",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--tensor-parallel-size",
        "2",
        "--dtype",
        "auto",
        "--max-model-len",
        "262144",
        "--gpu-memory-utilization",
        "0.9",
        "--max-num-seqs",
        "16",
        "--max-num-batched-tokens",
        "65536",
        "--disable-custom-all-reduce",
        "--enable-prefix-caching",
        "--stream-interval",
        "20",
        "--language-model-only",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        "qwen3_xml",
        "--reasoning-parser",
        "qwen3",
        "--middleware",
        "multiverse.vllm_deployment.inference_guard.InferenceGuard",
        "--disable-fastapi-docs",
    ),
    "qwen3.6-35b-a3b-fp8-a40": (
        "/models/model",
        "--served-model-name",
        "qwen3.6-35b-a3b-fp8",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--tensor-parallel-size",
        "1",
        "--dtype",
        "auto",
        "--max-model-len",
        "262144",
        "--gpu-memory-utilization",
        "0.94",
        "--max-num-seqs",
        "4",
        "--max-num-batched-tokens",
        "8192",
        "--quantization",
        "fp8",
        "--disable-custom-all-reduce",
        "--enable-prefix-caching",
        "--stream-interval",
        "20",
        "--language-model-only",
        "--enable-auto-tool-choice",
        "--tool-call-parser",
        "qwen3_coder",
        "--reasoning-parser",
        "qwen3",
        "--middleware",
        "multiverse.vllm_deployment.inference_guard.InferenceGuard",
        "--disable-fastapi-docs",
    ),
}
_RECORDED_QWEN_PROFILE_HASHES = {
    "qwen3.6-35b-a3b": (
        "ff44f90cf7d77db5047f3ef26b47f252810e5e54252ee0a58fa3cc763b7393f5"
    ),
    "qwen3.6-35b-a3b-fp8-a40": (
        "161e7032e284374f4077874eeecc63ddabc9e7c98228dcc198494ec8d225d9ee"
    ),
}


@pytest.mark.parametrize("profile_id", sorted(_RECORDED_QWEN_SERVER_ARGS))
def test_checked_in_qwen_profiles_give_the_recorded_container_arguments(
    tmp_path: Path, profile_id: str
):
  from multiverse.vllm_deployment.config import load_profile_registry
  from multiverse.vllm_deployment.container_runtime import _server_args

  registry = load_profile_registry()
  gpu_ids = [
      str(index)
      for index in range(registry.profiles[profile_id].tensor_parallel_size)
  ]
  config = _config_for(tmp_path, profile_id, gpu_ids)
  prefetch_profile(profile_id, registry, config, downloader=_fake_downloader)
  resolved = resolve_profile_runtime(profile_id, registry, config)
  spec = _default_spec_factory(
      resolved,
      config,
      "32782b2f-17ef-4f39-8b46-365b0301f053",
      INFERENCE_TOKEN,
  )

  assert spec.profile_hash == _RECORDED_QWEN_PROFILE_HASHES[profile_id]
  assert _server_args(spec) == _RECORDED_QWEN_SERVER_ARGS[profile_id]
  argv = DockerRuntime(docker_binary="/usr/bin/docker").build_create_argv(
      spec, INSTANCE_ID
  )
  # The container command is the image followed by exactly these arguments.
  tail = len(_RECORDED_QWEN_SERVER_ARGS[profile_id])
  assert argv[-tail:] == _RECORDED_QWEN_SERVER_ARGS[profile_id]
  assert argv[-tail - 1] == config.image_ref
  assert "PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True" in argv
  assert (
      f"MULTIVERSE_VLLM_PROFILE_HASH={_RECORDED_QWEN_PROFILE_HASHES[profile_id]}"
      in argv
  )


def test_default_spec_passes_no_flag_for_a_field_the_profile_leaves_out(
    tmp_path: Path,
):
  """Only what the secured deployment needs has to be in a managed profile."""
  from multiverse.vllm_deployment.container_runtime import _server_args

  registry = ProfileRegistry.model_validate({
      "schema_version": 1,
      "profiles": {
          "example": {
              "repository": "Example/Model",
              "revision": "a" * 40,
              "served_model_name": "example-model",
              "tensor_parallel_size": 1,
              "max_model_len": 4096,
              "tool_call_parser": "llama3_json",
          }
      },
  })
  config = _config(tmp_path)
  prefetch_profile("example", registry, config, downloader=_fake_downloader)
  spec = _default_spec_factory(
      resolve_profile_runtime("example", registry, config),
      config,
      "32782b2f-17ef-4f39-8b46-365b0301f053",
      INFERENCE_TOKEN,
  )

  for field in (
      "gpu_memory_utilization",
      "max_num_seqs",
      "max_num_batched_tokens",
      "dtype",
      "quantization",
      "disable_custom_all_reduce",
      "enable_prefix_caching",
      "stream_interval",
      "language_model_only",
      "reasoning_parser",
      "pytorch_cuda_alloc_conf",
  ):
    assert getattr(spec, field) is None, field
  assert spec.enable_auto_tool_choice is True
  assert _server_args(spec) == (
      "/models/model",
      "--served-model-name",
      "example-model",
      "--host",
      "0.0.0.0",
      "--port",
      "8000",
      "--tensor-parallel-size",
      "1",
      "--max-model-len",
      "4096",
      "--enable-auto-tool-choice",
      "--tool-call-parser",
      "llama3_json",
      "--middleware",
      "multiverse.vllm_deployment.inference_guard.InferenceGuard",
      "--disable-fastapi-docs",
  )
  argv = DockerRuntime(docker_binary="/usr/bin/docker").build_create_argv(
      spec, INSTANCE_ID
  )
  assert not any(item.startswith("PYTORCH_CUDA_ALLOC_CONF=") for item in argv)


def test_default_spec_refuses_a_root_controller_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  config = _config(tmp_path)
  registry = _registry()

  def downloader(**kwargs):
    destination = Path(kwargs["local_dir"])
    (destination / "config.json").write_text("{}\n", encoding="ascii")
    return destination

  prefetch_profile("example", registry, config, downloader=downloader)
  resolved = resolve_profile_runtime("example", registry, config)
  monkeypatch.setattr(os, "geteuid", lambda: 0)

  with pytest.raises(
      ControllerInitializationError, match="root_service_user_forbidden"
  ):
    _default_spec_factory(
        resolved,
        config,
        "32782b2f-17ef-4f39-8b46-365b0301f053",
        INFERENCE_TOKEN,
    )


def test_runtime_engine_is_selected_only_from_server_config(tmp_path: Path):
  docker_config = _config(tmp_path)
  assert type(_runtime_for_config(docker_config)) is DockerRuntime

  podman_home = tmp_path / "podman-home"
  podman_runtime = tmp_path / "podman-runtime"
  podman_home.mkdir(mode=0o700)
  podman_runtime.mkdir(mode=0o700)
  payload = docker_config.model_dump()
  payload.update({
      "container_engine": "podman",
      "podman_home": podman_home,
      "podman_runtime_dir": podman_runtime,
  })
  podman_config = ServerConfig.model_validate(payload)
  runtime = _runtime_for_config(podman_config)
  assert type(runtime) is PodmanRuntime
  assert runtime.subprocess_environment == {
      "PATH": "/usr/bin:/bin",
      "LANG": "C.UTF-8",
      "LC_ALL": "C.UTF-8",
      "HOME": str(podman_home),
      "XDG_RUNTIME_DIR": str(podman_runtime),
  }


def test_controller_uses_one_loopback_production_worker(
    tmp_path: Path,
) -> None:
  config = _config(tmp_path)
  app = MagicMock()

  with patch("uvicorn.run") as run:
    serve_controller(app, config)

  (wrapped,) = run.call_args.args
  assert wrapped.app is app
  assert run.call_args.kwargs == {
      "host": "127.0.0.1",
      "port": 8000,
      "workers": 1,
      "reload": False,
      "proxy_headers": False,
      "forwarded_allow_ips": "",
      "server_header": False,
      "date_header": False,
      "access_log": False,
      "log_level": "warning",
      "lifespan": "off",
      "interface": "asgi3",
      "limit_concurrency": 32,
      "backlog": 64,
      "timeout_keep_alive": 5,
      "timeout_graceful_shutdown": 30,
  }


def test_create_timeout_adopts_only_the_exact_reconciled_deployment(tmp_path):
  config = _config(tmp_path)
  registry = _registry()
  runtime = FakeRuntime()
  manager = DeploymentManager(
      config=config,
      registry=registry,
      tokens=_tokens(),
      runtime=runtime,
      spec_factory=_spec_factory,
      handle_factory=lambda item: item,
  )

  class TimedOut(RuntimeError):
    code = SimpleNamespace(value="operation_timeout")

  def time_out_after_create(spec):
    runtime.handle.controller_id = spec.controller_id
    runtime.handle.profile_hash = spec.profile_hash
    runtime.handle.running = True
    runtime.discovered = [runtime.handle]
    raise TimedOut("request secret and /host/path must not escape")

  runtime.create_and_start = time_out_after_create
  try:
    adopted = manager.start("example")
    assert adopted["instance_id"] == INSTANCE_ID
    assert adopted["state"] == "starting"
    assert runtime.removed == []
    manager.delete(INSTANCE_ID)
    assert runtime.removed == [runtime.handle]
  finally:
    manager.close()


@pytest.mark.parametrize(
    ("status", "raw", "expected"),
    [
        (200, b'{"data":[{"id":"example-model"}]}', ReadinessKind.READY),
        (401, b'{"error":"no"}', ReadinessKind.UNAUTHORIZED),
        (302, b"", ReadinessKind.NOT_READY),
        (
            200,
            b'{"data":[{"id":"example-model"},{"id":"other"}]}',
            ReadinessKind.IDENTITY_MISMATCH,
        ),
        (
            200,
            b'{"data":[],"data":[{"id":"example-model"}]}',
            ReadinessKind.NOT_READY,
        ),
    ],
)
def test_readiness_probe_is_authenticated_proxy_free_bounded_and_strict(
    status: int, raw: bytes, expected: ReadinessKind
):
  response = FakeHttpResponse(status, raw)
  session = FakeHttpSession(response)
  probe = RequestsReadinessProbe(session)
  result = probe.check(
      url="http://127.0.0.1:8777/v1/models",
      token=INFERENCE_TOKEN,
      expected_model="example-model",
      timeout_seconds=5.0,
  )
  assert result == expected
  assert session.trust_env is False
  assert response.closed is True
  url, kwargs = session.calls[0]
  assert url == "http://127.0.0.1:8777/v1/models"
  assert kwargs["headers"] == {"Authorization": f"Bearer {INFERENCE_TOKEN}"}
  assert kwargs["allow_redirects"] is False
  assert kwargs["stream"] is True
