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

"""Tests for multiverse.vllm_deployment.smoke."""

from __future__ import annotations

import json
from pathlib import Path
import stat
from typing import Any

import pytest

from multiverse.vllm_deployment.config import ProfileRegistry
from multiverse.vllm_deployment.smoke import run_smoke
from multiverse.vllm_deployment.smoke import run_tool_call_trial
from multiverse.vllm_deployment.smoke import SmokeError
from multiverse.vllm_deployment.smoke import validate_loopback_origin
import multiverse.vllm_deployment.smoke as smoke_module

CONTROL_TOKEN = "control-" + "a" * 64
INFERENCE_TOKEN = "inference-" + "b" * 64
INSTANCE_ID = "0123456789abcdef0123456789abcdef"
PROFILE_HASH = ""
IMAGE_DIGEST = "sha256:" + "1" * 64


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


def _deployment(registry: ProfileRegistry, state: str) -> dict[str, Any]:
  return {
      "instance_id": INSTANCE_ID,
      "profile_id": "example",
      "profile_hash": registry.profile_hash("example"),
      "served_model_name": "example-model",
      "model_revision": "a" * 40,
      "image_digest": IMAGE_DIGEST,
      "policy_version": "1",
      "state": state,
  }


class FakeResponse:

  def __init__(
      self,
      status_code: int,
      payload: Any | None = None,
      *,
      raw: bytes | None = None,
      headers: dict[str, str] | None = None,
  ) -> None:
    self.status_code = status_code
    self._raw = (
        raw
        if raw is not None
        else (
            json.dumps(payload).encode("utf-8") if payload is not None else b""
        )
    )
    self.headers = {"Content-Length": str(len(self._raw)), **(headers or {})}
    if (
        status_code == 200
        and isinstance(payload, dict)
        and isinstance(payload.get("data"), list)
    ):
      self.headers.update({
          "X-MultiVerse-Deployment-Id": INSTANCE_ID,
          "X-MultiVerse-Profile-Hash": _registry().profile_hash("example"),
          "X-MultiVerse-Image-Digest": IMAGE_DIGEST,
          "X-MultiVerse-Policy-Version": "1",
      })
    self.closed = False

  def iter_content(self, chunk_size: int):
    for offset in range(0, len(self._raw), chunk_size):
      yield self._raw[offset : offset + chunk_size]

  def close(self) -> None:
    self.closed = True


class FakeSession:

  def __init__(self, responses: list[FakeResponse]) -> None:
    self.responses = list(responses)
    self.calls: list[dict[str, Any]] = []
    self.trust_env = True

  def _next(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
    self.calls.append({"method": method, "url": url, **kwargs})
    if not self.responses:
      raise AssertionError(f"unexpected request: {method} {url}")
    return self.responses.pop(0)

  def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
    return self._next(method, url, **kwargs)

  def get(self, url: str, **kwargs: Any) -> FakeResponse:
    return self._next("GET", url, **kwargs)

  def post(self, url: str, **kwargs: Any) -> FakeResponse:
    return self._next("POST", url, **kwargs)

  def delete(self, url: str, **kwargs: Any) -> FakeResponse:
    return self._next("DELETE", url, **kwargs)


def test_unknown_profile_fails_before_deployment_request():
  session = FakeSession([])
  with pytest.raises(SmokeError, match="unknown_profile"):
    run_smoke(
        profile_id="unregistered",
        registry=_registry(),
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=None,
        session=session,
    )
  assert session.calls == []


def test_disposable_success_runs_ten_trials_and_leaves_no_report(
    tmp_path: Path,
):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "starting")),
      FakeResponse(200, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
      FakeResponse(204),
  ])
  trial_calls: list[tuple[Any, ...]] = []

  def trial_runner(*args):
    trial_calls.append(args)

  report_path = tmp_path / "smoke-report.json"
  outcome = run_smoke(
      profile_id="example",
      registry=registry,
      controller_url="http://127.0.0.1:8000",
      inference_url="http://127.0.0.1:8777",
      control_token=CONTROL_TOKEN,
      inference_token=INFERENCE_TOKEN,
      report_path=None,
      session=session,
      trial_runner=trial_runner,
      poll_interval=0.0001,
  )

  assert outcome.report is None
  assert outcome.instance_id == INSTANCE_ID
  assert outcome.retained is False
  assert len(trial_calls) == 10
  assert session.trust_env is False
  assert session.calls[-1]["method"] == "DELETE"
  assert session.calls[-1]["url"].endswith(INSTANCE_ID)
  assert all(call["allow_redirects"] is False for call in session.calls)
  assert all(
      call["headers"]["Authorization"].startswith("Bearer ")
      for call in session.calls
  )
  assert not report_path.exists()


