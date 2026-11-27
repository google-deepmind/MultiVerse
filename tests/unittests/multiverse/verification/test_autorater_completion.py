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

"""Regression tests for deterministic autorater completion semantics."""

from datetime import date
import json
import os
import tempfile
from unittest.mock import MagicMock
from unittest.mock import patch

import httpx
import openai
import pytest

from multiverse.results.state import classify_result_state
from multiverse.verification.diff_calculator import DiffCalculator
from multiverse.verification.evaluator import _collapse_shared_database_alias_entries
from multiverse.verification.evaluator import _project_list_changes_for_verifier
from multiverse.verification.evaluator import Evaluator
from multiverse.verification.evaluator import format_database_diff_for_verifier
from multiverse.verification.score_outputs import AUTORATER_DIMENSION_STATUS
from multiverse.verification.score_outputs import AUTORATER_MARKER
from multiverse.verification.score_outputs import DIMENSION_ERROR
from multiverse.verification.score_outputs import DIMENSION_NOT_APPLICABLE
from multiverse.verification.score_outputs import DIMENSION_SCORED
from multiverse.verification.score_outputs import has_autorater_outputs
from multiverse.verification.scoring import _run_autoraters_inplace
from multiverse.verification.scoring import _run_autoraters_voting_inplace
from multiverse.verification.scoring import autorater_dimension_status
from multiverse.verification.scoring import expected_autorater_dimensions
from multiverse.verification.scoring import run_autoraters


def _applicable_rubric():
  return {
      "developer_instructions": [{
          "instruction": "Do X",
          "rubrics": [{"rubric": "X is done", "applicable": True}],
      }]
  }


def _scored_pass(include_rubrics=False):

  def populate(eval_data, *args, **kwargs):
    eval_data["autorater_dblevel_result"] = "db rationale"
    eval_data["autorater_dblevel_outcome"] = True
    if include_rubrics:
      eval_data["autorater_rubrics_result"] = "rubric rationale"
      eval_data["autorater_rubrics_outcome"] = True
    return True

  return populate


def _dispatch(side_effects):
  calls = iter(side_effects)

  def run(*args, **kwargs):
    return next(calls)(*args, **kwargs)

  return run


@pytest.mark.parametrize("retry_first_vote", [False, True])
def test_votes_reuse_computed_diff_with_fresh_evaluators(retry_first_vote):
  data = {
      "query": "Change the value",
      "model_logs": [],
      "initial_db_state": {"value": 1},
      "final_db_state": {"value": 2},
      "gold_diff": [],
      "db_diff": "stale persisted diff",
  }
  expected_diff = [{"path": ["value"], "d1_content": 1, "d2_content": 2}]
  evaluators = []

  def fresh_evaluator(*_args, **_kwargs):
    evaluator = Evaluator.__new__(Evaluator)
    evaluator.diff_calculator = DiffCalculator()
    evaluator._api_error_occurred = False
    evaluator._unscorable_reason = None
    verdict = (
        "Unparseable verdict"
        if retry_first_vote and not evaluators
        else "Evaluation: CORRECT_CHANGES"
    )
    evaluator._run_database_evaluation_with_timeout = MagicMock(
        return_value=verdict
    )
    evaluators.append(evaluator)
    return evaluator

  with (
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          side_effect=fresh_evaluator,
      ),
      patch.object(
          DiffCalculator,
          "calculate_database_diff",
          wraps=DiffCalculator.calculate_database_diff,
      ) as diff,
      patch(
          "multiverse.verification.log_formatter.LogFormatter.format_logs"
      ) as format_logs,
  ):
    assert _run_autoraters_voting_inplace(data, "m")

  diff.assert_called_once_with({"value": 1}, {"value": 2})
  format_logs.assert_not_called()
  assert len(evaluators) == 3 + retry_first_vote
  assert len(data["autorater_votes"]) == 3
  assert json.loads(data["db_diff"]) == expected_diff
  for evaluator in evaluators:
    call = evaluator._run_database_evaluation_with_timeout
    call.assert_called_once()
    assert call.call_args.args[1] == expected_diff


