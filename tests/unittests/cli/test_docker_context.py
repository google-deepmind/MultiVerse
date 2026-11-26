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

"""Tests for the Docker build context."""

from pathlib import Path


def test_docker_context_excludes_nested_python_bytecode():
  repository_root = Path(__file__).resolve().parents[3]
  patterns = {
      line.strip()
      for line in (
          (repository_root / ".dockerignore")
          .read_text(encoding="utf-8")
          .splitlines()
      )
      if line.strip() and not line.lstrip().startswith("#")
  }

  assert "**/__pycache__" in patterns
  assert "**/*.py[cod]" in patterns
