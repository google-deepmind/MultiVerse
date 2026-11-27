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

"""Prepare a pinned viewer corpus locally, with bounded simulator workers.

This runs the trusted release tasks' setup and reference trajectories through
the visualizer's existing worker. It does not call a viewer server or write task
files. Preparation success and reference-replay outcomes are reported separately;
neither is a benchmark score. Each worker retains the existing 600-second limit.
"""

import argparse
from collections import Counter
from datetime import datetime
from datetime import timezone
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
import time

REPO_ROOT = Path(__file__).resolve().parents[2]


def sha256_file(path):
  digest = hashlib.sha256()
  with path.open("rb") as stream:
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
      digest.update(chunk)
  return digest.hexdigest()


def write_report(path, report):
  report["counts"] = dict(Counter(task["status"] for task in report["tasks"]))
  report["updated_at"] = datetime.now(timezone.utc).isoformat()
  temporary = path.with_name(path.name + ".tmp")
  temporary.write_text(json.dumps(report, indent=2) + "\n")
  temporary.chmod(0o600)
  temporary.replace(path)


def preparation_mode_changed(cached, snapshots_only):
  """Do not reuse a replay cache as an annotated snapshot, or vice versa."""
  if cached is None:
    return False
  if snapshots_only:
    return not (
        cached.get("final_source") == "reference_diff"
        and cached.get("replay_skipped_reason") == "reference snapshots only"
    )
  return bool(cached.get("replay_skipped_reason"))


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--data_dir", required=True, type=Path)
  parser.add_argument("--environment", default="v1.1.0")
  parser.add_argument("--workers", type=int, default=4)
  parser.add_argument("--limit", type=int)
  parser.add_argument("--setting", choices=("ST", "IF", "MT", "MTIF"))
  parser.add_argument(
      "--retry_failed",
      action="store_true",
      help="Recompute failed caches while retaining successful ones",
  )
  parser.add_argument(
      "--force",
      action="store_true",
      help="Recompute all selected tasks after a runtime repair",
  )
  parser.add_argument(
      "--snapshots_only",
      action="store_true",
      help="Prepare initial and annotated final states without replay",
  )
  parser.add_argument(
      "--report",
      type=Path,
      help="Defaults to a timestamped JSON in the data directory",
  )
  args = parser.parse_args(argv)
  if args.workers < 1 or (args.limit is not None and args.limit < 1):
    parser.error("workers and limit must be positive")

  data_dir = args.data_dir.resolve()
  manifest = json.loads((data_dir / "dataset-manifest.json").read_text())
  if manifest["revision"] != args.environment:
    parser.error("environment must match the imported dataset revision")
  records = [
      task
      for task in manifest["tasks"]
      if args.setting is None or task["setting"] == args.setting
  ]
  if args.limit is not None:
    records = records[: args.limit]
  if not records:
    parser.error("no tasks match this selection")
  if len({task["task_id"] for task in records}) != len(records):
    parser.error("manifest contains duplicate task IDs")
  for record in records:
    task_id = record["task_id"]
    if Path(task_id).name != task_id or task_id in {".", ".."}:
      parser.error("manifest contains an invalid task ID")
    path = data_dir / "samples" / f"{task_id}.json"
    if sha256_file(path) != record["task_sha256"]:
      parser.error(f"sample bytes do not match the pinned manifest: {task_id}")

  # Configure before importing backend.settings; its paths are import-time state.
  sys.path[:0] = [str(REPO_ROOT), str(REPO_ROOT / "cli")]
  os.environ["VIZ_DATA_DIR"] = str(data_dir)
  os.environ.setdefault("VIZ_WORKER_PYTHON", sys.executable)
  os.environ["VIZ_SNAPSHOTS_ONLY"] = "1" if args.snapshots_only else "0"
  os.environ["VIZ_ENVIRONMENTS"] = json.dumps({
      args.environment: {
          "api_version": args.environment,
          "gui_bundle": str(REPO_ROOT / "visualizer" / "bundles" / "default"),
      }
  })
  from visualizer.backend import env_manager
  from visualizer.backend import settings

  _, environment = settings.get_environment(args.environment)
  apis_dir = environment["apis_dir"]
  stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
  report_path = (
      args.report or data_dir / f"preparation-{stamp}.json"
  ).resolve()
  report_path.parent.mkdir(parents=True, exist_ok=True)
  report = {
      "repository": manifest["repository"],
      "revision": manifest["revision"],
      "resolved_revision": manifest["resolved_revision"],
      "split": manifest["split"],
      "environment": args.environment,
      "apis_dir": apis_dir,
      "workers": args.workers,
      "worker_python": settings.VIZ_WORKER_PYTHON,
      "snapshots_only": args.snapshots_only,
      "worker_timeout_seconds": 600,
      "started_at": datetime.now(timezone.utc).isoformat(),
      "tasks": [
          {
              "task_id": task["task_id"],
              "setting": task["setting"],
              "status": "pending",
              "replay_summary": None,
          }
          for task in records
      ],
  }
  write_report(report_path, report)
  print(
      f"Preparing {len(records)} tasks with at most {args.workers} workers",
      flush=True,
  )
  print(f"Report: {report_path}", flush=True)

  stopping = False

  def request_stop(_signum, _frame):
    nonlocal stopping
    stopping = True

  old_handlers = {
      sig: signal.signal(sig, request_stop)
      for sig in (signal.SIGINT, signal.SIGTERM)
  }
  active = {}
  next_index = 0
  stop_announced = False
  started = time.monotonic()

  def finish(index, state, start_time):
    entry = report["tasks"][index]
    entry.update(
        status=state["status"],
        elapsed_seconds=round(time.monotonic() - start_time, 3),
    )
    if state.get("error"):
      entry["error"] = state["error"]
    result = env_manager.result_for(entry["task_id"], apis_dir)
    if result is not None:
      replay_counts = Counter(
          item.get("status", "unknown") for item in result.get("replay_log", [])
      )
      entry["replay_summary"] = {
          "total": sum(replay_counts.values()),
          "by_status": dict(replay_counts),
      }
      entry["modules"] = result.get("modules", [])
      if result.get("replay_skipped_reason"):
        entry["replay_skipped_reason"] = result["replay_skipped_reason"]
      # This local diagnostic report is not a public API response.
      if result.get("error"):
        entry["worker_error"] = result["error"]
    entry["sample_unchanged"] = (
        sha256_file(data_dir / "samples" / f"{entry['task_id']}.json")
        == records[index]["task_sha256"]
    )
    if not entry["sample_unchanged"]:
      entry.update(status="error", error="Sample changed during preparation")
    print(
        f"{entry['setting']} {entry['task_id']}: {entry['status']}"
        f" ({entry['elapsed_seconds']}s); replay={entry['replay_summary']}",
        flush=True,
    )
    write_report(report_path, report)

  try:
    while next_index < len(records) or active:
      if stopping and not stop_announced:
        print(
            "Stopping new work; waiting for active workers (up to their"
            " 600-second limit).",
            flush=True,
        )
        stop_announced = True
      while (
          not stopping
          and next_index < len(records)
          and len(active) < args.workers
      ):
        index = next_index
        next_index += 1
        start_time = time.monotonic()
        entry = report["tasks"][index]
        try:
          cached = env_manager.result_for(entry["task_id"], apis_dir)
          force = (
              args.force
              or preparation_mode_changed(cached, args.snapshots_only)
              or (
                  args.retry_failed
                  and env_manager.status_of(entry["task_id"], apis_dir)[
                      "status"
                  ]
                  == "error"
              )
          )
          state = env_manager.start(entry["task_id"], apis_dir, force=force)
          if state["status"] in {"done", "error"}:
            finish(index, state, start_time)
          else:
            entry["status"] = "running"
            active[index] = start_time
        except Exception as exc:
          entry.update(
              status="error",
              error=f"{type(exc).__name__}: {exc}",
              elapsed_seconds=0,
          )
          print(f"{entry['task_id']}: {entry['error']}", flush=True)
          write_report(report_path, report)
      for index, start_time in list(active.items()):
        try:
          state = env_manager.status_of(records[index]["task_id"], apis_dir)
          if state["status"] in {"done", "error"}:
            finish(index, state, start_time)
            del active[index]
        except Exception as exc:
          # Do not free this slot while its worker might still be running.
          report["tasks"][index]["poll_error"] = f"{type(exc).__name__}: {exc}"
          if time.monotonic() - start_time > 610:
            report["tasks"][index].update(
                status="error",
                error="Cannot read worker status after its timeout",
            )
            del active[index]
            stopping = True
            write_report(report_path, report)
      if stopping and not active:
        break
      if active:
        time.sleep(0.25)
    for entry in report["tasks"][next_index:]:
      entry["status"] = "cancelled"
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    report["interrupted"] = stopping
    write_report(report_path, report)
    print(
        json.dumps({"counts": report["counts"], "report": str(report_path)}),
        flush=True,
    )
    return (
        130
        if stopping
        else int(any(task["status"] != "done" for task in report["tasks"]))
    )
  finally:
    for sig, handler in old_handlers.items():
      signal.signal(sig, handler)


if __name__ == "__main__":
  raise SystemExit(main())
