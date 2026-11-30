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

"""Prepare annotated reference states without executing a gold trajectory."""

import copy
import json
from unittest.mock import Mock

import pytest

from visualizer.backend import env_worker
from visualizer.backend.multiverse import harness


def test_reference_snapshots_apply_diff_without_replay_or_tool_discovery(
    tmp_path, monkeypatch
):
  initial = {
      "notes": {
          "records": {"old": {"title": "Before"}, "remove": {"title": "Gone"}}
      }
  }
  original = copy.deepcopy(initial)
  diff = [
      {
          "path": ["notes", "records", "old"],
          "d1_content": {"title": "Before"},
          "d2_content": {"title": "After"},
      },
      {
          "path": ["notes", "records", "new"],
          "d1_content": "<MISSING>",
          "d2_content": {"title": "Added"},
      },
      {
          "path": ["notes", "records", "remove"],
          "d1_content": {"title": "Gone"},
          "d2_content": "<MISSING>",
      },
  ]
  sample = {
      "verification": {"gold_db_diff": json.dumps(diff)},
      "gold_trajectories": [
          {"steps": [{"function_call": {"name": "notes.delete_all"}}]}
      ],
  }
  init = Mock(return_value=(["notes"], {}))
  snapshot = Mock(return_value=initial)
  replay = Mock(side_effect=AssertionError("must not replay"))
  registry = Mock(side_effect=AssertionError("must not build a tool registry"))
  monkeypatch.setenv("VIZ_SNAPSHOTS_ONLY", "1")
  monkeypatch.setattr(env_worker.harness, "init_sample", init)
  monkeypatch.setattr(env_worker.harness, "snapshot_all", snapshot)
  monkeypatch.setattr(env_worker.harness, "load_sample", lambda _path: sample)
  monkeypatch.setattr(env_worker, "replay_gold_trajectory", replay)
  monkeypatch.setattr(env_worker, "build_registry", registry)
  output = tmp_path / "snapshot.json"
  monkeypatch.setattr(
      env_worker.sys,
      "argv",
      ["worker", "sample.json", "/runtime/APIs", str(output)],
  )
  assert env_worker.main() == 0
  result = json.loads(output.read_text())
  init.assert_called_once_with(
      "sample.json", "/runtime/APIs", discover_tools=False
  )
  snapshot.assert_called_once_with(["notes"])
  assert initial == original
  assert result["initial"] == original
  assert result["final"] == {
      "notes": {
          "records": {"old": {"title": "After"}, "new": {"title": "Added"}}
      }
  }
  assert result["replay_log"] == []
  assert result["replay_skipped_reason"] == "reference snapshots only"
  assert result["final_source"] == "reference_diff"


@pytest.mark.parametrize("raw", [None, "not JSON", "{}"])
def test_missing_reference_is_an_error_not_an_initial_state_fallback(
    tmp_path, monkeypatch, raw
):
  monkeypatch.setenv("VIZ_SNAPSHOTS_ONLY", "1")
  monkeypatch.setattr(
      env_worker.harness,
      "init_sample",
      lambda *_args, **_kwargs: (["notes"], {}),
  )
  monkeypatch.setattr(
      env_worker.harness, "snapshot_all", lambda _modules: {"notes": {}}
  )
  monkeypatch.setattr(
      env_worker.harness,
      "load_sample",
      lambda _path: {"verification": {"gold_db_diff": raw}},
  )
  output = tmp_path / "error.json"
  monkeypatch.setattr(
      env_worker.sys,
      "argv",
      ["worker", "sample.json", "/runtime/APIs", str(output)],
  )
  assert env_worker.main() == 1
  result = json.loads(output.read_text())
  assert "valid gold_db_diff" in result["error"]
  assert result["final"] == {}


def test_harness_can_initialize_without_discovering_tools(monkeypatch):
  sample = {
      "environment_config": {"available_services": [{"connector": "NOTES"}]}
  }
  monkeypatch.setattr(harness, "load_sample", lambda _path: sample)
  monkeypatch.setattr(harness, "setup_api_sys_path", Mock())
  initialize = Mock()
  discover = Mock(side_effect=AssertionError("must not discover tools"))
  monkeypatch.setattr(harness, "run_db_init", initialize)
  monkeypatch.setattr(harness, "discover_tools_from_code", discover)
  assert harness.init_sample(
      "sample.json", "/runtime/APIs", discover_tools=False
  ) == (["notes"], {})
  initialize.assert_called_once()
  discover.assert_not_called()
