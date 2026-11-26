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

"""Per-run metadata snapshots, latest-run index, and source provenance."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import subprocess

from multiverse.results.paths import run_timestamp_sort_key
from multiverse.results.persistence import atomic_write_json

logger = logging.getLogger(__name__)

_INDEX_LOCK_BASENAME = "run_metadata.lock"

_RUN_SNAPSHOT_PREFIX = "run_metadata."
_RUN_SNAPSHOT_SUFFIX = ".json"


def run_snapshot_path(results_dir: str, eval_name: str, run_ts: str) -> str:
  return os.path.join(results_dir, eval_name, f"run_metadata.{run_ts}.json")


def run_index_path(results_dir: str, eval_name: str) -> str:
  return os.path.join(results_dir, eval_name, "run_metadata.json")


@contextlib.contextmanager
def _locked_run_index(results_dir: str, eval_name: str):
  """Serialize snapshot-write + index-rebuild across processes sharing one
  eval. `rebuild_run_index()`'s read-modify-write of run_metadata.json is
  not otherwise atomic across processes: one process can rebuild the index
  with a concurrent snapshot included, then a second process, still holding
  a snapshot list read from before that snapshot existed, overwrites the
  index and silently drops it.
  """
  meta_dir = os.path.join(results_dir, eval_name)
  os.makedirs(meta_dir, exist_ok=True)
  lock_path = os.path.join(meta_dir, _INDEX_LOCK_BASENAME)
  lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
  try:
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    try:
      yield
    finally:
      fcntl.flock(lock_fd, fcntl.LOCK_UN)
  finally:
    os.close(lock_fd)


def load_run_snapshots(results_dir: str, eval_name: str) -> list[dict]:
  """Return readable per-run snapshots sorted oldest to newest."""
  meta_dir = os.path.join(results_dir, eval_name)
  snapshots = []
  try:
    names = os.listdir(meta_dir)
  except OSError:
    return snapshots
  for name in names:
    if not name.startswith(_RUN_SNAPSHOT_PREFIX) or not name.endswith(
        _RUN_SNAPSHOT_SUFFIX
    ):
      continue
    run_ts = name[len(_RUN_SNAPSHOT_PREFIX) : -len(_RUN_SNAPSHOT_SUFFIX)]
    # Reuse the result filename parser's accepted timestamp shapes rather than
    # letting snapshot and result compatibility drift apart. A noncanonical
    # value receives a lexical fallback key, so reject it here explicitly.
    if run_timestamp_sort_key(run_ts)[1] < 0:
      continue
    try:
      with open(os.path.join(meta_dir, name), encoding="utf-8") as file:
        snapshot = json.load(file)
    except (json.JSONDecodeError, OSError):
      continue
    # The filename is the snapshot identity. Do not allow stale/corrupt JSON
    # content to reorder a correctly named snapshot.
    snapshot["run_ts"] = run_ts
    snapshots.append(snapshot)
  snapshots.sort(key=lambda item: run_timestamp_sort_key(item.get("run_ts")))
  return snapshots


def rebuild_run_index(results_dir: str, eval_name: str) -> None:
  """Atomically rebuild the latest-mirror index from the run snapshots.

  A run that the existing index lists but that has no readable snapshot stays
  in the index.
  """
  index_path = run_index_path(results_dir, eval_name)
  snapshots = load_run_snapshots(results_dir, eval_name)

  seen_ts = {snapshot.get("run_ts") for snapshot in snapshots}
  index_only_runs = []
  if os.path.exists(index_path):
    try:
      with open(index_path, encoding="utf-8") as file:
        for run in json.load(file).get("runs", []):
          if run.get("run_ts") not in seen_ts:
            index_only_runs.append(run)
    except (json.JSONDecodeError, OSError):
      pass
  runs = sorted(
      index_only_runs + snapshots,
      key=lambda item: run_timestamp_sort_key(
          item.get("run_ts") or item.get("timestamp", "")
      ),
  )
  if not runs:
    return
  index = dict(runs[-1])
  index["eval_name"] = eval_name
  index["runs"] = runs
  try:
    atomic_write_json(index_path, index, indent=2)
    logger.info("Wrote run metadata index to %s", index_path)
  except OSError as error:
    logger.warning(
        "Failed to write run metadata index to %s: %s", index_path, error
    )


def update_run_snapshot(
    results_dir: str,
    eval_name: str,
    run_ts: str,
    updates: dict,
) -> None:
  """Merge one run's metadata atomically, then rebuild the latest index.

  Holds one eval-local lock across the snapshot read-modify-write and the
  index rebuild so a concurrent updater for a different run_ts under the
  same eval_name can't rebuild the index from a stale snapshot listing and
  silently drop this run (or a sibling's) from run_metadata.json.
  """
  meta_dir = os.path.join(results_dir, eval_name)
  os.makedirs(meta_dir, exist_ok=True)
  with _locked_run_index(results_dir, eval_name):
    snapshot_path = run_snapshot_path(results_dir, eval_name, run_ts)
    snapshot = {}
    if os.path.exists(snapshot_path):
      try:
        with open(snapshot_path, encoding="utf-8") as file:
          snapshot = json.load(file)
      except (json.JSONDecodeError, OSError) as error:
        logger.warning(
            "Run snapshot %s unreadable (%s); skipping update to avoid"
            " clobbering it.",
            snapshot_path,
            error,
        )
        return
    snapshot.update(updates)
    snapshot.setdefault("eval_name", eval_name)
    snapshot["run_ts"] = run_ts
    try:
      atomic_write_json(snapshot_path, snapshot, indent=2)
    except OSError as error:
      logger.warning(
          "Failed to write run snapshot to %s: %s", snapshot_path, error
      )
      return
    rebuild_run_index(results_dir, eval_name)


def git_head_info(repo_dir: str | os.PathLike[str]) -> dict:
  """Return best-effort commit and dirty-tree provenance for one repository."""

  def _git(*git_args):
    try:
      completed = subprocess.run(
          ["git", "-C", os.fspath(repo_dir), *git_args],
          capture_output=True,
          text=True,
          timeout=10,
      )
      return completed.stdout if completed.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
      return None

  head = _git("rev-parse", "HEAD")
  if head is None:
    return {"git_commit": None, "git_dirty": None, "git_dirty_stat": None}
  status = _git("status", "--porcelain")
  dirty = None if status is None else bool(status.strip())
  dirty_stat = None
  if dirty:
    stat = _git("diff", "--stat", "HEAD")
    untracked = [
        line[3:]
        for line in (status or "").splitlines()
        if line.startswith("?? ")
    ]
    parts = []
    if stat and stat.strip():
      parts.append(stat.strip())
    if untracked:
      parts.append("untracked: " + ", ".join(untracked[:20]))
    dirty_stat = "\n".join(parts)[:4000] or None
  return {
      "git_commit": head.strip(),
      "git_dirty": dirty,
      "git_dirty_stat": dirty_stat,
  }
