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

"""Run folders and groups of runs under the results directory."""

from __future__ import annotations

import os

from multiverse_cli.runtime import TASK_SETTINGS

from multiverse.results.paths import split_result_filename

# A run is saved in the folder that its name gives under the results
# directory. The name has one component (`debug-run`) or two
# (`qwen3.5-0.8b/ST`): a task setting of the released dataset is saved as
# `<eval_name>/<SETTING>`, so the folder `<eval_name>` is the group of the
# runs of one evaluation. A folder is a run or a group of runs, never both.

# The records a run writes beside its model folders: `run_metadata.json`,
# `run_metadata.<run_ts>.json` and `outcome_report.<run_ts>.json`.
_RUN_RECORD_PREFIXES = ("run_metadata.", "outcome_report.")


class RunFolderConflictError(ValueError):
  """A run would be saved where a folder is already a run or a group."""


def _has_run_records(folder: str) -> bool:
  try:
    names = os.listdir(folder)
  except OSError:
    return False
  return any(
      name.startswith(_RUN_RECORD_PREFIXES) and name.endswith(".json")
      for name in names
  )


def _has_result_files(folder: str) -> bool:
  """Whether a folder holds result files as a run stamps them."""
  try:
    names = os.listdir(folder)
  except OSError:
    return False
  # Only `<sample>.<run_ts>.json`: any other JSON file has the form of a
  # result file without a timestamp, so it marks nothing.
  return any((split_result_filename(name) or (None, None))[1] for name in names)


def is_run_folder(folder: str) -> bool:
  """Whether a folder is the folder of one run.

  A run folder holds the records a run writes beside its model folders: its
  run metadata (`run_metadata.json`, `run_metadata.<run_ts>.json`) or an
  outcome report (`outcome_report.<run_ts>.json`). A run writes its metadata
  before anything else, and an outcome report before it starts a task, so a
  run that was started has them. Results kept without these records are a run
  folder as well: a folder with a model folder that holds result files
  (`<model>/<sample>.<run_ts>.json`).
  """
  if _has_run_records(folder):
    return True
  try:
    entries = list(os.scandir(folder))
  except OSError:
    return False
  # A folder with run records is a run of its own, not a model folder: its
  # reports have the form of result files.
  return any(
      entry.is_dir()
      and not _has_run_records(entry.path)
      and _has_result_files(entry.path)
      for entry in entries
  )


def group_settings(folder: str) -> tuple[str, ...]:
  """The task settings that a group of runs holds, in the order of the settings.

  A group is a folder that is not itself a run and holds the run folder of at
  least one task setting. Any other folder has no settings.
  """
  if is_run_folder(folder):
    return ()
  return tuple(
      setting
      for setting in TASK_SETTINGS
      if is_run_folder(os.path.join(folder, setting))
  )


def is_run_name(name: str) -> bool:
  """Whether an argument has the form of a run name and not of a path.

  A run name is one plain component or two (`debug-run`, `qwen3.5-0.8b/ST`).
  """
  components = name.split("/")
  return len(components) <= 2 and all(
      component not in ("", ".", "..") for component in components
  )


def run_name(run_dir: str, results_dir: str | os.PathLike[str]) -> str:
  """The name of the run in a folder.

  For a folder under the results directory this is its path there, such as
  `qwen3.5-0.8b/ST`. For a folder elsewhere it is the last component, preceded by
  the component of its group when the last one is a task setting.
  """
  run_dir = os.path.abspath(run_dir)
  # As the paths are written, and then with their links resolved: the results
  # directory or the checkout may be reached through a link.
  for resolve in (os.path.abspath, os.path.realpath):
    relative = os.path.relpath(resolve(run_dir), resolve(results_dir))
    components = relative.split(os.sep)
    if (
        relative != os.curdir
        and os.pardir not in components
        and len(components) <= 2
    ):
      return "/".join(components)
  group_dir, name = os.path.split(run_dir)
  group = os.path.basename(group_dir)
  if name in TASK_SETTINGS and group:
    return f"{group}/{name}"
  return name


def check_run_folder_is_free(
    results_dir: str | os.PathLike[str], eval_name: str
) -> None:
  """Raise when a run named `eval_name` cannot be saved in its folder.

  The folder of a run holds no other runs, and a folder that holds runs is
  not a run. Nothing is written here; the check reads the results directory
  only.
  """
  group, _, member = eval_name.partition("/")
  group_dir = os.path.join(results_dir, group)
  if member:
    if is_run_folder(group_dir):
      raise RunFolderConflictError(
          f"Cannot save the run {eval_name!r}: {group_dir} is the folder of"
          f" the run {group!r} (it holds run metadata or result files), so no"
          " run can be saved inside it. A folder under the results directory"
          " is one run or a group of runs. Use a different --eval_name."
      )
    return
  if is_run_folder(group_dir):
    # The run itself, started earlier: the same name continues it.
    return
  try:
    held = sorted(
        entry.name
        for entry in os.scandir(group_dir)
        if entry.is_dir() and is_run_folder(entry.path)
    )
  except OSError:
    return
  if held:
    raise RunFolderConflictError(
        f"Cannot save the run {eval_name!r}: {group_dir} is a group of runs"
        f" (it holds {', '.join(f'{group}/{name}' for name in held)}), so it"
        " cannot be a run itself. A folder under the results directory is one"
        " run or a group of runs. Use a different --eval_name."
    )
