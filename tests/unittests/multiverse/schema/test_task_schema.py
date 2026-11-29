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

"""Contracts for task JSON, the dataset columns and the task schema."""

import copy

import pytest

from multiverse.benchmark import tasks
from multiverse.schema import task_schema
from multiverse.schema.task_schema import normalize_task


def test_normalize_task_returns_an_independent_copy():
  task = {
      "task_id": "stable-id",
      "sample_id": "00023_stable-id",
      "contamination_canary": "publication metadata",
      "verification": {
          "assertion_code": "assert True",
          "gold_db_diff": "[]",
          "reference_response": "done",
          "rubrics": [{"rubric": "Keep this text", "applicable": True}],
      },
      "user_simulation_metadata": {
          "query": "Please help",
          "expected_outcome": "A valid outcome",
      },
      "environment_config": {
          "available_services": [{"connector": "GRIDWELL_MAIL"}],
          "initialization": {"setup_code": "setup()"},
      },
      "gold_trajectories": [{"tool_call_count": "3", "step_count": "7"}],
      "unknown_metadata": {"kept": ["as", "is"]},
  }
  original = copy.deepcopy(task)

  copied = normalize_task(task)

  assert copied == original and copied is not task
  copied["verification"]["rubrics"][0]["rubric"] = "changed copy"
  copied["unknown_metadata"]["kept"].append("more")
  assert task == original
  with pytest.raises(TypeError, match="mapping"):
    normalize_task(["not", "a", "task"])


@pytest.mark.parametrize(
    "gold, expected",
    [
        ({"tool_call_count": "8", "steps": [{"code": {}}]}, 8),
        ({"steps": [{"code": {}}]}, None),
        ({"steps": [{"function_call": {}}] * 3}, 3),
    ],
)
def test_gold_tool_count_for_viewers(gold, expected):
  assert task_schema.gold_tool_call_count(gold) == expected


def test_dataset_columns_are_the_top_level_fields_of_a_task():
  assert sorted(task_schema.TASK_COLUMNS) == [
      "contamination_canary",
      "environment_config",
      "gold_trajectories",
      "task_id",
      "task_properties",
      "user_simulation_metadata",
      "verification",
  ]
  assert set(task_schema.TASK_VALUE_COLUMNS) == {
      "contamination_canary",
      "task_id",
  }
  assert set(task_schema.TASK_JSON_COLUMNS) == (
      set(task_schema.TASK_COLUMNS) - set(task_schema.TASK_VALUE_COLUMNS)
  )
  assert set(task_schema.TASK_LIST_COLUMNS) == {"gold_trajectories"}
  assert not set(task_schema.TASK_COLUMNS) & set(task_schema.DERIVED_COLUMNS)


def test_rows_hold_the_task_json_of_the_schema(tmp_path):
  task = {
      "user_simulation_metadata": {"query": "query"},
      "environment_config": {"initialization": {"setup_code": "setup()"}},
      "verification": {},
      "gold_trajectories": [{
          "tool_call_count": "2",
          "step_count": "7",
          "steps": [{"function_call": {"arguments": {"count": 2.0}}}],
      }],
      "task_id": "row-id",
      "contamination_canary": "",
  }

  row = task_schema.row_from_task(task)

  assert set(row) == set(task_schema.TASK_COLUMNS)
  assert row["task_id"] == "row-id" and row["contamination_canary"] == ""
  assert row["task_properties"] is None and row["verification"] == "{}"
  assert task_schema.task_from_row(row) == task
  assert task_schema.task_from_row(
      {"task_id": "x", "gold_trajectories": "[]"}
  ) == {"task_id": "x"}
  path = tmp_path / "tasks.parquet"
  tasks.write_tasks(str(path), [task])
  assert tasks.parse_samples(str(path)) == [task]
  tasks.preflight_exact_sample_selection(str(path), "row-id")


def test_cache_namespace_includes_schema_even_when_dataset_is_unchanged(
    tmp_path, monkeypatch
):
  path = tmp_path / "tasks.parquet"
  tasks.write_tasks(str(path), [])
  digest = tasks.dataset_digest(str(path))
  original_dir = tasks.dataset_dir(tmp_path, str(path), digest)

  monkeypatch.setattr(tasks, "TASK_SCHEMA_FINGERPRINT", "another-schema")

  changed_dir = tasks.dataset_dir(tmp_path, str(path), digest)
  assert changed_dir != original_dir
  assert digest in original_dir and digest in changed_dir
  assert tasks.parse_samples(str(path)) == []


def test_selection_and_sample_ids_preserve_result_associations():
  samples = [
      {"task_id": "shared"},
      {"task_id": "shared"},
      {"task_id": "last"},
  ]
  selected = tasks.resolve_sample_selection(samples, "last,shared")
  assert selected[0] is samples[2]
  assert selected[1:] == samples[:2]

  numbered = tasks.assign_sample_ids(samples)

  assert [sample["sample_id"] for sample in numbered] == [
      "00000_shared",
      "00001_shared",
      "00002_last",
  ]
  assert tasks.resolve_sample_selection(numbered, "last") == [numbered[2]]
