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

"""API-image selection checks using synthetic files; no Docker or model calls."""

import hashlib
import json
from types import SimpleNamespace

import click
from multiverse_cli import api_archive
from multiverse_cli.release import DEFAULT_API_VERSION
import pytest

from multiverse.gold_replay.run import api_content_path
from tools import run_gold_replay_batch as batch


def make_image(repository, version=DEFAULT_API_VERSION):
  relative = api_content_path(version)
  release = (repository / relative).parent
  (release / "APIs").mkdir(parents=True, exist_ok=True)
  (release / "APIs/example.py").write_bytes(b"synthetic API file")
  digest = hashlib.sha256(b"synthetic API file").hexdigest()
  (release / "SHA256SUMS").write_text(f"{digest}  APIs/example.py\n")
  (release / "manifest.json").write_text(
      json.dumps({
          "api_version": version,
          "debranded": True,
          "archive": "content.tar",
          "sha256": api_archive.archive_identity(release).sha256,
      })
  )
  return {
      "Id": "sha256:" + "a" * 64,
      "Config": {
          "Env": [
              f"MULTIVERSE_API_CONTENT_TAR={relative}",
              f"MULTIVERSE_IMAGE_API_VERSION={version}",
          ],
      },
  }


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
def test_accepts_matching_public_runtime(tmp_path, version):
  image = make_image(tmp_path, version)
  identity = batch.validate_api_image(image, tmp_path, version)
  assert identity["api_version"] == version
  assert identity["api_content_tar"] == api_content_path(version)


@pytest.mark.parametrize(
    "defect",
    [
        "other_archive",
        "unlabeled_image",
        "missing_release_file",
        "mutable_id",
    ],
)
def test_rejects_mismatched_or_unidentified_images(tmp_path, defect):
  image = make_image(tmp_path)
  release = (tmp_path / api_content_path()).parent
  if defect == "other_archive":
    image["Config"]["Env"][
        0
    ] = "MULTIVERSE_API_CONTENT_TAR=other-runtime/content.tar"
  elif defect == "unlabeled_image":
    image["Config"]["Env"] = []
  elif defect == "missing_release_file":
    (release / "APIs/example.py").unlink()
  elif defect == "mutable_id":
    image["Id"] = "multiverse:latest"
  with pytest.raises((click.ClickException, ValueError, RuntimeError)):
    batch.validate_api_image(image, tmp_path)


def test_release_file_changes_do_not_require_an_image_checksum(tmp_path):
  image = make_image(tmp_path)
  release = (tmp_path / api_content_path()).parent
  (release / "APIs/example.py").write_bytes(b"changed local API file")
  assert batch.validate_api_image(image, tmp_path)["api_content_tar"] == (
      api_content_path()
  )


@pytest.mark.parametrize("defect", ["image_path", "missing_release_files"])
def test_mismatch_stops_before_credentials_output_or_containers(
    tmp_path, monkeypatch, defect
):
  repository = tmp_path / "repo"
  image = make_image(repository)
  if defect == "image_path":
    image["Config"]["Env"] = [
        "MULTIVERSE_API_CONTENT_TAR=other-runtime/content.tar"
    ]
  else:
    ((repository / api_content_path()).parent / "SHA256SUMS").unlink()
  output = tmp_path / "output"
  monkeypatch.setattr(batch, "REPOSITORY_ROOT", repository)
  monkeypatch.setattr(
      batch.subprocess, "check_output", lambda *_a, **_k: json.dumps([image])
  )
  monkeypatch.setattr(
      batch,
      "dotenv_values",
      lambda *_: pytest.fail("must not load credentials"),
  )
  monkeypatch.setattr(
      batch.subprocess,
      "run",
      lambda *_a, **_k: pytest.fail("must not start a container"),
  )
  with pytest.raises(SystemExit) as error:
    batch.main([
        "--dataset_dir",
        str(tmp_path / "data"),
        "--output_dir",
        str(output),
        "--image",
        "test:tag",
        "--env_file",
        str(tmp_path / "unused.env"),
        "--tasks",
        "ST:0",
    ])
  assert error.value.code == 2
  assert not output.exists()


@pytest.mark.parametrize("version", ["v1.0.0", "v1.1.0"])
@pytest.mark.parametrize("split", ["validation", "test"])
def test_pinned_runtime_reaches_worker_and_manifest(
    tmp_path, monkeypatch, version, split
):
  repository = tmp_path / "repo"
  image = make_image(repository, version)
  dataset = tmp_path / "dataset"
  filename = f"data/ST/{split}-00000-of-00001.parquet"
  (dataset / "data" / "ST").mkdir(parents=True)
  (dataset / filename).write_bytes(b"synthetic dataset fixture")
  output = tmp_path / "output"
  monkeypatch.setattr(batch, "REPOSITORY_ROOT", repository)
  monkeypatch.setattr(
      batch,
      "dotenv_values",
      lambda *_: {"GEMINI_API_KEY": "synthetic-unused-key"},
  )

  def inspect(command, **_kwargs):
    if command == ["docker", "image", "inspect", "test:tag"]:
      return json.dumps([image])
    assert command == ["git", "rev-parse", "HEAD"]
    return "synthetic-head\n"

  calls = []

  def replay(command, **_kwargs):
    calls.append(command)
    assert command[0] == "docker"
    assert image["Id"] in command and "test:tag" not in command
    assert command[command.index("--api_version") + 1] == version
    assert command[command.index("--input") + 1] == f"/gold-data/{filename}"
    assert command[command.index("-m") + 1] == "multiverse.gold_replay.run"
    result_dir = output / "replay" / "ST0"
    result_dir.mkdir()
    (result_dir / "result.json").write_text(
        json.dumps({
            "verdict": "ERROR",
            "score_eligible": False,
        })
    )
    return SimpleNamespace(returncode=2)

  monkeypatch.setattr(batch.subprocess, "check_output", inspect)
  monkeypatch.setattr(batch.subprocess, "run", replay)
  code = batch.main([
      "--dataset_dir",
      str(dataset),
      "--output_dir",
      str(output),
      "--image",
      "test:tag",
      "--api_version",
      version,
      "--split",
      split,
      "--env_file",
      str(tmp_path / "unused.env"),
      "--tasks",
      "ST:0",
      "--jobs",
      "1",
  ])
  assert code == 1  # Synthetic error is unresolved, never reported as pass.
  assert len(calls) == 1  # No judge process for incomplete replay.
  manifest = json.loads((output / "run.json").read_text())
  assert manifest["api_version"] == version
  assert manifest["image_id"] == image["Id"]
  assert list(manifest["dataset_sha256"]) == [filename]
  assert manifest["api_content_tar"] == api_content_path(version)
  assert "api_content_sha256" not in manifest
