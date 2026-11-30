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

import json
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


@pytest.mark.parametrize(
    "result_file", (f"00001_case.{RUN_TS}.json", "00001_case.json")
)
def test_a_folder_with_result_files_is_a_run_folder(tmp_path, result_file):
  """Results that are kept without the records of their run."""
  run = tmp_path / "copied-run"
  run.mkdir()
  (run / result_file).write_text("{}")
  (run / "result_summary.csv").write_text("")

  assert run_layout.is_run_folder(str(run))
  assert run_layout.group_settings(str(run)) == ()


def test_folders_without_a_mark_of_a_run_are_no_run_folders(tmp_path):
  missing = tmp_path / "missing"
  empty = tmp_path / "empty"
  empty.mkdir()
  # The lock of the run metadata is written before the first record.
  locked = tmp_path / "locked"
  locked.mkdir()
  (locked / "run_metadata.lock").write_text("")
  # Files that are neither result files nor the metadata or the outcome
  # report of a run, and a subfolder with a file named as a result.
  other_files = tmp_path / "other-files"
  (other_files / "notes").mkdir(parents=True)
  (other_files / "notes" / f"00001_case.{RUN_TS}.json").write_text("{}")
  (other_files / "analysis.json").write_text("{}")
  (other_files / "scoring_disagreements.json").write_text("{}")
  (other_files / f"skip_report.{RUN_TS}.md").write_text("")
  (other_files / f"00001_case.{RUN_TS}.txt").write_text("")
  (other_files / f"0001_case.{RUN_TS}.json").write_text("{}")
  (other_files / "result_summary.csv").write_text("")
  a_file = tmp_path / "file"
  a_file.write_text("")

  for folder in (missing, empty, locked, other_files, a_file):
    assert not run_layout.is_run_folder(str(folder)), folder
    assert run_layout.group_settings(str(folder)) == ()


def test_a_group_holds_the_run_folders_of_its_settings(tmp_path):
  group = tmp_path / "my-model"
  make_run(group / "MT")
  make_run(group / "ST", f"outcome_report.{RUN_TS}.json")
  # A setting whose folder holds no mark of a run has not started.
  (group / "IF").mkdir()

  assert run_layout.group_settings(str(group)) == ("ST", "MT")
  assert not run_layout.is_run_folder(str(group))
  # A setting is a run, and a run is no group.
  assert run_layout.is_run_folder(str(group / "ST"))
  assert run_layout.group_settings(str(group / "ST")) == ()


def test_the_files_of_a_setting_do_not_make_its_group_a_run(tmp_path):
  """The result files and the records of a setting are in its own folder, so
  the folder of the group holds no mark of a run."""
  group = tmp_path / "my-model"
  for setting in ("ST", "IF"):
    run = make_run(group / setting)
    (run / f"run_metadata.{RUN_TS}.json").write_text("{}")
    (run / f"outcome_report.{RUN_TS}.json").write_text("{}")
    (run / "scoring_disagreements.json").write_text("{}")
    (run / f"00001_case.{RUN_TS}.json").write_text("{}")
    (run / "hermes_skills" / ".curator_backups" / RUN_TS).mkdir(parents=True)
    (run / "hermes_skills" / ".usage.json").write_text("{}")

  assert not run_layout.is_run_folder(str(group))
  assert run_layout.group_settings(str(group)) == ("ST", "IF")
  run_layout.check_run_folder_is_free(str(tmp_path), "my-model/MT")
  run_layout.check_run_folder_is_free(str(tmp_path), "my-model/ST")


def test_a_group_of_settings_kept_without_their_records(tmp_path):
  group = tmp_path / "copied"
  (group / "MT").mkdir(parents=True)
  (group / "MT" / f"00001_case.{RUN_TS}.json").write_text("{}")
  (group / "ST").mkdir()

  assert not run_layout.is_run_folder(str(group))
  assert run_layout.group_settings(str(group)) == ("MT",)


