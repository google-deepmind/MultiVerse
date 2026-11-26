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

"""Tests for multiverse.results.publication."""

import pytest

from multiverse.results.publication import PublicationPlan
from multiverse.results.publication import publish_staging_tree


def test_publish_moves_logs_then_atomically_exposes_result(tmp_path):
  stage = tmp_path / "stage"
  stage_result = stage / "results" / "eval" / "model" / "sample.json"
  stage_log = stage / "logs"
  stage_result.parent.mkdir(parents=True)
  stage_log.mkdir()
  stage_result.write_text('{"score": 1}', encoding="utf-8")
  (stage_log / "sample.log").write_text("clean", encoding="utf-8")
  final_result = tmp_path / "public" / "results" / "sample.json"
  final_logs = tmp_path / "public" / "logs"

  publish_staging_tree(
      publication=PublicationPlan(
          stage_dir=stage,
          stage_results_dir=stage / "results",
          stage_result_path=stage_result,
          stage_log_dir=stage_log,
          final_result_path=final_result,
      ),
      final_log_dir=final_logs,
  )

  assert final_result.read_text(encoding="utf-8") == '{"score": 1}'
  assert (final_logs / "sample.log").read_text(encoding="utf-8") == "clean"
  assert not stage.exists()


def test_publish_refuses_to_overwrite_existing_result(tmp_path):
  stage = tmp_path / "stage"
  stage_result = stage / "results" / "sample.json"
  stage_log = stage / "logs"
  stage_result.parent.mkdir(parents=True)
  stage_log.mkdir()
  stage_result.write_text("new", encoding="utf-8")
  final_result = tmp_path / "public" / "sample.json"
  final_result.parent.mkdir()
  final_result.write_text("existing", encoding="utf-8")

  with pytest.raises(FileExistsError):
    publish_staging_tree(
        publication=PublicationPlan(
            stage_dir=stage,
            stage_results_dir=stage / "results",
            stage_result_path=stage_result,
            stage_log_dir=stage_log,
            final_result_path=final_result,
        ),
        final_log_dir=tmp_path / "logs",
    )

  assert final_result.read_text(encoding="utf-8") == "existing"
  assert stage_result.read_text(encoding="utf-8") == "new"
