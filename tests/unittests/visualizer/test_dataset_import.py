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

"""Release imports preserve source tasks and refuse ambiguous provenance."""

import hashlib
import json
from types import SimpleNamespace

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from multiverse.schema.task_schema import row_from_task
from visualizer.scripts import import_dataset

COMMIT = "a" * 40


def task(task_id):
  return {
      "task_id": task_id,
      "contamination_canary": "MULTIVERSE-CANARY-test-preserve-me",
      "user_simulation_metadata": {"query": "Read a note", "user_goals": []},
      "environment_config": {
          "available_services": [{"connector": "NOTES_AND_LISTS"}],
          "initialization": {
              "setup_code": "raise AssertionError('must not execute')"
          },
      },
      "verification": {"gold_db_diff": "[]", "rubrics": []},
      "gold_trajectories": [
          {"steps": [{"text": {"content": "Done", "role": "AGENT"}}]}
      ],
      "task_properties": {"task_name": "Keep exact source content"},
  }


def shard(root, setting, tasks, *, split="validation", extra=None):
  path = root / "data" / setting / f"{split}-00000-of-00001.parquet"
  path.parent.mkdir(parents=True, exist_ok=True)
  rows = [
      dict(row_from_task(item), setting=setting, **(extra or {}))
      for item in tasks
  ]
  pq.write_table(pa.Table.from_pylist(rows), path)
  return {
      "path": path.relative_to(root).as_posix(),
      "setting": setting,
      "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
      "size": path.stat().st_size,
  }


def run_import(root, destination, files, settings=("ST",)):
  return import_dataset.import_snapshot(
      root,
      destination,
      repository="example/tasks",
      revision="v1.1.0",
      resolved_revision=COMMIT,
      settings=settings,
      files=files,
  )


def test_preserves_task_fields_canary_and_release_order(tmp_path):
  root = tmp_path / "source"
  original = [task("z-first"), task("a-second"), task("if-third")]
  files = [shard(root, "ST", original[:2]), shard(root, "IF", original[2:])]
  destination = tmp_path / "viewer"
  manifest = run_import(root, destination, files, settings=("IF", "ST"))
  assert [entry["task_id"] for entry in manifest["tasks"]] == [
      t["task_id"] for t in original
  ]
  assert manifest["counts"] == {"ST": 2, "IF": 1}
  assert manifest["resolved_revision"] == COMMIT
  for index, item in enumerate(original):
    saved = json.loads(
        (destination / "samples" / f"{item['task_id']}.json").read_text()
    )
    assert saved == item
    meta = json.loads(
        (destination / "samples" / f"{item['task_id']}.meta.json").read_text()
    )
    assert meta["dataset_order"] == index
    assert meta["split"] == "validation"
    assert COMMIT in meta["source_url"]
    assert meta["sha256"] == files[0 if index < 2 else 1]["sha256"]
    saved_bytes = (
        destination / "samples" / f"{item['task_id']}.json"
    ).read_bytes()
    assert meta["task_sha256"] == hashlib.sha256(saved_bytes).hexdigest()
  assert (
      json.loads((destination / "dataset-manifest.json").read_text())
      == manifest
  )


def test_mixed_splits_cannot_be_published_as_validation(tmp_path):
  root = tmp_path / "source"
  files = [shard(root, "ST", [task("validation-task")])]
  shard(root, "ST", [task("test-task")], split="test")
  destination = tmp_path / "viewer"
  with pytest.raises(ValueError, match="splits|validation split"):
    run_import(root, destination, files)
  assert not (destination / "dataset-manifest.json").exists()
  assert not (destination / "samples").exists()


def test_duplicate_across_settings_leaves_no_partial_publication(tmp_path):
  root = tmp_path / "source"
  files = [
      shard(root, setting, [task("duplicate")]) for setting in ("ST", "IF")
  ]
  destination = tmp_path / "viewer"
  with pytest.raises(ValueError, match="Duplicate task_id"):
    run_import(root, destination, files, settings=("ST", "IF"))
  assert list(destination.iterdir()) == []


