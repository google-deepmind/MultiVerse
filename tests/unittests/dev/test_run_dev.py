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

"""Development launches rebuild before running; no real Docker/model calls."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import textwrap

from multiverse_cli import api_archive
import pytest

from multiverse.benchmark.tasks import write_tasks

_ROOT = Path(__file__).resolve().parents[3]
_BUILT_IMAGE = "sha256:" + "b" * 64


@pytest.fixture(params=["v1.0.0", "v1.1.0"])
def development_launch(tmp_path, request):
  version = request.param
  (tmp_path / "dev").mkdir()
  shutil.copy2(_ROOT / "dev/run_dev.sh", tmp_path / "dev/run_dev.sh")
  for name in (".venv", "cli", "multiverse"):
    (tmp_path / name).symlink_to(_ROOT / name, target_is_directory=True)
  runtime = tmp_path / "api_runtime" / version
  release_file = runtime / "APIs/example.py"
  release_file.parent.mkdir(parents=True)
  release_file.write_text("initial API file")
  digest = hashlib.sha256(release_file.read_bytes()).hexdigest()
  (runtime / "SHA256SUMS").write_text(f"{digest}  APIs/example.py\n")
  (runtime / "manifest.json").write_text(
      json.dumps({
          "api_version": version,
          "debranded": True,
          "archive": "content.tar",
          "sha256": api_archive.archive_identity(runtime).sha256,
      })
  )
  dataset = tmp_path / "tasks.parquet"
  write_tasks(str(dataset), [{"task_id": "dev-task"}])
  commands = tmp_path / "bin"
  commands.mkdir()
  calls = tmp_path / "calls.jsonl"
  stub = f"#!{sys.executable}\n" + textwrap.dedent("""\
      import json, os, sys, tarfile
      from pathlib import Path

      name = Path(sys.argv[0]).name
      args = sys.argv[1:]
      record = {'command': name, 'args': args}
      if name == 'docker' and args[0] == 'build':
          archive = next(arg.split('=', 1)[1] for arg in args
                         if arg.startswith('CONTENT_TAR='))
          with tarfile.open(archive) as bundle:
              record['archive_contents'] = {
                  member.name: bundle.extractfile(member).read().decode()
                  for member in bundle
              }
      with open(os.environ['DEV_IMAGE_TEST_CALLS'], 'a') as stream:
          stream.write(json.dumps(record) + '\\n')
      if name == 'uv':
          sys.exit(0)
      if args[0] == 'images':
          print('old-development-image')
      elif args[0] == 'build':
          mode = os.environ['DEV_IMAGE_TEST_MODE']
          if mode == 'build-failure':
              sys.exit(1)
          if mode != 'missing-image-id':
              Path(args[args.index('--iidfile') + 1]).write_text(
                  os.environ['DEV_IMAGE_TEST_BUILT_IMAGE'])
      elif args[0] == 'run':
          print('fake-container')
      else:
          sys.exit('Unexpected Docker invocation: ' + repr(args))
      """)
  for name in ("docker", "uv"):
    executable = commands / name
    executable.write_text(stub)
    executable.chmod(0o755)

  def launch(mode="success"):
    calls.unlink(missing_ok=True)
    completed = subprocess.run(
        [
            "/bin/bash",
            "dev/run_dev.sh",
            "dev-task",
            "gemini_3_1_pro_high",
            "dev-test",
        ],
        cwd=tmp_path,
        env={
            "PATH": os.pathsep.join(
                (str(commands), str(_ROOT / ".venv/bin"), "/usr/bin", "/bin")
            ),
            "VIRTUAL_ENV": str(tmp_path / ".venv"),
            "TMPDIR": str(tmp_path),
            "MULTIVERSE_DATASET": str(dataset),
            "MULTIVERSE_API_VERSION": version,
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
            "DEV_IMAGE_TEST_CALLS": str(calls),
            "DEV_IMAGE_TEST_MODE": mode,
            "DEV_IMAGE_TEST_BUILT_IMAGE": _BUILT_IMAGE,
        },
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    records = (
        [json.loads(line) for line in calls.read_text().splitlines()]
        if calls.exists()
        else []
    )
    return completed, records

  return launch, runtime / "content.tar"


def test_existing_image_does_not_skip_build_and_launch_uses_build_result(
    development_launch,
):
  launch, archive = development_launch
  completed, records = launch()
  assert completed.returncode == 0, completed.stdout + completed.stderr
  docker_calls = [r["args"] for r in records if r["command"] == "docker"]
  assert [args[0] for args in docker_calls] == ["build", "run"]
  build, run = docker_calls
  assert build[build.index("-t") + 1] == "multiverse-dev"
  assert f"API_VERSION={archive.parent.name}" in build
  assert f"MULTIVERSE_API_VERSION={archive.parent.name}" in run
  assert "--no-cache" not in build
  assert run[-3] == _BUILT_IMAGE
  image_id_file = archive.parents[2] / build[build.index("--iidfile") + 1]
  assert not image_id_file.exists()
  assert "Building development image" in completed.stdout


def test_each_launch_builds_with_current_release_files(development_launch):
  launch, archive = development_launch
  for contents in ("first API file", "updated API file"):
    (archive.parent / "APIs/example.py").write_text(contents)
    completed, records = launch()
    assert completed.returncode == 0, completed.stdout + completed.stderr
    builds = [r for r in records if r["args"][0] == "build"]
    assert len(builds) == 1
    assert builds[0]["archive_contents"] == {"APIs/example.py": contents}


@pytest.mark.parametrize("mode", ["build-failure", "missing-image-id"])
def test_failed_build_cannot_fall_back_to_old_image(development_launch, mode):
  launch, _ = development_launch
  completed, records = launch(mode)
  assert completed.returncode != 0
  assert [r["args"][0] for r in records if r["command"] == "docker"] == [
      "build"
  ]
  assert not any(r["command"] == "uv" for r in records)
