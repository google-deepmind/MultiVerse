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

"""Tests for multiverse.results.run_layout."""

import os

from multiverse_cli import runtime as cli_runtime
import pytest

from multiverse.leaderboard import submission_format
from multiverse.results import run_layout

RUN_TS = "20261128_100000_000000-aaaaaaaa"


def make_run(folder, record="run_metadata.json"):
  """Write the least a started run leaves in its folder."""
  folder.mkdir(parents=True, exist_ok=True)
  (folder / record).write_text("{}")
  return folder


def test_the_settings_are_those_of_the_released_dataset():
  assert run_layout.TASK_SETTINGS == ("ST", "IF", "MT", "MTIF")
  assert run_layout.TASK_SETTINGS is cli_runtime.TASK_SETTINGS
  assert run_layout.TASK_SETTINGS == submission_format.SETTINGS


@pytest.mark.parametrize(
    "record",
    (
        "run_metadata.json",
        f"run_metadata.{RUN_TS}.json",
        f"outcome_report.{RUN_TS}.json",
    ),
)
def test_a_folder_with_a_run_record_is_a_run_folder(tmp_path, record):
  assert run_layout.is_run_folder(str(make_run(tmp_path / "run", record)))


def test_folders_without_a_run_record_are_no_run_folders(tmp_path):
  missing = tmp_path / "missing"
  empty = tmp_path / "empty"
  empty.mkdir()
  # The lock of the run metadata is written before the first record.
  locked = tmp_path / "locked"
  locked.mkdir()
  (locked / "run_metadata.lock").write_text("")
  # Result files alone do not mark a run: every JSON file in a folder has the
  # form of a result file name.
  results_only = tmp_path / "results-only"
  (results_only / "model").mkdir(parents=True)
  (results_only / "model" / f"00001_case.{RUN_TS}.json").write_text("{}")
  (results_only / "result_summary.csv").write_text("")
  a_file = tmp_path / "file"
  a_file.write_text("")

  for folder in (missing, empty, locked, results_only, a_file):
    assert not run_layout.is_run_folder(str(folder)), folder
    assert run_layout.group_settings(str(folder)) == ()


def test_a_group_holds_the_run_folders_of_its_settings(tmp_path):
  group = tmp_path / "my-model"
  make_run(group / "MT")
  make_run(group / "ST", f"outcome_report.{RUN_TS}.json")
  # A setting whose folder holds no run record has not started.
  (group / "IF").mkdir()

  assert run_layout.group_settings(str(group)) == ("ST", "MT")
  assert not run_layout.is_run_folder(str(group))
  # A setting is a run, and a run is no group.
  assert run_layout.is_run_folder(str(group / "ST"))
  assert run_layout.group_settings(str(group / "ST")) == ()


def test_a_folder_is_decided_by_what_it_holds_not_by_its_name(tmp_path):
  # A run folder whose name ends like the name of a setting, with a model
  # folder that has the name of a setting.
  flat = make_run(tmp_path / "my-model-ST")
  (flat / "ST").mkdir()
  (flat / "ST" / f"00001_case.{RUN_TS}.json").write_text("{}")
  # A folder that is a run and also holds the run of a setting is a run.
  both = make_run(tmp_path / "both")
  make_run(both / "ST")
  # Runs under other names than the settings do not make a group.
  others = tmp_path / "others"
  make_run(others / "debug")
  make_run(others / "st")

  assert run_layout.is_run_folder(str(flat))
  assert run_layout.group_settings(str(flat)) == ()
  assert run_layout.group_settings(str(both)) == ()
  assert run_layout.group_settings(str(others)) == ()
  assert not run_layout.is_run_folder(str(others))


@pytest.mark.parametrize(
    "name", ("my-model", "my-model/ST", "my-model-ST", "a.b_c-1/IF", "a/b")
)
def test_one_or_two_plain_components_have_the_form_of_a_run_name(name):
  assert run_layout.is_run_name(name)


@pytest.mark.parametrize(
    "name",
    (
        "a/b/c",
        "/abs/path",
        "./my-model",
        "../my-model",
        "my-model/",
        "my-model/..",
        "a//b",
        "output/results/my-model",
        "",
    ),
)
def test_anything_else_has_the_form_of_a_path(name):
  assert not run_layout.is_run_name(name)