def test_modified_file_and_unknown_columns_are_rejected(tmp_path):
  root = tmp_path / "source"
  files = [shard(root, "ST", [task("source-task")])]
  files[0]["sha256"] = "0" * 64
  with pytest.raises(ValueError, match="hash mismatch"):
    run_import(root, tmp_path / "hash-failure", files)
  files = [
      shard(
          root,
          "ST",
          [task("source-task")],
          extra={"future_task_field": "must preserve"},
      )
  ]
  with pytest.raises(ValueError, match="Unknown task columns"):
    run_import(root, tmp_path / "schema-failure", files)


def test_resolves_branch_then_downloads_immutable_commit(tmp_path, monkeypatch):
  root = tmp_path / "source"
  entry = shard(root, "ST", [task("source-task")])
  info = SimpleNamespace(
      sha=COMMIT,
      siblings=[
          SimpleNamespace(
              rfilename=entry["path"],
              size=entry["size"],
              lfs=SimpleNamespace(sha256=entry["sha256"]),
          )
      ],
  )

  class FakeApi:

    def __init__(self, token):
      assert token == "test-token"

    def dataset_info(self, repository, revision, files_metadata):
      assert (repository, revision, files_metadata) == (
          "example/tasks",
          "moving-branch",
          True,
      )
      return info

  def download(**kwargs):
    assert kwargs["revision"] == COMMIT
    assert kwargs["allow_patterns"] == [entry["path"]]
    assert kwargs["token"] == "test-token"
    return str(root)

  monkeypatch.setattr(import_dataset, "HfApi", FakeApi)
  monkeypatch.setattr(import_dataset, "snapshot_download", download)
  local, commit, files = import_dataset.resolve_source(
      "example/tasks", "moving-branch", ["ST"], token="test-token"
  )
  assert (local, commit, files) == (root, COMMIT, [entry])


def test_import_never_replaces_existing_samples(tmp_path):
  root = tmp_path / "source"
  files = [shard(root, "ST", [task("task")])]
  destination = tmp_path / "viewer"
  run_import(root, destination, files)
  before = (destination / "samples" / "task.json").read_bytes()
  with pytest.raises(ValueError, match="fresh data directory"):
    run_import(root, destination, files)
  assert (destination / "samples" / "task.json").read_bytes() == before


def test_inputs_use_evaluator_revision_and_setting_semantics():
  assert import_dataset.parse_inputs([
      "hf://datasets/example/tasks/data/ST",
  ]) == ("example/tasks", "main", ["ST"], ["data/ST"])
  assert import_dataset.parse_inputs([
      "hf://datasets/example/tasks@releases%2Fv1.1.0/data/MTIF/",
      "hf://datasets/example/tasks@releases%2Fv1.1.0/data/ST",
  ]) == (
      "example/tasks",
      "releases/v1.1.0",
      ["ST", "MTIF"],
      ["data/MTIF", "data/ST"],
  )


@pytest.mark.parametrize(
    "references",
    [
        ["hf://datasets/example/tasks@v1.1.0"],
        ["hf://datasets/example/tasks@v1.1.0/data"],
        [
            "hf://datasets/example/tasks@v1.1.0/data/ST/test-00000-of-00001.parquet"
        ],
        ["hf://datasets/example/tasks@v1.1.0/data/ST/../IF"],
        ["hf://datasets/example/tasks@v1.1.0/data/ST"] * 2,
        [
            "hf://datasets/example/tasks@v1.1.0/data/ST",
            "hf://datasets/example/tasks@v1.1.0/data/ST/validation-00000-of-00001.parquet",
        ],
        [
            "hf://datasets/example/tasks@v1.1.0/data/ST",
            "hf://datasets/example/tasks@v1.0.0/data/IF",
        ],
        [
            "hf://datasets/example/tasks@v1.1.0/data/ST",
            "hf://datasets/other/tasks@v1.1.0/data/IF",
        ],
    ],
)
def test_inputs_reject_ambiguous_or_non_validation_selection(references):
  with pytest.raises(ValueError):
    import_dataset.parse_inputs(references)


