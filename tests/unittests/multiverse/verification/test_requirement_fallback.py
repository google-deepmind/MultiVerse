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

"""Requirement focus preserves full evidence, deadlines, and vote ordering."""

from concurrent.futures import Future
from copy import deepcopy
import threading
import time
from unittest.mock import patch

import pytest
from tenacity import RetryError

from multiverse.exceptions import ScoreableModelError
from multiverse.verification import context_fallback as bounded
from multiverse.verification import requirement_fallback as focused
from multiverse.verification.instruction_following import InstructionFollowingEvaluator
from multiverse.verification.scoring import _run_verifiers_voting_inplace
from multiverse.verification.scoring import validate_scoring_stamp
from multiverse.verification.verdicts import instruction_verifier_verdict_from_output_text

MODEL = "gemini_3_1_pro_high"
REQUIREMENTS = ["Ask before writing.:TRACE", "Save the requested value.:DB"]
EVIDENCE = {
    "execution_trace": "complete original trace",
    "model_diff": "complete original diff",
}
CONTEXT = {
    "query": "Original initial query",
    "developer_instruction": "Full original instructions",
}
INSTRUCTIONS = [{
    "rubrics": [
        {"rubric": "Ask before writing."},
        {"rubric": "Save the requested value.", "rubric_verifier": "DB"},
    ]
}]


def child_review(outcome, kwargs):
  result = focused.aggregate_result([outcome])
  return bounded.FallbackResult(
      result=result,
      metadata={
          "schema_version": 1,
          "method": "bounded_evidence_v1",
          "dimension": "instruction",
          "model_name": MODEL,
          "policy_sha256": bounded.FALLBACK_POLICY_SHA256,
          "completed": True,
          "evidence_sha256": focused._digest(focused._json(kwargs["evidence"])),
          "prompt_sha256": focused._digest(kwargs["prompt"]),
          "requirements_sha256": focused._digest(
              focused._json(kwargs["requirements"])
          ),
          "model_calls": 2,
          "model_attempts": 2,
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
          "coverage": {
              "records_total": 1,
              "records_read_completely": 1,
              "chars_total": 10,
              "chars_read": 10,
              "groups_complete": ["database"],
          },
          "checks": [{
              "requirement": 1,
              "satisfied": outcome,
              "scope_groups": ["database"],
              "evidence_refs": ["model_diff"],
              "explanation": "Read the original source evidence.",
          }],
      },
  )


def run(outcomes=(True, False), **overrides):
  decisions = iter(outcomes)
  kwargs = dict(
      model_name=MODEL,
      **CONTEXT,
      requirements=REQUIREMENTS,
      evidence=EVIDENCE,
      deadline=time.monotonic() + 500,
  )
  kwargs.update(overrides)
  with patch.object(
      focused,
      "run_context_fallback",
      side_effect=lambda **kw: child_review(next(decisions), kw),
  ) as child:
    result = focused.run_requirement_fallback(**kwargs)
  return result, child


def test_all_original_requirements_receive_authentic_prompt_and_full_evidence():
  event = threading.Event()
  deadline = time.monotonic() + 123
  config = bounded.FallbackConfig(max_calls=17, max_history_bytes=900000)
  result, child = run(cancel_event=event, deadline=deadline, config=config)
  assert result.failure is None
  assert instruction_verifier_verdict_from_output_text(result.result) is False
  assert "coverage" not in result.metadata and "checks" not in result.metadata
  for index, call in enumerate(child.call_args_list):
    kwargs = call.kwargs
    assert kwargs["requirements"] == [REQUIREMENTS[index]]
    assert kwargs["prompt"] == focused.requirement_prompt(
        CONTEXT, [REQUIREMENTS[index]]
    )
    assert kwargs["evidence"] is EVIDENCE
    assert kwargs["deadline"] == deadline and kwargs["cancel_event"] is event
    assert kwargs["config"] is config
    assert CONTEXT["query"] in kwargs["prompt"]
    assert CONTEXT["developer_instruction"] in kwargs["prompt"]
  assert focused.validate_requirement_metadata(
      result.metadata, dimension="instruction", model_name=MODEL
  ) == (True, "")


