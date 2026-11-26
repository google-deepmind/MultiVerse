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

"""Tests for visualizer.backend.samples."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from visualizer.backend import samples


def _sample(sample_id: object) -> bytes:
  return json.dumps({
      "task_id": sample_id,
      "environment_config": {"available_services": []},
      "gold_trajectories": [{"steps": [{"text": {"content": "test"}}]}],
  }).encode()


@pytest.fixture
def sample_dir(tmp_path, monkeypatch):
  path = tmp_path / "samples"
  path.mkdir()
  monkeypatch.setattr(samples.settings, "SAMPLES_DIR", path)
  return path


@pytest.mark.parametrize(
    "sample_id",
    ["../escaped", "/tmp/escaped", "has/slash", "hidden.meta", 0],
)
def test_unsafe_sample_ids_are_rejected(sample_dir, sample_id):
  with pytest.raises(samples.SampleValidationError):
    samples.save_sample(_sample(sample_id))

  assert list(sample_dir.iterdir()) == []


def test_safe_sample_id_stays_inside_sample_directory(sample_dir):
  result = samples.save_sample(_sample("sample-1.good"))

  assert result["id"] == "sample-1.good"
  assert (sample_dir / "sample-1.good.json").is_file()
  assert (sample_dir / "sample-1.good.meta.json").is_file()
  assert (sample_dir / "sample-1.good.json").stat().st_mode & 0o777 == 0o600


def test_task_set_with_late_invalid_id_writes_nothing(sample_dir):
  first = json.loads(_sample("safe-first"))
  second = json.loads(_sample("../unsafe-second"))

  with pytest.raises(samples.SampleValidationError):
    samples.save_sample(json.dumps({"tasks": [first, second]}).encode())

  assert list(sample_dir.iterdir()) == []


def test_duplicate_ids_in_task_set_are_rejected_before_writing(sample_dir):
  task = json.loads(_sample("duplicate"))

  with pytest.raises(samples.SampleValidationError, match="Duplicate"):
    samples.save_sample(json.dumps({"tasks": [task, task]}).encode())

  assert list(sample_dir.iterdir()) == []


def test_public_sample_summary_retains_ui_contract(sample_dir):
  task = {
      "task_id": "public-task",
      "user_simulation_metadata": {"query": "Read the clock"},
      "environment_config": {"available_services": [{"connector": "CLOCK"}]},
      "verification": {"gold_db_diff": "[]"},
      "gold_trajectories": [{"steps": [{"text": {"content": "Done"}}]}],
  }
  result = samples.save_sample(json.dumps(task).encode())
  assert result["id"] == result["task_id"] == "public-task"
  assert result["query"] == "Read the clock"
  assert result["services"] == ["clock"]
  assert result["has_reference_diff"] is True
  assert samples.load("public-task") == task


def test_saved_json_is_loaded_without_rewriting_it(sample_dir):
  original = _sample("saved-task")
  path = sample_dir / "saved-task.json"
  path.write_bytes(original)
  loaded = samples.load("saved-task")
  assert loaded["task_id"] == "saved-task"
  assert loaded["environment_config"]["available_services"] == []
  assert path.read_bytes() == original


def test_visualizer_execution_and_diff_helpers_read_task_fields():
  from visualizer.backend.diffs import parse_reference_diff
  from visualizer.backend.multiverse.harness import extract_db_init_code
  from visualizer.backend.multiverse.harness import extract_modules

  task = {
      "environment_config": {
          "available_services": [{"connector": "CLOCK"}],
          "initialization": {"setup_code": "print('setup')"},
      },
      "verification": {
          "gold_db_diff": json.dumps([{
              "path": ["clock", "value"],
              "d1_content": "0",
              "d2_content": "1",
          }])
      },
  }
  assert extract_modules(task) == ["clock"]
  assert "print('setup')" in extract_db_init_code(task)
  assert parse_reference_diff(task) == [
      {"path": ["clock", "value"], "op": "changed", "old": 0, "new": 1}
  ]


@pytest.mark.parametrize("repo_on_pythonpath", [False, True])
def test_worker_script_finds_shared_schema_from_an_unrelated_cwd(
    tmp_path, repo_on_pythonpath
):
  worker = Path(samples.__file__).with_name("env_worker.py")
  task = tmp_path / "task.json"
  task.write_text(
      json.dumps({
          "task_id": "worker-task",
          "environment_config": {
              "available_services": [],
              "initialization": {"setup_code": "pass"},
          },
      })
  )
  api_root = tmp_path / "APIs"
  api_root.mkdir()
  output = tmp_path / "result.json"
  env = dict(os.environ)
  if repo_on_pythonpath:
    env["PYTHONPATH"] = str(worker.parents[2])
  else:
    env.pop("PYTHONPATH", None)
  result = subprocess.run(
      [
          sys.executable,
          str(worker),
          str(task),
          str(api_root),
          str(output),
      ],
      cwd=tmp_path,
      env=env,
      capture_output=True,
      text=True,
      timeout=30,
  )
  assert result.returncode == 0, result.stderr
  assert json.loads(output.read_text()) == {
      "modules": [],
      "initial": {},
      "final": {},
      "replay_log": [],
  }
