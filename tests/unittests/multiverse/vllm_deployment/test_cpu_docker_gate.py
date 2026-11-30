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

"""Tests for tools.vllm.cpu_docker_gate."""

import copy
import errno
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from multiverse.vllm_deployment.container_runtime import ContainerRuntimeError
from multiverse.vllm_deployment.container_runtime import ProcessResult
from tools.vllm.cpu_docker_gate import _assert_raw_logs_clean
from tools.vllm.cpu_docker_gate import _build_probe_image
from tools.vllm.cpu_docker_gate import _capture_redacted_failure_log
from tools.vllm.cpu_docker_gate import _cleanup_base_alias
from tools.vllm.cpu_docker_gate import _cleanup_probe_images
from tools.vllm.cpu_docker_gate import _CpuGateDockerRuntime
from tools.vllm.cpu_docker_gate import _deployment_spec
from tools.vllm.cpu_docker_gate import _is_exact_container_not_found
from tools.vllm.cpu_docker_gate import _is_exact_image_not_found
from tools.vllm.cpu_docker_gate import _remove_running_container
from tools.vllm.cpu_docker_gate import _runtime_identity
from tools.vllm.cpu_docker_gate import _validate_base_alias
from tools.vllm.cpu_docker_gate import _validate_child_base_layers
from tools.vllm.cpu_docker_gate import cpu_create_argv
from tools.vllm.cpu_docker_gate import GateError
from tools.vllm.cpu_docker_gate import IMAGE_NONCE_LABEL
from tools.vllm.cpu_docker_gate import run_gate
import tools.vllm.cpu_docker_gate as cpu_gate
import tools.vllm.cpu_dummy_server as dummy_server

IMAGE_ID = "sha256:" + "a" * 64
OTHER_IMAGE_ID = "sha256:" + "b" * 64
LAYER = "sha256:" + "c" * 64


class _Executor:

  def __init__(self, results: list[ProcessResult]) -> None:
    self.results = results
    self.calls: list[tuple[str, ...]] = []

  def run(self, argv, *, env, timeout):
    self.calls.append(tuple(argv))
    if not self.results:
      raise AssertionError(f"unexpected command: {argv!r}")
    return self.results.pop(0)


class _BuildExecutor:

  def __init__(self, image_id: str, nonce: str) -> None:
    self.image_id = image_id
    self.nonce = nonce
    self.calls: list[tuple[str, ...]] = []

  def run(self, argv, *, env, timeout):
    argv = tuple(argv)
    self.calls.append(argv)
    if argv[1] == "build":
      iid_path = Path(argv[argv.index("--iidfile") + 1])
      iid_path.write_text(self.image_id, encoding="ascii")
      return ProcessResult(0)
    if argv[1:3] == ("image", "inspect"):
      return ProcessResult(
          0,
          stdout=json.dumps([{
              "Id": self.image_id,
              "Config": {"Labels": {IMAGE_NONCE_LABEL: self.nonce}},
              "RootFS": {"Layers": [LAYER, "sha256:" + "d" * 64]},
          }]),
      )
    raise AssertionError(f"unexpected command: {argv!r}")


def _inspect_result(image_id: str) -> ProcessResult:
  return ProcessResult(
      0,
      stdout=json.dumps([{
          "Id": image_id,
          "RootFS": {"Layers": [LAYER]},
      }]),
  )


def _owned_image_result(image_id: str, nonce: str) -> ProcessResult:
  return ProcessResult(
      0,
      stdout=json.dumps([{
          "Id": image_id,
          "Config": {"Labels": {IMAGE_NONCE_LABEL: nonce}},
      }]),
  )


def _missing_image_result(reference: str) -> ProcessResult:
  return ProcessResult(
      1,
      stdout="[]\n",
      stderr=f"Error response from daemon: No such image: {reference}\n",
  )