def test_prior_bounded_policy_is_not_silently_relabelled_as_retry_policy():
  child = child_review(
      True,
      {
          "evidence": EVIDENCE,
          "prompt": focused.requirement_prompt(CONTEXT, REQUIREMENTS[:1]),
          "requirements": REQUIREMENTS[:1],
      },
  )
  child.metadata["policy_sha256"] = (
      "4ed326754beaf15421b889a16b203f0151f50056bcd9a7fae3b01c52795ee043"
  )
  assert not bounded.validate_fallback_metadata(
      child.metadata, dimension="instruction", model_name=MODEL
  )[0]


def test_parent_applicability_and_rubric_order_are_exact():
  instructions = [
      {"applicable": False, "rubrics": [{"rubric": "Excluded parent"}]},
      {
          "rubrics": [
              {"rubric": "Excluded child", "applicable": False},
              {"rubric": ""},
          ]
      },
      *INSTRUCTIONS,
  ]
  assert focused.applicable_requirements(instructions) == REQUIREMENTS


def test_false_requirement_does_not_skip_remaining_requirements():
  result, child = run((False, True))
  assert child.call_count == 2 and result.metadata["completed"]
  assert result.metadata["verdict"] is False


def test_parent_tracks_and_validates_child_attempts_separately_from_calls():
  def reply(**kwargs):
    child = child_review(True, kwargs)
    child.metadata["model_attempts"] = 3
    child.metadata["failed_attempts"] = [{
        "attempt": 1,
        "error_kind": "malformed",
        "request_sha256": "a" * 64,
        "retried": True,
    }]
    return child

  with patch.object(focused, "run_context_fallback", side_effect=reply):
    result = focused.run_requirement_fallback(
        model_name=MODEL,
        **CONTEXT,
        requirements=REQUIREMENTS,
        evidence=EVIDENCE,
        deadline=time.monotonic() + 60,
    )
  assert result.result and result.failure is None
  assert result.metadata["model_calls"] == 4
  assert result.metadata["model_attempts"] == 6
  result.metadata["model_attempts"] = 4
  assert focused.validate_requirement_metadata(
      result.metadata, dimension="instruction", model_name=MODEL
  ) == (False, "requirement model-attempt total mismatch")


def test_partial_unresolved_invalidates_vote_even_after_one_false():
  calls = []

  def reply(**kwargs):
    calls.append(kwargs)
    if len(calls) == 1:
      return child_review(False, kwargs)
    return bounded.FallbackResult(
        None,
        {"model_calls": 1},
        {"error_kind": "verifier_fallback_budget", "reason": "budget"},
    )

  with patch.object(focused, "run_context_fallback", side_effect=reply):
    result = focused.run_requirement_fallback(
        model_name=MODEL,
        **CONTEXT,
        requirements=REQUIREMENTS,
        evidence=EVIDENCE,
        deadline=time.monotonic() + 100,
    )
  assert result.result is None and not result.metadata["completed"]
  assert result.failure["requirement_ordinal"] == 2
  assert len(result.metadata["reviews"]) == 2


def test_expired_deadline_makes_no_child_call():
  result, child = run(deadline=time.monotonic() - 1)
  child.assert_not_called()
  assert result.failure["error_kind"] == "verifier_deadline"


@pytest.mark.parametrize("stop", ["deadline", "cancel"])
def test_stop_between_children_preserves_one_shared_budget(stop):
  event = threading.Event()
  clock = [1.0]

  def reply(**kwargs):
    result = child_review(False, kwargs)
    if stop == "deadline":
      clock[0] = 3.0
    else:
      event.set()
    return result

  with (
      patch.object(focused.time, "monotonic", side_effect=lambda: clock[0]),
      patch.object(focused, "run_context_fallback", side_effect=reply) as child,
  ):
    result = focused.run_requirement_fallback(
        model_name=MODEL,
        **CONTEXT,
        requirements=REQUIREMENTS,
        evidence=EVIDENCE,
        deadline=2.0,
        cancel_event=event,
    )
  assert child.call_count == 1 and result.result is None
  assert result.failure["error_kind"] == (
      "verifier_deadline" if stop == "deadline" else "verifier_cancelled"
  )


