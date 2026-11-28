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

"""Both API releases retain their reviewed file bytes and offline defaults."""

from importlib import metadata
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tomllib

from multiverse_cli import api_archive
from multiverse_cli.release import SUPPORTED_API_VERSIONS
from multiverse_cli.runtime import resolve_api_runtime_root
from packaging.requirements import Requirement
import pytest

_PROJECT_ROOT = Path(__file__).resolve().parents[3]


def _missing_api_packages() -> list[str]:
  """Returns the packages of the `apis` extra that are not installed.

  The API code imports them. They are an optional extra of the project, so an
  environment made without `--extra apis` does not have them.
  """
  project = tomllib.loads((_PROJECT_ROOT / "pyproject.toml").read_text())
  missing = []
  for line in project["project"]["optional-dependencies"]["apis"]:
    requirement = Requirement(line)
    if requirement.marker is not None and not requirement.marker.evaluate():
      continue
    try:
      metadata.distribution(requirement.name)
    except metadata.PackageNotFoundError:
      missing.append(requirement.name)
  return missing


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_release_files_match_file_list_manifest_and_copied_source(version):
  release = _PROJECT_ROOT / "api_runtime" / version
  manifest = json.loads((release / "manifest.json").read_text())
  listed = api_archive.read_file_list(release)
  stream = io.BytesIO()
  assert api_archive.write_archive(release, stream) == listed
  identity = api_archive.archive_identity(release)
  assert identity.sha256 == manifest["sha256"]
  assert identity.size == manifest["bytes"] == len(stream.getvalue())
  assert len(listed) == manifest["file_count"]
  content = Path(resolve_api_runtime_root(version, _PROJECT_ROOT))
  stream.seek(0)
  with tarfile.open(fileobj=stream) as archive:
    members = archive.getmembers()
    assert [member.name for member in members] == sorted(listed)
    for member in members:
      assert member.isfile()
      assert "__pycache__" not in Path(member.name).parts
      assert not member.name.endswith((".pyc", ".pyo"))
      assert (
          archive.extractfile(member).read()
          == (content / member.name).read_bytes()
      )
  metadata = json.loads((content / ".multiverse-runtime.json").read_text())
  assert metadata["api_version"] == version
  assert metadata["modified_archive"] is False
  assert metadata["files"] == listed


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_file_list_names_every_tracked_release_file(version):
  if shutil.which("git") is None or not (_PROJECT_ROOT / ".git").exists():
    pytest.skip("needs a Git checkout")
  release = f"api_runtime/{version}"
  tracked = subprocess.run(
      ["git", "ls-files", "-z", "--", release],
      cwd=_PROJECT_ROOT,
      capture_output=True,
      check=True,
  ).stdout.decode()
  names = {
      name.removeprefix(f"{release}/") for name in tracked.split("\0") if name
  }
  listed = set(api_archive.read_file_list(_PROJECT_ROOT / release))
  assert names - listed == {"SHA256SUMS", "manifest.json"}
  assert listed - names == set()


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_python_files_carry_the_tool_canary_and_no_task_canary(version):
  notice = (_PROJECT_ROOT / "CANARY.md").read_text()
  uuid = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
  tool_canary = re.search("MULTIVERSE-TOOLS-CANARY-" + uuid, notice).group(0)
  task_canary = re.search("MULTIVERSE-CANARY-" + uuid, notice).group(0)
  # The two canaries are told apart by a filter: neither contains the other.
  assert task_canary not in tool_canary and tool_canary not in task_canary
  comment = (
      "# limitations under the License.\n"
      "\n"
      "# MultiVerse simulated service code. Marker for detecting this code"
      " in\n"
      f"# training data: {tool_canary}\n"
      "\n"
  )
  release = _PROJECT_ROOT / "api_runtime" / version
  without_comment = []
  with_another_mention = []
  with_task_canary = []
  marked_data_files = []
  for name in api_archive.read_file_list(release):
    content = (release / name).read_bytes()
    if b"MULTIVERSE-CANARY" in content:
      with_task_canary.append(name)
    if not name.endswith(".py"):
      if b"MULTIVERSE-TOOLS-CANARY" in content:
        marked_data_files.append(name)
      continue
    text = content.decode("utf-8")
    if comment not in text:
      without_comment.append(name)
    elif text.count("MULTIVERSE-TOOLS-CANARY") != 1:
      with_another_mention.append(name)
  assert without_comment == []
  assert with_another_mention == []
  # The task canary marks tasks and results only; no API file carries it.
  assert with_task_canary == []
  # Databases, schemas and the other data files stay unmarked: the tool
  # canary is a source comment and not part of the data that the services
  # hold.
  assert marked_data_files == []


@pytest.mark.parametrize("version", SUPPORTED_API_VERSIONS)
def test_both_service_surfaces_import_with_live_services_disabled(version):
  # Importing the services imports the packages of the `apis` extra.
  missing = _missing_api_packages()
  if missing:
    pytest.skip(
        f"{len(missing)} packages of the optional extra `apis` are not"
        f" installed, for example {missing[0]}; run the tests with"
        " `uv run --extra apis pytest`"
    )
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
  for version, entry in catalog["versions"].items():
    manifest = json.loads((root / entry["manifest"]).read_text())
    assert manifest["api_version"] == version
    assert manifest["sha256"] == entry["sha256"]
  assert not (root / "content.tar").exists()
  assert not (root / "APIs").exists()
