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

"""Task JSON helpers shared by the runtime and the tools.

Task JSON uses the field names of the task schema, which
`docs/task-schema.md` lists.

Tasks are distributed as dataset rows, one row per task. A row has one column
per top-level field of the schema: a nested field is stored as JSON text, a
plain field keeps its value, and a null means that the field is not set. The
rows also carry derived columns that repeat parts of a task for browsing;
they are not part of the task.
"""

from collections.abc import Mapping
import copy
import hashlib
import json
from typing import Any

# Top-level fields that hold nested data, stored in a row as JSON text.
TASK_JSON_COLUMNS = (
    "user_simulation_metadata",
    "environment_config",
    "verification",
    "gold_trajectories",
    "task_properties",
)
# Top-level fields stored in a row as they are.
TASK_VALUE_COLUMNS = (
    "task_id",
    "contamination_canary",
)
# Fields that hold a list; a row with an empty list means "not set".
TASK_LIST_COLUMNS = ("gold_trajectories",)
TASK_COLUMNS = TASK_JSON_COLUMNS + TASK_VALUE_COLUMNS
# Columns that repeat parts of a task for filtering and for dataset viewers.
DERIVED_COLUMNS = (
    "id",
    "setting",
    "task_name",
    "scenario_type",
    "main_capabilities",
    "available_services",
    "query",
)

# Bump when the task JSON format changes independently of the columns. The
# fingerprint invalidates extracted JSON even for unchanged dataset files.
TASK_JSON_FORMAT_VERSION = 3
TASK_SCHEMA_FINGERPRINT = hashlib.sha256(
    f"multiverse-task-json:{TASK_JSON_FORMAT_VERSION}\0".encode()
    + "\0".join(
        [*TASK_JSON_COLUMNS, "", *TASK_VALUE_COLUMNS, "", *TASK_LIST_COLUMNS]
    ).encode()
).hexdigest()


def gold_tool_call_count(gold: Mapping[str, Any]) -> int | None:
  """Read the recorded count, or count structured calls in an unmarked trajectory.

  Code steps can invoke several services. Their tool-call count is unknown
  without a recorded total.
  """
  recorded = gold.get("tool_call_count")
  if isinstance(recorded, str) and recorded.isdecimal():
    return int(recorded)
  if type(recorded) is int and recorded >= 0:
    return recorded
  steps = gold.get("steps") or []
  if any("code" in step for step in steps):
    return None
  return sum("function_call" in step for step in steps)


def normalize_task(task: Mapping[str, Any]) -> dict[str, Any]:
  """Return an independent copy of a task.

  Callers may change the copy without affecting the task they were given.
  Every key is kept as it is, including sample_id and contamination_canary.
  This is not a task validator or a publication filter.
  """
  if not isinstance(task, Mapping):
    raise TypeError("task must be a mapping")
  return copy.deepcopy(dict(task))


def task_from_row(row: Mapping[str, Any]) -> dict[str, Any]:
  """Return the task JSON of one dataset row.

  Derived columns are ignored. A column this release does not know is an
  error, so that a newer dataset is never read with part of a task missing.
  """
  if not isinstance(row, Mapping):
    raise TypeError("row must be a mapping")
  unknown = sorted(set(row) - set(TASK_COLUMNS) - set(DERIVED_COLUMNS))
  if unknown:
    raise ValueError(f"Unknown task columns: {', '.join(unknown)}")
  task = {}
  for name in TASK_COLUMNS:
    value = row.get(name)
    if value is None:
      continue
    if name in TASK_JSON_COLUMNS:
      if not isinstance(value, str):
        raise ValueError(f"Task column {name} must hold JSON text")
      value = json.loads(value)
    if name in TASK_LIST_COLUMNS:
      value = list(value)
      if not value:
        continue
    task[name] = value
  if not isinstance(task.get("task_id"), str) or not task["task_id"]:
    raise ValueError("A task row needs a task_id")
  return task


def row_from_task(task: Mapping[str, Any]) -> dict[str, Any]:
  """Return the dataset row of a task, without derived columns.

  The inverse of `task_from_row`. Keys that are not top-level task fields,
  such as sample_id, are refused instead of being dropped.
  """
  if not isinstance(task, Mapping):
    raise TypeError("task must be a mapping")
  unknown = sorted(set(task) - set(TASK_COLUMNS))
  if unknown:
    raise ValueError(f"Not task fields: {', '.join(unknown)}")
  row = {}
  for name in TASK_COLUMNS:
    value = task.get(name)
    if value is None and name in TASK_LIST_COLUMNS:
      value = []
    if value is not None and name in TASK_JSON_COLUMNS:
      value = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    row[name] = value
  return row