def test_run_name_of_a_folder_under_the_results_directory(tmp_path):
  results = tmp_path / "results"

  def name_of(path):
    return run_layout.run_name(str(path), str(results))

  assert name_of(results / "my-model" / "ST") == "my-model/ST"
  assert name_of(results / "my-model-ST") == "my-model-ST"
  assert name_of(results / "my-model" / "debug") == "my-model/debug"
  # A folder named like a setting directly in the results directory is a run
  # of one component.
  assert name_of(results / "ST") == "ST"
  assert name_of(str(results / "my-model" / "ST") + os.sep) == "my-model/ST"
  # The results directory is given as a path object by the configuration.
  assert run_layout.run_name(str(results / "a" / "MT"), results) == "a/MT"


def test_run_name_of_a_folder_elsewhere(tmp_path):
  results = tmp_path / "results"

  def name_of(path):
    return run_layout.run_name(str(path), str(results))

  # A task setting is named with its group, so that the settings of two
  # groups are told apart.
  assert name_of(tmp_path / "copies" / "my-model" / "ST") == "my-model/ST"
  assert name_of(tmp_path / "copies" / "other" / "MTIF") == "other/MTIF"
  assert name_of(tmp_path / "copies" / "my-model-ST") == "my-model-ST"
  assert name_of(tmp_path / "copies" / "my-model" / "debug") == "debug"
  # Deeper than a run can be under the results directory.
  assert name_of(results / "a" / "b" / "c") == "c"
  assert name_of(results / "a" / "b" / "ST") == "b/ST"
  assert name_of(results) == "results"


def test_run_name_of_a_relative_folder(tmp_path, monkeypatch):
  monkeypatch.chdir(tmp_path)

  assert run_layout.run_name("results/my-model/ST", "results") == "my-model/ST"
  assert run_layout.run_name("elsewhere/trial-ST", "results") == "trial-ST"


def test_a_new_run_and_a_new_setting_are_free_to_start(tmp_path):
  results = tmp_path / "results"
  # Nothing exists yet, not even the results directory.
  run_layout.check_run_folder_is_free(str(results), "my-model")
  run_layout.check_run_folder_is_free(str(results), "my-model/ST")
  make_run(results / "my-model" / "ST")
  make_run(results / "flat-run")
  (results / "empty").mkdir()

  # The next setting of the group, the same setting again, and the same run
  # again.
  run_layout.check_run_folder_is_free(str(results), "my-model/IF")
  run_layout.check_run_folder_is_free(str(results), "my-model/ST")
  run_layout.check_run_folder_is_free(str(results), "flat-run")
  run_layout.check_run_folder_is_free(str(results), "empty")
  run_layout.check_run_folder_is_free(str(results), "empty/ST")
  # The check wrote nothing.
  assert sorted(os.listdir(results)) == ["empty", "flat-run", "my-model"]
  assert os.listdir(results / "empty") == []


def test_no_run_is_saved_inside_the_folder_of_a_run(tmp_path):
  results = tmp_path / "results"
  make_run(results / "my-model")

  with pytest.raises(run_layout.RunFolderConflictError) as raised:
    run_layout.check_run_folder_is_free(str(results), "my-model/ST")

  assert str(raised.value) == (
      f"Cannot save the run 'my-model/ST': {results / 'my-model'} is the"
      " folder of the run 'my-model' (it holds run metadata), so no run can"
      " be saved inside it. A folder under the results directory is one run"
      " or a group of runs. Use a different --eval_name."
  )
  assert sorted(os.listdir(results / "my-model")) == ["run_metadata.json"]


def test_no_run_is_saved_as_the_folder_of_a_group(tmp_path):
  results = tmp_path / "results"
  make_run(results / "my-model" / "ST")
  make_run(results / "my-model" / "IF")
  (results / "my-model" / "MT").mkdir()

  with pytest.raises(run_layout.RunFolderConflictError) as raised:
    run_layout.check_run_folder_is_free(str(results), "my-model")

  assert str(raised.value) == (
      f"Cannot save the run 'my-model': {results / 'my-model'} is a group of"
      " runs (it holds my-model/IF, my-model/ST), so it cannot be a run"
      " itself. A folder under the results directory is one run or a group of"
      " runs. Use a different --eval_name."
  )
  assert sorted(os.listdir(results / "my-model")) == ["IF", "MT", "ST"]


def test_a_folder_that_holds_any_run_is_no_place_for_a_run(tmp_path):
  """A run of two components need not be a task setting."""
  results = tmp_path / "results"
  make_run(results / "lab" / "debug")

  with pytest.raises(run_layout.RunFolderConflictError, match="lab/debug"):
    run_layout.check_run_folder_is_free(str(results), "lab")
  run_layout.check_run_folder_is_free(str(results), "lab/other")
