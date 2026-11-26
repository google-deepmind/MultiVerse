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

"""The optional desktop must not change the default playground bundles."""

import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("desktop", [False, True])
def test_launcher_selects_desktop_only_when_requested(tmp_path, desktop):
  root = Path(__file__).resolve().parents[3]
  visualizer = tmp_path / "visualizer"
  scripts = visualizer / "scripts"
  scripts.mkdir(parents=True)
  launcher = scripts / "run.sh"
  launcher.write_bytes((root / "visualizer/scripts/run.sh").read_bytes())
  built = visualizer / ".desktop-bundle/gui/frontend/dist/index.html"
  built.parent.mkdir(parents=True)
  built.write_text("desktop")
  stub = tmp_path / "python"
  stub.write_text(
      f"#!{sys.executable}\nimport os,json\nprint(json.dumps({{"
      "'gui_bundle':os.environ['VIZ_GUI_BUNDLE'],"
      "'api_version':os.environ['MULTIVERSE_API_VERSION']}))\n"
  )
  stub.chmod(0o700)
  env = {**os.environ, "VIZ_DESKTOP_GUI": "1" if desktop else "0"}
  env.pop("VIZ_GUI_BUNDLE", None)
  result = subprocess.run(
      ["bash", str(launcher), str(stub), "v1.0.0"],
      env=env,
      text=True,
      capture_output=True,
      check=True,
  )
  configured = json.loads(result.stdout)
  bundle = ".desktop-bundle" if desktop else "bundles/default"
  assert configured["gui_bundle"] == str(visualizer / bundle)
  assert configured["api_version"] == "v1.0.0"

  if desktop:
    built.unlink()
    missing = subprocess.run(
        ["bash", str(launcher), str(stub)],
        env=env,
        text=True,
        capture_output=True,
    )
    assert missing.returncode == 1
    assert "Build the desktop first" in missing.stderr
    assert not missing.stdout