class _DatabasePassEvaluator:
  _api_error_occurred = False
  _unscorable_reason = None

  def evaluate_model_data(self, model_data, *, model_diff=None):
    return {
        "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
        "autorater_dblevel_outcome": True,
    }


class _DatabaseContextLimitEvaluator:
  _api_error_occurred = True
  _unscorable_reason = None
  _unresolved_failure = {
      "error_kind": "verifier_context_limit",
      "provider": "google",
      "reason": "verifier input exceeded the model context limit",
      "exception_type": "GeminiWorkerRemoteError",
  }

  def evaluate_model_data(self, model_data, *, model_diff=None):
    return {
        "autorater_dblevel_result": (
            "Error: Database exceeds the maximum number of tokens allowed"
            " for evaluation"
        )
    }


def test_shared_drive_aliases_are_deduplicated_only_when_exact():
  same = {
      "path": ["gridwell_drive", "users", "me", "x"],
      "d1_content": 1,
      "d2_content": 2,
  }
  sheets_alias = {**same, "path": ["gridwell_sheets", "users", "me", "x"]}
  slides_alias = {**same, "path": ["gridwell_slides", "users", "me", "x"]}
  docs_distinct = {
      **same,
      "path": ["gridwell_docs", "users", "me", "x"],
      "d2_content": 3,
  }
  docs_with_extra_evidence = {
      **same,
      "path": ["gridwell_docs", "users", "me", "x"],
      "source": "docs-only",
  }
  unrelated = {**same, "path": ["gridwell_mail", "users", "me", "x"]}

  assert _collapse_shared_database_alias_entries([
      same,
      sheets_alias,
      slides_alias,
      docs_distinct,
      docs_with_extra_evidence,
      unrelated,
  ]) == [same, docs_distinct, docs_with_extra_evidence, unrelated]


def test_debranded_shared_drive_aliases_are_deduplicated_when_exact():
  same = {
      "path": ["gridwell_drive", "users", "me", "x"],
      "d1_content": 1,
      "d2_content": 2,
  }
  docs_alias = {
      **same,
      "path": ["gridwell_docs", "users", "me", "x"],
  }
  sheets_alias = {
      **same,
      "path": ["gridwell_sheets", "users", "me", "x"],
  }
  slides_alias = {
      **same,
      "path": ["gridwell_slides", "users", "me", "x"],
  }

  assert _collapse_shared_database_alias_entries([
      same,
      docs_alias,
      sheets_alias,
      slides_alias,
  ]) == [same]


def test_shared_database_alias_collapse_keeps_non_json_lookalikes():
  dated = {
      "path": ["gridwell_drive", "files", "created"],
      "d1_content": date(2026, 8, 1),
      "d2_content": None,
  }
  dated_string = {
      **dated,
      "path": ["gridwell_docs", "files", "created"],
      "d1_content": "2026-08-01",
  }
  tuple_value = {
      "path": ["gridwell_drive", "files", "coordinates"],
      "d1_content": (1, 2),
      "d2_content": None,
  }
  list_value = {
      **tuple_value,
      "path": ["gridwell_docs", "files", "coordinates"],
      "d1_content": [1, 2],
  }

  assert _collapse_shared_database_alias_entries([
      dated,
      dated_string,
      tuple_value,
      list_value,
  ]) == [dated, dated_string, tuple_value, list_value]


def test_list_tail_projection_exposes_only_appended_rows_without_mutation():
  unchanged = [{"id": index, "body": "x" * 100} for index in range(340)]
  appended = {"id": "spaces/tRellPromoSpace001/messages/1", "body": "brief"}
  entry = {
      "path": ["gridwell_chat", "Message"],
      "d1_content": unchanged,
      "d2_content": [*unchanged, appended],
  }
  original_json = json.dumps(entry, sort_keys=True)

  projected = _project_list_changes_for_verifier([entry])

  assert projected == [{
      "path": ["gridwell_chat", "Message", 340],
      "d1_content": "<MISSING_IN_D1>",
      "d2_content": appended,
  }]
  assert json.dumps(entry, sort_keys=True) == original_json
  assert len(json.dumps(projected)) < len(original_json) // 100


