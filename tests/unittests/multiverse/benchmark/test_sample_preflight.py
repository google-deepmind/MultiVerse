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

"""Tests for the runner's preflight of the selected samples."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from multiverse import config as multiverse_config
from multiverse.benchmark import runner
from multiverse.benchmark import tasks
from multiverse.schema import task_schema


def _write_dataset(path, *sample_ids: str) -> None:
  tasks.write_tasks(
      str(path), [{"task_id": sample_id} for sample_id in sample_ids]
  )


def test_preflight_accepts_all_exact_ids_without_full_parse(
    tmp_path, monkeypatch
):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a", "sample-b", "sample-c")
  monkeypatch.setattr(
      tasks,
      "parse_samples",
      lambda *_args, **_kwargs: pytest.fail("full parse was used"),
  )

  tasks.preflight_exact_sample_selection(str(dataset), "sample-c,sample-a")


def test_preflight_rejects_partial_exact_selection(tmp_path):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a", "sample-b")

  with pytest.raises(tasks.SampleSelectionError) as error:
    tasks.preflight_exact_sample_selection(
        str(dataset), "sample-a,missing-sample"
    )

  assert error.value.matched == ["sample-a"]
  assert error.value.missing == ["missing-sample"]


def test_a_task_is_selected_by_the_name_its_result_file_has(tmp_path):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a", "sample-b", "sample-c")

  # Results name a task by its position and its ID: 00002_sample-c.
  tasks.preflight_exact_sample_selection(str(dataset), "00002_sample-c")
  selected = tasks.resolve_sample_selection(
      tasks.parse_samples(str(dataset)), "00002_sample-c,sample-a,sample-c"
  )

  assert [sample["task_id"] for sample in selected] == ["sample-c", "sample-a"]


def test_a_task_id_in_the_form_of_a_result_name_is_itself(tmp_path):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a", "00000_sample-a")

  selected = tasks.resolve_sample_selection(
      tasks.parse_samples(str(dataset)), "00000_sample-a"
  )

  assert [sample["task_id"] for sample in selected] == ["00000_sample-a"]


def test_a_result_name_of_no_task_is_reported_as_given(tmp_path):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a")

  with pytest.raises(tasks.SampleSelectionError) as error:
    tasks.preflight_exact_sample_selection(str(dataset), "00000_sample-z")

  assert error.value.missing == ["00000_sample-z"]


def test_preflight_rejects_a_truncated_file(tmp_path):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "sample-a")
  dataset.write_bytes(dataset.read_bytes()[:-1])

  with pytest.raises(tasks.DatasetUnavailableError, match="Parquet task file"):
    tasks.preflight_exact_sample_selection(str(dataset), "sample-a")


def test_file_without_task_id_column_is_not_a_task_file(tmp_path):
  dataset = tmp_path / "other.parquet"
  pq.write_table(pa.table({"name": ["a"]}), dataset)

  with pytest.raises(tasks.DatasetUnavailableError, match="task_id"):
    tasks.parse_samples(str(dataset))


def test_missing_dataset_is_reported(tmp_path):
  with pytest.raises(FileNotFoundError, match="Dataset not found"):
    tasks.parse_samples(str(tmp_path / "missing.parquet"))


def test_written_tasks_read_back_with_the_same_canonical_bytes(tmp_path):
  sample = {
      "task_id": "unicode- café",
      "contamination_canary": "",
      "verification": {},
      "gold_trajectories": [{
          "step_count": str(2**60),
          "steps": [{
              "function_call": {
                  "name": "example",
                  "arguments": {"z": [True, None, 1.5], "a": {"nested": "✓"}},
              }
          }],
      }],
  }
  path = tmp_path / "samples.parquet"
  tasks.write_tasks(str(path), [sample, {"task_id": "second"}])

  loaded = tasks.parse_samples(str(path))

  assert loaded == [sample, {"task_id": "second"}]
  assert tasks.canonical_dumps(loaded[0]) == tasks.canonical_dumps(sample)
  assert tasks.dataset_task_ids(str(path)) == ["unicode- café", "second"]


def test_derived_columns_are_ignored_and_unknown_columns_refused():
  row = task_schema.row_from_task(
      {"task_id": "sample", "verification": {"assertion_code": "pass"}}
  )
  row.update({"id": "sample", "setting": "ST", "query": "Do it"})

  assert task_schema.task_from_row(row) == {
      "task_id": "sample",
      "verification": {"assertion_code": "pass"},
  }
  with pytest.raises(ValueError, match="Unknown task columns: later_field"):
    task_schema.task_from_row({**row, "later_field": "value"})
  with pytest.raises(ValueError, match="Not task fields: sample_id"):
    task_schema.row_from_task(
        {"task_id": "sample", "sample_id": "00000_sample"}
    )
  with pytest.raises(ValueError, match="needs a task_id"):
    task_schema.task_from_row({"contamination_canary": ""})


def test_directory_reads_the_files_of_one_split_in_order(tmp_path):
  directory = tmp_path / "MultiVerse" / "data" / "ST"
  directory.mkdir(parents=True)
  _write_dataset(directory / "validation-00001-of-00002.parquet", "third")
  _write_dataset(
      directory / "validation-00000-of-00002.parquet", "first", "second"
  )

  assert tasks.dataset_task_ids(str(directory)) == ["first", "second", "third"]
  assert [
      sample["task_id"] for sample in tasks.parse_samples(str(directory))
  ] == ["first", "second", "third"]
  assert tasks.dataset_name(str(directory)) == "MultiVerse-ST"
  digest = tasks.dataset_digest(str(directory))
  assert tasks.dataset_dir("root", str(directory)) == (
      f"root/MultiVerse-ST-{digest}-schema-"
      f"{task_schema.TASK_SCHEMA_FINGERPRINT}"
  )


def test_directory_must_hold_one_complete_split(tmp_path):
  directory = tmp_path / "ST"
  directory.mkdir()
  _write_dataset(directory / "validation-00000-of-00002.parquet", "first")
  with pytest.raises(tasks.DatasetUnavailableError, match="complete file set"):
    tasks.dataset_files(str(directory))

  _write_dataset(directory / "validation-00001-of-00002.parquet", "second")
  _write_dataset(directory / "other-00000-of-00001.parquet", "third")
  with pytest.raises(tasks.DatasetUnavailableError, match="other, validation"):
    tasks.dataset_files(str(directory))

  empty = tmp_path / "empty"
  empty.mkdir()
  with pytest.raises(tasks.DatasetUnavailableError, match="No Parquet files"):
    tasks.dataset_files(str(empty))


def test_single_file_digest_is_the_file_sha256(tmp_path):
  import hashlib

  dataset = tmp_path / "MultiVerse-validation-v1.1.0-ST.parquet"
  _write_dataset(dataset, "sample")

  assert (
      tasks.dataset_digest(str(dataset))
      == hashlib.sha256(dataset.read_bytes()).hexdigest()
  )
  assert tasks.dataset_name(str(dataset)) == "MultiVerse-validation-v1.1.0-ST"


def test_hub_reference_names_repository_revision_and_path():
  reference = "hf://datasets/google/MultiVerse@v1.1.0/data/ST"

  assert tasks.is_hub_reference(reference)
  assert tasks.parse_hub_reference(reference) == (
      "google/MultiVerse",
      "v1.1.0",
      "data/ST",
  )
  assert tasks.parse_hub_reference(
      "hf://datasets/google/MultiVerse/data/IF"
  ) == (
      "google/MultiVerse",
      "main",
      "data/IF",
  )
  assert tasks.dataset_name(reference) == "MultiVerse-v1.1.0-ST"
  assert tasks.normalize_reference(reference) == reference
  assert not tasks.is_hub_reference("data/ST")
  with pytest.raises(tasks.DatasetUnavailableError, match="Not a dataset"):
    tasks.parse_hub_reference("hf://google/MultiVerse/data/ST")


def test_hub_reference_downloads_only_its_parquet_files(tmp_path, monkeypatch):
  import huggingface_hub

  snapshot = tmp_path / "snapshot"
  (snapshot / "data" / "MT").mkdir(parents=True)
  _write_dataset(
      snapshot / "data" / "MT" / "validation-00000-of-00001.parquet", "sample"
  )
  calls = []

  def snapshot_download(**kwargs):
    calls.append(kwargs)
    return str(snapshot)

  monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
  tasks._download.cache_clear()
  reference = "hf://datasets/example/tasks@v9/data/MT"

  assert tasks.dataset_task_ids(reference) == ["sample"]
  assert tasks.dataset_task_ids(reference) == ["sample"]
  assert calls == [{
      "repo_id": "example/tasks",
      "repo_type": "dataset",
      "revision": "v9",
      "allow_patterns": ["data/MT/*.parquet"],
  }]
  tasks._download.cache_clear()


def test_hub_download_failure_names_the_reference(monkeypatch):
  import huggingface_hub

  def snapshot_download(**_kwargs):
    raise RuntimeError("offline")

  monkeypatch.setattr(huggingface_hub, "snapshot_download", snapshot_download)
  tasks._download.cache_clear()

  with pytest.raises(tasks.DatasetUnavailableError) as error:
    tasks.parse_samples("hf://datasets/example/tasks@v9/data/ST")

  assert "hf://datasets/example/tasks@v9/data/ST" in str(error.value)
  assert "HF_TOKEN" in str(error.value)
  tasks._download.cache_clear()


@pytest.mark.parametrize("selector", [None, "one-task-id"])
def test_runner_exits_when_the_dataset_cannot_be_read(tmp_path, selector):
  missing = str(tmp_path / "missing.parquet")

  with pytest.raises(SystemExit) as error:
    runner.load_dataset_tasks(missing)
  assert error.value.code == 1
  with pytest.raises(SystemExit) as error:
    runner._preflight_sample_selection(
        SimpleNamespace(samples=selector, input=missing)
    )
  assert error.value.code == 1


def test_runner_names_the_run_after_the_dataset():
  args = SimpleNamespace(
      input="hf://datasets/google/MultiVerse@v1.1.0/data/ST",
      action_model="provider/model",
      harness="openhands",
      agent="end_user_harness_agent",
  )

  name = runner.generate_eval_name(args)

  assert "-MultiVerse-v1.1.0-ST-provider_model-openhands" in name


@pytest.mark.parametrize("limit", [0, 1, None])
def test_materialization_limits_writes_after_assigning_global_ids(
    tmp_path, monkeypatch, limit
):
  dataset = tmp_path / "samples.parquet"
  _write_dataset(dataset, "first", "second", "third")
  monkeypatch.setattr(
      multiverse_config, "SAMPLES_DIR", str(tmp_path / "extracted")
  )
  monkeypatch.setattr(runner, "_record_dataset_sample_dir", lambda *_: None)
  plan = SimpleNamespace(
      input_path=str(dataset),
      sample_selector="second,third",
      eval_name="test",
  )
  files = runner._materialize_selected_samples(
      plan, tasks.dataset_digest(str(dataset)), limit=limit
  )

  expected = ["00001_second", "00002_third"][:limit]
  assert [
      json.loads(Path(path).read_text())["sample_id"] for path in files
  ] == expected
  assert len(list((tmp_path / "extracted").glob("*/*.json"))) == len(expected)
