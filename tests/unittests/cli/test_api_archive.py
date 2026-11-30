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

"""File lists, manifests and archives written by the API archive commands."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from multiverse_cli import api_archive
import pytest

_CLI_ROOT = Path(api_archive.__file__).resolve().parents[1]


def _folder(root, version="v1.1.0"):
  """Write release files with no file list or manifest yet."""
  release = root / "api_runtime" / version
  for name, content in {
      "APIs/example/__init__.py": b"value = 1\n",
      "DBs/ExampleDefaultDB.json": b"{}",
      "Schemas/example.json": b"{}",
      "Scripts/helper.py": b"pass\n",
      "pyproject.toml": b"[project]\n",
  }.items():
    path = release / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
  (root / "api_runtime/manifest.json").write_text(
      json.dumps({"default_api_version": version, "versions": {}})
  )
  return release


def test_update_lists_release_files_and_records_the_archive(tmp_path):
  release = _folder(tmp_path)
  (release / "APIs/example/__pycache__").mkdir()
  (release / "APIs/example/__pycache__/x.cpython-312.pyc").write_bytes(b"x")
  (release / ".pytest_cache").mkdir()
  (release / ".pytest_cache/README.md").write_text("cache")
  assert api_archive.main(["--repository_root", str(tmp_path), "update"]) == 1
  assert (
      api_archive.main(["--repository_root", str(tmp_path), "update", "v1.1.0"])
      == 0
  )
  listed = api_archive.read_file_list(release)
  assert sorted(listed) == [
      "APIs/example/__init__.py",
      "DBs/ExampleDefaultDB.json",
      "Schemas/example.json",
      "Scripts/helper.py",
      "pyproject.toml",
  ]
  assert listed["Scripts/helper.py"] == hashlib.sha256(b"pass\n").hexdigest()
  identity = api_archive.build_archive(release)
  archive = release / "content.tar"
  manifest = json.loads((release / "manifest.json").read_text())
  assert manifest == {
      "format_version": 1,
      "api_version": "v1.1.0",
      "debranded": True,
      "archive": "content.tar",
      "sha256": hashlib.sha256(archive.read_bytes()).hexdigest(),
      "bytes": archive.stat().st_size,
      "file_count": 5,
  }
  assert identity == api_archive.archive_identity(release)
  catalog = json.loads((tmp_path / "api_runtime/manifest.json").read_text())
  assert catalog["versions"]["v1.1.0"] == {
      "manifest": "v1.1.0/manifest.json",
      "archive": "v1.1.0/content.tar",
      "sha256": manifest["sha256"],
  }
  # A second update of unchanged files, with the archive present, is stable.
  before = (release / "SHA256SUMS").read_bytes()
  api_archive.update_release_metadata(tmp_path, "v1.1.0")
  assert (release / "SHA256SUMS").read_bytes() == before
  assert json.loads((release / "manifest.json").read_text()) == manifest


def test_check_names_changed_missing_and_unlisted_files(tmp_path, capsys):
  release = _folder(tmp_path)
  api_archive.update_release_metadata(tmp_path, "v1.1.0")
  arguments = ["--repository_root", str(tmp_path), "check", "v1.1.0"]
  assert api_archive.main(arguments) == 0
  assert "5 files match the release" in capsys.readouterr().out
  (release / "Scripts/helper.py").write_bytes(b"changed\n")
  (release / "Schemas/example.json").unlink()
  (release / "error_log.txt").write_text("written by a test run")
  assert api_archive.main(arguments) == 1
  assert capsys.readouterr().err.splitlines() == [
      "v1.1.0: differs from its release",
      "  missing: Schemas/example.json",
      "  changed: Scripts/helper.py",
      "  not listed: error_log.txt",
  ]


def test_check_reports_a_manifest_of_other_files(tmp_path, capsys):
  release = _folder(tmp_path)
  api_archive.update_release_metadata(tmp_path, "v1.1.0")
  manifest = json.loads((release / "manifest.json").read_text())
  manifest["sha256"] = "0" * 64
  (release / "manifest.json").write_text(json.dumps(manifest))
  assert (
      api_archive.main(["--repository_root", str(tmp_path), "check", "v1.1.0"])
      == 1
  )
  assert "manifest.json records archive" in capsys.readouterr().err


def test_build_command_runs_without_installed_packages(tmp_path):
  release = _folder(tmp_path, "v1.0.0")
  api_archive.update_release_metadata(tmp_path, "v1.0.0")
  result = subprocess.run(
      [sys.executable, "-S", "-m", "multiverse_cli.api_archive"]
      + ["--repository_root", str(tmp_path), "build", "v1.0.0"],
      cwd=tmp_path,
      env={"PATH": os.environ["PATH"], "PYTHONPATH": str(_CLI_ROOT)},
      capture_output=True,
      text=True,
      check=False,
  )
  assert result.returncode == 0, result.stderr
  assert result.stdout.strip() == str(release / "content.tar")
  assert result.stderr == ""
  manifest = json.loads((release / "manifest.json").read_text())
  assert (
      hashlib.sha256((release / "content.tar").read_bytes()).hexdigest()
      == manifest["sha256"]
  )


def test_build_command_warns_about_files_other_than_the_release(
    tmp_path, capsys
):
  release = _folder(tmp_path)
  api_archive.update_release_metadata(tmp_path, "v1.1.0")
  (release / "Scripts/helper.py").write_bytes(b"changed\n")
  arguments = ["--repository_root", str(tmp_path), "build", "v1.1.0"]
  assert api_archive.main(arguments) == 0
  captured = capsys.readouterr()
  assert captured.out.strip() == str(release / "content.tar")
  assert "do not give the archive that its manifest records" in captured.err


@pytest.mark.parametrize("command", ["build", "check", "update"])
def test_commands_reject_unsupported_versions(tmp_path, command, capsys):
  _folder(tmp_path)
  assert (
      api_archive.main(["--repository_root", str(tmp_path), command, "v9.0.0"])
      == 1
  )
  assert "Unsupported API release" in capsys.readouterr().err
