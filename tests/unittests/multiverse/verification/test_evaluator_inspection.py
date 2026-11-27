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

"""Tests for inspection evaluation in multiverse.verification.evaluator."""

import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse.verification.evaluator import Evaluator


class TestEvaluatorInspection(unittest.TestCase):

  @patch("multiverse.verification.evaluator.ModelFactory.get_llm")
  def test_evaluate_inspection_formats_prompt_and_invokes_model(
      self, mock_get_llm
  ):
    # The inspection (golden-answer) verifier lives on the Evaluator and
    # runs on the verifier model in the post-hoc evaluation phase.
    mock_get_llm.return_value = MagicMock()
    evaluator = Evaluator(model_name="test_verifier_model")
    evaluator._invoke_llm = MagicMock(return_value="Inspection Response")

    with patch(
        "multiverse.verification.evaluator.FINAL_RESPONSE_VERIFIER_PROMPT"
    ) as mock_prompt_template:
      mock_prompt_template.format.return_value = "Formatted Prompt"

      result = evaluator.evaluate_inspection(
          query_text="test question",
          candidate_response="Candidate Answer",
          correct_response="correct answer",
          developer_instruction="Always state the source.",
          rubrics="Include the invoice total.",
      )

      # The prompt is formatted with the live inspection inputs...
      call_kwargs = mock_prompt_template.format.call_args[1]
      self.assertEqual(call_kwargs.get("query_text"), "test question")
      self.assertEqual(
          call_kwargs.get("candidate_response"), "Candidate Answer"
      )
      self.assertEqual(call_kwargs.get("correct_response"), "correct answer")
      self.assertEqual(
          call_kwargs.get("developer_instruction"), "Always state the source."
      )
      self.assertEqual(call_kwargs.get("rubrics"), "Include the invoice total.")

      # ...and dispatched to the evaluator model via _invoke_llm.
      evaluator._invoke_llm.assert_called_once_with("Formatted Prompt")
      self.assertEqual(result, "Inspection Response")


if __name__ == "__main__":
  unittest.main()
