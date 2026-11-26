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

"""Focused tests for the host-side resumable scoring design.

Covers:
  - has_autorater_outputs() detection across scored / inputs-only / skipped states,
    including files that have autorater outputs without a scored_at stamp.
  - decide_actions() gating matrix across (state, flags).
  - save_inference_result() writes inputs without autorater fields.
  - run_autoraters() runs scoring on an existing inputs-only file
    and on an already scored file (--force_score use case).
"""

import json
import os
import tempfile
import threading
import unittest
from unittest import mock
from unittest.mock import patch

from multiverse_cli.release import APPROVED_TOOL_VERSION
from tenacity import Future
from tenacity import RetryError

from multiverse.benchmark.scheduler import decide_actions
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.state import classify_result_state
from multiverse.verification.record import VerificationRecord
from multiverse.verification.result_preparation import save_inference_result
from multiverse.verification.score_outputs import AUTORATER_MARKER
from multiverse.verification.score_outputs import has_autorater_outputs
from multiverse.verification.scoring import run_autoraters
from multiverse.verification.scoring import SCORING_SEMANTICS_VERSION
from multiverse.verification.scoring import ScoringCancelledError
from multiverse.verification.scoring import validate_scoring_stamp
from multiverse.verification.scoring import verify_prepared_result


def _complete_scored_payload(**overrides):
  payload = {
      AUTORATER_MARKER: "2026-06-11T00:00:00Z",
      "verifier_model": "rater",
      "autorater_dimension_status": {
          "dblevel": "scored",
          "inspection": "not_applicable",
          "rubrics": "not_applicable",
      },
      "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
      "autorater_dblevel_outcome": True,
      "autorater_dblevel_majority_pass": 1,
      "autorater_votes": [
          {
              "pass": ordinal,
              "dblevel": {
                  "result": "Evaluation: CORRECT_CHANGES",
                  "outcome": True,
              },
          }
          for ordinal in range(1, 4)
      ],
      "multiverse_scoring_identity": {
          "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
          "verifier_model": "rater",
          "scoring_semantics": {
              "schema_version": SCORING_SEMANTICS_VERSION,
              "verifier_votes": 3,
          },
      },
      "final_assertion_outcome": True,
      "model_logs": [{"type": "ai", "data": {}}],
  }
  payload.update(overrides)
  return payload


class TestHasAutoraterOutputs(unittest.TestCase):

  def test_scored_at_marker(self):
    self.assertTrue(
        has_autorater_outputs({AUTORATER_MARKER: "2026-01-01T00:00:00Z"})
    )

  def test_scored_via_dblevel_result_without_marker(self):
    """A file can have autorater outputs without a scored_at stamp.
    has_autorater_outputs must recognize it so the score matrix sees it as
    scored.
    """
    self.assertTrue(
        has_autorater_outputs({"autorater_dblevel_result": "PASS reasoning..."})
    )

  def test_scored_via_rubric_result_without_marker(self):
    self.assertTrue(
        has_autorater_outputs({"autorater_rubrics_result": "Evaluation: pass"})
    )

  def test_inputs_only_not_scored(self):
    """A file with model_logs / db_states but no autorater outputs is the
    inputs-only state the score path targets."""
    self.assertFalse(
        has_autorater_outputs({
            "model_logs": [{"a": 1}],
            "initial_db_state": {"x": 1},
            "final_db_state": {"x": 2},
        })
    )

  def test_skeleton_skipped_not_scored(self):
    """Skipped skeletons must not be classified as scored — they have no
    autorater outputs and no scored_at marker."""
    self.assertFalse(
        has_autorater_outputs({"skipped": True, "skip_reason": "DB init"})
    )

  def test_empty_string_autorater_not_scored(self):
    """Empty-string autorater values shouldn't count as scored."""
    self.assertFalse(has_autorater_outputs({"autorater_dblevel_result": ""}))


class TestClassifyLlmError(unittest.TestCase):
  """Rater-side error classification: infra errors must set
  _api_error_occurred (sample left unscored, re-rated later) instead of
  being returned as text that persists as a False verdict."""

  def _evaluator(self):
    from multiverse.verification.evaluator import Evaluator

    with patch(
        "multiverse.verification.evaluator.ModelFactory.get_llm",
        return_value=object(),
    ):
      return Evaluator(None, None)

  def test_timeout_after_retries_is_infra(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(
        TimeoutError("Gemini API call timed out after 240s for model x")
    )
    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)

  def test_token_limit_still_distinct(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(
        Exception("input exceeds the maximum number of tokens allowed")
    )
    self.assertEqual(out, "TOKEN_LIMIT_ERROR")

  def test_judge_policy_block_is_a_distinct_unresolved_kind(self):
    """A safety block of the verifier's own response is its own unresolved
    kind, not part of the opaque verifier_internal_error bucket."""
    ev = self._evaluator()
    ev.model_name = "gemini_3_1_pro_high"
    out = ev._classify_llm_error(
        ScoreableModelError(error_kind="policy_block", detail="judge blocked")
    )

    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)
    self.assertEqual(
        ev._unresolved_failure["error_kind"], "verifier_policy_block"
    )
    self.assertEqual(ev._unresolved_failure["provider"], "google")

  def test_typed_context_limit_is_bounded_verifier_failure(self):
    ev = self._evaluator()
    ev.model_name = "gemini_3_1_pro_high"
    provider_text = "private provider context-window diagnostic"
    out = ev._classify_llm_error(
        ScoreableModelError(error_kind="context_window", detail=provider_text)
    )

    self.assertEqual(out, "TOKEN_LIMIT_ERROR")
    self.assertTrue(ev._api_error_occurred)
    self.assertEqual(
        ev._unresolved_failure,
        {
            "error_kind": "verifier_context_limit",
            "provider": "google",
            "phase": "model_call",
            "reason": "verifier input exceeded the model context limit",
            "exception_type": "ScoreableModelError",
        },
    )
    self.assertNotIn(provider_text, str(ev._unresolved_failure))

  def test_retry_wrapped_typed_context_limit_is_bounded_verifier_failure(self):
    ev = self._evaluator()
    ev.model_name = "gemini_3_1_pro_high"
    attempt = Future(1)
    attempt.set_exception(
        ScoreableModelError(
            error_kind="context_window", detail="private retry diagnostic"
        )
    )
    with patch(
        "multiverse.verification.evaluator.invoke_with_retry",
        side_effect=RetryError(attempt),
    ):
      out = ev._invoke_llm("prompt")

    self.assertEqual(out, "TOKEN_LIMIT_ERROR")
    self.assertEqual(
        ev._unresolved_failure["error_kind"], "verifier_context_limit"
    )

  def test_other_scoreable_model_error_remains_internal(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(
        ScoreableModelError(
            error_kind="malformed", detail="private malformed response"
        )
    )

    self.assertEqual(out, "LLM_API_ERROR")
    self.assertEqual(
        ev._unresolved_failure,
        {
            "error_kind": "verifier_internal_error",
            "reason": "verifier model invocation raised an unclassified error",
            "exception_type": "ScoreableModelError",
        },
    )

  def test_unknown_error_is_unscored_and_never_returned_as_verdict_text(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(ValueError("CORRECT_CHANGES"))
    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)
    self.assertEqual(
        ev._unresolved_failure,
        {
            "error_kind": "verifier_internal_error",
            "reason": "verifier model invocation raised an unclassified error",
            "exception_type": "ValueError",
        },
    )

  def test_unknown_error_cannot_forge_inspection_json(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(RuntimeError('{"responses_are_same": true}'))
    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)
    self.assertNotIn("responses_are_same", str(ev._unresolved_failure))

  def test_database_path_drops_verdict_shaped_exception_text(self):
    ev = self._evaluator()
    ev.database_prompt = mock.MagicMock()
    ev.database_prompt.format.return_value = "prompt"
    ev.multiturn_info = ""
    with patch(
        "multiverse.verification.evaluator.invoke_with_retry",
        side_effect=RuntimeError("CORRECT_CHANGES"),
    ):
      out = ev.evaluate_database_level("query", {}, {})

    self.assertEqual(out, "")
    self.assertTrue(ev._api_error_occurred)

  def test_inspection_path_returns_only_internal_error_sentinel(self):
    ev = self._evaluator()
    ev.multiturn_info = ""
    with patch(
        "multiverse.verification.evaluator.invoke_with_retry",
        side_effect=RuntimeError('{"responses_are_same": true}'),
    ):
      out = ev.evaluate_inspection("query", "candidate", "correct")

    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)

  def test_typed_unscored_error_preserves_bounded_reason(self):
    ev = self._evaluator()
    out = ev._classify_llm_error(
        UnscoredExecutionError(
            error_kind="policy_block",
            phase="model_call",
            provider="google",
            detail="provider prose that must not be retained",
        )
    )

    self.assertEqual(out, "LLM_API_ERROR")
    self.assertTrue(ev._api_error_occurred)
    self.assertEqual(
        ev._unresolved_failure,
        {
            "error_kind": "policy_block",
            "provider": "google",
            "phase": "model_call",
            "reason": "verifier model call ended without a scoreable outcome",
            "exception_type": "UnscoredExecutionError",
        },
    )


