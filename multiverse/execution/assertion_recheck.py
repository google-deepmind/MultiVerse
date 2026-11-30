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

"""Re-run the current final assertion on a recorded final database state."""

from __future__ import annotations

import argparse
import copy
import json

from multiverse.config import CONTENT_DIR
from multiverse.execution.connector_registry import loaded_connector_modules
from multiverse.execution.environment_runtime import EnvironmentRuntime
from multiverse.execution.task_preparation import prepare_task
from multiverse.results.persistence import atomic_write_json
from multiverse.tool_server.simulation_time import configure_simulation_local_datetime
from multiverse.utils.notebook_utils import execute_assertion_code

_BASELINE_REFRESH_HOOK = "_MULTIVERSE_ASSERTION_RECHECK_CAPTURE_BASELINE"


def _restore_db_state(
    modules: list[str], state: object, state_name: str
) -> None:
  if not isinstance(state, dict):
    raise RuntimeError(f"recorded result has no {state_name} object")

  restored_storages: set[int] = set()
  for module_name in modules:
    snapshot = state.get(module_name)
    if not isinstance(snapshot, dict):
      raise RuntimeError(
          f"recorded {state_name} is missing connector {module_name}"
      )
    module = loaded_connector_modules.get(module_name)
    simulation_engine = getattr(module, "SimulationEngine", None)
    database = getattr(simulation_engine, "db", None)
    if database is None:
      raise RuntimeError(f"connector {module_name} has no database module")

    manager = getattr(database, "DB_MANAGER", None)
    storage = getattr(manager, "DB", None) if manager is not None else None
    if storage is None:
      storage = getattr(database, "DB", None)
    if not isinstance(storage, dict):
      raise RuntimeError(f"connector {module_name} has no mutable database")

    # Drive, Docs, Sheets, and Slides share one dictionary.
    if id(storage) in restored_storages:
      continue
    restored_storages.add(id(storage))

    storage.clear()
    # Results contain snapshots of the already-loaded in-memory databases.
    # Restore them directly: connector load_state hooks are for persisted input
    # files and can normalize an in-memory snapshot a second time (for example,
    # shifting Calendar event timestamps by their UTC offset again).
    storage.update(copy.deepcopy(snapshot))


def _restore_final_db_state(modules: list[str], final_state: object) -> None:
  _restore_db_state(modules, final_state, "final_db_state")


def _baseline_refresh_hooks() -> list[object]:
  hooks = []
  for module in loaded_connector_modules.values():
    hook = getattr(module, _BASELINE_REFRESH_HOOK, None)
    if callable(hook) and not any(existing is hook for existing in hooks):
      hooks.append(hook)
  return hooks


def recheck_assertion(sample_path: str, result_path: str) -> bool:
  """Overwrite one copied result with the current final-assertion verdict."""
  with open(sample_path, "r", encoding="utf-8") as sample_file:
    sample = json.load(sample_file)
  with open(result_path, "r", encoding="utf-8") as result_file:
    result = json.load(result_file)
  if not isinstance(sample, dict) or not isinstance(result, dict):
    raise RuntimeError("sample and result must both be JSON objects")

  prepared = prepare_task(sample)
  if not prepared.final_assertion_cells:
    raise RuntimeError("current task has no final assertion")

  configure_simulation_local_datetime(prepared.global_context_variables)
  loaded_connector_modules.clear()
  runtime = EnvironmentRuntime(
      root_folder=str(CONTENT_DIR),
      module_registry=loaded_connector_modules,
  )
  runtime.setup_file_system(prepared.setup_cells)
  db_init = runtime.prepare_db_init_script(
      prepared.setup_cells, prepared.is_cursor_sample
  )
  runtime.initialize_database(db_init)
  modules = list(prepared.modules)
  modules.sort(key=lambda name: name.count("_"), reverse=True)
  runtime.import_modules(modules)
  runtime.activate_agent_file_root()

  baseline_hooks = _baseline_refresh_hooks()
  if baseline_hooks:
    _restore_db_state(
        modules, result.get("initial_db_state"), "initial_db_state"
    )
    for hook in baseline_hooks:
      hook()
  _restore_final_db_state(modules, result.get("final_db_state"))

  success, message, failing_line = execute_assertion_code(
      prepared.final_assertion_cells
  )
  errors = [] if success else [message]
  result["assertion_code"] = prepared.final_assertion_cells[0]
  result["final_assertion_verdict"] = success
  result["final_assertion_errors"] = errors
  if failing_line is None:
    result.pop("assertion_failing_line", None)
  else:
    result["assertion_failing_line"] = failing_line

  trajectory = result.get("trajectory")
  if (
      isinstance(trajectory, list)
      and trajectory
      and isinstance(trajectory[-1], dict)
      and "type" not in trajectory[-1]
      and "final_assertion_passed" in trajectory[-1]
  ):
    trajectory[-1]["final_assertion_passed"] = success
    trajectory[-1]["final_assertion_errors"] = errors

  atomic_write_json(result_path, result)
  return success


def main() -> None:
  parser = argparse.ArgumentParser()
  parser.add_argument("--sample", required=True)
  parser.add_argument("--result", required=True)
  args = parser.parse_args()
  recheck_assertion(args.sample, args.result)


if __name__ == "__main__":
  main()