def test_cpu_probe_removes_only_the_single_production_gpu_pair() -> None:
  production = (
      "/usr/bin/docker",
      "create",
      "--name",
      "multiverse-vllm-instance",
      "--gpus",
      '"device=0,7"',
      "--network",
      "bridge",
  )

  assert cpu_create_argv(production) == (
      "/usr/bin/docker",
      "create",
      "--name",
      "multiverse-vllm-instance",
      "--network",
      "bridge",
  )


@pytest.mark.parametrize(
    "argv",
    [
        ("/usr/bin/docker", "create"),
        ("/usr/bin/docker", "create", "--gpus"),
        ("/usr/bin/docker", "create", "--gpus", "all"),
        (
            "/usr/bin/docker",
            "create",
            "--gpus",
            '"device=0"',
            "--gpus",
            '"device=1"',
        ),
    ],
)
def test_cpu_probe_rejects_ambiguous_or_nonproduction_gpu_shapes(
    argv: tuple[str, ...],
) -> None:
  with pytest.raises(GateError):
    cpu_create_argv(argv)


def test_gate_rejects_mutable_base_before_contacting_docker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
  def forbidden_executor(*_args, **_kwargs):
    raise AssertionError("Docker executor was constructed")

  monkeypatch.setattr(cpu_gate, "SubprocessCommandExecutor", forbidden_executor)
  with pytest.raises(GateError, match="exact local sha256 image ID"):
    run_gate("multiverse-eval:latest")


def test_ephemeral_alias_and_child_layers_are_bound_to_exact_base() -> None:
  base = {"Id": IMAGE_ID, "RootFS": {"Layers": [LAYER]}}
  child = {
      "Id": OTHER_IMAGE_ID,
      "RootFS": {"Layers": [LAYER, "sha256:" + "d" * 64]},
  }

  _validate_base_alias(base, expected_image_id=IMAGE_ID)
  _validate_child_base_layers(base, child)
  with pytest.raises(GateError, match="exact base ID"):
    _validate_base_alias(base, expected_image_id=OTHER_IMAGE_ID)
  with pytest.raises(GateError, match="rootfs prefix"):
    _validate_child_base_layers(
        base,
        {"Id": OTHER_IMAGE_ID, "RootFS": {"Layers": ["sha256:" + "e" * 64]}},
    )


def test_probe_build_is_offline_and_uses_only_ephemeral_base_alias(
    tmp_path: Path,
) -> None:
  nonce = "4" * 32
  alias = f"multiverse-vllm-cpu-base-{nonce}:local"
  executor = _BuildExecutor(OTHER_IMAGE_ID, nonce)

  built = _build_probe_image(
      executor,
      base_image_reference=alias,
      base_inspect={"RootFS": {"Layers": [LAYER]}},
      nonce=nonce,
      temporary_root=tmp_path,
      uid=12345,
      gid=23456,
  )

  assert built == OTHER_IMAGE_ID
  build = executor.calls[0]
  assert build[:2] == ("/usr/bin/docker", "build")
  assert build.count("--pull=false") == 1
  assert build.count("--network=none") == 1
  assert f"CPU_TEST_BASE_IMAGE={alias}" in build
  assert "multiverse-eval:latest" not in build
  assert f"CPU_TEST_UID=12345" in build
  assert f"CPU_TEST_GID=23456" in build


def test_ephemeral_alias_cleanup_verifies_before_and_after_removal() -> None:
  alias = "multiverse-vllm-cpu-base-nonce:local"
  executor = _Executor([
      _inspect_result(IMAGE_ID),
      ProcessResult(0),
      _missing_image_result(alias),
      _inspect_result(IMAGE_ID),
  ])

  _cleanup_base_alias(
      executor,
      alias=alias,
      expected_image_id=IMAGE_ID,
      required=True,
  )

  assert executor.calls == [
      ("/usr/bin/docker", "image", "inspect", alias),
      ("/usr/bin/docker", "image", "rm", alias),
      ("/usr/bin/docker", "image", "inspect", alias),
      ("/usr/bin/docker", "image", "inspect", IMAGE_ID),
  ]