def test_list_projection_preserves_deletion_and_small_edit_fallback():
  rows = [{"id": 1}, {"id": 2}, {"id": 3}]
  deleted_tail = {
      "path": ["service", "rows"],
      "d1_content": rows,
      "d2_content": rows[:2],
  }
  reordered = {
      "path": ["service", "rows"],
      "d1_content": rows,
      "d2_content": [rows[1], rows[0], rows[2]],
  }
  replaced = {
      "path": ["service", "rows"],
      "d1_content": rows,
      "d2_content": [rows[0], {"id": 20}, rows[2]],
  }

  assert _project_list_changes_for_verifier([deleted_tail]) == [{
      "path": ["service", "rows", 2],
      "d1_content": {"id": 3},
      "d2_content": "<MISSING_IN_D2>",
  }]
  assert _project_list_changes_for_verifier([reordered, replaced]) == [
      reordered,
      {
          "path": ["service", "rows", 1],
          "d1_content": {"id": 2},
          "d2_content": {"id": 20},
      },
  ]


def test_list_tail_projection_does_not_hide_json_type_changes():
  integer_to_boolean_then_append = {
      "path": ["service", "rows"],
      "d1_content": [{"enabled": 1}],
      "d2_content": [{"enabled": True}, {"id": "new"}],
  }
  float_to_integer_then_append = {
      "path": ["service", "rows"],
      "d1_content": [{"value": 0.0}],
      "d2_content": [{"value": 0}, {"id": "new"}],
  }

  assert _project_list_changes_for_verifier(
      [integer_to_boolean_then_append, float_to_integer_then_append]
  ) == [integer_to_boolean_then_append, float_to_integer_then_append]


def test_list_projection_exposes_equal_length_changed_row_with_identity():
  rows = [
      {"number": index, "title": f"PR {index}", "body": "x" * 200}
      for index in range(45)
  ]
  changed = {**rows[44], "state": "closed", "merged": True}
  entry = {
      "path": ["githut", "PullRequests"],
      "d1_content": rows,
      "d2_content": [*rows[:44], changed],
  }

  projected = _project_list_changes_for_verifier([entry])

  assert projected == [{
      "path": ["githut", "PullRequests", 44],
      "d1_content": rows[44],
      "d2_content": changed,
  }]
  assert projected[0]["d1_content"]["number"] == 44
  assert len(json.dumps(projected)) < len(json.dumps(entry)) // 10


def _hazard_document_content(mitigation: str):
  """Small, shape-faithful Google Docs table fixture from the live failure."""
  content = []
  for section_index in range(22):
    if section_index != 10:
      content.append({
          "elementId": f"section-{section_index}",
          "text": f"unchanged section {section_index} " + "x" * 200,
          "table": None,
      })
      continue

    table_rows = []
    for row_index in range(13):
      table_cells = []
      for column_index in range(8):
        text = (
            mitigation
            if (row_index, column_index) == (7, 6)
            else f"unchanged cell {row_index}:{column_index} " + "y" * 100
        )
        table_cells.append({
            "content": [{
                "elementId": f"cell-{row_index}-{column_index}",
                "text": text,
                "table": None,
            }],
            "tableCellStyle": None,
        })
      table_rows.append({
          "tableCells": table_cells,
          "tableRowStyle": None,
      })
    content.append({
        "elementId": "hazard-table",
        "text": None,
        "table": {
            "rows": 13,
            "columns": 8,
            "tableRows": table_rows,
        },
    })
  return content


def test_list_projection_exposes_nested_hazard_table_text():
  before_text = "Steward-to-attendee currently at 1:250"
  after_text = f"{before_text} (still recruiting)"
  entry = {
      "path": [
          "gridwell_drive",
          "users",
          "me",
          "files",
          "gdoc-hs-risk-assessment-2026",
          "content",
      ],
      "d1_content": _hazard_document_content(before_text),
      "d2_content": _hazard_document_content(after_text),
  }
  original_json = json.dumps(entry, sort_keys=True)

  projected = _project_list_changes_for_verifier([entry])

  assert projected == [{
      "path": [
          *entry["path"],
          10,
          "table",
          "tableRows",
          7,
          "tableCells",
          6,
          "content",
          0,
          "text",
      ],
      "d1_content": before_text,
      "d2_content": after_text,
  }]
  assert json.dumps(entry, sort_keys=True) == original_json
  assert len(json.dumps(projected)) < len(original_json) // 50