class TestVerdictParsers(unittest.TestCase):
  """Tri-state verdict parsing: True/False for a recognized verdict, None
  for anything unparseable — which the scorer must translate into 'leave
  the file unscored', never into a False outcome."""

  def test_dblevel(self):
    from multiverse.verification.verdicts import dblevel_outcome_from_result as parse

    self.assertIs(parse("reasoning\nEvaluation: CORRECT_CHANGES"), True)
    self.assertIs(parse("reasoning\nEvaluation: INCORRECT_CHANGES"), False)
    # The verifier failing to read its input is not evidence of an incorrect
    # database mutation.
    self.assertIsNone(
        parse(
            "Error: Database exceeds the maximum number of tokens allowed"
            " for evaluation"
        )
    )
    self.assertIsNone(parse("Gemini API call timed out after 240s"))
    self.assertIsNone(parse("free-form reasoning with no verdict line"))
    self.assertIsNone(
        parse(
            "Evaluation: CORRECT_CHANGES\n"
            "Correction: Evaluation: INCORRECT_CHANGES"
        )
    )
    self.assertIsNone(parse(""))
    self.assertIsNone(parse(None))

  def test_rubrics(self):
    from multiverse.verification.verdicts import rubrics_outcome_from_result as parse

    self.assertIs(parse("Evaluation: SATISFIES_ALL_EXPECTATIONS"), True)
    self.assertIs(
        parse("Evaluation: FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"), False
    )
    # bracketed verdicts occur in real rater output
    self.assertIs(
        parse("Evaluation: [FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION]"),
        False,
    )
    self.assertIsNone(parse("LLM_API_ERROR"))
    self.assertIsNone(
        parse(
            "Evaluation: SATISFIES_ALL_EXPECTATIONS\n"
            "Correction: FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"
        )
    )

  def test_rubrics_compatibility_aliases_are_exact_whole_lines(self):
    from multiverse.verification.verdicts import dblevel_outcome_from_result as parse_db
    from multiverse.verification.verdicts import rubrics_outcome_from_result as parse

    self.assertIs(parse("reasoning\nEvaluation: PASS"), True)
    for alias in (
        "FAIL",
        "FAILURE",
        "FAIL_TO_SATISFY_AT_LEAST_ONE_EXPECTATION",
    ):
      self.assertIs(parse(f"reasoning\r\n\tEvaluation: {alias} \r\n"), False)

    # Compatibility is deliberately rubric-specific. A generic PASS/FAIL is
    # not a database-diff verdict.
    self.assertIsNone(parse_db("Evaluation: PASS"))
    self.assertIsNone(parse_db("Evaluation: FAIL"))

    # The alias variants are uppercase verdict lines, not arbitrary uses
    # of the same English words or unbounded prefixes.
    self.assertIsNone(parse("Evaluation: pass"))
    self.assertIsNone(parse("This evaluation should PASS."))
    self.assertIsNone(parse("Conclusion: Evaluation: FAIL"))
    self.assertIsNone(parse("Evaluation: FAILURE because one item failed"))
    self.assertIsNone(parse("Evaluation: FAILS"))

    # Any conflict between compatibility or canonical verdicts fails closed.
    self.assertIsNone(parse("Evaluation: PASS\nEvaluation: FAIL"))
    self.assertIsNone(
        parse("Evaluation: FAIL\nEvaluation: SATISFIES_ALL_EXPECTATIONS")
    )

  def test_inspection(self):
    from multiverse.verification.verdicts import inspection_outcome_from_result as parse

    self.assertIs(parse('{"responses_are_same": true}'), True)
    self.assertIs(parse('{"responses_are_same": false}'), False)
    # fenced JSON, including a single-line fence
    self.assertIs(parse('```json\n{"responses_are_same": true}\n```'), True)
    self.assertIs(parse('```json {"responses_are_same": false} ```'), False)
    # regex fallback for annotated/non-JSON output
    self.assertIs(parse('reasoning...\nresponses_are_same: "true"'), True)
    # error text / no verdict → None, never False
    self.assertIsNone(parse("Gemini API call timed out after 240s"))
    self.assertIsNone(parse('{"some_other_key": 1}'))


class TestClassifyResultState(unittest.TestCase):
  """Existing-result → scheduling-state mapping, incl. --retry_budgeted."""

  SCORED = _complete_scored_payload()

  def test_skipped_always_reruns(self):
    # An infra skip is not an agent verdict: a plain re-run re-attempts it so
    # it heals itself.
    self.assertIsNone(classify_result_state({"skipped": True}))
    self.assertIsNone(
        classify_result_state({"skipped": True, "skip_kind": "infra"})
    )
    self.assertIsNone(
        classify_result_state(
            {"skipped": True, "skip_reason": "OUTPUT_SKIPPED: rate limit"}
        )
    )

  def test_scored_and_inputs_only(self):
    self.assertEqual(classify_result_state(dict(self.SCORED)), "scored")
    # inputs_only requires an actual trajectory (>=1 ai entry): scoring is
    # the only missing phase. A payload with inputs but NO model activity
    # re-runs inference instead — see NoActivityInputsOnlyTest.
    self.assertEqual(
        classify_result_state({
            "sample_id": "S1",
            "query": "q",
            "final_assertion_outcome": False,
            "model_logs": [{"type": "ai", "data": {}}],
        }),
        "inputs_only",
    )
    self.assertIsNone(classify_result_state({"sample_id": "S1", "query": "q"}))

  def test_complete_score_without_assertion_field_remains_readable(self):
    payload = dict(self.SCORED)
    payload.pop("final_assertion_outcome")

    self.assertEqual(classify_result_state(payload), "scored")

  def test_scalar_score_without_stamp_is_readable_but_not_reusable(self):
    payload = {
        AUTORATER_MARKER: "2026-06-11T00:00:00Z",
        "autorater_dblevel_result": "PASS",
        "autorater_dblevel_outcome": True,
        "final_assertion_outcome": True,
        "model_logs": [{"type": "ai", "data": {}}],
    }

    self.assertEqual(classify_result_state(payload), "scored")
    self.assertEqual(
        classify_result_state(payload, require_valid_scoring_stamp=True),
        "inputs_only",
    )

  def test_declared_but_incomplete_assertion_cannot_reuse_stale_scores(self):
    incomplete = dict(self.SCORED, final_assertion_outcome=None)

    self.assertIsNone(classify_result_state(incomplete))

  def test_scoreable_model_failure_without_ai_log_remains_scored(self):
    for reason in (
        "malformed",
        "json_decode",
        "context_window",
        "content_filter",
        "output_limit",
        "policy_block",
    ):
      payload = dict(
          self.SCORED,
          termination_reason=reason,
          model_logs=[{
              "type": "execution",
              "execution_successful": False,
          }],
      )
      self.assertEqual(classify_result_state(payload), "scored")

  def test_unscoreable_provider_terminal_rows_are_rescheduled(self):
    for reason in ("content_policy",):
      payload = dict(self.SCORED, termination_reason=reason)
      self.assertIsNone(classify_result_state(payload))

  def test_explicit_unknown_terminal_reason_is_never_silently_scored(self):
    payload = dict(
        self.SCORED,
        termination_reason="unresolved",
    )
    self.assertIsNone(classify_result_state(payload))

  def test_no_ai_log_needs_scoreable_terminal_and_assertion_boundary(self):
    payload = dict(
        self.SCORED,
        termination_reason="malformed",
        model_logs=[{
            "type": "execution",
            "execution_successful": False,
        }],
    )
    payload["termination_reason"] = "malformed"
    payload["final_assertion_outcome"] = None
    self.assertIsNone(classify_result_state(payload))

  def test_model_call_budget_out_kept_without_flag(self):
    payload = dict(self.SCORED, termination_reason="model_call_budget")
    self.assertEqual(classify_result_state(payload), "scored")

  def test_model_call_budget_out_reruns_with_flag(self):
    payload = dict(self.SCORED, termination_reason="model_call_budget")
    self.assertIsNone(classify_result_state(payload, retry_budgeted=True))

  def test_non_budget_termination_unaffected_by_flag(self):
    payload = dict(self.SCORED, termination_reason="completed")
    self.assertEqual(
        classify_result_state(payload, retry_budgeted=True), "scored"
    )

  def test_all_skip_kinds_auto_retry(self):
    """Every skip kind (container death, no skip kind, attributed infra)
    re-runs on a plain re-run: none stay frozen."""
    for payload in (
        {"skipped": True, "skip_kind": "container_died"},
        {"skipped": True, "skip_reason": "(see log file)"},
        {
            "skipped": True,
            "skip_kind": "infra",
            "skip_reason": "OUTPUT_SKIPPED: rate limit",
        },
    ):
      self.assertIsNone(classify_result_state(payload))

  def test_unscoreable_reason_without_inputs_always_reruns(self):
    # A termination reason outside the scoreable set means the attempt is
    # redone rather than scored.
    payload = {"sample_id": "S1", "termination_reason": "unresolved"}
    self.assertIsNone(classify_result_state(payload))


class TestScoringStampValidation(unittest.TestCase):

  def test_valid_identity_keeps_the_scored_state_without_mutation(self):
    payload = _complete_scored_payload()
    before = json.dumps(payload, sort_keys=True)
    self.assertEqual(validate_scoring_stamp(payload), (True, ""))
    self.assertEqual(
        classify_result_state(payload, require_valid_scoring_stamp=True),
        "scored",
    )
    self.assertEqual(json.dumps(payload, sort_keys=True), before)

  def test_invalid_identity_is_not_a_scored_state(self):
    for invalid in (None, "invalid", {"schema_version": 0}):
      with self.subTest(invalid=invalid):
        payload = _complete_scored_payload()
        payload["multiverse_scoring_identity"] = invalid
        self.assertFalse(validate_scoring_stamp(payload)[0])
        self.assertEqual(
            classify_result_state(payload, require_valid_scoring_stamp=True),
            "inputs_only",
        )

  def test_complete_majority_vote_stamp_is_valid(self):
    self.assertEqual(
        validate_scoring_stamp(_complete_scored_payload()), (True, "")
    )

  def test_stale_identity_schema_version_is_rejected(self):
    # A structurally valid identity stamped under a different
    # SCORING_IDENTITY_SCHEMA_VERSION must not pass as current: that
    # version exists specifically as this compatibility boundary.
    payload = _complete_scored_payload()
    payload["multiverse_scoring_identity"]["schema_version"] = 0

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("schema version", reason)

  def test_stale_scoring_semantics_version_is_rejected(self):
    # A scorer-input change can alter a verdict without changing the persisted
    # vote envelope's shape. The semantics version is the compatibility
    # boundary that prevents a score from another version from being reused.
    payload = _complete_scored_payload()
    payload["multiverse_scoring_identity"]["scoring_semantics"][
        "schema_version"
    ] = 3

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("semantics version", reason)

  def test_unsupported_outer_schema_version_is_rejected(self):
    payload = _complete_scored_payload()
    payload["multiverse_scoring_identity"]["schema_version"] = 999

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("schema version", reason)

  def test_verifier_model_mismatch_is_rejected_when_expected_is_declared(self):
    payload = _complete_scored_payload(verifier_model="rater-v1")

    valid, reason = validate_scoring_stamp(
        payload, expected_verifier_model="rater-v2"
    )

    self.assertFalse(valid)
    self.assertIn("verifier model", reason)

  def test_identity_missing_verifier_model_is_rejected(self):
    payload = _complete_scored_payload()
    del payload["multiverse_scoring_identity"]["verifier_model"]

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("verifier model", reason)

  def test_identity_verifier_model_mismatch_is_rejected_without_expected(self):
    # No expected_verifier_model is passed here -- the host-owned identity
    # is still the source of truth, so a scalar verifier_model that
    # disagrees with it must fail closed even without an external
    # expectation to compare against.
    payload = _complete_scored_payload(verifier_model="scalar-rater")
    payload["multiverse_scoring_identity"]["verifier_model"] = "identity-rater"

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("verifier model", reason)

  def test_scalar_score_without_votes_is_rejected(self):
    payload = _complete_scored_payload()
    payload.pop("autorater_votes")

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("votes", reason)

  def test_vote_ordinals_must_cover_exact_declared_range(self):
    payload = _complete_scored_payload()
    payload["autorater_votes"][1]["pass"] = 3

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("ordinals", reason)

  def test_vote_ordinal_must_be_an_exact_integer(self):
    for tampered_ordinal in (True, 1.0):
      with self.subTest(tampered_ordinal=tampered_ordinal):
        payload = _complete_scored_payload()
        payload["autorater_votes"][0]["pass"] = tampered_ordinal

        valid, reason = validate_scoring_stamp(payload)

        self.assertFalse(valid)
        self.assertIn("ordinals", reason)

  def test_majority_pass_must_be_an_exact_integer(self):
    for tampered_majority_pass in (True, 1.0):
      with self.subTest(tampered_majority_pass=tampered_majority_pass):
        payload = _complete_scored_payload()
        payload["autorater_dblevel_majority_pass"] = tampered_majority_pass

        valid, reason = validate_scoring_stamp(payload)

        self.assertFalse(valid)
        self.assertIn("provenance", reason)

  def test_vote_rationale_must_parse_to_its_stored_outcome(self):
    payload = _complete_scored_payload()
    payload["autorater_votes"][1]["dblevel"][
        "result"
    ] = "Evaluation: INCORRECT_CHANGES"

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("rationale/outcome", reason)

  def test_scalar_outcome_and_rationale_must_match_majority_pass(self):
    payload = _complete_scored_payload()
    payload["autorater_dblevel_outcome"] = False
    valid, outcome_reason = validate_scoring_stamp(payload)
    payload = _complete_scored_payload()
    payload["autorater_dblevel_result"] = "different rationale"
    valid_result, result_reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("majority", outcome_reason)
    self.assertFalse(valid_result)
    self.assertIn("rationale", result_reason)

  def test_status_and_applicable_dimensions_must_agree(self):
    payload = _complete_scored_payload(reference_response="expected answer")

    valid, reason = validate_scoring_stamp(payload)

    self.assertFalse(valid)
    self.assertIn("applicability", reason)

  def test_verifier_model_and_timestamp_are_required(self):
    for field in ("verifier_model", AUTORATER_MARKER):
      with self.subTest(field=field):
        payload = _complete_scored_payload()
        payload.pop(field)
        valid, reason = validate_scoring_stamp(payload)
        self.assertFalse(valid)
        self.assertTrue(reason)


