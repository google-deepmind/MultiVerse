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

"""The preview draws every scene of the display without an evaluation."""

import sys
from unittest.mock import patch

import pytest

from tools import preview_eval_display as preview


@pytest.mark.parametrize("scene", preview.SCENES)
@pytest.mark.parametrize("width", [110, 80])
def test_every_scene_fits_the_width_it_is_drawn_for(scene, width):
  text = preview.draw(scene, width).export_text()

  assert "MultiVerse evaluation" in text
  for line in text.splitlines():
    # A command, a path and a line of runner output are left to the terminal
    # to wrap, so that they can be copied whole.
    if line.startswith(("  ", "Full output: ")):
      continue
    assert len(line) <= width, line


def test_the_scenes_are_the_states_of_one_scripted_call():
  statuses = {
      scene: [run.status for run in preview.scripted_call(scene)[0].runs]
      for scene in preview.SCENES
  }

  assert statuses == {
      "build": ["pending"] * 4,
      "progress": ["complete", "running", "pending", "pending"],
      "summary": ["complete", "incomplete", "not_started", "not_started"],
      "summary_complete": ["complete"] * 4,
      "failure": ["failed", "complete", "complete", "complete"],
  }
  with pytest.raises(ValueError, match="unknown scene"):
    preview.scripted_call("no such scene")


def test_the_script_saves_each_scene_as_text_and_as_an_image(tmp_path, capsys):
  arguments = [
      "preview_eval_display.py",
      "--width",
      "80",
      "--output_dir",
      str(tmp_path / "scenes"),
      "--scenes",
      "progress",
      "summary",
      "--svg",
  ]

  with patch.object(sys, "argv", arguments):
    preview.main()

  saved = sorted(path.name for path in (tmp_path / "scenes").iterdir())
  assert saved == [
      "progress_80.svg",
      "progress_80.txt",
      "summary_80.svg",
      "summary_80.txt",
  ]
  assert capsys.readouterr().out.splitlines() == [
      str(tmp_path / "scenes" / name)
      for name in (
          "progress_80.txt",
          "progress_80.svg",
          "summary_80.txt",
          "summary_80.svg",
      )
  ]
  progress = (tmp_path / "scenes" / "progress_80.txt").read_text()
  assert "Running now" in progress and "Finished" in progress
  assert "<svg" in (tmp_path / "scenes" / "summary_80.svg").read_text()
