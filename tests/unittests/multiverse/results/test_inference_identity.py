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

"""Tests for multiverse.results.inference_identity."""

from __future__ import annotations

import json

import pytest

from multiverse.results.inference_identity import INFERENCE_IDENTITY_FIELD
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import read_inference_identity
from multiverse.results.inference_identity import read_scoring_identity
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.inference_identity import sample_input_digests_from_object
from multiverse.results.inference_identity import SCORING_IDENTITY_FIELD
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import stamp_inference_identity
from multiverse.results.inference_identity import stamp_scoring_identity


@pytest.mark.parametrize(
    "reader,field",
    [
        (read_inference_identity, INFERENCE_IDENTITY_FIELD),
        (read_scoring_identity, SCORING_IDENTITY_FIELD),
    ],
)
def test_identity_is_read_without_rewriting(tmp_path, reader, field):
  path = tmp_path / "result.json"
  identity = {"schema_version": 2, "dataset_sha256": "d" * 64}
  original = json.dumps({field: identity}).encode()
  path.write_bytes(original)
  assert reader(path) == identity
  assert path.read_bytes() == original

  path.write_text(json.dumps({field: None}))
  assert reader(path) is None


def test_host_stamp_replaces_container_authored_identity(tmp_path):
  result = tmp_path / "result.json"
  result.write_text(
      json.dumps({
          "sample_id": "sample",
          INFERENCE_IDENTITY_FIELD: {"schema_version": 1, "forged": True},
      }),
      encoding="utf-8",
  )
  expected = {
      "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
      "dataset_sha256": "d" * 64,
  }

  stamp_inference_identity(result, expected)

  assert read_inference_identity(result) == expected
  assert json.loads(result.read_text(encoding="utf-8"))["sample_id"] == "sample"


def test_identity_reader_does_not_follow_result_symlink(tmp_path):
  target = tmp_path / "target.json"
  target.write_text(
      json.dumps({INFERENCE_IDENTITY_FIELD: {"schema_version": 1}}),
      encoding="utf-8",
  )
  link = tmp_path / "result.json"
  link.symlink_to(target)

  with pytest.raises(OSError):
    read_inference_identity(link)


def test_stamp_rejects_unknown_schema_before_mutating_result(tmp_path):
  result = tmp_path / "result.json"
  result.write_text(json.dumps({"sample_id": "sample"}), encoding="utf-8")
  before = result.read_bytes()

  with pytest.raises(ValueError, match="unsupported"):
    stamp_inference_identity(
        result, {"schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION + 1}
    )

  assert result.read_bytes() == before


def test_sample_input_digest_is_stable_across_json_key_order(tmp_path):
  first = tmp_path / "first.json"
  second = tmp_path / "second.json"
  first.write_text(
      json.dumps({"sample_id": "sample", "prompt": {"b": 2, "a": 1}}),
      encoding="utf-8",
  )
  second.write_text(
      json.dumps({"prompt": {"a": 1, "b": 2}, "sample_id": "sample"}),
      encoding="utf-8",
  )

  assert sample_input_digests(first) == sample_input_digests(second)


def test_snapshotted_object_digest_matches_path_digest(tmp_path):
  sample = {
      "sample_id": "sample",
      "verification": {"reference_response": "yes"},
      "gold_trajectories": [{"ignored_by_inference": True}],
  }
  path = tmp_path / "sample.json"
  path.write_text(json.dumps(sample), encoding="utf-8")

  assert sample_input_digests_from_object(sample) == sample_input_digests(path)


def test_prompt_change_invalidates_inference_and_scoring(tmp_path):
  sample = tmp_path / "sample.json"
  sample.write_text(
      json.dumps({"sample_id": "sample", "prompt": "before"}),
      encoding="utf-8",
  )
  before = sample_input_digests(sample)
  sample.write_text(
      json.dumps({"sample_id": "sample", "prompt": "after"}),
      encoding="utf-8",
  )

  after = sample_input_digests(sample)
  assert before[0] != after[0]
  assert before[1] != after[1]


def test_final_verification_change_invalidates_inference_and_scoring(tmp_path):
  sample = tmp_path / "sample.json"
  payload = {
      "sample_id": "sample",
      "prompt": "do the task",
      "verification": {"expected": "before"},
  }
  sample.write_text(json.dumps(payload), encoding="utf-8")
  before = sample_input_digests(sample)
  payload["verification"] = {"expected": "after"}
  sample.write_text(json.dumps(payload), encoding="utf-8")

  after = sample_input_digests(sample)
  assert before[0] != after[0]
  assert before[1] != after[1]


def test_gold_trajectory_change_does_not_repeat_inference(tmp_path):
  sample = tmp_path / "sample.json"
  payload = {
      "sample_id": "sample",
      "prompt": "do the task",
      "gold_trajectories": [{"step": "before"}],
  }
  sample.write_text(json.dumps(payload), encoding="utf-8")
  before = sample_input_digests(sample)
  payload["gold_trajectories"] = [{"step": "after"}]
  sample.write_text(json.dumps(payload), encoding="utf-8")

  after = sample_input_digests(sample)
  assert before[0] == after[0]
  assert before[1] != after[1]


def test_host_scoring_stamp_replaces_untrusted_value(tmp_path):
  result = tmp_path / "result.json"
  result.write_text(
      json.dumps({
          "sample_id": "sample",
          SCORING_IDENTITY_FIELD: {"schema_version": 1, "forged": True},
      }),
      encoding="utf-8",
  )
  expected = {
      "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
      "sample_scoring_sha256": "s" * 64,
  }

  stamp_scoring_identity(result, expected)

  assert read_scoring_identity(result) == expected
  assert json.loads(result.read_text(encoding="utf-8"))["sample_id"] == "sample"


def test_scoring_stamp_rejects_unknown_schema_before_mutating_result(tmp_path):
  result = tmp_path / "result.json"
  result.write_text(json.dumps({"sample_id": "sample"}), encoding="utf-8")
  before = result.read_bytes()

  with pytest.raises(ValueError, match="unsupported"):
    stamp_scoring_identity(
        result, {"schema_version": SCORING_IDENTITY_SCHEMA_VERSION + 1}
    )

  assert result.read_bytes() == before