def test_retained_report_is_strict_and_owner_only(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
  ])
  report_path = tmp_path / "retained-report.json"

  outcome = run_smoke(
      profile_id="example",
      registry=registry,
      controller_url="http://127.0.0.1:8000",
      inference_url="http://127.0.0.1:8777",
      control_token=CONTROL_TOKEN,
      inference_token=INFERENCE_TOKEN,
      report_path=report_path,
      session=session,
      trial_runner=lambda *_args: None,
      retain_on_success=True,
  )

  assert outcome.report is not None
  stored = json.loads(report_path.read_text(encoding="ascii"))
  assert stored == {
      "deployment_id": INSTANCE_ID,
      "image_digest": IMAGE_DIGEST,
      "model_revision": "a" * 40,
      "policy_version": "1",
      "profile_hash": registry.profile_hash("example"),
      "profile_id": "example",
      "schema_version": 1,
      "served_model_name": "example-model",
      "status": "passed",
  }
  assert stat.S_IMODE(report_path.stat().st_mode) == 0o600
  serialized = report_path.read_text(encoding="ascii")
  assert CONTROL_TOKEN not in serialized
  assert INFERENCE_TOKEN not in serialized


def test_retained_success_publishes_then_leaves_exact_instance(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
  ])
  report_path = tmp_path / "retained.json"
  outcome = run_smoke(
      profile_id="example",
      registry=registry,
      controller_url="http://127.0.0.1:8000",
      inference_url="http://127.0.0.1:8777",
      control_token=CONTROL_TOKEN,
      inference_token=INFERENCE_TOKEN,
      report_path=report_path,
      session=session,
      trial_runner=lambda *_args: None,
      retain_on_success=True,
  )
  assert outcome.report.status == "passed"
  assert outcome.retained is True
  assert outcome.instance_id == INSTANCE_ID
  assert report_path.exists()
  assert all(call["method"] != "DELETE" for call in session.calls)


def test_retained_trial_failure_still_cleans_exact_instance(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
      FakeResponse(204),
  ])

  def fail(*_args):
    raise SmokeError("trial_failed")

  with pytest.raises(SmokeError, match="tool_call_trials_failed"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=tmp_path / "retained-failure.json",
        session=session,
        trial_runner=fail,
        retain_on_success=True,
    )
  assert session.calls[-1]["method"] == "DELETE"
  assert session.calls[-1]["url"].endswith(INSTANCE_ID)


def test_retained_report_write_failure_still_cleans_exact_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
      FakeResponse(204),
  ])

  def fail_write(*_args):
    raise SmokeError("report_write_failed")

  monkeypatch.setattr(smoke_module, "write_report", fail_write)
  with pytest.raises(SmokeError, match="report_write_failed"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=tmp_path / "report-write-failure.json",
        session=session,
        trial_runner=lambda *_args: None,
        retain_on_success=True,
    )
  assert session.calls[-1]["method"] == "DELETE"
  assert session.calls[-1]["url"].endswith(INSTANCE_ID)


def test_trial_failures_still_run_all_trials_and_cleanup(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
      FakeResponse(204),
  ])
  calls = 0

  def fail_trial(*_args):
    nonlocal calls
    calls += 1
    raise SmokeError("deliberate_trial_failure")

  with pytest.raises(SmokeError, match="tool_call_trials_failed"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=None,
        session=session,
        trial_runner=fail_trial,
    )
  assert calls == 10
  assert session.calls[-1]["method"] == "DELETE"
  assert not (tmp_path / "failed.json").exists()