def test_ephemeral_alias_cleanup_refuses_wrong_image_without_removal() -> None:
  alias = "multiverse-vllm-cpu-base-nonce:local"
  executor = _Executor([_inspect_result(OTHER_IMAGE_ID)])

  with pytest.raises(GateError, match="exact base ID"):
    _cleanup_base_alias(
        executor,
        alias=alias,
        expected_image_id=IMAGE_ID,
        required=True,
    )

  assert executor.calls == [("/usr/bin/docker", "image", "inspect", alias)]


def test_cpu_inspect_normalization_changes_only_device_requests() -> None:
  runtime = _CpuGateDockerRuntime(executor=_Executor([]))
  inspected = {
      "Id": "a" * 64,
      "Config": {"Env": ["EXAMPLE=value"]},
      "HostConfig": {
          "DeviceRequests": None,
          "ReadonlyRootfs": True,
          "SecurityOpt": ["no-new-privileges=true"],
      },
      "Mounts": [{"Source": "/source", "Destination": "/target"}],
  }
  original = copy.deepcopy(inspected)

  normalized = runtime._normalize_inspect(inspected)

  assert inspected == original
  expected = copy.deepcopy(original)
  expected["HostConfig"]["DeviceRequests"] = [{
      "Driver": "",
      "Count": 0,
      "DeviceIDs": ["0"],
      "Capabilities": [["gpu"]],
      "Options": {},
  }]
  assert normalized == expected


def test_cpu_inspect_normalization_rejects_real_device_requests() -> None:
  runtime = _CpuGateDockerRuntime(executor=_Executor([]))

  with pytest.raises(ContainerRuntimeError, match="contains device requests"):
    runtime._normalize_inspect(
        {"HostConfig": {"DeviceRequests": [{"DeviceIDs": ["0"]}]}}
    )


def test_exact_not_found_classification_rejects_timeout_and_daemon_error() -> (
    None
):
  reference = "probe:local"
  assert _is_exact_image_not_found(_missing_image_result(reference), reference)
  assert not _is_exact_image_not_found(
      ProcessResult(
          1,
          stdout="[]\n",
          stderr=f"Error response from daemon: No such image: {reference}\n",
          timed_out=True,
      ),
      reference,
  )
  assert not _is_exact_image_not_found(
      ProcessResult(1, stderr="Cannot connect to the Docker daemon\n"),
      reference,
  )
  assert not _is_exact_image_not_found(
      _missing_image_result("different:local"), reference
  )

  container_id = "f" * 64
  exact_container = ProcessResult(
      1,
      stdout="[]\n",
      stderr=f"error: no such object: {container_id}\n",
  )
  assert _is_exact_container_not_found(exact_container, container_id)
  assert not _is_exact_container_not_found(
      ProcessResult(
          1,
          stdout="[]\n",
          stderr=f"error: no such object: {container_id}\n",
          output_truncated=True,
      ),
      container_id,
  )
  other_container_id = "0" * 64
  assert not _is_exact_container_not_found(
      ProcessResult(
          1,
          stdout="[]\n",
          stderr=f"error: no such object: {other_container_id}\n",
      ),
      container_id,
  )


def test_failed_build_cleanup_discovers_and_removes_unknown_nonce_image() -> (
    None
):
  nonce = "1" * 32
  executor = _Executor([
      ProcessResult(0, stdout=IMAGE_ID + "\n"),
      _owned_image_result(IMAGE_ID, nonce),
      ProcessResult(0),
      _missing_image_result(IMAGE_ID),
      ProcessResult(0),
  ])

  _cleanup_probe_images(
      executor,
      nonce=nonce,
      expected_image_id=None,
  )

  discovery = (
      "/usr/bin/docker",
      "image",
      "ls",
      "--all",
      "--no-trunc",
      "--quiet",
      "--filter",
      f"label={IMAGE_NONCE_LABEL}={nonce}",
  )
  assert executor.calls == [
      discovery,
      ("/usr/bin/docker", "image", "inspect", IMAGE_ID),
      ("/usr/bin/docker", "image", "rm", IMAGE_ID),
      ("/usr/bin/docker", "image", "inspect", IMAGE_ID),
      discovery,
  ]