def test_nested_projection_falls_back_at_structural_parent():
  unchanged = "unchanged identity context " + "x" * 500
  dict_shape_changed = {
      "path": ["service", "rows"],
      "d1_content": [{
          "id": "row-1",
          "unchanged": unchanged,
          "payload": {"status": "draft"},
      }],
      "d2_content": [{
          "id": "row-1",
          "unchanged": unchanged,
          "payload": {"status": "draft", "owner": "Mara"},
      }],
  }
  list_shape_changed = {
      "path": ["service", "rows"],
      "d1_content": [{
          "id": "row-1",
          "unchanged": unchanged,
          "payload": {"items": [{"id": 1}], "note": unchanged},
      }],
      "d2_content": [{
          "id": "row-1",
          "unchanged": unchanged,
          "payload": {
              "items": [{"id": 1}, {"id": 2}],
              "note": unchanged,
          },
      }],
  }

  assert _project_list_changes_for_verifier([dict_shape_changed]) == [{
      "path": ["service", "rows", 0, "payload"],
      "d1_content": {"status": "draft"},
      "d2_content": {"status": "draft", "owner": "Mara"},
  }]
  assert _project_list_changes_for_verifier([list_shape_changed]) == [{
      "path": ["service", "rows", 0, "payload", "items"],
      "d1_content": [{"id": 1}],
      "d2_content": [{"id": 1}, {"id": 2}],
  }]


def test_nested_projection_preserves_exact_json_scalar_types():
  unchanged = "x" * 1000
  entry = {
      "path": ["service", "rows"],
      "d1_content": [{
          "id": "typed-row",
          "payload": {
              "integer": 1,
              "number": 1.0,
              "zero": -0.0,
              "unchanged": unchanged,
          },
      }],
      "d2_content": [{
          "id": "typed-row",
          "payload": {
              "integer": True,
              "number": 1,
              "zero": 0.0,
              "unchanged": unchanged,
          },
      }],
  }

  assert _project_list_changes_for_verifier([entry]) == [
      {
          "path": ["service", "rows", 0, "payload", "integer"],
          "d1_content": 1,
          "d2_content": True,
      },
      {
          "path": ["service", "rows", 0, "payload", "number"],
          "d1_content": 1.0,
          "d2_content": 1,
      },
      {
          "path": ["service", "rows", 0, "payload", "zero"],
          "d1_content": -0.0,
          "d2_content": 0.0,
      },
  ]


def test_list_projection_preserves_middle_insertion():
  entry = {
      "path": ["service", "rows"],
      "d1_content": [
          {"id": 1, "body": "x" * 100},
          {"id": 2, "body": "x" * 100},
          {"id": 3, "body": "x" * 100},
      ],
      "d2_content": [
          {"id": 1, "body": "x" * 100},
          {"id": "new"},
          {"id": 2, "body": "x" * 100},
          {"id": 3, "body": "x" * 100},
      ],
  }

  assert _project_list_changes_for_verifier([entry]) == [{
      "path": ["service", "rows", 1],
      "d1_content": "<MISSING_IN_D1>",
      "d2_content": {"id": "new"},
  }]


def test_list_projection_keeps_entries_with_unknown_metadata():
  entry = {
      "path": ["service", "rows"],
      "d1_content": [{"id": 1}],
      "d2_content": [{"id": 1}, {"id": 2}],
      "source": "reference",
  }

  assert _project_list_changes_for_verifier([entry]) == [entry]


def test_list_projection_keeps_ambiguous_unequal_mixed_edit():
  entry = {
      "path": ["service", "rows"],
      "d1_content": [{"id": 1}, {"id": 2}, {"id": 3}],
      "d2_content": [{"id": 1}, {"id": "new"}, {"id": 20}, {"id": 3}],
  }

  assert _project_list_changes_for_verifier([entry]) == [entry]


