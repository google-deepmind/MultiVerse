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

"""Public response contracts using synthetic samples and cached diagnostics."""

import copy
import json
from pathlib import Path
import subprocess
import sys
import time

from fastapi.testclient import TestClient
import pytest

from visualizer.backend import app as app_module
from visualizer.backend import env_manager
from visualizer.backend import env_worker
from visualizer.backend import output
from visualizer.backend import playgrounds
from visualizer.backend import samples

SECRET = "private-runtime-sentinel"


@pytest.fixture
def sample_env(tmp_path, monkeypatch):
  sample_dir = tmp_path / "samples"
  cache_dir = tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  monkeypatch.setattr(env_manager, "_jobs", {})
  monkeypatch.setattr(
      app_module.settings,
      "ENVIRONMENTS",
      {
          "test": {
              "apis_dir": "/private/apis",
              "gui_bundle": "/private/gui",
              "token": SECRET,
          },
      },
  )
  sample = {
      "task_id": "sample",
      "environment_config": {"available_services": [{"connector": "clock"}]},
      "gold_trajectories": [{
          "steps": [
              {
                  "function_call": {
                      "name": "clock_test",
                      "arguments": {"authorization": None},
                  }
              },
              {
                  "function_call_response": {
                      "name": "clock_test",
                      "arguments": {
                          "result": (
                              "{'message': 'benchmark text', 'authorization':"
                              " None}"
                          ),
                      },
                  }
              },
          ]
      }],
  }
  samples.save_sample(json.dumps(sample).encode())
  cache = cache_dir / (
      env_manager.cache_key_for("sample", "/private/apis") + ".json"
  )
  return TestClient(app_module.create_app()), cache, sample


@pytest.mark.parametrize(
    "value",
    [
        f"ValueError: password={SECRET}",
        (
            "An error occurred while executing the function:"
            f" {{'ValidationError': '{SECRET}'}}."
        ),
        (
            "Traceback (most recent call last):\n  File"
            f' "/private/{SECRET}.py"\nRuntimeError: failed'
        ),
        f"ModuleNotFoundError: No module named 'jsonpath_ng'\n{SECRET}",
        f"GUI bundle at /private/{SECRET} is incomplete",
        f"Playground failed to become healthy. Server log tail:\n{SECRET}",
        f"Could not load all playground state: {{'clock': '{SECRET}'}}",
        {"password": SECRET},
    ],
)
def test_unreviewed_diagnostic_text_is_not_returned(value):
  message = output.diagnostic(value)
  assert SECRET not in message
  assert "/private" not in message
  assert "Traceback" not in message
  assert message
  assert output.diagnostic(message) == message


def test_reviewed_dependency_error_remains_actionable():
  message = "ModuleNotFoundError: No module named 'jsonpath_ng'"
  assert output.diagnostic(message) == message
  assert (
      output.diagnostic("Missing environment_config")
      == "Missing environment_config"
  )
  assert (
      output.diagnostic("env worker timed out after 600s")
      == "env worker timed out after 600s"
  )


def test_config_selects_public_fields_on_success_and_failure(
    sample_env, monkeypatch
):
  client, _, _ = sample_env
  monkeypatch.setattr(
      playgrounds,
      "check_bundle",
      lambda *_: {"flavor": "debranded", "token": SECRET},
  )
  assert client.get("/api/config").json() == {
      "environments": {
          "test": {"gui_bundle_ok": True, "gui_flavor": "debranded"},
      },
      "playground_modes": {
          "desktop": {"label": "Desktop GUI", "available": True},
          "tools": {"label": "Tools and state", "available": True},
      },
      "default_playground_mode": "desktop",
  }

  def broken(*_):
    raise playgrounds.PlaygroundError(
        f"GUI bundle/API version mismatch: {SECRET}"
    )

  monkeypatch.setattr(playgrounds, "check_bundle", broken)
  response = client.get("/api/config")
  assert response.json()["environments"]["test"] == {
      "gui_bundle_ok": False,
      "gui_bundle_error": "GUI bundle/API version mismatch.",
  }
  assert SECRET not in response.text


def test_failed_cache_is_safe_on_all_public_paths(sample_env):
  client, cache, _ = sample_env
  raw = json.dumps({
      "modules": [],
      "initial": {},
      "final": {},
      "replay_log": [],
      "error": f"ValueError: {SECRET}",
      "traceback": f"Traceback {SECRET}",
  })
  cache.write_text(raw)
  for method, path, status in [
      ("GET", "/api/samples/sample/env/status", 200),
      ("POST", "/api/samples/sample/env", 200),
      ("GET", "/api/samples/sample/env/replay_log", 502),
      ("GET", "/api/samples/sample/db/initial", 502),
      ("GET", "/api/samples/sample/db/final", 502),
      ("POST", "/api/playgrounds", 502),
      ("POST", "/api/playgrounds/any/push", 502),
  ]:
    response = client.request(method, path, json={"sample_id": "sample"})
    assert response.status_code == status
    assert SECRET not in response.text
    assert "traceback" not in response.text.lower()
    if status == 200:
      assert response.json() == {
          "status": "error",
          "error": "ValueError: operation failed.",
      }
  assert (
      cache.read_text() == raw
  )  # Raw private diagnostics remain available locally.