class TestDecideActions(unittest.TestCase):
  """The (state × flags) decision matrix. Each row is one scenario."""

  def _check(self, state, flags, expected):
    got = decide_actions(state, **flags)
    self.assertEqual(
        got,
        expected,
        f"state={state!r} flags={flags} → got {got}, want {expected}",
    )

  NO_FLAGS = dict(force=False, force_score=False)

  # Default behavior: do whatever's missing.
  def test_default_missing_runs_both(self):
    self._check(None, self.NO_FLAGS, (True, True))

  def test_default_inputs_only_runs_score(self):
    self._check("inputs_only", self.NO_FLAGS, (False, True))

  def test_default_scored_skips(self):
    self._check("scored", self.NO_FLAGS, (False, False))

  def test_default_skipped_skips(self):
    self._check("skipped", self.NO_FLAGS, (False, False))

  # --force: redo everything, regardless of state.
  def test_force_missing(self):
    self._check(None, dict(force=True, force_score=False), (True, True))

  def test_force_scored(self):
    self._check("scored", dict(force=True, force_score=False), (True, True))

  def test_force_skipped_retries_inference(self):
    """--force is the only escape hatch for a stuck-skipped sample."""
    self._check("skipped", dict(force=True, force_score=False), (True, True))

  # --force_score: re-rate samples that have inputs.
  def test_force_score_missing_does_nothing(self):
    """--force_score doesn't trigger inference — missing samples are skipped."""
    self._check(None, dict(force=False, force_score=True), (False, False))

  def test_force_score_inputs_only_scores(self):
    self._check(
        "inputs_only", dict(force=False, force_score=True), (False, True)
    )

  def test_force_score_scored_overwrites(self):
    """The whole point of --force_score: re-rate already-scored samples."""
    self._check("scored", dict(force=False, force_score=True), (False, True))

  def test_force_score_skipped_skips(self):
    """Skipped samples have no scoreable inputs — even --force_score skips."""
    self._check("skipped", dict(force=False, force_score=True), (False, False))


class TestSaveInferenceResult(unittest.TestCase):

  def test_writes_inputs_without_autorater_fields(self):
    """The container path must not emit autorater_* fields — those are the
    host scorer's territory. Otherwise a partial file would be misclassified
    as scored on a follow-up run."""
    with tempfile.TemporaryDirectory() as td:
      eval_data = {
          "sample_id": "S001",
          "query": "test query",
          "model_logs": [{
              "execution_successful": True,
              "db_setup_errors": None,
              "initial_assertion_errors": None,
              "final_assertion_errors": None,
          }],
          "initial_db_state": {"a": 1},
          "final_db_state": {"a": 2},
          # gold_diff omitted — the DiffCalculator format isn't this test's
          # subject, and without it preparation skips gold_final.
      }
      out = save_inference_result(
          eval_name="eval1",
          resolved_model_name="some-model",
          evaluation_data=eval_data,
          user_simulator_model="user-sim-model",
          results_dir=td,
          agent_type="harness_agent",
      )
      self.assertIsNotNone(out)
      with open(out) as f:
        payload = json.load(f)
      self.assertEqual(payload["sample_id"], "S001")
      self.assertEqual(payload["model_name"], "some-model")
      self.assertEqual(payload["api_version"], APPROVED_TOOL_VERSION)
      self.assertEqual(payload["agent"], "harness_agent")
      # user_simulator_model is the user-simulator from this inference run; stamped
      # here so the host scoring path doesn't have to know it.
      self.assertEqual(payload["user_simulator_model"], "user-sim-model")
      # parsed_logs is an input-side derived field, fine to be present.
      self.assertIn("parsed_logs", payload)
      # Critical: no scoring outputs.
      self.assertNotIn("autorater_dblevel_result", payload)
      self.assertNotIn("autorater_rubrics_result", payload)
      self.assertNotIn(AUTORATER_MARKER, payload)
      # No verifier_model yet — that's stamped by run_autoraters host-side.
      self.assertNotIn("verifier_model", payload)
      # And the file must be in the "inputs_only" state.
      self.assertFalse(has_autorater_outputs(payload))

  def test_returns_none_on_unwritable_dir(self):
    out = save_inference_result(
        eval_name="eval1",
        resolved_model_name="m",
        evaluation_data={"sample_id": "x"},
        results_dir="/proc/this-cannot-exist/results",
    )
    self.assertIsNone(out)


class TestRunAutoraters(unittest.TestCase):

  def _write(self, td, payload, sample_id="S1"):
    path = os.path.join(td, f"{sample_id}.json")
    with open(path, "w") as f:
      json.dump(payload, f)
    return path

  def test_verification_record_is_typed_and_does_not_mutate_input(self):
    source = {
        "sample_id": "S1",
        "query": "q",
        "global_context_variables": "not persisted",
    }

    def populate(candidate, *args, **kwargs):
      candidate["autorater_dblevel_result"] = "Evaluation: CORRECT_CHANGES"
      candidate["autorater_dblevel_outcome"] = True
      return True

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=populate,
    ):
      record = verify_prepared_result(
          source, "some-model", "some-rater", votes=1
      )

    self.assertIsInstance(record, VerificationRecord)
    self.assertTrue(record.complete)
    self.assertEqual(
        source,
        {
            "sample_id": "S1",
            "query": "q",
            "global_context_variables": "not persisted",
        },
    )
    self.assertEqual(record.payload["model_name"], "some-model")
    self.assertEqual(record.payload["verifier_model"], "some-rater")
    self.assertNotIn("global_context_variables", record.payload)

  def test_incomplete_verification_record_discards_partial_outputs(self):
    source = {"sample_id": "S1", "query": "q"}

    def fail_after_partial_output(candidate, *args, **kwargs):
      candidate["autorater_dblevel_result"] = "partial garbage"
      return False

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=fail_after_partial_output,
    ):
      record = verify_prepared_result(
          source, "some-model", "some-rater", votes=1
      )

    self.assertFalse(record.complete)
    self.assertEqual(source, {"sample_id": "S1", "query": "q"})
    self.assertNotIn("autorater_dblevel_result", record.payload)
    self.assertEqual(
        record.payload["autorater_dimension_status"]["dblevel"], "error"
    )
    self.assertEqual(
        record.failure_details["error_kind"], "verifier_vote_failed"
    )

  def test_scores_inputs_only_file_and_stamps_marker(self):
    """Default resume path: container left an inputs_only file, host scores."""
    with tempfile.TemporaryDirectory() as td:
      path = self._write(
          td,
          {
              "sample_id": "S1",
              "model_name": "some-model",
              "query": "q",
          },
      )
      with patch(
          "multiverse.verification.scoring._run_autoraters_inplace"
      ) as mock_score:

        def populate(eval_data, *a, **kw):
          eval_data["autorater_dblevel_result"] = "Evaluation: CORRECT_CHANGES"
          eval_data["autorater_dblevel_outcome"] = True
          return True

        mock_score.side_effect = populate
        ok = run_autoraters(path, verifier_model="some-rater")
      self.assertTrue(ok)
      with open(path) as f:
        scored = json.load(f)
      self.assertEqual(
          scored["autorater_dblevel_result"],
          "Evaluation: CORRECT_CHANGES",
      )
      # run_autoraters stamps verifier_model (the rater), NOT user_simulator_model
      # (which is inference-time metadata set by save_inference_result).
      self.assertEqual(scored["verifier_model"], "some-rater")
      self.assertIn(AUTORATER_MARKER, scored)
      self.assertTrue(has_autorater_outputs(scored))

  def test_skipped_file_is_short_circuited(self):
    """A skeleton with skipped=True must not invoke the rater."""
    with tempfile.TemporaryDirectory() as td:
      path = self._write(
          td,
          {
              "sample_id": "S1",
              "model_name": "m",
              "skipped": True,
              "skip_reason": "DB init failed",
          },
      )
      with patch(
          "multiverse.verification.scoring._run_autoraters_inplace"
      ) as mock_score:
        ok = run_autoraters(path, verifier_model="some-rater")
      self.assertFalse(ok)
      mock_score.assert_not_called()

  def test_rater_infra_failure_leaves_file_unscored(self):
    """A rater infra failure persists only an error status: the file stays
    inputs_only so the next run re-scores without re-running the agent."""
    with tempfile.TemporaryDirectory() as td:
      inputs = {
          "sample_id": "S1",
          "model_name": "m",
          "query": "q",
      }
      path = self._write(td, inputs)
      with patch(
          "multiverse.verification.scoring._run_autoraters_inplace"
      ) as mock_score:

        def infra_fail(eval_data, *a, **kw):
          # _run_autoraters_inplace mutates eval_data before discovering
          # the infra error; none of it may reach disk.
          eval_data["autorater_dblevel_result"] = "partial garbage"
          return False

        mock_score.side_effect = infra_fail
        ok = run_autoraters(path, verifier_model="some-rater")
      self.assertFalse(ok)
      with open(path) as f:
        on_disk = json.load(f)
      self.assertEqual(
          on_disk["autorater_dimension_status"]["dblevel"], "error"
      )
      self.assertNotIn("autorater_dblevel_result", on_disk)
      self.assertFalse(has_autorater_outputs(on_disk))

  def test_rescores_file_with_outputs_but_no_scored_at(self):
    """A file with autorater outputs but no scored_at stamp is rescorable
    by --force_score without re-running inference."""
    with tempfile.TemporaryDirectory() as td:
      path = self._write(
          td,
          {
              "sample_id": "S1",
              "model_name": "m",
              "query": "q",
              "model_logs": [{"execution_successful": True}],
              "initial_db_state": {"x": 1},
              "final_db_state": {"x": 2},
              "gold_diff": [],
              # A stored file may carry no per-sample provenance. Scoring
              # must preserve that uncertainty rather than stamping the
              # current runtime identity onto the stored run.
              "api_version": None,
              # Scoring outputs already in the file:
              "autorater_dblevel_result": "OLD verdict text",
              "autorater_dblevel_outcome": False,
          },
      )
      # Pre-condition: classified as scored without our marker.
      with open(path) as f:
        pre = json.load(f)
      self.assertTrue(has_autorater_outputs(pre))
      self.assertNotIn(AUTORATER_MARKER, pre)

      with patch(
          "multiverse.verification.scoring._run_autoraters_inplace"
      ) as mock_score:

        def fresh(eval_data, *a, **kw):
          eval_data["autorater_dblevel_result"] = "Evaluation: CORRECT_CHANGES"
          eval_data["autorater_dblevel_outcome"] = True
          return True

        mock_score.side_effect = fresh
        ok = run_autoraters(path, verifier_model="new-rater")
      self.assertTrue(ok)
      with open(path) as f:
        post = json.load(f)
      self.assertEqual(
          post["autorater_dblevel_result"],
          "Evaluation: CORRECT_CHANGES",
      )
      self.assertEqual(post["verifier_model"], "new-rater")
      self.assertIn(AUTORATER_MARKER, post)
      self.assertIsNone(post["api_version"])
      self.assertNotIn("agent", post)

  def test_unreadable_file_returns_false(self):
    ok = run_autoraters(
        "/tmp/nonexistent-path-xyz-1234.json", verifier_model="some-rater"
    )
    self.assertFalse(ok)


