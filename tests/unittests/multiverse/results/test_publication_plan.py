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

"""Tests for PublicationPlan in multiverse.results.publication."""

from pathlib import Path

import pytest

from multiverse.results.publication import PublicationPlan


def _plan(tmp_path: Path, **overrides) -> PublicationPlan:
  stage = tmp_path / "private" / "task"
  values = {
      "stage_dir": stage,
      "stage_results_dir": stage / "results",
      "stage_log_dir": stage / "logs",
      "stage_result_path": stage / "results" / "eval" / "sample.json",
      "final_result_path": tmp_path / "public" / "sample.json",
  }
  values.update(overrides)
  return PublicationPlan(**values)


def test_publication_plan_normalizes_one_exact_path_set(tmp_path):
  publication = _plan(tmp_path)

  assert publication.stage_dir == str(tmp_path / "private" / "task")
  assert publication.stage_result_path.endswith("/results/eval/sample.json")
  assert publication.final_result_path == str(
      tmp_path / "public" / "sample.json"
  )


@pytest.mark.parametrize(
    "overrides",
    (
        {"stage_dir": ""},
        {"stage_results_dir": "/outside/results"},
        {"stage_log_dir": "/outside/logs"},
        {"stage_result_path": "/outside/result.json"},
        {"final_result_path": "private/task/public.json"},
    ),
)
def test_publication_plan_rejects_path_role_escape(tmp_path, overrides):
  if "final_result_path" in overrides:
    overrides = {"final_result_path": tmp_path / overrides["final_result_path"]}
  with pytest.raises(ValueError):
    _plan(tmp_path, **overrides)
