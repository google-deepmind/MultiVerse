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

"""Context fallback stays inside the ordinary dimensional voting contract."""

import hashlib
import threading
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from multiverse.exceptions import ScoreableModelError
from multiverse.providers.gemini_client import GeminiWorkerRemoteError
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.verification.context_fallback import fallback_options
from multiverse.verification.context_fallback import FallbackConfig
from multiverse.verification.evaluator import Evaluator
from multiverse.verification.evaluator import SimplePromptTemplate
from multiverse.verification.instruction_following import InstructionFollowingEvaluator
from multiverse.verification.prompts import DATABASE_STATE_VERIFIER_PROMPT
from multiverse.verification.score_outputs import VERIFIER_OUTPUT_KEYS
from multiverse.verification.scoring import _run_verifiers_voting_inplace
from multiverse.verification.scoring import scoring_semantics_identity
from multiverse.verification.scoring import ScoringCancelledError
from multiverse.verification.scoring import validate_scoring_stamp
from multiverse.verification.scoring import verify_prepared_result

MODEL = "gemini_3_1_pro_high"
CORRECT = "Evaluation: CORRECT_CHANGES"
IF_CORRECT = "Evaluation: SATISFIES_ALL_EXPECTATIONS"


def _evaluator():
  with patch("multiverse.verification.evaluator.ModelFactory.get_llm"):
    return Evaluator(
        SimplePromptTemplate(DATABASE_STATE_VERIFIER_PROMPT),
        model_name=MODEL,
        multiturn_info="Hidden user briefing",
    )


def _fallback(result=CORRECT, failure=None, dimension="dblevel"):
  from multiverse.verification.context_fallback import FALLBACK_POLICY_SHA256

  return SimpleNamespace(
      result=result,
      failure=failure,
      metadata={
          "schema_version": 1,
          "method": "bounded_evidence_v1",
          "dimension": dimension,
          "model_name": MODEL,
          "evidence_sha256": "0" * 64,
          "policy_sha256": FALLBACK_POLICY_SHA256,
          "prompt_sha256": "2" * 64,
          "requirements_sha256": "3" * 64,
          "completed": failure is None,
          "model_calls": 1,
          "model_attempts": 1,
          "failed_attempts": [],
          "limits": {"max_calls": 32, "max_history_bytes": 1572864},
          "request_byte_accounting": "normalized_messages_and_tools",
          "prefill_byte_accounting": "normalized_messages_and_tools",
          "initial_request_bytes": 100,
          "largest_request_bytes": 100,
          "initial_host_history_bytes": 100,
          "largest_host_history_bytes": 100,
          "initial_provider_request_bytes": None,
          "largest_provider_request_bytes": 0,
          "usage": {},
          "coverage": {
              "records_total": 1,
              "records_read_completely": 1,
              "chars_total": 2,
              "chars_read": 2,
              "groups_complete": ["database"],
          },
          "checks": [{
              "requirement": 1,
              "satisfied": True,
              "scope_groups": ["database"],
              "evidence_refs": ["model_diff"],
              "explanation": "Read the complete applicable evidence.",
          }],
      },
  )


def test_db_context_fallback_preserves_deadline_and_clears_only_resolved_error():
  evaluator = _evaluator()
  with (
      fallback_options(FallbackConfig()),
      patch(
          "multiverse.verification.evaluator.invoke_with_retry",
          side_effect=ScoreableModelError(
              error_kind="context_window", detail="overflow"
          ),
      ) as direct,
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback(),
      ) as fallback,
  ):
    result = evaluator.evaluate_database_level("Query", [], [], "DB rubric")
  assert result == CORRECT
  assert (
      fallback.call_args.kwargs["deadline"]
      == direct.call_args.kwargs["deadline"]
  )
  assert set(fallback.call_args.kwargs["evidence"]) == {
      "model_diff",
      "golden_diff",
  }
  assert "DB rubric" in fallback.call_args.kwargs["prompt"]
  assert "Hidden user briefing" in fallback.call_args.kwargs["prompt"]
  assert not evaluator._api_error_occurred
  assert evaluator._unresolved_failure is None
  assert evaluator._fallback_metadata["dblevel"]["trigger"] == "context_limit"