if __name__ == "__main__":
  unittest.main()


class NoActivityInputsOnlyTest(unittest.TestCase):
  # A provider failure can leave an unscored payload with no model activity.
  # Such a payload needs inference on retry; scoring an empty trajectory
  # alone cannot produce a completed result.

  def test_no_activity_payload_treated_as_missing(self):
    from multiverse.benchmark import runner

    payload = {
        "skipped": None,
        "termination_reason": None,
        "model_logs": [{"type": "tool", "data": {}}],  # no 'ai' entries
    }
    self.assertIsNone(classify_result_state(payload))
    payload["model_logs"] = []
    self.assertIsNone(classify_result_state(payload))
    payload["model_logs"] = None
    self.assertIsNone(classify_result_state(payload))

  def test_real_trajectory_without_scores_stays_inputs_only(self):
    from multiverse.benchmark import runner

    payload = {
        "skipped": None,
        "termination_reason": "completed",
        "final_assertion_outcome": False,
        "model_logs": [
            {"type": "ai", "data": {}},
            {"type": "tool", "data": {}},
        ],
    }
    self.assertEqual(classify_result_state(payload), "inputs_only")

  def test_scored_payload_without_execution_evidence_is_retried(self):
    from multiverse.benchmark import runner

    payload = {
        "skipped": None,
        "scored_at": "2026-07-13T00:00:00Z",
        "autorater_dblevel_result": "PASS",
        "autorater_dblevel_outcome": True,
        "model_logs": [],
    }
    self.assertIsNone(classify_result_state(payload))