def test_replay_projection_preserves_payload_and_verdict(sample_env):
  client, cache, _ = sample_env
  benchmark = {
      "authorization": None,
      "email": "person@example.test",
      "password": "public-fixture",
  }
  record = {
      "index": 0,
      "name": "clock_test",
      "status": "error",
      "arguments": benchmark,
      "recorded_result": benchmark,
      "error": f"ValueError: {SECRET}",
      "traceback": SECRET,
      "internal_only": SECRET,
  }
  raw = json.dumps(
      {"modules": ["clock"], "initial": {}, "final": {}, "replay_log": [record]}
  )
  cache.write_text(raw)
  response = client.get("/api/samples/sample/env/replay_log")
  assert response.json() == [{
      "index": 0,
      "name": "clock_test",
      "status": "error",
      "arguments": benchmark,
      "recorded_result": benchmark,
      "error": "ValueError: operation failed.",
  }]
  assert SECRET not in response.text
  status = client.get("/api/samples/sample/env/status").json()
  assert status == {
      "status": "done",
      "modules": ["clock"],
      "replay_summary": {"total": 1, "by_status": {"error": 1}},
      "final_source": "replay",
  }
  for query in ("", "?debug"):
    response = client.get("/api/samples/sample/gold_trajectory" + query)
    step = response.json()["steps"][0]
    assert step["replay_status"] == "error"
    assert step["replay_error"] == "ValueError: operation failed."
    assert step["result"] == {
        "message": "benchmark text",
        "authorization": None,
    }
    assert (
        step["result_raw"]
        == "{'message': 'benchmark text', 'authorization': None}"
    )
    assert SECRET not in response.text
  assert cache.read_text() == raw


def test_state_reference_and_diff_are_not_redacted_in_place(sample_env):
  client, cache, sample = sample_env
  initial = {
      "clock": {
          "records": {
              "one": {"authorization": None, "password": "public-initial"}
          }
      }
  }
  final_record = {"authorization": None, "password": "public-final"}
  sample["verification"] = {
      "gold_db_diff": json.dumps([
          {
              "path": ["clock", "records", "one"],
              "d1_content": initial["clock"]["records"]["one"],
              "d2_content": final_record,
          },
      ])
  }
  samples.save_sample(json.dumps(sample).encode())
  cache = cache.parent / (
      env_manager.cache_key_for("sample", "/private/apis") + ".json"
  )
  raw = json.dumps({
      "modules": ["clock"],
      "initial": initial,
      "final": initial,
      "replay_log": [],
  })
  cache.write_text(raw)
  assert client.get("/api/samples/sample/db/initial").json() == initial
  assert (
      client.get("/api/samples/sample/db/final").json()["clock"]["records"][
          "one"
      ]
      == final_record
  )
  diff = client.get("/api/samples/sample/db_diff").json()
  assert diff["computed"] == []
  assert diff["reference"][0]["new"] == final_record
  assert (
      client.get("/api/samples/sample/env/status").json()["final_source"]
      == "reference_diff"
  )
  assert cache.read_text() == raw


def test_framework_validation_does_not_echo_input_or_context(sample_env):
  client, _, _ = sample_env
  for response in (
      client.get(
          "/api/samples/sample/gold_trajectory", params={"index": SECRET}
      ),
      client.post("/api/playgrounds", json=[SECRET]),
  ):
    assert response.status_code == 422
    assert SECRET not in response.text
    for error in response.json()["detail"]:
      assert set(error) == {"loc", "type", "msg"}
      assert error["msg"] == "Invalid request value"


@pytest.mark.parametrize(
    "failure",
    ["no-output", "nonzero", "invalid-json", "timeout", "worker-error"],
)
def test_worker_failure_fallbacks_are_filtered_without_changing_state(
    sample_env, monkeypatch, failure
):
  client, _, _ = sample_env

  def fake_run(command, **kwargs):
    assert kwargs["capture_output"]
    if failure == "timeout":
      raise subprocess.TimeoutExpired(command, 600, stderr=SECRET)
    target = Path(command[4])
    if failure == "nonzero":
      target.write_text('{"modules": [], "replay_log": []}')
    elif failure == "invalid-json":
      target.write_text(SECRET)
    elif failure == "worker-error":
      target.write_text(
          json.dumps({"error": f"RuntimeError: {SECRET}", "traceback": SECRET})
      )
    return subprocess.CompletedProcess(command, 1, stderr=f"Traceback {SECRET}")

  monkeypatch.setattr(env_manager.subprocess, "run", fake_run)
  response = client.post("/api/samples/sample/env")
  assert response.json()["status"] == "running"
  deadline = time.monotonic() + 3
  while time.monotonic() < deadline:
    response = client.get("/api/samples/sample/env/status")
    if response.json()["status"] == "error":
      break
    time.sleep(0.01)
  assert response.json()["status"] == "error"
  assert SECRET not in response.text