def test_probe_image_cleanup_refuses_ambiguous_discovery() -> None:
  nonce = "2" * 32
  executor = _Executor([ProcessResult(0, stdout=f"{IMAGE_ID}\n{IMAGE_ID}\n")])

  with pytest.raises(GateError, match="ambiguous image IDs"):
    _cleanup_probe_images(
        executor,
        nonce=nonce,
        expected_image_id=None,
    )

  assert executor.calls == [(
      "/usr/bin/docker",
      "image",
      "ls",
      "--all",
      "--no-trunc",
      "--quiet",
      "--filter",
      f"label={IMAGE_NONCE_LABEL}={nonce}",
  )]


def test_probe_image_cleanup_refuses_wrong_nonce_without_removal() -> None:
  nonce = "3" * 32
  executor = _Executor([
      ProcessResult(0, stdout=IMAGE_ID + "\n"),
      _owned_image_result(IMAGE_ID, "wrong"),
  ])

  with pytest.raises(GateError, match="foreign ownership"):
    _cleanup_probe_images(
        executor,
        nonce=nonce,
        expected_image_id=None,
    )

  assert executor.calls == [
      (
          "/usr/bin/docker",
          "image",
          "ls",
          "--all",
          "--no-trunc",
          "--quiet",
          "--filter",
          f"label={IMAGE_NONCE_LABEL}={nonce}",
      ),
      ("/usr/bin/docker", "image", "inspect", IMAGE_ID),
  ]


def test_known_probe_image_cleanup_refuses_extra_same_nonce_image() -> None:
  nonce = "5" * 32
  executor = _Executor([
      ProcessResult(0, stdout=f"{IMAGE_ID}\n{OTHER_IMAGE_ID}\n"),
      _owned_image_result(IMAGE_ID, nonce),
      _owned_image_result(OTHER_IMAGE_ID, nonce),
  ])

  with pytest.raises(GateError, match="image set is not exact"):
    _cleanup_probe_images(
        executor,
        nonce=nonce,
        expected_image_id=IMAGE_ID,
    )

  assert not any(call[1:3] == ("image", "rm") for call in executor.calls)


class _InspectingRuntime:

  def __init__(self, logs: str = "") -> None:
    self.inspections = 0
    self.logs = logs

  def inspect_owned(self, _handle, _spec):
    self.inspections += 1
    return {}

  def capture_log_tail(self, _handle):
    return self.logs


def test_raw_log_scan_detects_unredacted_token_without_echoing_it() -> None:
  raw_token = "raw-test-token-that-must-not-be-reported"
  runtime = _InspectingRuntime()
  executor = _Executor([ProcessResult(0, stdout="prefix " + raw_token)])
  handle = SimpleNamespace(container_id="d" * 64)

  with pytest.raises(GateError) as raised:
    _assert_raw_logs_clean(
        runtime=runtime,
        log_executor=executor,
        handle=handle,
        spec=object(),
        raw_token=raw_token,
        inherited_canary="host-canary",
    )

  assert raw_token not in str(raised.value)
  assert runtime.inspections == 1
  assert executor.calls == [("/usr/bin/docker", "logs", "d" * 64)]