def test_a_folder_is_decided_by_what_it_holds_not_by_its_name(tmp_path):
  # A run folder whose name ends like the name of a setting, with a subfolder
  # that has the name of a setting.
  flat = make_run(tmp_path / "my-model-ST")
  (flat / "ST").mkdir()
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


def test_explicit_and_unambiguous_relative_paths_with_output(
    tmp_path, monkeypatch
):
  monkeypatch.chdir(tmp_path)
  results = tmp_path / "output" / "results"
  external = make_run(tmp_path / "local" / "trial")
  resolve = run_layout.resolve_evaluation_dir
  assert resolve("local/trial", results, output_selected=True) == str(external)
  named = make_run(results / "local" / "trial")
  assert resolve("local/trial", results, output_selected=True) == str(named)
  assert resolve("./local/trial", results, output_selected=True) == str(
      external
  )
  assert resolve(str(external), results, output_selected=True) == str(external)
  assert resolve("local/trial", results) == str(external)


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


def test_run_name_of_a_folder_reached_through_a_link(tmp_path):
  """The configured results directory is a resolved path, and a run may be
  given through a link to the checkout or to the results directory."""
  results = tmp_path / "checkout" / "output" / "results"
  (results / "lab" / "debug").mkdir(parents=True)
  (results / "flat-run").mkdir()
  os.symlink(tmp_path / "checkout", tmp_path / "link")
  linked = tmp_path / "link" / "output" / "results"

  def name_of(path):
    return run_layout.run_name(str(path), str(results))

  assert name_of(linked / "lab" / "debug") == "lab/debug"
  assert name_of(linked / "flat-run") == "flat-run"
  # A run folder that is itself a link keeps the name it has under the
  # results directory.
  (tmp_path / "elsewhere" / "kept").mkdir(parents=True)
  os.symlink(tmp_path / "elsewhere" / "kept", results / "lab" / "linked")
  assert name_of(results / "lab" / "linked") == "lab/linked"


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
      " folder of the run 'my-model' (it holds run metadata or result files),"
      " so no run can be saved inside it. A folder under the results directory"
      " is one run or a group of runs. Use a different --eval_name."
  )
  assert sorted(os.listdir(results / "my-model")) == ["run_metadata.json"]


def test_no_run_is_saved_inside_results_kept_without_their_records(tmp_path):
  results = tmp_path / "results"
  (results / "copied-run").mkdir(parents=True)
  (results / "copied-run" / f"00001_case.{RUN_TS}.json").write_text("{}")

  with pytest.raises(run_layout.RunFolderConflictError, match="result files"):
    run_layout.check_run_folder_is_free(str(results), "copied-run/ST")
  # The run itself continues under its name.
  run_layout.check_run_folder_is_free(str(results), "copied-run")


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


def write_result(folder, sample, model, run_ts=RUN_TS):
  """Write a result file of `model` into the folder of a run."""
  folder.mkdir(parents=True, exist_ok=True)
  path = folder / f"{sample}.{run_ts}.json"
  path.write_text(json.dumps({"sample_id": sample, "model_name": model}))
  return path


def test_the_model_of_a_run_is_the_one_its_result_files_name(tmp_path):
  run = tmp_path / "run"
  write_result(run, "00002_b", "gemini-3.5-flash")
  # The first result file cannot be read, so the next one answers.
  (run / f"00001_a.{RUN_TS}.json").write_text("{")
  # A record of the run is no result file, whatever it holds.
  for record in ("run_metadata.json", f"outcome_report.{RUN_TS}.json"):
    (run / record).write_text(json.dumps({"model_name": "another-model"}))

  assert run_layout.run_model(str(run)) == "gemini-3.5-flash"


