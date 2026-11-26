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

"""Tests for rubric transformation during task preparation.

These tests verify the actual transform_rubrics_from_sample function
from task_preparation.py, not a test helper.
"""

import unittest

from multiverse.execution.task_preparation import transform_rubrics_from_sample


class TestTransformRubricsFromSample(unittest.TestCase):
  """Test the task-preparation rubric normalizer."""

  def test_rubrics_from_verification_config_final_state(self):
    """Test extraction from verification.rubrics (Source 1)."""
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "Does the response include tool calls?",
                    "rubric_verifier": "TRACE",
                    "applicable": True,
                },
                {
                    "rubric": "Do the DB changes confirm the update?",
                    "rubric_verifier": "DB",
                    "applicable": True,
                },
                {
                    "rubric": "The final response is correct",
                    "rubric_verifier": "FINAL_RESPONSE",
                    "applicable": True,
                },
            ]
        }
    }

    rubric_map = transform_rubrics_from_sample(dataset)

    self.assertEqual(len(rubric_map["TRACE"]), 1)
    self.assertEqual(len(rubric_map["DB"]), 1)
    self.assertEqual(len(rubric_map["FINAL_RESPONSE"]), 1)
    self.assertIn("tool calls", rubric_map["TRACE"][0])
    self.assertIn("DB changes", rubric_map["DB"][0])
    self.assertIn("final response", rubric_map["FINAL_RESPONSE"][0])

  def test_rubrics_from_developer_instructions(self):
    """Test extraction from developer_instructions (Source 2)."""
    dataset = {
        "verification": {
            "rubrics": [],
        }
    }
    developer_instructions = [
        {
            "instruction": "Chunk 1",
            "rubrics": [
                {
                    "rubric": "TRACE rubric from dev chunk",
                    "rubric_verifier": "TRACE",
                    "applicable": True,
                },
            ],
        },
        {
            "instruction": "Chunk 2",
            "rubrics": [
                {
                    "rubric": "DB rubric from dev chunk",
                    "rubric_verifier": "DB",
                    "applicable": True,
                },
            ],
        },
    ]

    rubric_map = transform_rubrics_from_sample(dataset, developer_instructions)

    self.assertEqual(len(rubric_map["TRACE"]), 1)
    self.assertEqual(len(rubric_map["DB"]), 1)
    self.assertIn("dev chunk", rubric_map["TRACE"][0])
    self.assertIn("dev chunk", rubric_map["DB"][0])

  def test_non_applicable_rubrics_excluded(self):
    """Test that rubrics with applicable=False are excluded."""
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "Should be included",
                    "rubric_verifier": "TRACE",
                    "applicable": True,
                },
                {
                    "rubric": "Should be excluded",
                    "rubric_verifier": "TRACE",
                    "applicable": False,
                },
            ]
        }
    }

    rubric_map = transform_rubrics_from_sample(dataset)

    self.assertEqual(len(rubric_map["TRACE"]), 1)
    self.assertIn("Should be included", rubric_map["TRACE"][0])

  def test_unspecified_verifier_goes_to_all(self):
    """Test that rubrics with UNSPECIFIED verifier go to all lists."""
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "General rubric for all",
                    "rubric_verifier": "UNSPECIFIED",
                    "applicable": True,
                },
            ]
        }
    }

    rubric_map = transform_rubrics_from_sample(dataset)

    self.assertEqual(len(rubric_map["TRACE"]), 1)
    self.assertEqual(len(rubric_map["DB"]), 1)
    self.assertEqual(len(rubric_map["FINAL_RESPONSE"]), 1)

  def test_empty_dataset(self):
    """Test that empty dataset results in empty rubric lists."""
    dataset = {}

    rubric_map = transform_rubrics_from_sample(dataset)

    self.assertEqual(len(rubric_map["TRACE"]), 0)
    self.assertEqual(len(rubric_map["DB"]), 0)
    self.assertEqual(len(rubric_map["FINAL_RESPONSE"]), 0)

  def test_camel_case_keys_supported(self):
    """Test that camelCase keys (from JSON) are also supported."""
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "CamelCase rubric",
                    "rubricVerifier": "TRACE",  # camelCase
                    "applicable": True,
                },
            ]
        }
    }

    rubric_map = transform_rubrics_from_sample(dataset)

    self.assertEqual(len(rubric_map["TRACE"]), 1)
    self.assertIn("CamelCase", rubric_map["TRACE"][0])


class TestBothRubricSources(unittest.TestCase):
  """Rubrics come from verification.rubrics and the developer instruction chunks."""

  def test_sources_contribute_to_their_verifier_lists(self):
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "Direct FINAL_RESPONSE rubric",
                    "rubric_verifier": "FINAL_RESPONSE",
                    "applicable": True,
                },
            ],
        },
    }
    developer_instructions = [
        {
            "instruction": "Check the folder first.",
            "rubrics": [
                {
                    "rubric": "DevChunk TRACE rubric",
                    "rubric_verifier": "TRACE",
                    "applicable": True,
                },
                {
                    "rubric": "DevChunk DB rubric",
                    "rubric_verifier": "DB",
                    "applicable": True,
                },
            ],
        },
        # A chunk without rubrics contributes nothing.
        {"instruction": "Be brief."},
    ]

    rubric_map = transform_rubrics_from_sample(dataset, developer_instructions)

    self.assertEqual(rubric_map["TRACE"], ["DevChunk TRACE rubric : TRACE"])
    self.assertEqual(rubric_map["DB"], ["DevChunk DB rubric : DB"])
    self.assertEqual(
        rubric_map["FINAL_RESPONSE"],
        ["Direct FINAL_RESPONSE rubric : FINAL_RESPONSE"],
    )

  def test_repeated_rubrics_are_deduplicated_by_verifier_and_text(self):
    """Repeats collapse, while the same text for another verifier remains."""
    dataset = {
        "verification": {
            "rubrics": [
                {
                    "rubric": "Use the approved subject",
                    "rubric_verifier": "TRACE",
                    "applicable": True,
                },
                {
                    "rubric": "Use the approved subject",
                    "rubric_verifier": "DB",
                    "applicable": True,
                },
            ]
        }
    }
    developer_instructions = [{
        "applicable": True,
        "rubrics": [{
            "rubric": "Use the approved subject",
            "rubric_verifier": "TRACE",
            "applicable": True,
        }],
    }]

    rubric_map = transform_rubrics_from_sample(dataset, developer_instructions)

    self.assertEqual(rubric_map["TRACE"], ["Use the approved subject : TRACE"])
    self.assertEqual(rubric_map["DB"], ["Use the approved subject : DB"])

  def test_inapplicable_chunk_excludes_its_rubrics(self):
    developer_instructions = [
        {
            "applicable": False,
            "rubrics": [{
                "rubric": "Never expose the private field",
                "rubric_verifier": "TRACE",
                "applicable": True,
            }],
        },
        # A later repeat cannot bring back a rubric excluded with its chunk.
        {
            "applicable": True,
            "rubrics": [{
                "rubric": "Never expose the private field",
                "rubric_verifier": "TRACE",
                "applicable": True,
            }],
        },
    ]

    rubric_map = transform_rubrics_from_sample({}, developer_instructions)

    self.assertEqual(rubric_map["TRACE"], [])


if __name__ == "__main__":
  unittest.main()
