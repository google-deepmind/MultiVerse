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

"""Tests for the database evaluator in multiverse.verification.evaluator."""

import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.verification.evaluator import Evaluator
from multiverse.verification.prompt_templates import SimplePromptTemplate


class TestEvaluatorInstructionInjection(unittest.TestCase):

  @patch("multiverse.verification.evaluator.ModelFactory")
  def test_instruction_injection_database(self, mock_model_factory):
    # Setup
    mock_llm = MagicMock()
    mock_model_factory.get_llm.return_value = mock_llm

    # Template expecting developer_instruction
    database_template = SimplePromptTemplate(
        "Query: {query_text} Instruction: {developer_instruction} DB:"
        " {model_diff}"
    )

    evaluator = Evaluator(database_prompt_template=database_template)

    # Mock _invoke_llm
    evaluator._invoke_llm = MagicMock(return_value="Valid Response")

    instruction = "IMPORTANT_INSTRUCTION"
    model_data = {
        "query": "test query",
        "case_description": "test case",
        "trajectory": "test logs",
        "rubrics": "test rubrics",
        "developer_instruction_text": instruction,
        "initial_db_state": {"a": 1},
        "final_db_state": {"a": 2},
        "gold_db_diff": {},
    }

    # Act
    evaluator.evaluate_model_data(model_data)

    # Assert
    self.assertEqual(evaluator._invoke_llm.call_count, 1)

    # Check if one of the calls contains the instruction
    found_instruction = False
    for call in evaluator._invoke_llm.call_args_list:
      prompt_str = call[0][0]
      if instruction in prompt_str:
        found_instruction = True
        break

    self.assertTrue(
        found_instruction, "Instruction not found in any LLM call prompt"
    )

  def test_database_evaluator_installs_and_restores_absolute_deadline(self):
    evaluator = Evaluator.__new__(Evaluator)
    evaluator._api_error_occurred = False
    evaluator._verifier_deadline = 17.0
    evaluator.evaluate_database_level = MagicMock(return_value="verdict")

    with patch(
        "multiverse.verification.evaluator.deadline_after", return_value=23.0
    ):
      result = evaluator._run_database_evaluation_with_timeout(
          "query", {}, {}, "rubric", "instruction"
      )

    self.assertEqual(result, "verdict")
    evaluator.evaluate_database_level.assert_called_once_with(
        "query", {}, {}, "rubric", "instruction"
    )
    self.assertEqual(evaluator._verifier_deadline, 17.0)