class TestMajorityVoting(unittest.TestCase):
  """3-pass majority voting (_run_autoraters_voting_inplace): per-dimension
  aggregation, rationale provenance, and the all-or-nothing contract — a
  failed or partially-parseable vote must leak nothing into eval_data."""

  @staticmethod
  def _pass_fn(**fields):
    """A fake single-pass scorer stamping the given autorater fields."""

    def populate(eval_data, *a, **kw):
      eval_data.update(fields)
      return True

    return populate

  def _vote(self, side_effects, eval_data=None, votes=3):
    from multiverse.verification.scoring import _run_autoraters_voting_inplace

    data = (
        eval_data
        if eval_data is not None
        else {"sample_id": "S1", "model_name": "m", "query": "q"}
    )
    # side_effect with an iterable yields each element as a RETURN VALUE;
    # we need each element CALLED (they mutate pass_data), so dispatch.
    calls = iter(side_effects)

    def dispatch(*a, **kw):
      return next(calls)(*a, **kw)

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace"
    ) as mock_score:
      mock_score.side_effect = dispatch
      ok = _run_autoraters_voting_inplace(data, "m", votes=votes)
    return ok, data, mock_score

  def test_split_vote_majority_true(self):
    ok, data, mock_score = self._vote([
        self._pass_fn(
            autorater_dblevel_result="yes1", autorater_dblevel_outcome=True
        ),
        self._pass_fn(
            autorater_dblevel_result="no2", autorater_dblevel_outcome=False
        ),
        self._pass_fn(
            autorater_dblevel_result="yes3", autorater_dblevel_outcome=True
        ),
    ])
    self.assertTrue(ok)
    self.assertEqual(mock_score.call_count, 3)
    self.assertIs(data["autorater_dblevel_outcome"], True)
    # Rationale comes from the FIRST majority-side pass, and its provenance
    # is recorded so the viewer can label it.
    self.assertEqual(data["autorater_dblevel_result"], "yes1")
    self.assertEqual(data["autorater_dblevel_majority_pass"], 1)
    self.assertEqual(
        [v["dblevel"]["outcome"] for v in data["autorater_votes"]],
        [True, False, True],
    )
    self.assertEqual([v["pass"] for v in data["autorater_votes"]], [1, 2, 3])

  def _vote_payload(self, data):
    from multiverse.verification.scoring import expected_autorater_dimensions

    return {
        key: value
        for dim in expected_autorater_dimensions(data)
        for key, value in (
            (f"autorater_{dim}_result", "Evaluation: CORRECT_CHANGES"),
            (f"autorater_{dim}_outcome", True),
        )
    }

  def test_policy_blocked_vote_is_reasked_once(self):
    """A judge-side safety block is not deterministic per call; re-ask the
    one vote instead of voiding the whole sample's scoring."""
    from multiverse.verification.scoring import _run_autoraters_voting_inplace

    data = {"sample_id": "S1", "model_name": "m", "query": "q"}
    payload = self._vote_payload(data)
    calls = []

    def flaky_vote(pass_data, *_args, failure_details=None, **_kwargs):
      calls.append(1)
      if len(calls) == 1:
        failure_details.update({
            "error_kind": "verifier_policy_block",
            "reason": "verifier model's own response was safety-blocked",
        })
        return False
      pass_data.update(payload)
      return True

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=flaky_vote,
    ):
      ok = _run_autoraters_voting_inplace(data, "m", votes=1)

    self.assertTrue(ok)
    self.assertEqual(len(calls), 2)

  def test_non_reaskable_vote_failure_is_not_retried(self):
    from multiverse.verification.scoring import _run_autoraters_voting_inplace

    data = {"sample_id": "S1", "model_name": "m", "query": "q"}
    calls = []

    def deadline_vote(pass_data, *_args, failure_details=None, **_kwargs):
      calls.append(1)
      failure_details.update({
          "error_kind": "verifier_deadline",
          "reason": "total verifier budget exhausted",
      })
      return False

    failure = {}
    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=deadline_vote,
    ):
      ok = _run_autoraters_voting_inplace(
          data, "m", votes=1, failure_details=failure
      )

    self.assertFalse(ok)
    self.assertEqual(len(calls), 1)
    self.assertEqual(failure["error_kind"], "verifier_deadline")

  def test_cancellation_after_one_vote_prevents_the_next_vote(self):
    from multiverse.verification.scoring import _run_autoraters_voting_inplace

    cancelled = threading.Event()
    data = {"sample_id": "S1", "model_name": "m", "query": "q"}

    def first_vote(pass_data, *_args, **_kwargs):
      pass_data.update({
          "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
          "autorater_dblevel_outcome": True,
      })
      cancelled.set()
      return True

    with patch(
        "multiverse.verification.scoring._run_autoraters_inplace",
        side_effect=first_vote,
    ) as score:
      with self.assertRaises(ScoringCancelledError):
        _run_autoraters_voting_inplace(
            data, "m", votes=3, cancel_event=cancelled
        )

    score.assert_called_once()
    self.assertNotIn("autorater_votes", data)

  def test_cancellation_after_database_verifier_prevents_rubric_call(self):
    from multiverse.verification.scoring import _run_autoraters_inplace

    cancelled = threading.Event()
    evaluator = mock.MagicMock()
    evaluator._api_error_occurred = False
    evaluator._unscorable_reason = None

    def database_call(_data, **_kwargs):
      cancelled.set()
      return {
          "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
          "autorater_dblevel_outcome": True,
      }

    evaluator.evaluate_model_data.side_effect = database_call
    data = {
        "model_logs": [],
        "initial_db_state": {},
        "final_db_state": {},
        "gold_diff": {},
        "developer_instructions": [
            {"rubrics": [{"rubric": "Do X", "applicable": True}]}
        ],
    }
    with (
        patch(
            "multiverse.verification.scoring.setup_llm_evaluator",
            return_value=evaluator,
        ),
        patch(
            "multiverse.verification.log_formatter.LogFormatter.format_logs",
            return_value={},
        ),
        patch(
            "multiverse.verification.scoring.evaluate_instruction_following_rubrics"
        ) as rubric,
        self.assertRaises(ScoringCancelledError),
    ):
      _run_autoraters_inplace(data, "m", cancel_event=cancelled)

    evaluator.evaluate_model_data.assert_called_once()
    rubric.assert_not_called()

  def test_cancellation_after_rubric_verifier_prevents_inspection_call(self):
    from multiverse.verification.scoring import _run_autoraters_inplace

    cancelled = threading.Event()
    evaluator = mock.MagicMock()
    evaluator._api_error_occurred = False
    evaluator._unscorable_reason = None
    evaluator.evaluate_model_data.return_value = {
        "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
        "autorater_dblevel_outcome": True,
    }

    def rubric_call(*_args, **_kwargs):
      cancelled.set()
      return "Evaluation: COMPLETE", True

    data = {
        "model_logs": [],
        "initial_db_state": {},
        "final_db_state": {},
        "gold_diff": {},
        "reference_response": "expected",
        "developer_instructions": [
            {"rubrics": [{"rubric": "Do X", "applicable": True}]}
        ],
    }
    with (
        patch(
            "multiverse.verification.scoring.setup_llm_evaluator",
            return_value=evaluator,
        ),
        patch(
            "multiverse.verification.log_formatter.LogFormatter.format_logs",
            return_value={},
        ),
        patch(
            "multiverse.verification.scoring.evaluate_instruction_following_rubrics",
            side_effect=rubric_call,
        ) as rubric,
        self.assertRaises(ScoringCancelledError),
    ):
      _run_autoraters_inplace(data, "m", cancel_event=cancelled)

    rubric.assert_called_once()
    evaluator.evaluate_inspection.assert_not_called()

  def test_inspection_receives_authoritative_instruction_and_final_rubrics(
      self,
  ):
    from multiverse.verification.scoring import _run_autoraters_inplace

    evaluator = mock.MagicMock()
    evaluator._api_error_occurred = False
    evaluator._unscorable_reason = None
    evaluator.evaluate_model_data.return_value = {
        "autorater_dblevel_result": "Evaluation: CORRECT_CHANGES",
        "autorater_dblevel_outcome": True,
    }
    evaluator.evaluate_inspection.return_value = (
        '{"responses_are_same": true, "rating_explanation": "same"}'
    )
    data = {
        "query": "Send it",
        "model_logs": [],
        "initial_db_state": {},
        "final_db_state": {},
        "gold_diff": {},
        "reference_response": "Sent",
        "final_response_text": "Done",
        "developer_instruction_text": "Name the destination.",
        "rubrics": {
            "DB": ["DB_ONLY"],
            "TRACE": ["TRACE_ONLY"],
            "FINAL_RESPONSE": ["Mention the destination", "Be concise"],
        },
    }

    with (
        patch(
            "multiverse.verification.scoring.setup_llm_evaluator",
            return_value=evaluator,
        ),
        patch(
            "multiverse.verification.log_formatter.LogFormatter.format_logs",
            return_value={},
        ),
    ):
      self.assertTrue(_run_autoraters_inplace(data, "m"))

    evaluator.evaluate_inspection.assert_called_once_with(
        query_text="Send it",
        candidate_response="Done",
        correct_response="Sent",
        developer_instruction="Name the destination.",
        rubrics="Mention the destination\nBe concise",
    )

  def test_split_vote_majority_false_representative_from_false_side(self):
    ok, data, _ = self._vote([
        self._pass_fn(
            autorater_dblevel_result="yes1", autorater_dblevel_outcome=True
        ),
        self._pass_fn(
            autorater_dblevel_result="no2", autorater_dblevel_outcome=False
        ),
        self._pass_fn(
            autorater_dblevel_result="no3", autorater_dblevel_outcome=False
        ),
    ])
    self.assertTrue(ok)
    self.assertIs(data["autorater_dblevel_outcome"], False)
    self.assertEqual(data["autorater_dblevel_result"], "no2")
    self.assertEqual(data["autorater_dblevel_majority_pass"], 2)

  def test_multiple_dimensions_aggregate_independently(self):
    rubric_data = {
        "sample_id": "S1",
        "model_name": "m",
        "query": "q",
        "developer_instructions": [
            {"rubrics": [{"rubric": "Do X", "applicable": True}]}
        ],
    }
    ok, data, _ = self._vote(
        [
            self._pass_fn(
                autorater_dblevel_result="d1",
                autorater_dblevel_outcome=True,
                autorater_rubrics_result="r1",
                autorater_rubrics_outcome=False,
            ),
            self._pass_fn(
                autorater_dblevel_result="d2",
                autorater_dblevel_outcome=True,
                autorater_rubrics_result="r2",
                autorater_rubrics_outcome=False,
            ),
            self._pass_fn(
                autorater_dblevel_result="d3",
                autorater_dblevel_outcome=False,
                autorater_rubrics_result="r3",
                autorater_rubrics_outcome=True,
            ),
        ],
        eval_data=rubric_data,
    )
    self.assertTrue(ok)
    self.assertIs(data["autorater_dblevel_outcome"], True)
    self.assertIs(data["autorater_rubrics_outcome"], False)
    self.assertEqual(data["autorater_rubrics_result"], "r1")

  def test_failed_pass_aborts_and_leaks_nothing(self):
    def fail(eval_data, *a, **kw):
      eval_data["autorater_dblevel_result"] = "partial garbage"
      return False

    ok, data, mock_score = self._vote([
        self._pass_fn(
            autorater_dblevel_result="yes1", autorater_dblevel_outcome=True
        ),
        fail,
    ])
    self.assertFalse(ok)
    # Second pass failed -> third never runs, and NOTHING from the first
    # (successful) pass or the failed one reaches eval_data.
    self.assertEqual(mock_score.call_count, 2)
    self.assertNotIn("autorater_dblevel_result", data)
    self.assertNotIn("autorater_dblevel_outcome", data)
    self.assertNotIn("autorater_votes", data)

  def test_dimension_missing_in_one_pass_aborts(self):
    """A dimension rated in some passes but verdict-less in another means
    the sample's verification is incomplete: persist nothing."""
    rubric_data = {
        "sample_id": "S1",
        "model_name": "m",
        "query": "q",
        "developer_instructions": [
            {"rubrics": [{"rubric": "Do X", "applicable": True}]}
        ],
    }
    ok, data, _ = self._vote(
        [
            self._pass_fn(
                autorater_dblevel_result="d1",
                autorater_dblevel_outcome=True,
                autorater_rubrics_result="r1",
                autorater_rubrics_outcome=True,
            ),
            self._pass_fn(
                autorater_dblevel_result="d2",
                autorater_dblevel_outcome=True,
            ),
            self._pass_fn(
                autorater_dblevel_result="d3",
                autorater_dblevel_outcome=True,
                autorater_rubrics_result="r3",
                autorater_rubrics_outcome=True,
            ),
        ],
        eval_data=rubric_data,
    )
    self.assertFalse(ok)
    self.assertNotIn("autorater_votes", data)
    self.assertNotIn("autorater_dblevel_outcome", data)

  def test_dimension_absent_everywhere_is_fine(self):
    """Rubrics/inspection legitimately don't run on samples without
    if_instructions / a golden answer — absent in ALL passes is not an
    error."""
    passes = [
        self._pass_fn(
            autorater_dblevel_result=f"d{i}", autorater_dblevel_outcome=True
        )
        for i in range(3)
    ]
    ok, data, _ = self._vote(passes)
    self.assertTrue(ok)
    self.assertNotIn("autorater_rubrics_outcome", data)
    self.assertNotIn("autorater_inspection_outcome", data)

  def test_each_pass_gets_a_clean_slate(self):
    """Pass N must not see pass N-1's verdicts (independent votes)."""
    seen = []

    def populate(eval_data, *a, **kw):
      seen.append("autorater_dblevel_result" in eval_data)
      eval_data["autorater_dblevel_result"] = "d"
      eval_data["autorater_dblevel_outcome"] = True
      return True

    ok, _, _ = self._vote([populate, populate, populate])
    self.assertTrue(ok)
    self.assertEqual(seen, [False, False, False])

  def test_stale_scoring_outputs_are_replaced(self):
    """Re-scoring a scored file must not carry stale verdicts from
    dimensions that aren't re-rated this time."""
    data = {
        "sample_id": "S1",
        "model_name": "m",
        "query": "q",
        "autorater_inspection_result": "stale inspection verdict",
        "autorater_inspection_outcome": True,
        "scored_at": "2026-01-01T00:00:00Z",
        "verifier_model": "old-rater",
    }
    passes = [
        self._pass_fn(
            autorater_dblevel_result=f"d{i}", autorater_dblevel_outcome=True
        )
        for i in range(3)
    ]
    ok, data, _ = self._vote(passes, eval_data=data)
    self.assertTrue(ok)
    self.assertNotIn("autorater_inspection_result", data)
    self.assertNotIn("autorater_inspection_outcome", data)
    self.assertIs(data["autorater_dblevel_outcome"], True)

  def test_db_diff_carried_from_pass(self):
    def populate(eval_data, *a, **kw):
      eval_data["db_diff"] = '{"x": 1}'
      eval_data["autorater_dblevel_result"] = "d"
      eval_data["autorater_dblevel_outcome"] = True
      return True

    ok, data, _ = self._vote([populate, populate, populate])
    self.assertTrue(ok)
    self.assertEqual(data["db_diff"], '{"x": 1}')

  def test_run_autoraters_persists_votes_and_majority(self):
    """End-to-end through run_autoraters: 3 mocked passes with a split vote
    persist the majority scalar + full votes list atomically."""
    outcomes = iter([True, False, True])
    texts = iter([
        "Evaluation: CORRECT_CHANGES",
        "Evaluation: INCORRECT_CHANGES",
        "Evaluation: CORRECT_CHANGES",
    ])

    def populate(eval_data, *a, **kw):
      eval_data["autorater_dblevel_result"] = next(texts)
      eval_data["autorater_dblevel_outcome"] = next(outcomes)
      return True

    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "S1.json")
      with open(path, "w") as f:
        json.dump(
            {
                "sample_id": "S1",
                "model_name": "m",
                "query": "q",
            },
            f,
        )
      with patch(
          "multiverse.verification.scoring._run_autoraters_inplace"
      ) as mock_score:
        mock_score.side_effect = populate
        ok = run_autoraters(path, verifier_model="rater")
      self.assertTrue(ok)
      with open(path) as f:
        scored = json.load(f)
    self.assertIs(scored["autorater_dblevel_outcome"], True)
    self.assertEqual(
        scored["autorater_dblevel_result"],
        "Evaluation: CORRECT_CHANGES",
    )
    self.assertEqual(scored["autorater_dblevel_majority_pass"], 1)
    self.assertEqual(len(scored["autorater_votes"]), 3)
    self.assertEqual(scored["verifier_model"], "rater")
    self.assertIn(AUTORATER_MARKER, scored)