def test_list_projection_keeps_non_json_and_expanding_candidates():
  non_json = {
      "path": ["service", "rows"],
      "d1_content": [],
      "d2_content": [{"not_json": object()}],
  }
  reversed_rows = {
      "path": ["service", "rows"],
      "d1_content": list(range(1000)),
      "d2_content": list(reversed(range(1000))),
  }

  projected = _project_list_changes_for_verifier([non_json, reversed_rows])

  assert projected[0] is non_json
  assert projected[1] is reversed_rows


def test_list_projection_rejects_python_types_that_look_like_json():
  tuple_row = {
      "path": ["service", "rows"],
      "d1_content": [(1,), {"id": "old"}],
      "d2_content": [[1], {"id": "new"}],
  }
  non_string_key = {
      "path": ["service", "rows"],
      "d1_content": [{1: "same"}, {"id": "old"}],
      "d2_content": [{"1": "same"}, {"id": "new"}],
  }

  assert _project_list_changes_for_verifier([tuple_row, non_string_key]) == [
      tuple_row,
      non_string_key,
  ]


def test_list_projection_keeps_subclassed_and_recursive_python_containers():
  class ListSubclass(list):
    pass

  recursive = []
  recursive.append(recursive)
  subclassed = {
      "path": ["service", "rows"],
      "d1_content": [],
      "d2_content": [ListSubclass([1])],
  }
  cyclic = {
      "path": ["service", "rows"],
      "d1_content": [],
      "d2_content": [recursive],
  }

  projected = _project_list_changes_for_verifier([subclassed, cyclic])

  assert projected[0] is subclassed
  assert projected[1] is cyclic


def test_verifier_diff_formatter_preserves_scalar_json_strings():
  assert format_database_diff_for_verifier("null") == "null"
  assert format_database_diff_for_verifier("true") == "true"
  assert format_database_diff_for_verifier('"value"') == '"value"'


def test_database_verifier_prompt_projects_model_and_golden_list_appends():
  evaluator = Evaluator.__new__(Evaluator)
  evaluator.database_prompt = MagicMock()
  evaluator.database_prompt.format.return_value = "prompt"
  evaluator.multiturn_info = ""
  evaluator._invoke_llm = MagicMock(return_value="Evaluation: CORRECT_CHANGES")
  rows = [{"id": index, "body": "historical"} for index in range(340)]
  model_new = {"id": "model-new"}
  gold_new = {"id": "gold-new"}

  result = evaluator.evaluate_database_level(
      "q",
      [{
          "path": ["chat", "messages"],
          "d1_content": rows,
          "d2_content": [*rows, model_new],
      }],
      [{
          "path": ["chat", "messages"],
          "d1_content": rows,
          "d2_content": [*rows, gold_new],
      }],
  )

  prompt_inputs = evaluator.database_prompt.format.call_args.kwargs
  assert result == "Evaluation: CORRECT_CHANGES"
  assert json.loads(prompt_inputs["model_diff"]) == [{
      "path": ["chat", "messages", 340],
      "d1_content": "<MISSING_IN_D1>",
      "d2_content": model_new,
  }]
  assert json.loads(prompt_inputs["golden_diff"]) == [{
      "path": ["chat", "messages", 340],
      "d1_content": "<MISSING_IN_D1>",
      "d2_content": gold_new,
  }]
  assert len(prompt_inputs["model_diff"]) < 300
  assert "historical" not in prompt_inputs["model_diff"]


def test_context_limit_is_typed_unresolved_not_a_false_verdict():
  data = {
      "query": "q",
      "model_logs": [],
      "initial_db_state": {},
      "final_db_state": {},
      "gold_diff": [],
  }
  failure = {}
  with (
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          return_value=_DatabaseContextLimitEvaluator(),
      ),
      patch(
          "multiverse.verification.log_formatter.LogFormatter.format_logs",
          return_value={"logs": "trace"},
      ),
  ):
    assert not _run_autoraters_inplace(data, "m", failure_details=failure)

  assert failure == _DatabaseContextLimitEvaluator._unresolved_failure
  assert "autorater_dblevel_outcome" not in data


