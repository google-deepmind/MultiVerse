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

"""Version isolation and extraction boundaries for host API runtimes."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import io
import json
from pathlib import Path
import tarfile

import click
from multiverse_cli import runtime
import pytest


def _archive(root, version, *, payload=b"first", extra=None):
  directory = root / "api_runtime" / version
  directory.mkdir(parents=True, exist_ok=True)
  archive = directory / "content.tar"
  with tarfile.open(archive, "w") as stream:
    for name in [
        "APIs/example/__init__.py",
        "DBs/default.json",
        "Schemas/example.json",
        "Scripts/__init__.py",
    ]:
      member = tarfile.TarInfo(name)
      member.size = len(payload)
      member.mtime = 12345
      stream.addfile(member, io.BytesIO(payload))
    if extra:
      stream.addfile(*extra)
  digest = hashlib.sha256(archive.read_bytes()).hexdigest()
  manifest = {
      "api_version": version,
      "debranded": True,
      "archive": "content.tar",
      "sha256": digest,
  }
  (directory / "manifest.json").write_text(json.dumps(manifest))
  return archive


def test_version_selection_is_explicit_or_environment_driven(
    tmp_path, monkeypatch
):
  old = _archive(tmp_path, "v1.0.0", payload=b"old")
  new = _archive(tmp_path, "v1.1.0", payload=b"new")
  monkeypatch.setenv("MULTIVERSE_API_VERSION", "v1.0.0")
  assert runtime.resolve_content_tar(tmp_path) == str(old)
  assert runtime.resolve_content_tar(tmp_path, "1.1.0") == str(new)
  old_root = Path(runtime.resolve_api_runtime_root(repository_root=tmp_path))
  new_root = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  assert old_root != new_root
  assert (old_root / "DBs/default.json").read_bytes() == b"old"
  assert (new_root / "DBs/default.json").read_bytes() == b"new"
  assert runtime.resolve_api_source_root("v1.1.0", tmp_path) == str(
      new_root / "APIs"
  )
  assert (new_root / "DBs/default.json").stat().st_mtime == 0


def test_missing_or_invalid_version_never_falls_back(tmp_path):
  _archive(tmp_path, "v1.1.0")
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


def test_changed_development_archive_gets_new_cache_and_records_identity(
    tmp_path,
):
  archive = _archive(tmp_path, "v1.1.0")
  original_manifest = archive.with_name("manifest.json").read_text()
  before = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  _archive(tmp_path, "v1.1.0", payload=b"development")
  archive.with_name("manifest.json").write_text(original_manifest)
  after = Path(runtime.resolve_api_runtime_root("v1.1.0", tmp_path))
  assert before != after
  metadata = json.loads((after / ".multiverse-runtime.json").read_text())
  assert metadata["modified_archive"] is True
  assert (
      metadata["content_sha256"]
      == hashlib.sha256(archive.read_bytes()).hexdigest()
  )
  assert (before / "DBs/default.json").read_bytes() == b"first"


def test_corrupt_cache_is_reconstructed_and_concurrent_readers_converge(
    tmp_path,
):
  _archive(tmp_path, "v1.1.0")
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
    "kind", ["traversal", "absolute", "symlink", "hardlink", "duplicate"]
)
def test_unsafe_archive_cannot_escape_or_publish_partial_cache(tmp_path, kind):
  name = {
      "traversal": "../escaped",
      "absolute": "/escaped",
      "duplicate": "DBs/default.json",
  }.get(kind, "APIs/link")
  member = tarfile.TarInfo(name)
  if kind in {"symlink", "hardlink"}:
    member.type = tarfile.SYMTYPE if kind == "symlink" else tarfile.LNKTYPE
    member.linkname = "../../escaped"
  _archive(tmp_path, "v1.1.0", extra=(member, None))
  with pytest.raises(click.ClickException):
    runtime.resolve_api_runtime_root("v1.1.0", tmp_path)
  assert not (tmp_path / "escaped").exists()
  assert not list(
      (tmp_path / "api_runtime/.cache").rglob(".multiverse-runtime.json")
  )