def test_execution_and_fifo_comparison_precede_output_projection():
  called = []

  def echo(value):
    called.append(value)
    return value

  def fail():
    raise ValueError(SECRET)

  gold_trajectory = {
      "steps": [
          {"function_call": {"name": "echo", "arguments": {"value": "first"}}},
          {"function_call": {"name": "echo", "arguments": {"value": "second"}}},
          {
              "function_call_response": {
                  "name": "echo",
                  "arguments": {"result": "first"},
              }
          },
          {
              "function_call_response": {
                  "name": "echo",
                  "arguments": {"result": "different"},
              }
          },
          {"function_call": {"name": "fail", "arguments": {}}},
          {"function_call": {"name": "missing", "arguments": {}}},
          {"function_call": {"name": "echo", "arguments": {"value": SECRET}}},
          {
              "code": {
                  "code": (
                      "raise AssertionError('recorded code is not executed')"
                  )
              }
          },
      ]
  }
  original = copy.deepcopy(gold_trajectory)
  records = env_worker.replay_gold_trajectory(
      gold_trajectory, {"echo": (echo, dict), "fail": (fail, dict)}
  )
  public = [output.replay_record(record) for record in records]
  assert [r["status"] for r in public] == [
      "match",
      "diverged",
      "error",
      "unknown_tool",
      "no_recorded",
  ]
  assert [r["index"] for r in public] == [0, 1, 4, 5, 6]
  assert called == ["first", "second", SECRET]
  assert (
      public[-1]["live_result"] == SECRET
  )  # Arbitrary benchmark values are not guessed to be secrets.
  assert SECRET not in public[2]["error"]
  assert "recorded_result" not in public[3]
  assert gold_trajectory == original
  assert output.redact_known_value(
      "first", "first"
  ) == output.redact_known_value("different", "different")
  assert (
      records[1]["status"] == "diverged"
  )  # Equal display markers must not determine the verdict.


def test_worker_retains_private_traceback_and_fails_without_executing_sample(
    tmp_path, monkeypatch
):
  target = tmp_path / "worker.json"

  def fail(*_):
    raise RuntimeError(SECRET)

  monkeypatch.setattr(env_worker.harness, "init_sample", fail)
  monkeypatch.setattr(
      sys, "argv", ["worker", "unused.json", "/unused/apis", str(target)]
  )
  assert env_worker.main() == 1
  internal = json.loads(target.read_text())
  assert SECRET in internal["traceback"]
  public = output.environment_status({
      "status": "error",
      "error": internal["error"],
      "traceback": internal["traceback"],
  })
  assert public == {
      "status": "error",
      "error": "RuntimeError: operation failed.",
  }


@pytest.mark.parametrize(
    ("operation", "message"),
    [
        (
            "spawn",
            "Playground failed to become healthy. Server log tail:\n" + SECRET,
        ),
        ("push_state", "upload-databases -> 409: " + SECRET),
    ],
)
def test_management_failures_do_not_forward_child_diagnostics(
    sample_env, monkeypatch, operation, message
):
  client, cache, _ = sample_env
  cache.write_text(
      json.dumps({"initial": {}, "final": {}, "modules": [], "replay_log": []})
  )

  def fail(**_):
    raise playgrounds.PlaygroundError(message)

  def fail_push(*_args, **_kwargs):
    raise playgrounds.PlaygroundError(message)

  monkeypatch.setattr(
      playgrounds, operation, fail if operation == "spawn" else fail_push
  )
  path = (
      "/api/playgrounds"
      if operation == "spawn"
      else "/api/playgrounds/instance/push"
  )
  response = client.post(path, json={"sample_id": "sample"})
  assert response.status_code == 502
  assert SECRET not in response.text
  assert set(response.json()) == {"detail"}


def test_sample_summary_projection_preserves_multi_import_count(sample_env):
  client, _, sample = sample_env
  second = copy.deepcopy(sample)
  second["task_id"] = "second"
  second["private_scores"] = {"internal_only": SECRET}
  sample["private_scores"] = {"internal_only": SECRET}
  summary = samples.save_sample(
      json.dumps({"tasks": [sample, second]}).encode()
  )
  assert summary["imported_count"] == 2
  assert SECRET not in json.dumps(summary)
  assert "private_scores" not in summary
  response = client.get("/api/samples")
  assert len(response.json()) == 2
  assert SECRET not in response.text
