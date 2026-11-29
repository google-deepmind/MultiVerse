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

"""Env worker: seed a sample's environment, replay the gold trajectory,
snapshot initial/final DB states.

Runs OUT OF PROCESS (run_db_init exec's sample code and floods sys.modules
with API packages): spawned as
  python env_worker.py <sample.json> <api_root> <out.json> \
    [gold_trajectory_index]
and writes {modules, initial, final, replay_log, error?} to <out.json>.
Exit code 0 even on partial replay failure — wholesale failures exit 1 with
the error recorded in the output file.
"""

import json
import logging
import os
from pathlib import Path
import sys
import traceback

# Script-mode bootstrap: make `backend.*` importable when spawned by path.
_VIS_ROOT = Path(__file__).resolve().parent.parent
if str(_VIS_ROOT) not in sys.path:
  sys.path.insert(0, str(_VIS_ROOT))

from backend import diffs  # noqa: E402
from backend.multiverse import harness  # noqa: E402
from backend.multiverse.tool_serving import json_schema_to_pydantic  # noqa: E402
from backend.multiverse.tool_serving import params_to_kwargs
from backend.multiverse.tool_serving import tool_error_text

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("env_worker")


def build_registry(all_tools: dict) -> dict:
  """Register each tool under its service.tool and service_tool names."""
  registry = {}
  for toolset, tools in all_tools.items():
    for tool_name, tool_info in tools.items():
      full_name = f"{toolset}_{tool_name}"
      input_model = json_schema_to_pydantic(
          f"{full_name}_Input", tool_info["spec"].get("parameters", {})
      )
      entry = (tool_info["func"], input_model)
      registry[f"{toolset}.{tool_name}"] = entry
      registry[full_name] = entry
  return registry


def json_safe(value):
  try:
    return json.loads(json.dumps(value, default=str))
  except (TypeError, ValueError):
    return repr(value)


def results_equal(live, recorded_raw) -> bool | None:
  """Loose live-vs-recorded comparison; None when there is no recording."""
  if recorded_raw is None:
    return None
  import ast

  recorded = recorded_raw
  if isinstance(recorded_raw, str):
    try:
      recorded = ast.literal_eval(recorded_raw)
    except (ValueError, SyntaxError):
      recorded = recorded_raw
  return json_safe(live) == json_safe(recorded)


def replay_gold_trajectory(gold_trajectory: dict, registry: dict) -> list[dict]:
  steps = gold_trajectory.get("steps", [])
  # Pair responses to calls by name, FIFO (same rule as
  # backend/gold_trajectory.py).
  pending: dict[str, list[dict]] = {}
  calls: list[dict] = []
  for i, step in enumerate(steps):
    if "function_call" in step:
      fc = step["function_call"] or {}
      entry = {
          "index": i,
          "name": fc.get("name") or "",
          "arguments": fc.get("arguments") or {},
          "recorded_result": None,
      }
      calls.append(entry)
      pending.setdefault(entry["name"], []).append(entry)
    elif "function_call_response" in step:
      fr = step["function_call_response"] or {}
      queue = pending.get(fr.get("name") or "", [])
      if queue:
        queue.pop(0)["recorded_result"] = (fr.get("arguments") or {}).get(
            "result"
        )

  log = []
  for entry in calls:
    name, args = entry["name"], entry["arguments"]
    record = {"index": entry["index"], "name": name, "arguments": args}
    reg = registry.get(name)
    if reg is None:
      record.update(status="unknown_tool", error=f"No tool named {name!r}")
      log.append(record)
      continue
    func, input_model = reg
    try:
      if input_model is dict or not hasattr(input_model, "model_validate"):
        kwargs = dict(args)
      else:
        kwargs = params_to_kwargs(input_model(**args))
      result = func(**kwargs)
      record["live_result"] = json_safe(result)
      match = results_equal(result, entry["recorded_result"])
      record["status"] = (
          "match" if match else "no_recorded" if match is None else "diverged"
      )
    except Exception as e:  # noqa: BLE001 - replay must continue past bad steps
      record.update(status="error", error=tool_error_text(e))
    if entry["recorded_result"] is not None:
      record["recorded_result"] = entry["recorded_result"]
    log.append(record)
    logger.info("replayed %s -> %s", name, record["status"])
  return log


def main() -> int:
  sample_path, api_root, out_path = sys.argv[1:4]
  gold_trajectory_index = int(sys.argv[4]) if len(sys.argv) > 4 else 0
  out: dict = {"modules": [], "initial": {}, "final": {}, "replay_log": []}
  try:
    snapshots_only = os.environ.get("VIZ_SNAPSHOTS_ONLY") == "1"
    if snapshots_only:
      modules, all_tools = harness.init_sample(
          sample_path, api_root, discover_tools=False
      )
    else:
      modules, all_tools = harness.init_sample(sample_path, api_root)
    out["modules"] = modules
    out["initial"] = harness.snapshot_all(modules)

    sample = harness.load_sample(sample_path)
    if snapshots_only:
      reference = diffs.parse_reference_diff(sample)
      if reference is None:
        raise ValueError("Snapshot preparation requires a valid gold_db_diff")
      out["final"] = diffs.apply_reference_diff(out["initial"], reference)
      out["final_source"] = "reference_diff"
      out["replay_skipped_reason"] = "reference snapshots only"
    else:
      gts = sample.get("gold_trajectories") or []
      if gts:
        registry = build_registry(all_tools)
        gold_trajectory_index = max(0, min(gold_trajectory_index, len(gts) - 1))
        out["replay_log"] = replay_gold_trajectory(
            gts[gold_trajectory_index], registry
        )
      out["final"] = harness.snapshot_all(modules)
    code = 0
  except Exception as e:  # noqa: BLE001
    out["error"] = f"{type(e).__name__}: {e}"
    out["traceback"] = traceback.format_exc()
    code = 1
  Path(out_path).write_text(json.dumps(out, default=str))
  return code


if __name__ == "__main__":
  sys.exit(main())