def fake_hub(monkeypatch, root, entries):
  calls = []

  class FakeApi:

    def __init__(self, token):
      calls.append(("token", token))

    def dataset_info(self, repository, revision, files_metadata):
      calls.append(("resolve", repository, revision, files_metadata))
      return SimpleNamespace(
          sha=COMMIT,
          siblings=[
              SimpleNamespace(
                  rfilename=entry["path"],
                  size=entry["size"],
                  lfs=SimpleNamespace(sha256=entry["sha256"]),
              )
              for entry in entries
          ],
      )

  def download(**kwargs):
    calls.append(("download", kwargs))
    return str(root)

  monkeypatch.setattr(import_dataset, "HfApi", FakeApi)
  monkeypatch.setattr(import_dataset, "snapshot_download", download)
  return calls


@pytest.mark.parametrize("reuse_snapshot", [False, True])
def test_cli_imports_hub_inputs_with_underscore_options(
    tmp_path, monkeypatch, capsys, reuse_snapshot
):
  root, destination = tmp_path / "source", tmp_path / "viewer"
  files = [shard(root, name, [task(name)]) for name in ("ST", "IF", "MT")]
  calls = fake_hub(monkeypatch, root, files)
  monkeypatch.setenv("TEST_HUB_TOKEN", "private-test-token")
  monkeypatch.setenv("VIZ_DATA_DIR", str(tmp_path / "unused"))
  args = [
      "--input",
      "hf://datasets/example/tasks@v1.1.0/data/IF",
      "--input",
      "hf://datasets/example/tasks@v1.1.0/data/ST",
      "--data_dir",
      str(destination),
      "--token_env",
      "TEST_HUB_TOKEN",
  ]
  if reuse_snapshot:
    args += ["--snapshot_dir", str(root)]
  assert import_dataset.main(args) == 0
  manifest = json.loads((destination / "dataset-manifest.json").read_text())
  assert manifest["counts"] == {"ST": 1, "IF": 1}
  assert manifest["revision"] == "v1.1.0"
  assert manifest["resolved_revision"] == COMMIT
  assert [entry["path"] for entry in manifest["files"]] == [
      entry["path"] for entry in files[:2]
  ]
  assert ("resolve", "example/tasks", "v1.1.0", True) in calls
  downloads = [args for method, *args in calls if method == "download"]
  if reuse_snapshot:
    assert downloads == []
  else:
    assert downloads == [[{
        "repo_id": "example/tasks",
        "repo_type": "dataset",
        "revision": COMMIT,
        "token": "private-test-token",
        "allow_patterns": [entry["path"] for entry in files[:2]],
    }]]
  assert "private-test-token" not in capsys.readouterr().out
  for path in destination.rglob("*.json"):
    assert "private-test-token" not in path.read_text()


def test_explicit_shard_input_imports_only_that_file(tmp_path, monkeypatch):
  root, destination = tmp_path / "source", tmp_path / "viewer"
  entry = shard(root, "ST", [task("selected")])
  original = root / entry["path"]
  entry["path"] = "data/ST/validation-00001-of-00002.parquet"
  original.rename(root / entry["path"])
  # Other validation and test rows in the cache must not leak into this input.
  other = shard(root, "ST", [task("unselected")])
  test = shard(root, "ST", [task("test-task")], split="test")
  calls = fake_hub(monkeypatch, root, [entry, other, test])
  monkeypatch.setenv("VIZ_DATA_DIR", str(destination))
  assert (
      import_dataset.main([
          "--input",
          f"hf://datasets/example/tasks@v1.1.0/{entry['path']}",
      ])
      == 0
  )
  manifest = json.loads((destination / "dataset-manifest.json").read_text())
  assert [item["task_id"] for item in manifest["tasks"]] == ["selected"]
  assert manifest["files"] == [entry]
  download = next(call[1] for call in calls if call[0] == "download")
  assert download["allow_patterns"] == [entry["path"]]