def test_openrouter_verifier_401_records_typed_unresolved_provider():
  evaluator = Evaluator.__new__(Evaluator)
  evaluator.model_name = "kimi_k3"
  evaluator._api_error_occurred = False
  evaluator._unresolved_failure = None
  request = httpx.Request(
      "POST", "https://openrouter.ai/api/v1/chat/completions"
  )
  response = httpx.Response(401, request=request, json={"error": {}})
  error = openai.AuthenticationError(
      "opaque", response=response, body=response.json()
  )

  assert evaluator._classify_llm_error(error) == "LLM_API_ERROR"
  assert evaluator._api_error_occurred is True
  assert evaluator._unresolved_failure == {
      "error_kind": "authentication",
      "provider": "openrouter",
      "reason": "verifier provider failure (authentication, HTTP 401)",
      "exception_type": "AuthenticationError",
      "http_status": 401,
  }


def test_empty_database_verifier_response_is_not_retried_outside_policy():
  """A successful-but-empty response is one contract failure.  Transport
  retries belong to invoke_with_retry; the evaluator must not secretly make
  dozens of additional paid calls."""
  evaluator = Evaluator.__new__(Evaluator)
  evaluator.database_prompt = MagicMock()
  evaluator.database_prompt.format.return_value = "prompt"
  evaluator.multiturn_info = ""
  evaluator._invoke_llm = MagicMock(return_value="")

  assert evaluator.evaluate_database_level("q", {}, {}) == ""
  evaluator._invoke_llm.assert_called_once_with("prompt")


def test_expected_dimensions_are_input_driven():
  base = {"query": "q"}
  assert expected_autorater_dimensions(base) == ("dblevel",)

  with_optional = {
      **base,
      **_applicable_rubric(),
      "reference_response": "gold",
  }
  assert expected_autorater_dimensions(with_optional) == (
      "dblevel",
      "inspection",
      "rubrics",
  )

  non_applicable = {
      **base,
      "developer_instructions": [
          {
              "rubrics": [
                  {"rubric": "disabled", "applicable": False},
                  {"rubric": "", "applicable": True},
              ]
          },
          {
              "applicable": False,
              "rubrics": [{"rubric": "disabled by parent"}],
          },
      ],
  }
  assert expected_autorater_dimensions(non_applicable) == ("dblevel",)

  implicit_applicable = {
      **base,
      "developer_instructions": [
          {"rubrics": [{"rubric": "applicable by default"}]}
      ],
  }
  assert expected_autorater_dimensions(implicit_applicable) == (
      "dblevel",
      "rubrics",
  )


def test_missing_applicable_output_is_error_not_na():
  data = {"query": "q", **_applicable_rubric()}
  assert autorater_dimension_status(data) == {
      "dblevel": DIMENSION_ERROR,
      "inspection": DIMENSION_NOT_APPLICABLE,
      "rubrics": DIMENSION_ERROR,
  }


def test_voting_rejects_rubric_absent_from_every_vote():
  data = {"query": "q", **_applicable_rubric()}
  with patch(
      "multiverse.verification.scoring._run_autoraters_inplace",
      side_effect=_dispatch([_scored_pass(), _scored_pass(), _scored_pass()]),
  ):
    ok = _run_autoraters_voting_inplace(data, "m")

  assert not ok
  assert data[AUTORATER_DIMENSION_STATUS]["dblevel"] == DIMENSION_ERROR
  assert data[AUTORATER_DIMENSION_STATUS]["rubrics"] == DIMENSION_ERROR
  assert "autorater_dblevel_outcome" not in data
  assert "autorater_votes" not in data
  assert AUTORATER_MARKER not in data


def test_valid_task_without_applicable_rubric_scores_with_explicit_na():
  data = {
      "query": "q",
      "developer_instructions": [
          {"rubrics": [{"rubric": "disabled", "applicable": False}]}
      ],
  }
  with patch(
      "multiverse.verification.scoring._run_autoraters_inplace",
      side_effect=_dispatch([_scored_pass(), _scored_pass(), _scored_pass()]),
  ):
    ok = _run_autoraters_voting_inplace(data, "m")

  assert ok
  assert data[AUTORATER_DIMENSION_STATUS] == {
      "dblevel": DIMENSION_SCORED,
      "inspection": DIMENSION_NOT_APPLICABLE,
      "rubrics": DIMENSION_NOT_APPLICABLE,
  }