def test_a_folder_without_a_readable_result_file_has_no_model(tmp_path):
  missing = tmp_path / "missing"
  started = make_run(tmp_path / "started")
  unreadable = tmp_path / "unreadable"
  unreadable.mkdir()
  (unreadable / f"00001_a.{RUN_TS}.json").write_text("{")
  (unreadable / f"00002_b.{RUN_TS}.json").write_text("[]")
  (unreadable / f"00003_c.{RUN_TS}.json").write_text('{"model_name": ""}')

  for folder in (missing, started, unreadable):
    assert run_layout.run_model(str(folder)) is None, folder


def test_an_evaluation_continues_with_the_model_of_its_results(tmp_path):
  results = tmp_path / "results"
  # Nothing exists yet, not even the results directory.
  run_layout.check_evaluation_model(str(results), "flat-run", "model-a")
  run_layout.check_evaluation_model(str(results), "my-model/ST", "model-a")
  write_result(results / "flat-run", "00001_a", "model-a")
  write_result(results / "my-model" / "ST", "00001_a", "model-a")
  # A run that was started and has no result yet is of no model.
  make_run(results / "my-model" / "IF")

  run_layout.check_evaluation_model(str(results), "flat-run", "model-a")
  for setting in ("ST", "IF", "MT"):
    run_layout.check_evaluation_model(
        str(results), f"my-model/{setting}", "model-a"
    )
  # The check wrote nothing.
  assert sorted(os.listdir(results / "my-model")) == ["IF", "ST"]
  assert os.listdir(results / "my-model" / "IF") == ["run_metadata.json"]


def test_a_run_of_another_model_is_refused(tmp_path):
  results = tmp_path / "results"
  write_result(results / "flat-run", "00001_a", "gemini-3.5-flash")

  with pytest.raises(run_layout.RunFolderConflictError) as raised:
    run_layout.check_evaluation_model(
        str(results), "flat-run", "gemini-3.1-pro-preview"
    )

  assert str(raised.value) == (
      "The evaluation 'flat-run' holds results of the model gemini-3.5-flash,"
      f" in {results / 'flat-run'}. An evaluation is tied to one model. Use a"
      " different --eval_name to evaluate gemini-3.1-pro-preview."
  )
  assert os.listdir(results / "flat-run") == [f"00001_a.{RUN_TS}.json"]


def test_a_setting_of_another_model_than_the_other_settings_is_refused(
    tmp_path,
):
  results = tmp_path / "results"
  write_result(results / "my-model" / "ST", "00001_a", "model-a")

  # The folder of the setting itself is empty or does not exist.
  (results / "my-model" / "IF").mkdir()
  for setting in ("ST", "IF", "MT"):
    with pytest.raises(run_layout.RunFolderConflictError) as raised:
      run_layout.check_evaluation_model(
          str(results), f"my-model/{setting}", "model-b"
      )
    assert str(raised.value) == (
        "The evaluation 'my-model' holds results of the model model-a, in"
        f" {results / 'my-model' / 'ST'}. An evaluation is tied to one model."
        " Use a different --eval_name to evaluate model-b."
    )
  assert sorted(os.listdir(results / "my-model")) == ["IF", "ST"]


def test_the_route_of_a_self_hosted_model_is_part_of_its_name(tmp_path):
  """The resolved name of a self-hosted model ends with the fingerprint of
  its vLLM route, so the same served model on another route is another one."""
  results = tmp_path / "results"
  write_result(
      results / "inkling-2-mini" / "ST",
      "00001_a",
      "vllm_local_inkling-2-mini__aaaaaaaaaaaa",
  )

  run_layout.check_evaluation_model(
      str(results),
      "inkling-2-mini/IF",
      "vllm_local_inkling-2-mini__aaaaaaaaaaaa",
  )
  with pytest.raises(run_layout.RunFolderConflictError):
    run_layout.check_evaluation_model(
        str(results),
        "inkling-2-mini/IF",
        "vllm_local_inkling-2-mini__bbbbbbbbbbbb",
    )