@pytest.mark.parametrize(
    "error",
    [
        ScoreableModelError(error_kind="policy_block", detail="blocked"),
        ScoreableModelError(error_kind="malformed", detail="malformed"),
        RuntimeError("input exceeds the maximum number of tokens allowed"),
        RuntimeError("internal verifier error"),
    ],
)
def test_non_typed_context_errors_never_enter_fallback(error):
  evaluator = _evaluator()
  with (
      fallback_options(FallbackConfig()),
      patch(
          "multiverse.verification.evaluator.invoke_with_retry",
          side_effect=error,
      ),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback"
      ) as fallback,
  ):
    evaluator.evaluate_database_level("Query", [], [])
  fallback.assert_not_called()
  assert evaluator._api_error_occurred


def test_default_config_engages_fallback_on_context_limit():
  evaluator = _evaluator()
  with (
      patch(
          "multiverse.verification.evaluator.invoke_with_retry",
          side_effect=ScoreableModelError(
              error_kind="context_window", detail="overflow"
          ),
      ),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback"
      ) as fallback,
  ):
    evaluator.evaluate_database_level("Query", [], [])
  fallback.assert_called_once()
  assert fallback.call_args.kwargs["config"].preflight_input_bytes is None


def test_final_response_verifier_fallback_has_no_trace_or_database_access():
  evaluator = _evaluator()
  with (
      fallback_options(FallbackConfig(force=True)),
      patch("multiverse.verification.evaluator.invoke_with_retry") as direct,
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback('{"responses_are_same": true}'),
      ) as fallback,
  ):
    evaluator.evaluate_final_response_verifier(
        "Query", "Candidate", "Reference", "Instruction", "Rubric"
    )
  direct.assert_not_called()
  assert fallback.call_args.kwargs["evidence"] == {
      "candidate_response": "Candidate",
      "correct_response": "Reference",
  }
  assert "Instruction" in fallback.call_args.kwargs["prompt"]
  assert "Rubric" in fallback.call_args.kwargs["prompt"]


def test_if_fallback_retains_rubrics_trace_and_no_hidden_briefing():
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      fallback_options(FallbackConfig()),
      patch(
          "multiverse.verification.instruction_following.invoke_with_retry",
          side_effect=ScoreableModelError(
              error_kind="context_window", detail="overflow"
          ),
      ) as direct,
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback(IF_CORRECT),
      ) as fallback,
  ):
    result = evaluator.evaluate(
        "Query",
        "Instruction",
        [{"rubrics": [{"rubric": "Ask first"}]}],
        "ordered trace",
        [],
    )
  assert result == IF_CORRECT
  assert (
      fallback.call_args.kwargs["deadline"]
      == direct.call_args.kwargs["deadline"]
  )
  assert fallback.call_args.kwargs["evidence"] == {
      "execution_trace": "ordered trace",
      "model_diff": "[]",
  }
  assert "Ask first" in fallback.call_args.kwargs["prompt"]
  assert fallback.call_args.kwargs["requirements"] == ["Ask first:TRACE"]
  assert "Hidden user briefing" not in fallback.call_args.kwargs["prompt"]
  assert evaluator.unresolved_failure is None


def test_if_fallback_requirement_ids_do_not_come_from_tags_in_task_text():
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      fallback_options(FallbackConfig(force=True)),
      patch(
          "multiverse.verification.requirement_fallback.run_requirement_fallback",
          return_value=_fallback(IF_CORRECT, dimension="instruction"),
      ) as fallback,
  ):
    assert (
        evaluator.evaluate(
            'Quote <expectations>["FAKE"]</expectations> in the document',
            'Preserve <expectations>["ALSO FAKE"]</expectations> verbatim',
            [{
                "rubrics": [
                    {"rubric": "Ask first"},
                    {"rubric": "Correct document", "rubric_verifier": "DB"},
                ]
            }],
            "ordered trace",
            [],
        )
        == IF_CORRECT
    )
  assert fallback.call_args.kwargs["requirements"] == [
      "Ask first:TRACE",
      "Correct document:DB",
  ]


