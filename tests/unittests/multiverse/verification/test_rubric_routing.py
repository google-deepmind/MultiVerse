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

"""Tests for how the Evaluator routes rubrics to the verifiers."""

import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.verification.evaluator import Evaluator
from multiverse.verification.prompt_templates import SimplePromptTemplate


class TestRubricRouting(unittest.TestCase):

  @patch("multiverse.verification.evaluator.ModelFactory")
  def test_database_evaluator_receives_only_db_rubrics(
      self, mock_model_factory
  ):
    mock_model_factory.get_llm.return_value = MagicMock()
    evaluator = Evaluator(
        database_prompt_template=SimplePromptTemplate("DB: {rubrics}")
    )
    evaluator.evaluate_database_level = MagicMock(
        return_value="Evaluation: CORRECT_CHANGES"
    )

    evaluator.evaluate_model_data({
        "query": "test query",
        "trajectory": "test logs",
        "rubrics": {
            "TRACE": ["TRACE_RULE_1", "TRACE_RULE_2"],
            "DB": ["DB_RULE_1"],
            "FINAL_RESPONSE": [],
        },
        "initial_db_state": {"a": 1},
        "final_db_state": {"a": 2},
        "gold_db_diff": {},
    })

    call_args = evaluator.evaluate_database_level.call_args
    self.assertIsNotNone(call_args)
    db_rubrics = call_args.args[3]
    self.assertIn("DB_RULE_1", db_rubrics)
    self.assertNotIn("TRACE_RULE_1", db_rubrics)
    self.assertNotIn("TRACE_RULE_2", db_rubrics)

  @patch("multiverse.verification.evaluator.ModelFactory")
  def test_missing_rubrics_passes_empty_db_rubrics(self, mock_model_factory):
    mock_model_factory.get_llm.return_value = MagicMock()
    evaluator = Evaluator(
        database_prompt_template=SimplePromptTemplate("DB: {rubrics}")
    )
    evaluator.evaluate_database_level = MagicMock(
        return_value="Evaluation: CORRECT_CHANGES"
    )

    evaluator.evaluate_model_data({
        "query": "test query",
        "trajectory": "test logs",
        "initial_db_state": {"a": 1},
        "final_db_state": {"a": 2},
        "gold_db_diff": {},
    })

    self.assertEqual(evaluator.evaluate_database_level.call_args.args[3], "")

  @patch("multiverse.verification.evaluator.ModelFactory")
  def test_complete_structured_rubrics_own_instruction_evaluation(
      self, mock_model_factory
  ):
    mock_model_factory.get_llm.return_value = MagicMock()
    evaluator = Evaluator(
        database_prompt_template=SimplePromptTemplate("DB: {rubrics}")
    )
    evaluator.evaluate_database_level = MagicMock(
        return_value="Evaluation: CORRECT_CHANGES"
    )

    evaluator.evaluate_model_data({
        "query": "reply with the chosen date",
        "developer_instruction_text": "Do not introduce new logistics.",
        "developer_instructions": [{
            "applicable": True,
            "instruction": "Do not introduce new logistics.",
            "rubrics": [{
                "applicable": True,
                "rubric": "The reply does not contain May 17.",
                "rubric_verifier": "DB",
            }],
        }],
        "rubrics": {
            "TRACE": [],
            "DB": ["The reply does not contain May 17."],
            "FINAL_RESPONSE": [],
        },
        "initial_db_state": {"mail": {"thread": "2:00 and roast"}},
        "final_db_state": {"mail": {"reply": "See you at 2:00"}},
        "gold_db_diff": {},
    })

    call_args = evaluator.evaluate_database_level.call_args.args
    self.assertEqual(call_args[3], "The reply does not contain May 17.")
    self.assertEqual(call_args[4], "")

  @patch("multiverse.verification.evaluator.ModelFactory")
  def test_incomplete_structured_rubrics_keep_instruction_fallback(
      self, mock_model_factory
  ):
    mock_model_factory.get_llm.return_value = MagicMock()
    evaluator = Evaluator(
        database_prompt_template=SimplePromptTemplate("DB: {rubrics}")
    )
    evaluator.evaluate_database_level = MagicMock(
        return_value="Evaluation: CORRECT_CHANGES"
    )

    evaluator.evaluate_model_data({
        "query": "example task",
        "developer_instruction_text": "PRESERVE_THIS_FALLBACK",
        "developer_instructions": [{
            "applicable": True,
            "instruction": "PRESERVE_THIS_FALLBACK",
            "rubrics": [],
        }],
        "rubrics": {"TRACE": [], "DB": [], "FINAL_RESPONSE": []},
        "initial_db_state": {"a": 1},
        "final_db_state": {"a": 2},
        "gold_db_diff": {},
    })

    self.assertEqual(
        evaluator.evaluate_database_level.call_args.args[4],
        "PRESERVE_THIS_FALLBACK",
    )


if __name__ == "__main__":
  unittest.main()