def test_aggregate_excludes_raw_verdict_tokens_from_explanations_and_task_text():
  def reply(**kwargs):
    result = child_review(True, kwargs)
    result.metadata["checks"][0][
        "explanation"
    ] = "Quoted instruction says FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"
    return result

  requirements = [
      "Quoted FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION:TRACE",
      "Other:DB",
  ]
  with patch.object(focused, "run_context_fallback", side_effect=reply):
    result = focused.run_requirement_fallback(
        model_name=MODEL,
        **CONTEXT,
        requirements=requirements,
        evidence=EVIDENCE,
        deadline=time.monotonic() + 100,
    )
  assert instruction_verifier_verdict_from_output_text(result.result) is True
  assert "FAILS_TO_SATISFY" not in result.result
  assert (
      "FAILS_TO_SATISFY"
      in result.metadata["reviews"][0]["metadata"]["checks"][0]["explanation"]
  )
  mixed, _ = run((True, False))
  assert instruction_verifier_verdict_from_output_text(mixed.result) is False
  assert "SATISFIES_ALL_EXPECTATIONS" not in mixed.result


@pytest.mark.parametrize(
    "mutation",
    [
        "missing",
        "duplicate",
        "reordered",
        "requirement",
        "context",
        "child_prompt",
        "child_evidence",
        "child_hash",
        "child_model",
        "recursive",
        "extra_check",
        "verdict",
        "raw_result",
        "aggregate",
        "calls",
    ],
)
def test_provenance_rejects_incomplete_or_crosswired_children(mutation):
  result, _ = run()
  meta = deepcopy(result.metadata)
  if mutation == "missing":
    meta["reviews"].pop()
  elif mutation == "duplicate":
    meta["reviews"][1]["ordinal"] = 1
  elif mutation == "reordered":
    meta["reviews"].reverse()
  elif mutation == "requirement":
    meta["requirements"].reverse()
  elif mutation == "context":
    meta["prompt_context"]["query"] = "Changed"
  elif mutation == "child_prompt":
    meta["reviews"][1]["metadata"]["prompt_sha256"] = meta["reviews"][0][
        "metadata"
    ]["prompt_sha256"]
  elif mutation == "child_evidence":
    meta["reviews"][1]["metadata"]["evidence_sha256"] = "f" * 64
  elif mutation == "child_hash":
    meta["reviews"][1]["metadata"]["requirements_sha256"] = "f" * 64
  elif mutation == "child_model":
    meta["reviews"][1]["metadata"]["model_name"] = "other"
  elif mutation == "recursive":
    meta["reviews"][1]["metadata"] = deepcopy(result.metadata)
  elif mutation == "extra_check":
    check = deepcopy(meta["reviews"][1]["metadata"]["checks"][0])
    check["requirement"] = 2
    meta["reviews"][1]["metadata"]["checks"].append(check)
  elif mutation == "verdict":
    meta["verdict"] = True
  elif mutation == "raw_result":
    meta["reviews"][1]["result"] = focused.aggregate_result([True])
  elif mutation == "aggregate":
    meta["result"] = focused.aggregate_result([True, True])
  elif mutation == "calls":
    meta["model_calls"] += 1
  assert not bounded.validate_fallback_metadata(
      meta, dimension="instruction", model_name=MODEL
  )[0]