def test_raw_log_scan_detects_host_canary_without_echoing_it() -> None:
  host_canary = "host-canary-that-must-not-be-reported"
  runtime = _InspectingRuntime()
  executor = _Executor([ProcessResult(0, stderr="prefix " + host_canary)])
  handle = SimpleNamespace(container_id="c" * 64)

  with pytest.raises(GateError) as raised:
    _assert_raw_logs_clean(
        runtime=runtime,
        log_executor=executor,
        handle=handle,
        spec=object(),
        raw_token="raw-token",
        inherited_canary=host_canary,
    )

  assert host_canary not in str(raised.value)
  assert executor.calls == [("/usr/bin/docker", "logs", "c" * 64)]


def test_raw_log_scan_detects_secret_before_more_than_400_lines() -> None:
  raw_token = "early-raw-token"
  logs = raw_token + "\n" + "safe line\n" * 500
  executor = _Executor([ProcessResult(0, stdout=logs)])

  with pytest.raises(GateError, match="reached container logs"):
    _assert_raw_logs_clean(
        runtime=_InspectingRuntime(),
        log_executor=executor,
        handle=SimpleNamespace(container_id="a" * 64),
        spec=object(),
        raw_token=raw_token,
        inherited_canary="host-canary",
    )

  assert executor.calls == [("/usr/bin/docker", "logs", "a" * 64)]


def test_raw_log_scan_accepts_clean_bounded_output() -> None:
  runtime = _InspectingRuntime()
  executor = _Executor([ProcessResult(0, stdout="clean", stderr="also clean")])
  handle = SimpleNamespace(container_id="b" * 64)

  _assert_raw_logs_clean(
      runtime=runtime,
      log_executor=executor,
      handle=handle,
      spec=object(),
      raw_token="raw-token",
      inherited_canary="host-canary",
  )

  assert runtime.inspections == 1
  assert executor.calls == [("/usr/bin/docker", "logs", "b" * 64)]


@pytest.mark.parametrize(
    "result",
    [
        ProcessResult(1, stderr="sensitive daemon output"),
        ProcessResult(1, stderr="sensitive timeout", timed_out=True),
        ProcessResult(0, stdout="sensitive truncation", output_truncated=True),
    ],
)
def test_raw_log_scan_reports_only_generic_command_failures(
    result: ProcessResult,
) -> None:
  runtime = _InspectingRuntime()
  executor = _Executor([result])

  with pytest.raises(GateError) as raised:
    _assert_raw_logs_clean(
        runtime=runtime,
        log_executor=executor,
        handle=SimpleNamespace(container_id="e" * 64),
        spec=object(),
        raw_token="raw-token",
        inherited_canary="host-canary",
    )

  assert "sensitive" not in str(raised.value)
  assert executor.calls == [("/usr/bin/docker", "logs", "e" * 64)]


def test_failure_log_capture_is_bounded_and_redacts_exact_canaries() -> None:
  raw_token = "raw-inference-token"
  host_canary = "host-environment-canary"
  runtime = _InspectingRuntime(
      "x" * 5000 + raw_token + " middle " + host_canary
  )

  captured = _capture_redacted_failure_log(
      runtime=runtime,
      handle=SimpleNamespace(container_id="8" * 64),
      spec=object(),
      raw_token=raw_token,
      inherited_canary=host_canary,
  )

  assert len(captured) <= 4096
  assert raw_token not in captured
  assert host_canary not in captured
  assert "<redacted-inference-token>" in captured
  assert "<redacted-host-canary>" in captured


