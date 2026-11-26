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

"""Tests for the operator-visible mixed-provenance warning."""

from multiverse.benchmark import runner as runner_mod


def test_warns_with_counts_when_cases_reuse_other_provenance():
  message = runner_mod._mixed_provenance_warning({
      "reused_inference_provenance_mismatch_case_count": 12,
      "declared_case_count": 175,
  })

  assert message is not None
  assert "12 of 175 declared case(s)" in message
  assert "Docker image" in message
  assert "not release-certified" in message


def test_warns_without_total_when_declared_count_is_missing():
  message = runner_mod._mixed_provenance_warning({
      "reused_inference_provenance_mismatch_case_count": 3,
  })

  assert message is not None
  assert "3 declared case(s)" in message


def test_silent_when_every_case_has_exact_provenance():
  assert (
      runner_mod._mixed_provenance_warning({
          "reused_inference_provenance_mismatch_case_count": 0,
          "declared_case_count": 175,
      })
      is None
  )


def test_silent_when_the_count_is_absent_or_malformed():
  assert runner_mod._mixed_provenance_warning({}) is None
  assert (
      runner_mod._mixed_provenance_warning({
          "reused_inference_provenance_mismatch_case_count": "many",
      })
      is None
  )
  assert (
      runner_mod._mixed_provenance_warning({
          "reused_inference_provenance_mismatch_case_count": True,
          "declared_case_count": 1,
      })
      is None
  )