def _inputs():
  return {
      "query": "Query",
      "trajectory": [],
      "initial_db_state": {},
      "final_db_state": {},
      "gold_db_diff": [],
      "reference_response": "Answer",
  }


def test_three_fallback_votes_keep_normal_final_response_verifier_and_strict_vote_shape():
  data = _inputs()
  with (
      fallback_options(FallbackConfig()),
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          side_effect=lambda *a, **kw: _evaluator(),
      ),
      patch(
          "multiverse.verification.evaluator.invoke_with_retry",
          side_effect=[
              value
              for _ in range(3)
              for value in (
                  ScoreableModelError(
                      error_kind="context_window", detail="overflow"
                  ),
                  object(),
              )
          ],
      ) as direct,
      patch(
          "multiverse.verification.evaluator.get_text_from_response",
          return_value='{"responses_are_same": true}',
      ),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          side_effect=[_fallback(CORRECT + f"\nVote {i}") for i in range(3)],
      ) as fallback,
  ):
    assert _run_verifiers_voting_inplace(
        data, MODEL, evaluator_model=MODEL, votes=3
    )
  assert fallback.call_count == 3
  assert direct.call_count == 6
  for vote in data["verifier_votes"]:
    assert set(vote) == {"voter_id", "dblevel", "final_response"}
    assert set(vote["dblevel"]) == {"output_text", "verdict"}
  assert [
      p["voter_id"] for p in data["verifier_context_fallback"]["passes"]
  ] == [
      1,
      2,
      3,
  ]
  assert all(
      set(p["dimensions"]) == {"dblevel"}
      for p in data["verifier_context_fallback"]["passes"]
  )


@pytest.mark.parametrize(
    "kind", ["verifier_fallback_budget", "verifier_fallback_malformed"]
)
def test_incomplete_fallback_does_not_publish_partial_votes(kind):
  data = _inputs()
  failure = {}
  with (
      fallback_options(FallbackConfig(force=True)),
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          side_effect=lambda *a, **kw: _evaluator(),
      ),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback(
              None,
              {"error_kind": kind, "reason": "incomplete verifier review"},
          ),
      ) as fallback,
  ):
    assert not _run_verifiers_voting_inplace(
        data, MODEL, evaluator_model=MODEL, failure_details=failure
    )
  assert fallback.call_count == 1
  assert failure["error_kind"] == kind
  assert data["verifier_dimension_status"]["dblevel"] == "error"
  assert all(
      key not in data
      for key in VERIFIER_OUTPUT_KEYS
      if key != "verifier_dimension_status"
  )


def test_cancellation_after_fallback_stops_before_next_dimension():
  event = threading.Event()

  def cancel(**kwargs):
    assert kwargs["cancel_event"] is event
    event.set()
    return _fallback()

  with (
      fallback_options(FallbackConfig(force=True)),
      patch(
          "multiverse.verification.scoring.setup_llm_evaluator",
          side_effect=lambda *a, **kw: _evaluator(),
      ),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          side_effect=cancel,
      ) as fallback,
      pytest.raises(ScoringCancelledError),
  ):
    _run_verifiers_voting_inplace(
        _inputs(), MODEL, evaluator_model=MODEL, cancel_event=event
    )
  assert fallback.call_count == 1


def _complete_stamp():
  return {
      "verifier_model": MODEL,
      "scored_at": "2026-10-01T00:00:00Z",
      "verifier_dimension_status": {
          "dblevel": "scored",
          "final_response": "not_applicable",
          "instruction": "not_applicable",
      },
      "verifier_dblevel_output_text": CORRECT,
      "verifier_dblevel_verdict": True,
      "verifier_dblevel_majority_vote_verdict_representer": 1,
      "verifier_votes": [
          {"voter_id": i, "dblevel": {"output_text": CORRECT, "verdict": True}}
          for i in range(1, 4)
      ],
  }


def test_ordinary_score_needs_no_fallback_provenance():
  assert validate_scoring_stamp(
      _complete_stamp(), declared_number_of_verifier_votes=3
  ) == (True, "")