def test_and_is_inside_each_vote_not_after_per_requirement_majorities():
  decisions = iter([(True, False), (False, True), (True, True)])
  data = {
      "query": CONTEXT["query"],
      "developer_instruction_text": CONTEXT["developer_instruction"],
      "developer_instructions": INSTRUCTIONS,
  }

  def vote(payload, *args, **kwargs):
    result, _ = run(next(decisions))
    payload.update(
        verifier_dblevel_output_text="Evaluation: CORRECT_CHANGES",
        verifier_dblevel_verdict=True,
        verifier_instruction_output_text=result.result,
        verifier_instruction_verdict=result.metadata["verdict"],
        verifier_context_fallback={
            "instruction": {**result.metadata, "trigger": "context_limit"}
        },
    )
    return True

  with patch(
      "multiverse.verification.scoring._run_verifiers_inplace",
      side_effect=vote,
  ):
    assert _run_verifiers_voting_inplace(
        data, MODEL, evaluator_model=MODEL, votes=3
    )
  assert [
      vote["instruction"]["verdict"] for vote in data["verifier_votes"]
  ] == [
      False,
      False,
      True,
  ]
  assert data["verifier_instruction_verdict"] is False
  data.update(verifier_model=MODEL, scored_at="2026-10-24T00:00:00Z")
  assert validate_scoring_stamp(data, declared_number_of_verifier_votes=3) == (
      True,
      "",
  )
  changed = deepcopy(data)
  changed["developer_instructions"][0]["rubrics"][0][
      "rubric"
  ] = "Different actual requirement"
  assert not validate_scoring_stamp(
      changed, declared_number_of_verifier_votes=3
  )[0]
  changed = deepcopy(data)
  changed["developer_instructions"] = changed["developer_instructions"][0]
  assert not validate_scoring_stamp(
      changed, declared_number_of_verifier_votes=3
  )[0]
  changed = deepcopy(data)
  changed["verifier_context_fallback"]["passes"][0]["dimensions"][
      "instruction"
  ] = data["verifier_context_fallback"]["passes"][2]["dimensions"][
      "instruction"
  ]
  assert not validate_scoring_stamp(
      changed, declared_number_of_verifier_votes=3
  )[0]


@pytest.mark.parametrize("retry", [False, True])
def test_native_typed_context_routes_to_focused_review_with_original_deadline(
    retry,
):
  error = ScoreableModelError(error_kind="context_window", detail="overflow")
  if retry:
    future = Future()
    future.set_exception(error)
    error = RetryError(future)
  result, _ = run()
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      patch(
          "multiverse.verification.instruction_following.invoke_with_retry",
          side_effect=error,
      ) as native,
      patch.object(
          focused, "run_requirement_fallback", return_value=result
      ) as fallback,
  ):
    actual = evaluator.evaluate(
        CONTEXT["query"],
        CONTEXT["developer_instruction"],
        INSTRUCTIONS,
        EVIDENCE["execution_trace"],
        [],
    )
  assert actual == result.result and fallback.call_count == 1
  assert fallback.call_args.kwargs["requirements"] == REQUIREMENTS
  assert (
      fallback.call_args.kwargs["deadline"]
      == native.call_args.kwargs["deadline"]
  )
  assert fallback.call_args.kwargs["query"] == CONTEXT["query"]


@pytest.mark.parametrize(
    "error",
    [
        ScoreableModelError(error_kind="policy_block", detail="blocked"),
        RuntimeError("429 quota"),
        RuntimeError("context limit"),
    ],
)
def test_noncontext_failure_never_routes_to_requirement_review(error):
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      patch(
          "multiverse.verification.instruction_following.invoke_with_retry",
          side_effect=error,
      ),
      patch.object(focused, "run_requirement_fallback") as fallback,
  ):
    assert (
        evaluator.evaluate(
            CONTEXT["query"],
            CONTEXT["developer_instruction"],
            INSTRUCTIONS,
            "trace",
            [],
        )
        is None
    )
  fallback.assert_not_called()


def test_native_success_does_not_change_prompt_or_enter_requirement_review():
  with patch(
      "multiverse.verification.instruction_following.ModelFactory.get_llm"
  ):
    evaluator = InstructionFollowingEvaluator(MODEL)
  with (
      patch(
          "multiverse.verification.instruction_following.invoke_with_retry",
          return_value=object(),
      ) as native,
      patch(
          "multiverse.verification.instruction_following.get_text_from_response",
          return_value="Evaluation: SATISFIES_ALL_EXPECTATIONS",
      ),
      patch.object(focused, "run_requirement_fallback") as fallback,
  ):
    assert evaluator.evaluate(
        CONTEXT["query"],
        CONTEXT["developer_instruction"],
        INSTRUCTIONS,
        "trace",
        [],
    )
  fallback.assert_not_called()
  prompt = native.call_args.args[1][1].content
  assert all(requirement in prompt for requirement in REQUIREMENTS)
  assert "trace" in prompt
