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

"""The visualizer image can normalize tasks without the host checkout."""

import json
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import sysconfig


def test_image_python_copy_closure_supports_tasks(tmp_path):
  root = Path(__file__).resolve().parents[3]
  dockerfile = (root / "visualizer/Dockerfile").read_text()
  ignore_rules = (
      (root / "visualizer/Dockerfile.dockerignore").read_text().splitlines()
  )
  copies = {}
  for line in dockerfile.splitlines():
    if line.startswith("COPY "):
      parts = shlex.split(line)
      source = parts[1]
      if (
          source.startswith(("multiverse/", "cli/multiverse_cli/"))
          or source == "visualizer/backend"
      ):
        assert len(parts) == 3
        copies[source] = parts[2]
  assert "multiverse/__init__.py" in copies
  assert "multiverse/schema" in copies
  for source in (
      "multiverse/__init__.py",
      "multiverse/schema/__init__.py",
      "multiverse/schema/task_schema.py",
      "multiverse/utils/__init__.py",
      "multiverse/utils/db_init_filter.py",
      "cli/multiverse_cli/__init__.py",
      "cli/multiverse_cli/api_archive.py",
      "cli/multiverse_cli/release.py",
      "cli/multiverse_cli/runtime.py",
  ):
    assert f"!{source}" in ignore_rules

  image = tmp_path / "image"
  for source, destination in copies.items():
    target = image / destination.lstrip("/")
    target.parent.mkdir(parents=True, exist_ok=True)
    path = root / source
    if path.is_dir():
      shutil.copytree(
          path, target, ignore=shutil.ignore_patterns("__pycache__")
      )
    else:
      shutil.copy2(path, target)

  # -I -S prevents PYTHONPATH and editable-install .pth files from resolving
  # absent image files back to the real repository. Add only dependency wheels.
  program = """
import json, pathlib, sys
app = pathlib.Path(sys.argv[1])
sys.path[:0] = [str(app), str(app / 'visualizer'), sys.argv[2]]
from backend import samples
from backend.multiverse import harness
import multiverse.schema.task_schema as schema
assert pathlib.Path(schema.__file__).is_relative_to(app)
task = {
    'task_id': 'image-task',
    'user_simulation_metadata': {'query': 'Read clock'},
    'environment_config': {
        'available_services': [{'connector': 'CLOCK'}],
        'initialization': {'setup_code': 'pass'},
    },
}
copied = schema.normalize_task(task)
assert copied == task and copied is not task
for task in (task, copied):
    assert harness.extract_modules(task) == ['clock']
    assert 'pass' in harness.extract_db_init_code(task)
    summary = samples.summarize('image-task', task)
    assert summary['query'] == 'Read clock'
    assert summary['services'] == ['clock']
print(json.dumps({'tasks': 'passed'}))
"""
  result = subprocess.run(
      [
          sys.executable,
          "-I",
          "-S",
          "-c",
          program,
          str(image / "app"),
          sysconfig.get_path("purelib"),
      ],
      cwd=tmp_path,
      capture_output=True,
      text=True,
      timeout=30,
  )
  assert result.returncode == 0, result.stderr
  assert json.loads(result.stdout) == {"tasks": "passed"}