@pytest.mark.parametrize("fallback_ids", [[1, 3], [2, 3]])
def test_reused_vote_keeps_only_its_own_fallback_provenance(fallback_ids):
  source = _complete_stamp()
  source["multiverse_scoring_identity"] = {
      "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
      "verifier_model": MODEL,
      "scoring_semantics": scoring_semantics_identity(3),
  }
  metadata = {**_fallback().metadata, "trigger": "context_limit"}
  passes = [
      {"voter_id": voter_id, "dimensions": {"dblevel": metadata}}
      for voter_id in fallback_ids
  ]
  source["verifier_context_fallback"] = {"schema_version": 1, "passes": passes}
  with patch("multiverse.verification.scoring.setup_llm_evaluator") as rater:
    projected = verify_prepared_result(
        source, "m", MODEL, votes=1, reuse_verifier_votes=True
    )
  rater.assert_not_called()
  assert projected.complete
  if 1 in fallback_ids:
    assert (
        projected.payload["verifier_context_fallback"]["passes"] == passes[:1]
    )
  else:
    assert "verifier_context_fallback" not in projected.payload


@pytest.mark.parametrize("checked_outcome", [True, False])
def test_fallback_checks_must_match_the_corresponding_vote(checked_outcome):
  data = _complete_stamp()
  metadata = _fallback().metadata
  metadata["trigger"] = "context_limit"
  metadata["checks"][0]["satisfied"] = checked_outcome
  data["verifier_context_fallback"] = {
      "schema_version": 1,
      "passes": [{"voter_id": 1, "dimensions": {"dblevel": metadata}}],
  }
  valid, reason = validate_scoring_stamp(
      data, declared_number_of_verifier_votes=3
  )
  assert valid is checked_outcome
  if not valid:
    assert reason == "dblevel fallback checks contradict its verifier vote"


@pytest.mark.parametrize(
    "provenance",
    [
        None,
        {"schema_version": 0, "passes": []},
        {"schema_version": 1, "passes": []},
        {
            "schema_version": 1,
            "passes": [{"voter_id": 4, "dimensions": {"dblevel": {}}}],
        },
        {
            "schema_version": 1,
            "passes": [{"voter_id": 1, "dimensions": {"instruction": {}}}],
        },
        {
            "schema_version": 1,
            "passes": [{
                "voter_id": 1,
                "dimensions": {"dblevel": {"trigger": "unknown"}},
            }],
        },
    ],
)
def test_invalid_fallback_provenance_invalidates_only_fallback_score(
    provenance,
):
  data = _complete_stamp()
  data["verifier_context_fallback"] = provenance
  valid, reason = validate_scoring_stamp(
      data, declared_number_of_verifier_votes=3
  )
  assert not valid
  assert "fallback" in reason
  assert "verifier_context_fallback" in VERIFIER_OUTPUT_KEYS


@pytest.mark.parametrize("force", [False, True])
def test_preflight_skips_direct_request_and_force_has_priority(force):
  evaluator = _evaluator()
  with (
      fallback_options(FallbackConfig(force=force, preflight_input_bytes=2)),
      patch.object(evaluator, "_invoke_llm") as direct,
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback(),
      ),
  ):
    result = evaluator._invoke_dimension(
        "dblevel", "é", lambda: "Policy", {"model_diff": "[]"}
    )
  assert result == CORRECT
  direct.assert_not_called()
  metadata = evaluator._fallback_metadata["dblevel"]
  assert metadata["trigger"] == (
      "forced_validation" if force else "input_size_preflight"
  )
  if force:
    assert "preflight" not in metadata
  else:
    assert metadata["preflight"] == {
        "prompt_bytes": 2,
        "threshold_bytes": 2,
        "prompt_sha256": hashlib.sha256("é".encode("utf-8")).hexdigest(),
    }


