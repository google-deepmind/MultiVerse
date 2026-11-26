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

"""Preparation modes must not silently reuse one another's cached output."""

import pytest

from visualizer.scripts.prepare_dataset import main
from visualizer.scripts.prepare_dataset import preparation_mode_changed


def test_underscore_options_parse_before_reading_the_manifest(tmp_path):
  # An empty directory stops preparation before any runtime is initialized.
  with pytest.raises(FileNotFoundError, match="dataset-manifest.json"):
    main(["--data_dir", str(tmp_path), "--retry_failed", "--snapshots_only"])


@pytest.mark.parametrize(
    ("cache", "snapshots_only", "changed"),
    [
        (None, True, False),
        (None, False, False),
        ({"replay_log": []}, True, True),
        ({"replay_log": [{"status": "error"}]}, True, True),
        ({"error": "Old replay failed"}, True, True),
        ({"replay_log": []}, False, False),
        ({"final_source": "reference_diff"}, True, True),
        (
            {
                "final_source": "reference_diff",
                "replay_skipped_reason": "reference snapshots only",
            },
            True,
            False,
        ),
        (
            {
                "final_source": "reference_diff",
                "replay_skipped_reason": "reference snapshots only",
            },
            False,
            True,
        ),
    ],
)
def test_switching_preparation_mode_requires_new_cache(
    cache, snapshots_only, changed
):
  assert preparation_mode_changed(cache, snapshots_only) is changed
