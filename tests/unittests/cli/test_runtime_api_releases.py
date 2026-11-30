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

"""Version isolation and copy boundaries for host API runtimes."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import tarfile

import click
from multiverse_cli import api_archive
from multiverse_cli import runtime
import pytest

_FILES = (
    "APIs/example/__init__.py",
    "DBs/default.json",
    "Schemas/example.json",
    "Scripts/__init__.py",
)


def _release(root, version, *, payload=b"first"):
  """Write a release folder whose manifest records its archive."""
  directory = root / "api_runtime" / version
  lines = []
  for name in _FILES:
    path = directory / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    lines.append(f"{hashlib.sha256(payload).hexdigest()}  {name}\n")
  (directory / "SHA256SUMS").write_text("".join(lines))
  manifest = {
      "api_version": version,
      "debranded": True,
      "archive": "content.tar",
      "sha256": api_archive.archive_identity(directory).sha256,
  }
  (directory / "manifest.json").write_text(json.dumps(manifest))
  return directory


def test_version_selection_is_explicit_or_environment_driven(
    tmp_path, monkeypatch
):
  old = _release(tmp_path, "v1.0.0", payload=b"old")
  new = _release(tmp_path, "v1.1.0", payload=b"new")
  monkeypatch.setenv("MULTIVERSE_API_VERSION", "v1.0.0")
  assert runtime.resolve_content_tar(tmp_path) == str(old / "content.tar")
  assert runtime.resolve_content_tar(tmp_path, "1.1.0") == str(
      new / "content.tar"
  )
  old_root = Path(runtime.resolve_api_runtime_root(repository_root=tmp_path))
  new_root = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  assert old_root != new_root
  assert (old_root / "DBs/default.json").read_bytes() == b"old"
  assert (new_root / "DBs/default.json").read_bytes() == b"new"
  assert runtime.resolve_api_source_root("v1.1.0", tmp_path) == str(
      new_root / "APIs"
  )
  assert (new_root / "DBs/default.json").stat().st_mtime == 0


def test_archive_holds_exactly_the_listed_files(tmp_path):
  release = _release(tmp_path, "v1.1.0")
  (release / "error_log.txt").write_text("written by a test run")
  (release / "DBs/unlisted.json").write_text("{}")
  archive = Path(runtime.resolve_content_tar(tmp_path, "v1.1.0"))
  manifest = json.loads((release / "manifest.json").read_text())
  assert hashlib.sha256(archive.read_bytes()).hexdigest() == manifest["sha256"]
  with tarfile.open(archive) as bundle:
    members = bundle.getmembers()
  assert [member.name for member in members] == sorted(_FILES)
  assert {
      (member.mode, member.uid, member.gid, member.mtime, member.type)
      for member in members
  } == {(0o644, 0, 0, 0, tarfile.REGTYPE)}
  root = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  assert not (root / "error_log.txt").exists()
  assert not (root / "DBs/unlisted.json").exists()


def test_archive_is_reproducible_and_left_untouched_when_current(tmp_path):
  release = _release(tmp_path, "v1.1.0")
  archive = Path(runtime.resolve_content_tar(tmp_path, "v1.1.0"))
  first = archive.read_bytes()
  os.utime(archive, (1, 1))
  for name in _FILES:
    os.utime(release / name, (12345, 12345))
  assert runtime.resolve_content_tar(tmp_path, "v1.1.0") == str(archive)
  assert archive.stat().st_mtime == 1
  archive.write_bytes(b"stale")
  runtime.resolve_content_tar(tmp_path, "v1.1.0")
  assert archive.read_bytes() == first
  assert [path.name for path in release.glob(".content.tar.*")] == []


def test_missing_or_invalid_version_never_falls_back(tmp_path):
  _release(tmp_path, "v1.1.0")
  with pytest.raises(click.ClickException, match="not found"):
    runtime.resolve_content_tar(tmp_path, "v1.0.0")
  with pytest.raises(ValueError, match="Unsupported"):
    runtime.resolve_content_tar(tmp_path, "v9.0.0")
  manifest = tmp_path / "api_runtime/v1.1.0/manifest.json"
  value = json.loads(manifest.read_text())
  value["api_version"] = "v1.0.0"
  manifest.write_text(json.dumps(value))
  with pytest.raises(click.ClickException, match="manifest"):
    runtime.resolve_api_runtime_root("v1.1.0", tmp_path)


def test_changed_development_files_get_new_cache_and_record_identity(
    tmp_path, capsys
):
  release = _release(tmp_path, "v1.1.0")
  before = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  (release / "DBs/default.json").write_bytes(b"development")
  after = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  assert before != after
  metadata = json.loads((after / ".multiverse-runtime.json").read_text())
  assert metadata["modified_archive"] is True
  archive = Path(runtime.resolve_content_tar(tmp_path, "v1.1.0"))
  assert (
      metadata["content_sha256"]
      == hashlib.sha256(archive.read_bytes()).hexdigest()
  )
  assert "1 of 4 listed files differ" in capsys.readouterr().err
  assert (before / "DBs/default.json").read_bytes() == b"first"
  assert (after / "DBs/default.json").read_bytes() == b"development"


def test_corrupt_cache_is_reconstructed_and_concurrent_readers_converge(
    tmp_path,
):
  _release(tmp_path, "v1.1.0")
  with ThreadPoolExecutor(max_workers=3) as pool:
    roots = list(
        pool.map(
            lambda _: runtime.resolve_api_runtime_root("v1.1.0", tmp_path),
            range(3),
        )
    )
  assert len(set(roots)) == 1
  root = Path(roots[0])
  (root / "DBs/default.json").write_text("corrupted")
  assert runtime.resolve_api_runtime_root("v1.1.0", tmp_path) == str(root)
  assert (root / "DBs/default.json").read_bytes() == b"first"


@pytest.mark.parametrize(
    "kind",
    [
        "traversal",
        "absolute",
        "unnormalized",
        "reserved",
        "duplicate",
        "missing",
        "symlink",
        "symlinked_directory",
        "malformed",
    ],
)
def test_unsafe_release_cannot_escape_or_publish_partial_cache(tmp_path, kind):
  release = _release(tmp_path, "v1.1.0")
  (tmp_path / "escaped").write_bytes(b"outside the release")
  digest = hashlib.sha256(b"outside the release").hexdigest()
  file_list = release / "SHA256SUMS"
  if kind == "symlink":
    (release / "APIs/link").symlink_to(tmp_path / "escaped")
    extra = f"{digest}  APIs/link\n"
  elif kind == "symlinked_directory":
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside/file").write_bytes(b"outside the release")
    (release / "APIs/linked").symlink_to(tmp_path / "outside")
    extra = f"{digest}  APIs/linked/file\n"
  else:
    extra = {
        "traversal": f"{digest}  ../../escaped\n",
        "absolute": f"{digest}  {tmp_path / 'escaped'}\n",
        "unnormalized": f"{digest}  APIs//example/../../../../escaped\n",
        "reserved": f"{digest}  manifest.json\n",
        "duplicate": f"{digest}  DBs/default.json\n",
        "missing": f"{digest}  DBs/absent.json\n",
        "malformed": "DBs/default.json\n",
    }[kind]
  file_list.write_text(file_list.read_text() + extra)
  for resolve in (
      runtime.resolve_api_runtime_root,
      lambda version, root: runtime.resolve_content_tar(root, version),
  ):
    with pytest.raises(click.ClickException):
      resolve("v1.1.0", tmp_path)
  assert not (release / "content.tar").exists()
  assert not list(
      (tmp_path / "api_runtime/.cache").rglob(".multiverse-runtime.json")
  )