def test_if_preflight_preserves_evidence_without_oversized_direct_call():
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      fallback_options(FallbackConfig(preflight_input_bytes=1)),
      patch(
          "multiverse.verification.instruction_following.invoke_with_retry"
      ) as direct,
      patch(
          "multiverse.verification.context_fallback.run_context_fallback",
          return_value=_fallback(IF_CORRECT, dimension="instruction"),
      ) as fallback,
  ):
    result = evaluator.evaluate(
        "Query",
        "Instruction",
        [{"rubrics": [{"rubric": "Ask first"}]}],
        "ordered trace",
        [],
    )
  assert result == IF_CORRECT
  direct.assert_not_called()
  assert fallback.call_args.kwargs["evidence"] == {
      "execution_trace": "ordered trace",
      "model_diff": "[]",
  }
  assert fallback.call_args.kwargs["requirements"] == ["Ask first:TRACE"]
  assert evaluator.fallback_metadata["trigger"] == "input_size_preflight"
  assert evaluator.fallback_metadata["preflight"]["prompt_bytes"] > 1
  assert evaluator.fallback_metadata["preflight"]["threshold_bytes"] == 1
  assert len(evaluator.fallback_metadata["preflight"]["prompt_sha256"]) == 64


@pytest.mark.parametrize("threshold", [None, 10**9])
@pytest.mark.parametrize("dimension", ["dblevel", "instruction"])
def test_short_requests_do_not_turn_quota_errors_into_fallback(
    threshold, dimension
):
  error = GeminiWorkerRemoteError(
      "RESOURCE_EXHAUSTED",
      remote_module="google.genai.errors",
      remote_type="ClientError",
      code=429,
  )
  with (
      fallback_options(FallbackConfig(preflight_input_bytes=threshold)),
      patch(
          "multiverse.verification.context_fallback.run_context_fallback"
      ) as fallback,
  ):
    if dimension == "dblevel":
      evaluator = _evaluator()
      with patch(
          "multiverse.verification.evaluator.invoke_with_retry",
          side_effect=error,
      ):
        evaluator.evaluate_database_level("Query", [], [])
      failure = evaluator._unresolved_failure
    else:
      with patch(
          "multiverse.verification.instruction_following.ModelFactory.get_llm"
      ):
        evaluator = InstructionFollowingEvaluator(MODEL)
      with patch(
          "multiverse.verification.instruction_following.invoke_with_retry",
          side_effect=error,
      ):
        evaluator.evaluate(
            "Query",
            "Instruction",
            [{"rubrics": [{"rubric": "Ask first"}]}],
            "ordered trace",
            [],
        )
      failure = evaluator.unresolved_failure
  fallback.assert_not_called()
  assert failure["error_kind"] == "rate_limit"


@pytest.mark.parametrize(
    "preflight",
    [
        None,
        {},
        {"prompt_bytes": 1, "threshold_bytes": 2, "prompt_sha256": "0" * 64},
        {"prompt_bytes": 2, "threshold_bytes": True, "prompt_sha256": "0" * 64},
        {"prompt_bytes": 2, "threshold_bytes": 0, "prompt_sha256": "0" * 64},
        {
            "prompt_bytes": 2,
            "threshold_bytes": 1,
            "prompt_sha256": "not-a-digest",
        },
    ],
)
def test_preflight_trigger_requires_size_and_hash_audit(preflight):
  data = _complete_stamp()
  metadata = _fallback().metadata
  metadata.update(trigger="input_size_preflight", preflight=preflight)
  data["verifier_context_fallback"] = {
      "schema_version": 1,
      "passes": [{"voter_id": 1, "dimensions": {"dblevel": metadata}}],
  }
  valid, reason = validate_scoring_stamp(
      data, declared_number_of_verifier_votes=3
  )
  assert not valid
  assert "preflight audit" in reason


def test_valid_preflight_audit_and_mislabeled_trigger():
  data = _complete_stamp()
  metadata = _fallback().metadata
  metadata.update(
      trigger="input_size_preflight",
      preflight={
          "prompt_bytes": 2,
          "threshold_bytes": 2,
          "prompt_sha256": "0" * 64,
      },
  )
  data["verifier_context_fallback"] = {
      "schema_version": 1,
      "passes": [{"voter_id": 1, "dimensions": {"dblevel": metadata}}],
  }
  assert validate_scoring_stamp(data, declared_number_of_verifier_votes=3) == (
      True,
      "",
  )
  metadata["trigger"] = "context_limit"
  valid, reason = validate_scoring_stamp(
      data, declared_number_of_verifier_votes=3
  )
  assert not valid
  assert "contradicts trigger" in reason
