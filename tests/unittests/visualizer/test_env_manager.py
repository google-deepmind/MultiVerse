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

"""Tests for visualizer.backend.env_manager."""

import json
from pathlib import Path
import subprocess
import threading
import time

import pytest

from visualizer.backend import env_manager
from visualizer.backend import samples


def _wait_until(predicate, timeout: float = 3) -> None:
  deadline = time.time() + timeout
  while time.time() < deadline:
    if predicate():
      return
    time.sleep(0.01)
  raise AssertionError("condition was not reached before timeout")


def test_same_sample_can_run_in_two_environments_without_status_bleed(
    tmp_path, monkeypatch
):
  sample_dir = tmp_path / "samples"
  cache_dir = tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  monkeypatch.setenv("EXAMPLE_API_TOKEN", "must-not-reach-worker")
  env_manager._jobs.clear()

  sample = {
      "task_id": "same-sample",
      "environment_config": {"available_services": []},
      "gold_trajectories": [{"steps": [{"text": {"content": "test"}}]}],
  }
  samples.save_sample(json.dumps(sample).encode())
  expected = (sample_dir / "same-sample.json").read_bytes()

  releases = {"env-a": threading.Event(), "env-b": threading.Event()}
  snapshots = {}

  def fake_run(command, **_kwargs):
    snapshot = Path(command[2])
    environment = Path(command[3]).parent.name
    output = Path(command[4])
    snapshots[environment] = snapshot.read_bytes()
    assert "EXAMPLE_API_TOKEN" not in _kwargs["env"]
    assert releases[environment].wait(timeout=3)
    output.write_text(json.dumps({"modules": [], "replay_log": []}))
    return subprocess.CompletedProcess(command, 0)

  monkeypatch.setattr(env_manager.subprocess, "run", fake_run)

  env_manager.start("same-sample", "/tmp/env-a")
  env_manager.start("same-sample", "/tmp/env-b")
  assert (
      env_manager.status_of("same-sample", "/tmp/env-a")["status"] == "running"
  )
  assert (
      env_manager.status_of("same-sample", "/tmp/env-b")["status"] == "running"
  )

  releases["env-a"].set()
  _wait_until(
      lambda: env_manager.status_of("same-sample", "/tmp/env-a")["status"]
      == "done"
  )
  assert (
      env_manager.status_of("same-sample", "/tmp/env-b")["status"] == "running"
  )

  # Replacing the uploaded file cannot change the immutable worker input.
  (sample_dir / "same-sample.json").write_text('{"changed": true}')
  releases["env-b"].set()
  _wait_until(
      lambda: len([
          path
          for path in cache_dir.glob("*.json")
          if not path.name.startswith(".")
      ])
      == 2
  )
  assert snapshots == {"env-a": expected, "env-b": expected}


def test_corrupt_cache_is_removed_for_recomputation(tmp_path, monkeypatch):
  sample_dir = tmp_path / "samples"
  cache_dir = tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  samples.save_sample(
      json.dumps({
          "task_id": "corrupt-cache",
          "environment_config": {"available_services": []},
          "gold_trajectories": [{"steps": [{"text": {"content": "x"}}]}],
      }).encode()
  )
  cache = cache_dir / (
      env_manager.cache_key_for("corrupt-cache", "/tmp/apis") + ".json"
  )
  cache.write_text("{truncated")

  assert env_manager.result_for("corrupt-cache", "/tmp/apis") is None
  assert not cache.exists()


@pytest.mark.parametrize("failure", ["timeout", "crash", "malformed-output"])
def test_failed_forced_refresh_replaces_old_success_for_fresh_process(
    tmp_path, monkeypatch, failure
):
  sample_dir, cache_dir = tmp_path / "samples", tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  monkeypatch.setattr(env_manager, "_jobs", {})
  samples.save_sample(
      json.dumps({
          "task_id": "refresh-task",
          "environment_config": {"available_services": []},
          "gold_trajectories": [{"steps": [{"text": {"content": "x"}}]}],
      }).encode()
  )
  original_sample = (sample_dir / "refresh-task.json").read_bytes()
  cache = cache_dir / (
      env_manager.cache_key_for("refresh-task", "/tmp/apis") + ".json"
  )
  cache.write_text(
      json.dumps({
          "initial": {"stale": True},
          "final": {"stale": True},
          "modules": [],
          "replay_log": [],
      })
  )
  assert env_manager.status_of("refresh-task", "/tmp/apis")["status"] == "done"

  def fail_worker(command, **_kwargs):
    if failure == "timeout":
      raise subprocess.TimeoutExpired(command, 600)
    if failure == "malformed-output":
      Path(command[4]).write_text("{partial")
    return subprocess.CompletedProcess(command, 1, stderr="worker crashed")

  monkeypatch.setattr(env_manager.subprocess, "run", fail_worker)
  env_manager.start("refresh-task", "/tmp/apis", force=True)
  _wait_until(
      lambda: env_manager.status_of("refresh-task", "/tmp/apis")["status"]
      == "error"
  )
  # Removing process-local job state simulates a separate/restarted server.
  env_manager._jobs.clear()
  assert env_manager.status_of("refresh-task", "/tmp/apis")["status"] == "error"
  result = env_manager.result_for("refresh-task", "/tmp/apis")
  assert result.get("error")
  assert "initial" not in result and "final" not in result
  assert cache.stat().st_mode & 0o777 == 0o600
  assert (sample_dir / "refresh-task.json").read_bytes() == original_sample
  assert not list(cache_dir.glob(".*.tmp"))


def test_failed_current_job_takes_precedence_over_previous_cache(
    tmp_path, monkeypatch
):
  sample_dir, cache_dir = tmp_path / "samples", tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  (sample_dir / "sample.json").write_text('{"task_id":"sample"}')
  key = env_manager.cache_key_for("sample", "/tmp/apis")
  (cache_dir / f"{key}.json").write_text('{"initial":{"stale":true}}')
  monkeypatch.setattr(
      env_manager,
      "_jobs",
      {
          key: {"status": "error", "error": "current refresh failed"},
      },
  )
  assert env_manager.status_of("sample", "/tmp/apis")["status"] == "error"


def test_snapshot_status_explicitly_reports_that_replay_was_not_run(
    tmp_path, monkeypatch
):
  sample_dir, cache_dir = tmp_path / "samples", tmp_path / "cache"
  sample_dir.mkdir()
  cache_dir.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", sample_dir)
  monkeypatch.setattr(env_manager.settings, "ENV_CACHE_DIR", cache_dir)
  monkeypatch.setattr(env_manager, "_jobs", {})
  (sample_dir / "sample.json").write_text('{"task_id":"sample"}')
  key = env_manager.cache_key_for("sample", "/tmp/apis")
  (cache_dir / f"{key}.json").write_text(
      json.dumps({
          "initial": {},
          "final": {},
          "final_source": "reference_diff",
          "replay_log": [],
          "replay_skipped_reason": "private/internal diagnostic",
      })
  )
  result = env_manager.status_of("sample", "/tmp/apis")
  assert result["status"] == "done"
  assert result["replay_summary"]["total"] == 0
  assert (
      result["replay_skipped_reason"]
      == "Reference snapshots only; replay was not run."
  )
