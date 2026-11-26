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

"""Tests that the runtime images normalize file modification times."""

from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "dockerfile", ["eval.Dockerfile", "harness.Dockerfile"]
)
def test_runtime_images_normalize_archive_mtimes(dockerfile):
  project_root = Path(__file__).resolve().parents[3]
  dockerfile_text = (project_root / "docker" / dockerfile).read_text(
      encoding="utf-8"
  )

  normalization = "find /content -depth -exec touch -h --date='@0' {} +"
  assert normalization in dockerfile_text
  # A normalization confined to the extraction stage is insufficient:
  # cross-stage and later source COPY steps recreate observable directory
  # mtimes. The final normalization must follow every COPY in the image.
  assert dockerfile_text.rindex(normalization) > dockerfile_text.rindex(
      "\nCOPY "
  )
