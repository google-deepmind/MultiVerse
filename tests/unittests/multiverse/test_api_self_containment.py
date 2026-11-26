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

"""Both API releases retain their reviewed archive bytes and offline defaults."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile

from multiverse_cli.release import SUPPORTED_API_VERSIONS
from multiverse_cli.runtime import resolve_api_runtime_root
from multiverse_cli.runtime import resolve_content_tar
import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_release_archive_matches_manifest_and_extracted_source(version):
  archive_path = Path(resolve_content_tar(_PROJECT_ROOT, version))
  manifest = json.loads((archive_path.parent / "manifest.json").read_text())
  with archive_path.open("rb") as source:
    assert (
        hashlib.file_digest(source, "sha256").hexdigest() == manifest["sha256"]
    )
  assert archive_path.stat().st_size == manifest["bytes"]
  content = Path(resolve_api_runtime_root(version, _PROJECT_ROOT))
  with tarfile.open(archive_path) as archive:
    files = [member for member in archive if member.isfile()]
    assert len(files) == manifest["file_count"]
    names = set()
    for member in files:
      name = member.name.removeprefix("./")
      assert name not in names
      names.add(name)
      assert "__pycache__" not in Path(name).parts
      assert not name.endswith((".pyc", ".pyo"))
      assert archive.extractfile(member).read() == (content / name).read_bytes()
  metadata = json.loads((content / ".multiverse-runtime.json").read_text())
  assert metadata["api_version"] == version
  assert metadata["modified_archive"] is False
  assert set(metadata["files"]) == names


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_both_service_surfaces_import_with_live_services_disabled(version):
  # Shared module names require process isolation when switching API releases.
  content = resolve_api_runtime_root(version, _PROJECT_ROOT)
  program = r"""
import contextlib, importlib, io, json, pathlib, sys
root=pathlib.Path(sys.argv[1])
sys.path[:0]=[str(root/'APIs'), str(root)]
from common_utils.live_services import FEATURES, live_service_enabled, require_live_service, LiveServiceDisabledError
assert all(not live_service_enabled(feature) for feature in FEATURES)
for feature in FEATURES:
    try: require_live_service(feature)
    except LiveServiceDisabledError: pass
    else: raise AssertionError(feature)
from multiverse.tool_server.serving import discover_tools_from_code
services=sorted(p.name for p in (root/'APIs').iterdir() if (p/'__init__.py').is_file() and p.name not in {'common_utils','authentication'})
with contextlib.redirect_stdout(io.StringIO()):
    for name in services:
        module=importlib.import_module(name)
        assert pathlib.Path(module.__file__).is_relative_to(root)
    tools=discover_tools_from_code(str(root/'APIs'), services)
assert len(services)==35
assert tools
assert set(tools)==set(services)
print(json.dumps({'services':len(services),'tools':sum(len(group) for group in tools.values())}))
"""
  result = subprocess.run(
      [sys.executable, "-c", program, content],
      cwd=_PROJECT_ROOT,
      env={
          **os.environ,
          "MULTIVERSE_LIVE_SERVICES": "",
          "PYTHONDONTWRITEBYTECODE": "1",
      },
      capture_output=True,
      text=True,
      timeout=120,
  )
  assert result.returncode == 0, result.stderr
  summary = json.loads(result.stdout)
  assert summary["services"] == 35
  assert summary["tools"] > 700


def test_catalog_exposes_exactly_both_public_releases():
  root = _PROJECT_ROOT / "api_runtime"
  catalog = json.loads((root / "manifest.json").read_text())
  assert set(catalog["versions"]) == set(SUPPORTED_API_VERSIONS)
  assert catalog["default_api_version"] == "v1.1.0"
  assert not (root / "content.tar").exists()
  assert not (root / "APIs").exists()