class TestWipeHelpers(unittest.TestCase):
  """--force / --force_score wipe primitives."""

  def test_wipe_removes_all_versions_of_only_that_sample(self):
    from multiverse.results.paths import wipe_sample_results

    with tempfile.TemporaryDirectory() as td:
      for name in (
          "S1.json",  # un-timestamped
          "S1.20260101_000000.json",
          "S1.20260102_000000.json",
          "S2.20260101_000000.json",
          "run_metadata.json",
          "run_metadata.20260101_000000.json",
      ):
        with open(os.path.join(td, name), "w") as f:
          json.dump({}, f)
      removed = wipe_sample_results(td, "S1")
      self.assertEqual(removed, 3)
      remaining = sorted(os.listdir(td))
      self.assertEqual(
          remaining,
          [
              "S2.20260101_000000.json",
              "run_metadata.20260101_000000.json",
              "run_metadata.json",
          ],
      )

  def test_wipe_missing_dir_returns_zero(self):
    from multiverse.results.paths import wipe_sample_results

    # Not "/nonexistent/...": on Debian that is the nobody user's home and can
    # exist with mode 0700, which turns ENOENT into EACCES.
    with tempfile.TemporaryDirectory() as td:
      missing_dir = os.path.join(td, "missing")
      self.assertEqual(wipe_sample_results(missing_dir, "S1"), 0)

  def test_wipe_fails_closed_when_result_cannot_be_deleted(self):
    from multiverse.results.paths import wipe_sample_results

    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "S1.20260101_000000.json")
      with open(path, "w") as f:
        json.dump({}, f)
      with patch("multiverse.results.paths.os.remove") as remove:
        remove.side_effect = PermissionError("read-only result")
        with self.assertRaisesRegex(
            RuntimeError, "could not remove prior result"
        ):
          wipe_sample_results(td, "S1")
      self.assertTrue(os.path.exists(path))

  def test_wipe_fails_closed_when_result_directory_is_unreadable(self):
    from multiverse.results.paths import wipe_sample_results

    with patch("multiverse.results.paths.os.listdir") as listdir:
      listdir.side_effect = PermissionError("unreadable directory")
      with self.assertRaisesRegex(
          RuntimeError, "could not inspect prior results"
      ):
        wipe_sample_results("/results/model", "S1")

  def test_strip_demotes_scored_file_to_inputs_only(self):
    from multiverse.verification.score_outputs import strip_autorater_outputs

    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "S1.json")
      payload = {
          "sample_id": "S1",
          "model_name": "m",
          "model_logs": [{"type": "ai", "data": {}}],
          "autorater_dblevel_result": "PASS",
          "autorater_dblevel_outcome": True,
          "autorater_dblevel_majority_pass": 1,
          "autorater_votes": [{"pass": 1}],
          "verifier_model": "rater",
          AUTORATER_MARKER: "2026-01-01T00:00:00Z",
      }
      with open(path, "w") as f:
        json.dump(payload, f)
      self.assertTrue(strip_autorater_outputs(path))
      with open(path) as f:
        on_disk = json.load(f)
    self.assertFalse(has_autorater_outputs(on_disk))
    self.assertNotIn("autorater_votes", on_disk)
    self.assertNotIn(AUTORATER_MARKER, on_disk)
    # The inference record survives.
    self.assertEqual(on_disk["model_logs"], [{"type": "ai", "data": {}}])

  def test_strip_noop_on_inputs_only_file(self):
    from multiverse.verification.score_outputs import strip_autorater_outputs

    with tempfile.TemporaryDirectory() as td:
      path = os.path.join(td, "S1.json")
      payload = {"sample_id": "S1", "model_logs": []}
      with open(path, "w") as f:
        json.dump(payload, f)
      self.assertFalse(strip_autorater_outputs(path))
      with open(path) as f:
        self.assertEqual(json.load(f), payload)


class TestScoringContextPersistenceAndRehydration(unittest.TestCase):
  """Persist rubrics and developer_instruction_text for host-side raters.
  Files missing these fields must be rehydratable from the source task."""

  @staticmethod
  def _authoritative_task():
    return {
        "sample_id": "S1",
        "user_simulation_metadata": {
            "query": "authoritative query",
            "global_context_variables": None,
            "user_goals": [{
                "goal": "authoritative follow-up goal",
                "hidden_information": {"account": "A-17"},
            }],
        },
        "environment_config": {
            "available_services": [],
            "initialization": {},
            "developer_instruction": {
                "instruction_text": "authoritative policy",
                "developer_instruction_chunks": [{
                    "rubrics": [{
                        "rubric": "Follow the authoritative policy",
                        "rubric_verifier": "TRACE",
                    }]
                }],
            },
        },
        "verification": {
            "reference_response": "authoritative answer",
            "gold_db_diff": '{"gridwell_mail": {"created": ["m1"]}}',
            "rubrics": [{
                "rubric": "Create the expected message",
                "rubric_verifier": "DB",
            }],
        },
    }

  def test_filter_keeps_rater_context_fields(self):
    from multiverse.verification.result_preparation import filter_result_payload

    payload = filter_result_payload({
        "rubrics": {"TRACE": ["r1 : TRACE"], "DB": [], "FINAL_RESPONSE": []},
        "developer_instruction_text": "Always narrate.",
        "global_context_variables": {"tz": "UTC"},
        "model_logs": [],
    })
    self.assertIn("rubrics", payload)
    self.assertIn("developer_instruction_text", payload)
    # Never consumed by any rater — stays filtered.
    self.assertNotIn("global_context_variables", payload)

  def test_rehydration_rebuilds_fields_from_source_task(self):
    import json
    import tempfile

    from multiverse.verification.result_preparation import rehydrate_scoring_context

    task = {
        "environment_config": {
            "developer_instruction": {
                "instruction_text": "Summarize before each call.",
                "developer_instruction_chunks": [{
                    "rubrics": [{
                        "rubric": "Summary precedes call",
                        "rubric_verifier": "TRACE",
                    }]
                }],
            }
        },
        "verification": {
            "rubrics": [
                {"rubric": "One email created", "rubric_verifier": "DB"}
            ]
        },
    }
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
      json.dump(task, f)
      path = f.name
    eval_data = {"model_logs": []}
    rehydrate_scoring_context(eval_data, path)
    self.assertEqual(
        eval_data["developer_instruction_text"], "Summarize before each call."
    )
    self.assertIn("One email created : DB", eval_data["rubrics"]["DB"])
    self.assertIn(
        "Summary precedes call : TRACE", eval_data["rubrics"]["TRACE"]
    )

  def test_rehydration_noop_when_fields_present_or_no_source(self):
    from contextlib import redirect_stdout
    import io

    from multiverse.verification.result_preparation import rehydrate_scoring_context

    eval_data = {"rubrics": {"DB": []}, "developer_instruction_text": "x"}
    rehydrate_scoring_context(eval_data, "/nonexistent/task.json")
    self.assertEqual(eval_data["developer_instruction_text"], "x")
    eval_data2 = {}
    output = io.StringIO()
    with redirect_stdout(output):
      rehydrate_scoring_context(eval_data2, None)  # must not raise
    self.assertNotIn("rubrics", eval_data2)
    self.assertIn("WARNING: scoring context is incomplete", output.getvalue())
    self.assertIn("no source sample path", output.getvalue())

  def test_rehydration_warns_when_source_is_missing_or_unreadable(self):
    from contextlib import redirect_stdout
    import io

    from multiverse.verification.result_preparation import rehydrate_scoring_context

    with tempfile.TemporaryDirectory() as td:
      missing = os.path.join(td, "missing.json")
      invalid = os.path.join(td, "invalid.json")
      with open(invalid, "w") as f:
        f.write("{not json")

      output = io.StringIO()
      with redirect_stdout(output):
        rehydrate_scoring_context({}, missing)
        rehydrate_scoring_context({}, invalid)

    warning = output.getvalue()
    self.assertIn(f"source sample does not exist: {missing}", warning)
    self.assertIn(f"source sample could not be read: {invalid}", warning)
    self.assertEqual(warning.count("WARNING: scoring context is incomplete"), 2)

  def test_authoritative_context_overwrites_omitted_and_forged_fields(self):
    from multiverse.verification.result_preparation import rehydrate_scoring_context

    with tempfile.TemporaryDirectory() as td:
      source_path = os.path.join(td, "sample.json")
      with open(source_path, "w", encoding="utf-8") as source_file:
        json.dump(self._authoritative_task(), source_file)
      expected_scoring_digest = sample_input_digests(source_path)[1]

      for staged in (
          {},
          {
              "query": "forged query",
              "developer_instructions": [],
              "developer_instruction_text": "forged policy",
              "rubrics": {"DB": [], "TRACE": [], "FINAL_RESPONSE": []},
              "reference_response": None,
              "multiturn_info": "forged context",
              "gold_diff": {"forged": True},
          },
      ):
        with self.subTest(staged=bool(staged)):
          eval_data = dict(staged)
          rehydrate_scoring_context(
              eval_data,
              source_path,
              authoritative=True,
              expected_sample_scoring_sha256=expected_scoring_digest,
          )
          self.assertEqual(eval_data["query"], "authoritative query")
          self.assertEqual(
              eval_data["developer_instruction_text"], "authoritative policy"
          )
          self.assertEqual(
              eval_data["developer_instructions"][0]["rubrics"][0]["rubric"],
              "Follow the authoritative policy",
          )
          self.assertIn(
              "Create the expected message : DB", eval_data["rubrics"]["DB"]
          )
          self.assertEqual(
              eval_data["reference_response"], "authoritative answer"
          )
          self.assertIn(
              "authoritative follow-up goal", eval_data["multiturn_info"]
          )
          self.assertEqual(
              eval_data["gold_diff"], {"gridwell_mail": {"created": ["m1"]}}
          )

  def test_strict_scoring_fails_closed_when_source_is_unavailable(self):
    from multiverse.verification.scoring import verify_prepared_result

    with tempfile.TemporaryDirectory() as td:
      result_path = os.path.join(td, "result.json")
      original = {
          "sample_id": "S1",
          "model_name": "m",
          "query": "container-authored query",
          "model_logs": [{"type": "ai"}],
      }
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(original, result_file)

      for source_name, source_bytes, expected_kind in (
          ("missing.json", None, "scoring_source_missing"),
          ("invalid.json", b"{not json", "scoring_source_unreadable"),
      ):
        source_path = os.path.join(td, source_name)
        if source_bytes is not None:
          with open(source_path, "wb") as source_file:
            source_file.write(source_bytes)
        failure = {}
        with patch(
            "multiverse.verification.scoring.verify_prepared_result",
            wraps=verify_prepared_result,
        ) as verify:
          ok = run_autoraters(
              result_path,
              verifier_model="rater",
              source_sample_path=source_path,
              require_authoritative_source=True,
              expected_sample_scoring_sha256="a" * 64,
              failure_details=failure,
          )
        self.assertFalse(ok)
        self.assertEqual(failure["error_kind"], expected_kind)
        verify.assert_not_called()
        with open(result_path, encoding="utf-8") as result_file:
          self.assertEqual(json.load(result_file), original)

  def test_strict_scoring_rejects_source_changed_after_scheduling(self):
    with tempfile.TemporaryDirectory() as td:
      result_path = os.path.join(td, "result.json")
      original_result = {
          "sample_id": "S1",
          "model_name": "m",
          "query": "container-authored query",
          "model_logs": [{"type": "ai"}],
      }
      with open(result_path, "w", encoding="utf-8") as result_file:
        json.dump(original_result, result_file)
      source_path = os.path.join(td, "sample.json")
      task = self._authoritative_task()
      with open(source_path, "w", encoding="utf-8") as source_file:
        json.dump(task, source_file)
      scheduled_digest = sample_input_digests(source_path)[1]

      task["verification"][
          "reference_response"
      ] = "answer edited while inference was running"
      with open(source_path, "w", encoding="utf-8") as source_file:
        json.dump(task, source_file)

      failure = {}
      with patch(
          "multiverse.verification.scoring.verify_prepared_result"
      ) as verify:
        ok = run_autoraters(
            result_path,
            verifier_model="rater",
            source_sample_path=source_path,
            require_authoritative_source=True,
            expected_sample_scoring_sha256=scheduled_digest,
            failure_details=failure,
        )

      self.assertFalse(ok)
      self.assertEqual(
          failure["error_kind"], "scoring_source_identity_mismatch"
      )
      verify.assert_not_called()
      with open(result_path, encoding="utf-8") as result_file:
        self.assertEqual(json.load(result_file), original_result)