def test_runtime_identity_and_spec_use_current_nonroot_uid_gid(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  monkeypatch.setattr(cpu_gate.os, "geteuid", lambda: 12345)
  monkeypatch.setattr(cpu_gate.os, "getegid", lambda: 23456)
  assert _runtime_identity() == (12345, 23456)
  snapshot = tmp_path / "model"
  cache = tmp_path / "cache"
  snapshot.mkdir()
  cache.mkdir()

  spec = _deployment_spec(
      controller_id="12345678-1234-1234-1234-123456789abc",
      profile_hash="1" * 64,
      image_id=IMAGE_ID,
      snapshot=snapshot,
      cache=cache,
      port=23456,
      token_digest="2" * 64,
      platform="linux/amd64",
      uid=12345,
      gid=23456,
  )

  assert spec.user == "12345:23456"


def test_runtime_identity_rejects_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
  monkeypatch.setattr(cpu_gate.os, "geteuid", lambda: 0)
  monkeypatch.setattr(cpu_gate.os, "getegid", lambda: 23456)

  with pytest.raises(GateError, match="non-root"):
    _runtime_identity()


def test_fixture_cache_write_and_readonly_errno_classification(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
  cache_probe = tmp_path / "cache-probe"
  monkeypatch.setattr(dummy_server, "_CACHE_PROBE", cache_probe)
  assert dummy_server._cache_write_probe() == b"ok"
  assert not cache_probe.exists()

  def raise_erofs(*_args, **_kwargs):
    raise OSError(errno.EROFS, "read-only file system")

  monkeypatch.setattr(dummy_server.os, "open", raise_erofs)
  assert dummy_server._readonly_write_probe(tmp_path / "model") == b"erofs"

  def raise_eacces(*_args, **_kwargs):
    raise OSError(errno.EACCES, "permission denied")

  monkeypatch.setattr(dummy_server.os, "open", raise_eacces)
  assert dummy_server._readonly_write_probe(tmp_path / "model") == b"unexpected"


class _RunningRemovalRuntime:

  def __init__(self, container_id: str) -> None:
    self.container_id = container_id
    self.discoveries = 0
    self.removed = None
    self.events: list[str] = []

  def discover_owned(self, _controller_id):
    self.events.append("discover")
    self.discoveries += 1
    if self.discoveries == 1:
      return (SimpleNamespace(container_id=self.container_id, running=True),)
    return ()

  def stop_and_remove(self, handle):
    self.events.append("stop_and_remove")
    self.removed = handle


def test_final_cleanup_calls_production_stop_remove_while_running() -> None:
  handle = SimpleNamespace(container_id="9" * 64)
  runtime = _RunningRemovalRuntime(handle.container_id)

  _remove_running_container(
      runtime,
      controller_id="12345678-1234-1234-1234-123456789abc",
      handle=handle,
  )

  assert runtime.removed is handle
  assert runtime.discoveries == 2
  assert runtime.events == ["discover", "stop_and_remove", "discover"]


def test_cpu_probe_dockerfile_has_no_mutable_or_networked_default() -> None:
  root = Path(__file__).resolve().parents[4]
  dockerfile = root / "docker" / "vllm-cpu-test.Dockerfile"
  assert dockerfile.is_file()
  lines = [
      line.strip()
      for line in dockerfile.read_text(encoding="utf-8").splitlines()
      if line.strip() and not line.lstrip().startswith("#")
  ]

  assert "ARG CPU_TEST_BASE_IMAGE" in lines
  assert "ARG CPU_TEST_UID" in lines
  assert "ARG CPU_TEST_GID" in lines
  assert not any(line.startswith("ARG CPU_TEST_BASE_IMAGE=") for line in lines)
  assert [line for line in lines if line.startswith("FROM ")] == [
      "FROM ${CPU_TEST_BASE_IMAGE}"
  ]
  assert any("inference_guard.py" in line for line in lines)
  lowered = "\n".join(lines).lower()
  assert ":latest" not in lowered
  assert "pip install" not in lowered
  assert "apt-get" not in lowered
  assert "curl " not in lowered
  assert "wget " not in lowered
  assert "# syntax=" not in dockerfile.read_text(encoding="utf-8")
  assert "--chown=${cpu_test_uid}:${cpu_test_gid}" in lowered
  assert "/opt/multiverse/rootfs-write-probe" in lowered
  assert (
      'RUN ["chmod", "0755", "/opt/multiverse", '
      '"/opt/multiverse/multiverse", '
      '"/opt/multiverse/multiverse/vllm_deployment"]'
      in dockerfile.read_text(encoding="utf-8")
  )
