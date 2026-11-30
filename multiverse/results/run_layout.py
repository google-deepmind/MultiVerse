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

import json
import os

from multiverse_cli.runtime import TASK_SETTINGS

from multiverse.results.paths import latest_results_in_dir
from multiverse.results.paths import split_result_filename

# A run is saved in the folder that its name gives under the results
# directory. The name has one component (`debug-run`) or two
# (`inkling-2-mini/ST`): a task setting of the released dataset is saved as
# `<eval_name>/<SETTING>`, so the folder `<eval_name>` is the group of the
# runs of one evaluation. A folder is a run or a group of runs, never both.
#
# The folder of a run holds its result files (`<sample_id>.<run_ts>.json`)
# and, beside them, the records of the run. An evaluation is tied to one
# model: all its result files are of the same model.

# The records a run writes beside its result files: `run_metadata.json`,
# `run_metadata.<run_ts>.json` and `outcome_report.<run_ts>.json`.
_RUN_RECORD_PREFIXES = ("run_metadata.", "outcome_report.")


class RunFolderConflictError(ValueError):
  """A run cannot be saved under its name.

  Its folder is already a run or a group of runs of another kind, or its
  evaluation holds results of another model.
  """


def is_run_folder(folder: str) -> bool:
  """Whether a folder is the folder of one run.

  A run folder holds result files (`<sample_id>.<run_ts>.json`) or the
  records a run writes beside them: its run metadata (`run_metadata.json`,
  `run_metadata.<run_ts>.json`) or an outcome report
  (`outcome_report.<run_ts>.json`). A run writes its metadata before anything
  else, and an outcome report before it starts a task, so a run that was
  started has them.
  """
  try:
    names = os.listdir(folder)
  except OSError:
    return False
  return any(
      (name.startswith(_RUN_RECORD_PREFIXES) and name.endswith(".json"))
      or split_result_filename(name) is not None
      for name in names
  )


def run_model(folder: str) -> str | None:
  """The model whose results a run folder holds, or None when it holds none.

  A result file names its model in `model_name`: the resolved name of the
  action model, such as `gemini-3.5-flash`. The result files of a run are of
  one model, so the first one that can be read answers for the folder.
  """
  for path in sorted(latest_results_in_dir(folder).values()):
    try:
      with open(path, encoding="utf-8") as result_file:
        result = json.load(result_file)
    except (OSError, ValueError):
      continue
    model = result.get("model_name") if isinstance(result, dict) else None
    if isinstance(model, str) and model:
      return model
  return None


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

  A run name is one plain component or two (`debug-run`, `inkling-2-mini/ST`).
  """
  components = name.split("/")
  return len(components) <= 2 and all(
      component not in ("", ".", "..") for component in components
  )


def resolve_evaluation_dir(
    name: str,
    results_dir: str | os.PathLike[str],
    *,
    output_selected: bool = False,
    await_runs: bool = False,
) -> str:
  """Resolve a run name under the selected results directory or an explicit path.

  With --output, an existing relative evaluation is still accepted when there
  is no named evaluation. The automatic viewer waits for the name the runner
  will create. Absolute paths and ./ or ../ paths always select that path.
  """
  plain_name = name.rstrip(os.sep)
  if not is_run_name(plain_name):
    return os.path.abspath(name)
  named = os.path.join(results_dir, plain_name)
  if output_selected and (await_runs or os.path.isdir(named)):
    return named
  if os.path.isdir(name) and (
      not output_selected or is_run_folder(name) or group_settings(name)
  ):
    return os.path.abspath(name)
  return named


def run_name(run_dir: str, results_dir: str | os.PathLike[str]) -> str:
  """The name of the run in a folder.

  For a folder under the results directory this is its path there, such as
  `inkling-2-mini/ST`. For a folder elsewhere it is the last component, preceded by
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


def check_evaluation_model(
    results_dir: str | os.PathLike[str], eval_name: str, model: str
) -> None:
  """Raise when the evaluation of a run holds results of another model.

  `model` is the resolved name of the action model of the run named
  `eval_name`. The evaluation of `<eval_name>/<SETTING>` is every run in the
  folder `<eval_name>`; the evaluation of a name with one component is that
  run. Nothing is written here; the check reads the results directory only.
  """
  group, _, member = eval_name.partition("/")
  group_dir = os.path.join(results_dir, group)
  folders = [group_dir]
  if member:
    try:
      folders = sorted(
          entry.path for entry in os.scandir(group_dir) if entry.is_dir()
      )
    except OSError:
      return
  for folder in folders:
    held = run_model(folder)
    if held is not None and held != model:
      raise RunFolderConflictError(
          f"The evaluation {group!r} holds results of the model {held}, in"
          f" {folder}. An evaluation is tied to one model. Use a different"
          f" --eval_name to evaluate {model}."
      )