def test_cleanup_failure_overrides_a_passing_smoke(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "example-model"}]}),
      FakeResponse(500, {"error": {"code": "runtime_operation_failed"}}),
  ])
  with pytest.raises(SmokeError, match="cleanup_failed"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=None,
        session=session,
        trial_runner=lambda *_args: None,
    )
  assert not (tmp_path / "failed-cleanup.json").exists()


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1:8000",
        "http://localhost:8000",
        "http://10.0.0.1:8000",
        "http://user@127.0.0.1:8000",
        "http://127.0.0.1:8000/path",
        "http://127.0.0.1:8000?next=http://evil.invalid",
        "http://127.0.0.1",
    ],
)
def test_only_literal_loopback_http_origins_are_accepted(url: str):
  with pytest.raises(SmokeError, match="invalid_loopback_url"):
    validate_loopback_origin(url)


def test_existing_report_is_refused_before_any_http_call(tmp_path: Path):
  registry = _registry()
  report = tmp_path / "existing.json"
  report.write_text('{"status":"passed"}\n', encoding="ascii")
  session = FakeSession([])
  with pytest.raises(SmokeError, match="report_already_exists"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=report,
        session=session,
        retain_on_success=True,
    )
  assert session.calls == []


def test_wrong_model_identity_fails_and_cleans_exact_instance(tmp_path: Path):
  registry = _registry()
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      FakeResponse(200, {"data": [{"id": "other-model"}]}),
      FakeResponse(204),
  ])
  with pytest.raises(SmokeError, match="inference_identity_mismatch"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=None,
        session=session,
        trial_runner=lambda *_args: None,
    )
  assert session.calls[-1]["url"].endswith(INSTANCE_ID)


def test_inference_attestation_mismatch_fails_and_cleans(tmp_path: Path):
  registry = _registry()
  response = FakeResponse(200, {"data": [{"id": "example-model"}]})
  response.headers["X-MultiVerse-Deployment-Id"] = "f" * 32
  session = FakeSession([
      FakeResponse(201, _deployment(registry, "ready")),
      response,
      FakeResponse(204),
  ])

  with pytest.raises(SmokeError, match="inference_attestation_mismatch"):
    run_smoke(
        profile_id="example",
        registry=registry,
        controller_url="http://127.0.0.1:8000",
        inference_url="http://127.0.0.1:8777",
        control_token=CONTROL_TOKEN,
        inference_token=INFERENCE_TOKEN,
        report_path=None,
        session=session,
        trial_runner=lambda *_args: None,
    )
  assert session.calls[-1]["method"] == "DELETE"


def test_real_trial_validator_accepts_parallel_calls_and_rejects_bad_arguments():
  success = {
      "choices": [{
          "finish_reason": "tool_calls",
          "message": {
              "tool_calls": [
                  {
                      "function": {
                          "name": "get_current_temperature",
                          "arguments": '{"location":"San Francisco"}',
                      }
                  },
                  {
                      "function": {
                          "name": "get_temperature_date",
                          "arguments": (
                              '{"location":"San Francisco","date":"2024-10-01"}'
                          ),
                      }
                  },
              ]
          },
      }]
  }
  session = FakeSession([FakeResponse(200, success)])
  run_tool_call_trial(
      session,
      "http://127.0.0.1:8777",
      INFERENCE_TOKEN,
      "example-model",
      30.0,
  )
  assert session.calls[0]["json"]["model"] == "example-model"
  assert session.calls[0]["allow_redirects"] is False

  invalid = {
      "choices": [{
          "finish_reason": "tool_calls",
          "message": {
              "tool_calls": [{
                  "function": {
                      "name": "get_temperature_date",
                      "arguments": '{"location":"San Francisco"}',
                  }
              }]
          },
      }]
  }
  with pytest.raises(SmokeError, match="trial_invalid_tool_arguments"):
    run_tool_call_trial(
        FakeSession([FakeResponse(200, invalid)]),
        "http://127.0.0.1:8777",
        INFERENCE_TOKEN,
        "example-model",
        30.0,
    )