class TestRubricFailureNotSilentNA(unittest.TestCase):
  """A rater failure with instructions present leaves the sample unscored.
  It must not use the neutral outcome reserved for tasks without instructions.
  """

  def test_evaluator_none_with_instructions_is_failure(self):
    from unittest.mock import MagicMock
    from unittest.mock import patch

    from multiverse.verification import instruction_following as instruction_rater

    data = {
        "developer_instructions": [{"instruction": "do X"}],
        "query": "q",
        "parsed_logs": "logs",
        "db_diff": "{}",
    }
    evaluator = MagicMock()
    evaluator.evaluate.return_value = None
    with patch.object(
        instruction_rater,
        "setup_instruction_following_evaluator",
        return_value=evaluator,
    ):
      result, success = (
          instruction_rater.evaluate_instruction_following_rubrics(data)
      )
    self.assertFalse(success)
    self.assertIn("rubric rater returned no result", result)

  def test_no_instructions_still_neutral(self):
    from multiverse.verification.instruction_following import evaluate_instruction_following_rubrics

    result, success = evaluate_instruction_following_rubrics(
        {"developer_instructions": None}
    )
    self.assertIsNone(result)
    self.assertTrue(success)


class TestTerminationMalformedGuard(unittest.TestCase):
  """Error-gate MALFORMED verdicts are authoritative.
  Negated category mentions in explanatory text must not override them."""

  def test_negated_mention_not_context_window(self):
    from multiverse.execution.engine import termination_reason_from_error_text

    self.assertIsNone(
        termination_reason_from_error_text(
            "[error_gate] malformed: The response body is empty and the log"
            " contains tool schema validation errors rather than an"
            " infrastructure or context window failure."
        )
    )

  def test_genuine_context_window_still_classified(self):
    from multiverse.execution.engine import termination_reason_from_error_text

    self.assertEqual(
        termination_reason_from_error_text(
            "litellm.BadRequestError: maximum context length (131072)"
        ),
        "context_window",
    )
    self.assertEqual(
        termination_reason_from_error_text(
            "context length exceeded ([error_gate] context_window): x"
        ),
        "context_window",
    )


class TestFormatterDefensiveArgs(unittest.TestCase):
  """Render non-dict tool-call arguments without crashing the formatter
  or reclassifying the sample as an infrastructure failure."""

  def test_non_dict_args_render(self):
    from multiverse.verification.log_formatter import LogFormatter

    self.assertEqual(LogFormatter.format_call_args(True), "True")
    self.assertEqual(LogFormatter.format_call_args(None), "None")
    self.assertEqual(LogFormatter.format_call_args([1, 2]), "[1, 2]")
    self.assertEqual(LogFormatter.format_call_args({"a": 1}), "a=1")

  def test_log_openai_with_bool_args_does_not_crash(self):
    from multiverse.verification.log_formatter import LogFormatter

    entries = [{
        "type": "ai",
        "data": {
            "content": "",
            "tool_calls": [{"name": "f", "args": True, "id": "c1"}],
        },
    }]
    out = LogFormatter().format_logs(
        entries, "m", provider=None, is_harness=True
    )
    self.assertIn("f(True)", out["logs"])


class TestStoredFormattedTrace(unittest.TestCase):
  """Results retain the formatted transcript for viewers and other readers."""

  def test_prepare_persists_the_formatted_transcript(self):
    from multiverse.verification.result_preparation import prepare_inference_inputs

    data = {"model_logs": [{"type": "ai", "data": {"content": "final answer"}}]}
    prepare_inference_inputs(data, "gemini-3.5-flash")
    self.assertIn("Entry type: ai", data["parsed_logs"])
    self.assertIn("final answer", data["parsed_logs"])
    self.assertNotIn("rater_trace", data)

  def test_anthropic_text_and_calls_keep_their_original_order(self):
    from multiverse.verification.log_formatter import LogFormatter

    out = LogFormatter().format_logs(
        [{
            "type": "ai",
            "data": {
                "content": [
                    {"type": "text", "text": "before"},
                    {
                        "type": "tool_use",
                        "id": "call-1",
                        "name": "lookup",
                        "input": {"q": "x"},
                    },
                    {"type": "text", "text": "after"},
                ]
            },
        }],
        "claude-sonnet-5",
        provider="anthropic",
    )
    logs = out["logs"]
    self.assertLess(logs.index("before"), logs.index("Function call:"))
    self.assertLess(logs.index("Function call:"), logs.index("after"))

  def test_exact_serialized_anthropic_response_emits_each_call_once(self):
    from types import SimpleNamespace

    from multiverse.llm.anthropic_client import AnthropicClient
    from multiverse.llm.messages import messages_to_dict
    from multiverse.verification.log_formatter import LogFormatter

    client = AnthropicClient.__new__(AnthropicClient)
    client.supports_thinking = False
    response = SimpleNamespace(
        content=[
            SimpleNamespace(type="text", text="before"),
            SimpleNamespace(
                type="tool_use",
                id="call-1",
                name="lookup",
                input={"q": "x"},
            ),
            SimpleNamespace(type="text", text="after"),
        ],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
        stop_reason="tool_use",
    )
    saved_entry = messages_to_dict(
        [client._parse_anthropic_response(response)]
    )[0]

    # This is the real client shape: the same call exists in the interleaved
    # Anthropic content stream and the parallel LangChain-compatible list.
    self.assertEqual(saved_entry["data"]["content"][1]["id"], "call-1")
    self.assertEqual(saved_entry["data"]["tool_calls"][0]["id"], "call-1")

    out = LogFormatter().format_logs(
        [saved_entry], "claude-sonnet-5", provider="anthropic"
    )
    content_only_entry = json.loads(json.dumps(saved_entry))
    content_only_entry["data"]["tool_calls"] = []
    content_only = LogFormatter().format_logs(
        [content_only_entry], "claude-sonnet-5", provider="anthropic"
    )
    self.assertEqual(out["fnCount"], 1)
    self.assertEqual(out["logs"].count("Function call:"), 1)
    # Scoring A/B: the real dual-carrier client output must produce exactly
    # the same verifier transcript as the canonical content-stream-only shape.
    self.assertEqual(out["logs"], content_only["logs"])
    self.assertEqual(out["fnCount"], content_only["fnCount"])

  def test_native_activity_is_visible_but_not_counted_as_semantic_call(self):
    from multiverse.verification.log_formatter import LogFormatter

    out = LogFormatter().format_logs(
        [{
            "type": "ai",
            "data": {
                "content": [{
                    "type": "native_activity",
                    "tool_name": "exec",
                    "arguments": {"command": "echo unrelated; curl multiverse"},
                    "result": "shell output",
                    "native_call_id": "native-1",
                }],
                "tool_calls": [{
                    "name": "gridwell_mail_search",
                    "args": {"q": "x"},
                    "id": "semantic-1",
                }],
            },
        }],
        "gpt-5.4",
        is_harness=True,
    )

    self.assertEqual(out["fnCount"], 1)
    self.assertIn(
        "Native activity (not counted as function call):", out["logs"]
    )
    self.assertIn("echo unrelated", out["logs"])
    self.assertIn("gridwell_mail_search(q='x')", out["logs"])

  def test_projected_native_activity_is_not_repeated_in_parsed_logs(self):
    from multiverse.verification.log_formatter import LogFormatter

    out = LogFormatter().format_logs(
        [
            {
                "type": "ai",
                "data": {
                    "content": [
                        {
                            "type": "native_activity",
                            "tool_name": "exec",
                            "arguments": {
                                "command": "curl multiverse-rest-gate"
                            },
                            "result": "raw response",
                            "native_call_id": "exec-1",
                        },
                        {
                            "type": "native_activity",
                            "tool_name": "exec",
                            "arguments": {"command": "printf local-audit"},
                            "result": "local-audit",
                            "native_call_id": "unprojected",
                        },
                    ],
                    "tool_calls": [{
                        "name": "generic_reminders_create_reminder",
                        "args": {"title": "Follow up"},
                        "id": "call-1",
                        "projection_native_call_id": "exec-1",
                    }],
                },
            },
            {
                "type": "ai",
                "data": {
                    "content": [{
                        "type": "native_activity",
                        "result": "later raw response",
                        "native_call_id": "exec-1",
                    }],
                    "tool_calls": [],
                },
            },
        ],
        "gemini-3.5-flash",
        is_harness=True,
    )

    self.assertEqual(out["fnCount"], 1)
    self.assertNotIn("curl multiverse-rest-gate", out["logs"])
    self.assertNotIn("raw response", out["logs"])
    self.assertIn("printf local-audit", out["logs"])
    self.assertEqual(out["logs"].count("Entry type: ai"), 1)

  def test_parallel_calls_remain_in_one_assistant_entry_and_in_order(self):
    from multiverse.verification.log_formatter import LogFormatter

    out = LogFormatter().format_logs(
        [{
            "type": "ai",
            "data": {
                "content": "checking both",
                "tool_calls": [
                    {"name": "lookup_a", "args": {"q": "a"}, "id": "a"},
                    {"name": "lookup_b", "args": {"q": "b"}, "id": "b"},
                ],
            },
        }],
        "gpt-5.4",
        is_harness=True,
    )

    self.assertEqual(out["logs"].count("Entry type: ai"), 1)
    self.assertEqual(out["logs"].count("Function call:"), 2)
    self.assertLess(
        out["logs"].index("lookup_a"), out["logs"].index("lookup_b")
    )