def test_single_pass_does_not_call_rubric_rater_when_not_applicable():
  data = {
      "query": "q",
      "model_logs": [],
      "initial_db_state": {},
      "final_db_state": {},
      "gold_diff": [],
      "developer_instructions": [
          {"rubrics": [{"rubric": "disabled", "applicable": False}]}
      ],
  }
  with (
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          return_value=_DatabasePassEvaluator(),
      ),
      patch(
          "multiverse.verification.log_formatter.LogFormatter.format_logs",
          return_value={"logs": "trace"},
      ),
      patch(
          "multiverse.verification.scoring.evaluate_instruction_following_rubrics"
      ) as mock_rubric,
  ):
    assert _run_autoraters_inplace(data, "m")
  mock_rubric.assert_not_called()


def test_single_pass_rejects_missing_applicable_rubric_verdict():
  data = {
      "query": "q",
      "model_logs": [],
      "initial_db_state": {},
      "final_db_state": {},
      "gold_diff": [],
      **_applicable_rubric(),
  }
  with (
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          return_value=_DatabasePassEvaluator(),
      ),
      patch(
          "multiverse.verification.log_formatter.LogFormatter.format_logs",
          return_value={"logs": "trace"},
      ),
      patch(
          "multiverse.verification.scoring.evaluate_instruction_following_rubrics",
          return_value=(None, True),
      ),
  ):
    assert not _run_autoraters_inplace(data, "m")


def test_failed_scoring_persists_status_only_and_retries_scoring():
  with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "S1.json")
    payload = {
        "sample_id": "S1",
        "model_name": "m",
        "query": "q",
        "final_assertion_outcome": False,
        "model_logs": [{"type": "ai", "data": {"content": "attempt"}}],
        **_applicable_rubric(),
    }
    with open(path, "w") as f:
      json.dump(payload, f)

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=_dispatch([_scored_pass(), _scored_pass(), _scored_pass()]),
    ):
      assert not run_autoraters(path, verifier_model="rater")

    with open(path) as f:
      saved = json.load(f)

  assert saved[AUTORATER_DIMENSION_STATUS]["rubrics"] == DIMENSION_ERROR
  assert not has_autorater_outputs(saved)
  assert not any(
      key.startswith("autorater_") and key != AUTORATER_DIMENSION_STATUS
      for key in saved
  )
  assert classify_result_state(saved) == "inputs_only"


def test_scored_file_without_parsed_outcome_is_not_reusable():
  incomplete = {
      "scored_at": "2026-07-01T00:00:00Z",
      "autorater_dblevel_result": "rationale without parsed outcome",
      "final_assertion_outcome": False,
      "model_logs": [{"type": "ai", "data": {"content": "attempt"}}],
  }
  assert classify_result_state(incomplete) == "inputs_only"

  complete = {
      **incomplete,
      "autorater_dblevel_outcome": False,
  }
  assert classify_result_state(complete) == "scored"
  assert (
      classify_result_state(complete, require_valid_scoring_stamp=True)
      == "inputs_only"
  )


def test_unexpected_scorer_exception_persists_retryable_status_only():
  with tempfile.TemporaryDirectory() as td:
    path = os.path.join(td, "S1.json")
    with open(path, "w") as f:
      json.dump(
          {
              "sample_id": "S1",
              "model_name": "m",
              "query": "q",
              "final_assertion_outcome": False,
              "model_logs": [{"type": "ai", "data": {"content": "attempt"}}],
          },
          f,
      )

    failure = {}
    with patch(
        "multiverse.verification.scoring._run_autoraters_voting_inplace",
        side_effect=RuntimeError("model factory unavailable"),
    ):
      assert not run_autoraters(
          path, verifier_model="rater", failure_details=failure
      )

    with open(path) as f:
      saved = json.load(f)

  assert saved[AUTORATER_DIMENSION_STATUS]["dblevel"] == DIMENSION_ERROR
  assert not has_autorater_outputs(saved)
  assert classify_result_state(saved) == "inputs_only"
  assert failure == {
      "error_kind": "scorer_exception",
      "reason": "RuntimeError: model factory unavailable",
      "exception_type": "RuntimeError",
  }