class TestVerifierPromptDesign260724(unittest.TestCase):
  """The DB verifier receives multi-turn Context in the flat format.
  It must not receive Case Description, and the IF verifier must not
  receive oracle-only context."""

  def test_db_prompt_has_context_without_case_description(self):
    from multiverse.verification.prompts import DATABASE_STATE_VERIFIER_PROMPT as P

    self.assertIn("<Context>\n{context_text}", P)
    self.assertLess(P.index("<Query>"), P.index("<Context>"))
    self.assertLess(P.index("<Context>"), P.index("<Model_Database_Diff>"))
    self.assertNotIn("case description", P.lower())
    self.assertNotIn("case_description", P.lower())
    self.assertNotIn("evaluator-only", P.lower())
    self.assertNotIn("not shown to the AI", P)
    # Context uses elicitation framing: the information
    # is what the AI must ASK the user for, not an oracle label.
    self.assertIn("expected to ask the user for", P)
    self.assertIn("A database diff contains changed paths only", P)
    self.assertIn("not evidence that candidate content was invented", P)

  def test_db_prompt_formats_with_evaluator_kwargs(self):
    from multiverse.verification.prompts import DATABASE_STATE_VERIFIER_PROMPT as P

    rendered = P.format(
        query_text="q",
        model_diff="{}",
        golden_diff="{}",
        rubrics="",
        developer_instruction="",
        context_text="",
        per_rubric_score_format="",
    )
    self.assertIn("<Context>\n\n</Context>", rendered)
    self.assertNotIn("{context_text}", rendered)

  def test_if_prompt_untouched_no_context_no_case(self):
    """The IF rater's input surface must stay oracle-free."""
    from multiverse.verification.prompts import INSTRUCTION_FOLLOWING_VERIFIER_PROMPT as P

    self.assertNotIn("{context_text}", P)
    self.assertNotIn("{case_description}", P)

  def test_instruction_rater_does_not_receive_briefing_context(self):
    from unittest.mock import patch

    from multiverse.verification import instruction_following as instruction_rater

    captured = {}

    class _FakeGen:

      def evaluate(self, **kw):
        captured.update(kw)
        return "Evaluation: SATISFIES_ALL_EXPECTATIONS"

    with patch.object(
        instruction_rater,
        "setup_instruction_following_evaluator",
        return_value=_FakeGen(),
    ):
      result, ok = instruction_rater.evaluate_instruction_following_rubrics({
          "developer_instructions": [{"rubrics": []}],
          "query": "do the thing",
          "parsed_logs": "### Entry",
          "db_diff": {},
          "developer_instruction_text": "",
          "multiturn_info": "Goal line\nhidden key: hidden value",
      })
    self.assertTrue(ok)
    self.assertNotIn("context_text", captured)
    self.assertEqual(captured["model_logs"], "### Entry")

  def test_evaluate_database_level_does_not_pass_case_description(self):
    """The active DB evaluator has no Case Description prompt input."""
    from unittest.mock import patch

    from multiverse.verification.evaluator import Evaluator
    from multiverse.verification.evaluator import SimplePromptTemplate

    ev = Evaluator.__new__(Evaluator)
    ev.database_prompt = SimplePromptTemplate(
        "CTX=[{context_text}] Q=[{query_text}]"
        " {model_diff}{golden_diff}{rubrics}{developer_instruction}"
        "{per_rubric_score_format}"
    )
    ev.multiturn_info = "the goal"
    with (
        patch.object(
            ev.database_prompt,
            "format",
            wraps=ev.database_prompt.format,
        ) as mock_format,
        patch.object(Evaluator, "_invoke_llm", return_value="ok") as mock_llm,
    ):
      ev.evaluate_database_level(
          query_text="q",
          model_diff={},
          golden_diff={},
      )
    self.assertNotIn("case_description", mock_format.call_args.kwargs)
    prompt_sent = mock_llm.call_args[0][0]
    self.assertIn("CTX=[the goal]", prompt_sent)


class TestH12NoFabricatedVerdict(unittest.TestCase):
  """H12: an absent terminal record must never become a scored failure.

  `execution_item.get("execution_successful", False)` turned a partial
  payload — one whose last model_logs entry is an AI message rather than the
  execution result — into a fabricated assertion FAILURE. Absent data must
  leave the outcome None so the sample stays unscored and re-rateable.
  """

  def _prepare(self, logs):
    from multiverse.verification.result_preparation import prepare_inference_inputs

    data = {"model_logs": logs, "sample_id": "s1"}
    prepare_inference_inputs(data, "gemini-3.5-flash", agent_type="llm_agent")
    return data

  def test_ai_only_partial_payload_stays_unscored(self):
    logs = [
        {"type": "human", "data": {"content": "do the thing"}},
        {"type": "ai", "data": {"content": "I did the thing"}},
    ]
    data = self._prepare(logs)
    self.assertIsNone(
        data["final_assertion_outcome"],
        "a partial payload must not fabricate an assertion verdict",
    )

  def test_genuine_terminal_failure_still_scores_false(self):
    """A real terminal failure is scored False, not skipped."""
    logs = [
        {"type": "ai", "data": {"content": "done"}},
        {
            "execution_successful": False,
            "final_assertion_errors": ["AssertionError: nope"],
        },
    ]
    data = self._prepare(logs)
    self.assertIs(data["final_assertion_outcome"], False)

  def test_genuine_terminal_success_still_scores_true(self):
    logs = [
        {"type": "ai", "data": {"content": "done"}},
        {"execution_successful": True},
    ]
    data = self._prepare(logs)
    self.assertIs(data["final_assertion_outcome"], True)


class TestH12SummaryUsesScoredSubset(unittest.TestCase):
  """H12: per-dimension metrics and the overall rate must describe the same
  population. Individual metrics read evaluated_df while overall used
  scored_df, so a dimension's denominator could exceed the overall total."""

  def test_individual_metrics_exclude_unscored_rows(self):
    import csv as _csv
    import tempfile

    from multiverse.results import summary as summarize_results

    model = "m"
    rows = [
        {  # fully scored pass
            "sample_id": "a",
            f"{model}_final_assertion_outcome": "True",
            f"{model}_autorater_dblevel_outcome": "True",
            f"{model}_skipped": "",
        },
        {  # unscored (dblevel missing) — must not inflate the assertion metric
            "sample_id": "b",
            f"{model}_final_assertion_outcome": "True",
            f"{model}_autorater_dblevel_outcome": "",
            f"{model}_skipped": "",
        },
    ]
    with tempfile.NamedTemporaryFile(
        "w", suffix=".csv", delete=False, newline=""
    ) as fh:
      w = _csv.DictWriter(fh, fieldnames=list(rows[0]))
      w.writeheader()
      w.writerows(rows)
      path = fh.name

    captured = {}

    def _capture(m, stats):
      captured[m] = stats

    with mock.patch.object(summarize_results, "print_model_stats", _capture):
      summarize_results.summarize_results_from_csv(path)

    stats = captured[model]
    self.assertEqual(stats["total"], 1, "only the scored row counts")
    self.assertEqual(stats["unscored"], 1)
    self.assertEqual(
        stats["assertion"]["total"],
        stats["total"],
        "per-dimension denominator must match the scored population",
    )


class TestInspectionParserExactBoolean(unittest.TestCase):
  """The inspection fallback must capture only the labeled boolean.

  A pattern that captures the rest of the line, combined with a substring
  test for "true" before "false", would score
    responses_are_same: false, ... the true claim differs
  as True. Ambiguous/malformed output must return None (unscored,
  re-rateable) rather than a guessed verdict.
  """

  def _verdict(self, text):
    from multiverse.verification.verdicts import inspection_outcome_from_result

    return inspection_outcome_from_result(text)

  def test_plain_json_still_primary(self):
    self.assertIs(self._verdict('{"responses_are_same": true}'), True)
    self.assertIs(self._verdict('{"responses_are_same": false}'), False)

  def test_fenced_json_still_supported(self):
    self.assertIs(
        self._verdict('```json\n{"responses_are_same": false}\n```'), False
    )

  def test_annotated_labels(self):
    self.assertIs(self._verdict("responses_are_same: true"), True)
    self.assertIs(self._verdict('responses_are_same: "false"'), False)
    self.assertIs(self._verdict("**responses_are_same**: true"), True)

  def test_false_followed_by_the_word_true_stays_false(self):
    """The exact reproduction from the review."""
    self.assertIs(
        self._verdict("responses_are_same: false, ... the true claim differs"),
        False,
    )

  def test_non_boolean_value_is_unresolved(self):
    self.assertIsNone(self._verdict("responses_are_same: maybe"))
    self.assertIsNone(self._verdict("responses_are_same: 1"))

  def test_missing_label_is_unresolved(self):
    self.assertIsNone(self._verdict("The two answers look alike to me."))
    self.assertIsNone(self._verdict(""))


class TestInspectionWrappedAndAmbiguousOutput(unittest.TestCase):

  def _verdict(self, text):
    from multiverse.verification.verdicts import inspection_outcome_from_result

    return inspection_outcome_from_result(text)

  def test_json_wrapped_in_prose_or_fence_is_supported(self):
    self.assertIs(self._verdict('Result: {"responses_are_same": false}'), False)
    self.assertIs(
        self._verdict(
            'Analysis follows.\n```json\n{"responses_are_same": true}\n```'
        ),
        True,
    )

  def test_generic_evaluation_line_is_not_inspection_verdict(self):
    self.assertIsNone(self._verdict("Evaluation: false"))

  def test_conflicting_verdicts_are_unresolved(self):
    cases = (
        (
            'Initially {"responses_are_same": true};\n'
            "correction: responses_are_same: false"
        ),
        '{"responses_are_same": true} then {"responses_are_same": false}',
        (
            '```json\n{"responses_are_same": true}\n```\n'
            "Correction: responses_are_same: false"
        ),
    )
    for text in cases:
      with self.subTest(text=text):
        self.assertIsNone(self._verdict(text))

  def test_consistent_restatement_is_supported(self):
    self.assertIs(
        self._verdict(
            "responses_are_same: true and again responses_are_same: true"
        ),
        True,
    )

  def test_examples_schemas_and_boolean_placeholders_are_not_verdicts(self):
    cases = (
        'Example format: {"responses_are_same": false}',
        'Example format:\nResult: {"responses_are_same": false}',
        "Example:\nResult: responses_are_same: true",
        "responses_are_same: true/false",
        "responses_are_same: false | true",
        "responses_are_same: true or false",
    )
    for text in cases:
      with self.subTest(text=text):
        self.assertIsNone(self._verdict(text))

  def test_example_does_not_shadow_explicit_final_verdict(self):
    self.assertIs(
        self._verdict(
            'Example: {"responses_are_same": false}\n'
            'Final result: {"responses_are_same": true}'
        ),
        True,
    )

  def test_suffix_disclaimer_marks_candidate_as_example(self):
    self.assertIsNone(
        self._verdict(
            "responses_are_same: true is only the example format, not my"
            " verdict."
        )
    )

  def test_structured_explanation_is_not_scanned_for_labels(self):
    self.assertIs(
        self._verdict(
            '{"responses_are_same": true, "rating_explanation": '
            '"The assistant wrote responses_are_same: false."}'
        ),
        True,
    )

  def test_nested_braces_in_string_do_not_break_embedded_json(self):
    self.assertIs(
        self._verdict(
            'Result: {"responses_are_same": true, "rating_explanation": '
            '"Both include {\\"status\\": \\"done\\"}."}'
        ),
        True,
    )
