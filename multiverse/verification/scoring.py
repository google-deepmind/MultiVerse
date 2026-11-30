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

"""Run verifier passes, aggregate votes, and persist scored results."""

import copy
import json
import re
from typing import Any
from typing import Dict
from typing import Optional
from typing import Tuple

from multiverse_cli.release import DEFAULT_VERIFIER_VOTES
from multiverse_cli.release import validate_verifier_votes

from multiverse.execution.record import token_usage_of_calls
from multiverse.providers.messages import sum_usage
from multiverse.results.inference_identity import get_scoring_identity
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.persistence import atomic_write_json
from multiverse.utils.model_utils import collect_usage
from multiverse.utils.utc_time import utc_timestamp

from .evaluator import setup_llm_evaluator
from .instruction_following import evaluate_instruction_verifier
from .record import VerificationRecord
from .result_preparation import filter_result_payload
from .result_preparation import prepare_inference_inputs
from .result_preparation import rehydrate_scoring_context
from .result_preparation import ScoringContextError
from .score_outputs import DIMENSION_ERROR
from .score_outputs import DIMENSION_NOT_APPLICABLE
from .score_outputs import DIMENSION_SCORED
from .score_outputs import VERIFIER_DIMENSION_STATUS
from .score_outputs import VERIFIER_DIMS as _VERIFIER_DIMS
from .score_outputs import VERIFIER_MARKER
from .score_outputs import VERIFIER_OUTPUT_KEYS as _VERIFIER_OUTPUT_KEYS
from .verdicts import dblevel_verdict_from_output_text
from .verdicts import final_response_verifier_verdict_from_output_text
from .verdicts import instruction_verifier_verdict_from_output_text

_VERDICT_KEYS = (
    "final_assertion_verdict",
    "verifier_dblevel_verdict",
    "verifier_final_response_verdict",
    "verifier_instruction_verdict",
)

# Each verifier votes independently in every round. The scalar verdict is
# the majority decision. Its output text comes from the first voter who
# reached that decision, identified by majority_vote_verdict_representer.
NUMBER_OF_VERIFIER_VOTES = DEFAULT_VERIFIER_VOTES

_VERDICT_PARSERS = {
    "dblevel": dblevel_verdict_from_output_text,
    "final_response": final_response_verifier_verdict_from_output_text,
    "instruction": instruction_verifier_verdict_from_output_text,
}

# Host-owned revision of the persisted scoring contract. Increment this when
# a scorer, parser, prompt, or verdict change can alter an existing sample's
# durable verifier outputs without changing that sample's task bytes. Keeping
# this explicit avoids making harmless source-code or checkout changes force a
# re-rate, while still giving intentional scoring repairs a compatibility
# boundary.
SCORING_SEMANTICS_VERSION = 4


class ScoringCancelledError(InterruptedError):
  """Cooperative host-scoring cancellation requested by the runner."""


def _raise_if_scoring_cancelled(cancel_event) -> None:
  if cancel_event is not None and cancel_event.is_set():
    raise ScoringCancelledError("runner shutdown requested during scoring")


def scoring_semantics_identity(
    votes: int = DEFAULT_VERIFIER_VOTES,
) -> Dict[str, int]:
  """Return the policy identity that every reusable score must match."""
  return {
      "schema_version": SCORING_SEMANTICS_VERSION,
      "number_of_verifier_votes": validate_verifier_votes(votes),
  }


def _has_applicable_if_rubrics(eval_data: Dict[str, Any]) -> bool:
  """Whether the IF verifier has at least one real, applicable rubric.

  Applicability is derived from the persisted task inputs, before any rater
  runs. This is deliberately not inferred from whether the rater happened to
  return output: an absent response for an applicable rubric is an error, not
  evidence that the dimension was N/A.
  """
  instructions = eval_data.get("developer_instructions")
  if isinstance(instructions, dict):
    instructions = [instructions]
  if not isinstance(instructions, list):
    return False
  for instruction in instructions:
    if not isinstance(instruction, dict):
      continue
    if not instruction.get("applicable", True):
      continue
    for rubric in instruction.get("rubrics") or []:
      if (
          isinstance(rubric, dict)
          and rubric.get("applicable", True)
          and bool(rubric.get("rubric"))
      ):
        return True
  return False


def expected_verifier_dimensions(
    eval_data: Dict[str, Any],
) -> Tuple[str, ...]:
  """Return the deterministic dimensions applicable to this valid trial."""
  expected = ["dblevel"]
  if eval_data.get("reference_response"):
    expected.append("final_response")
  if _has_applicable_if_rubrics(eval_data):
    expected.append("instruction")
  # Preserve the canonical order used everywhere else in the result schema.
  return tuple(dim for dim in _VERIFIER_DIMS if dim in expected)


def verifier_dimension_status(eval_data: Dict[str, Any]) -> Dict[str, str]:
  """Compute each dimension's scored/N/A/error state from inputs + verdicts.

  A Boolean verdict is the only evidence that an applicable dimension was
  scored. Missing output never implies not-applicable.
  """
  expected = set(expected_verifier_dimensions(eval_data))
  status: Dict[str, str] = {}
  for dim in _VERIFIER_DIMS:
    if dim not in expected:
      status[dim] = DIMENSION_NOT_APPLICABLE
    elif isinstance(eval_data.get(f"verifier_{dim}_verdict"), bool):
      status[dim] = DIMENSION_SCORED
    else:
      status[dim] = DIMENSION_ERROR
  return status


def validate_scoring_stamp(
    eval_data: Dict[str, Any],
    *,
    declared_number_of_verifier_votes: Optional[int] = None,
    expected_verifier_model: Optional[str] = None,
) -> Tuple[bool, str]:
  """Validate one complete, internally consistent majority-vote score.

  Persisted results declare their vote policy only through the host-owned
  scoring identity.  The explicit ``declared_number_of_verifier_votes`` argument exists
  solely for the scorer's pre-persistence check, before the worker stamps that
  host identity.  This keeps one durable source of truth for the policy.
  """
  if not isinstance(eval_data, dict):
    return False, "scored result is not an object"

  verifier_model = eval_data.get("verifier_model")
  if not isinstance(verifier_model, str) or not verifier_model.strip():
    return False, "scored result has no verifier model"

  if declared_number_of_verifier_votes is None:
    # A persisted identity is being validated (as opposed to the scorer's
    # own pre-persistence check with an explicit int), so its outer schema
    # and scoring-semantics versions must both be current. A structurally
    # valid identity stamped under a different
    # SCORING_IDENTITY_SCHEMA_VERSION or SCORING_SEMANTICS_VERSION is
    # rejected: those versions are the compatibility boundary for changes
    # to the scoring contract.
    scoring_identity = get_scoring_identity(eval_data)
    if not isinstance(scoring_identity, dict):
      return False, "scored result has no host-owned scoring identity"
    if (
        scoring_identity.get("schema_version")
        != SCORING_IDENTITY_SCHEMA_VERSION
    ):
      return False, "scoring identity schema version is not current"
    scoring_semantics = scoring_identity.get("scoring_semantics")
    if not isinstance(scoring_semantics, dict):
      return False, "scoring identity has no scoring semantics"
    if scoring_semantics.get("schema_version") != SCORING_SEMANTICS_VERSION:
      return False, "scoring semantics version is not current"
    # The identity is the host-owned source of truth for which verifier
    # actually ran; a scalar verifier_model that disagrees with it means the
    # two records describe different scoring runs, not one internally
    # consistent score.
    identity_verifier_model = scoring_identity.get("verifier_model")
    if (
        not isinstance(identity_verifier_model, str)
        or not identity_verifier_model.strip()
    ):
      return False, "scoring identity has no verifier model"
    if identity_verifier_model != verifier_model:
      return (
          False,
          "scoring identity verifier model does not match the scored result",
      )
    declared_number_of_verifier_votes = scoring_semantics.get(
        "number_of_verifier_votes"
    )
  # Saved evaluations may predate the current choices for --verifier_votes.
  if (
      type(declared_number_of_verifier_votes) is not int
      or declared_number_of_verifier_votes < 1
      or declared_number_of_verifier_votes % 2 == 0
  ):
    return False, "declared verifier vote count must be a positive odd integer"

  if (
      expected_verifier_model is not None
      and verifier_model != expected_verifier_model
  ):
    return False, "scored result has the wrong verifier model"
  scored_at = eval_data.get(VERIFIER_MARKER)
  if not isinstance(scored_at, str) or not scored_at.strip():
    return False, "scored result has no scoring timestamp"

  expected_dimensions = set(expected_verifier_dimensions(eval_data))
  fallback_provenance = eval_data.get("verifier_context_fallback")
  if "verifier_context_fallback" in eval_data:
    from .context_fallback import FALLBACK_VERSION
    from .context_fallback import validate_fallback_metadata

    if (
        not isinstance(fallback_provenance, dict)
        or set(fallback_provenance) != {"schema_version", "passes"}
        or type(fallback_provenance.get("schema_version")) is not int
        or fallback_provenance["schema_version"] != FALLBACK_VERSION
        or not isinstance(fallback_provenance.get("passes"), list)
        or not fallback_provenance["passes"]
    ):
      return False, "invalid context fallback provenance"
    previous_pass = 0
    for fallback_pass in fallback_provenance["passes"]:
      if not isinstance(fallback_pass, dict) or set(fallback_pass) != {
          "voter_id",
          "dimensions",
      }:
        return False, "invalid context fallback pass"
      ordinal = fallback_pass["voter_id"]
      dimensions = fallback_pass["dimensions"]
      if (
          type(ordinal) is not int
          or not previous_pass < ordinal <= declared_number_of_verifier_votes
          or not isinstance(dimensions, dict)
          or not dimensions
          or not set(dimensions).issubset(expected_dimensions)
      ):
        return False, "context fallback pass contradicts vote applicability"
      previous_pass = ordinal
      for dim, metadata in dimensions.items():
        if not isinstance(metadata, dict) or metadata.get("trigger") not in {
            "context_limit",
            "forced_validation",
            "input_size_preflight",
        }:
          return False, "invalid context fallback trigger"
        if metadata["trigger"] == "input_size_preflight":
          preflight = metadata.get("preflight")
          if (
              not isinstance(preflight, dict)
              or set(preflight)
              != {"prompt_bytes", "threshold_bytes", "prompt_sha256"}
              or type(preflight.get("prompt_bytes")) is not int
              or type(preflight.get("threshold_bytes")) is not int
              or not 0
              < preflight["threshold_bytes"]
              <= preflight["prompt_bytes"]
              or not isinstance(preflight.get("prompt_sha256"), str)
              or re.fullmatch(r"[0-9a-f]{64}", preflight["prompt_sha256"])
              is None
          ):
            return False, "invalid context fallback preflight audit"
        elif "preflight" in metadata:
          return False, "context fallback preflight audit contradicts trigger"
        valid, reason = validate_fallback_metadata(
            metadata, dimension=dim, model_name=verifier_model
        )
        if not valid:
          return False, f"invalid {dim} context fallback: {reason}"
        if metadata.get("method") == "bounded_requirements_v1":
          from .requirement_fallback import applicable_requirements

          instructions = eval_data.get("developer_instructions") or []
          if not isinstance(instructions, list) or not all(
              isinstance(instruction, dict)
              and isinstance(instruction.get("rubrics", []), list)
              and all(
                  isinstance(rubric, dict)
                  for rubric in instruction.get("rubrics", [])
              )
              for instruction in instructions
          ):
            return False, "invalid original requirement inputs"
          if metadata["requirements"] != applicable_requirements(
              instructions
          ) or metadata["prompt_context"] != {
              "query": eval_data.get("query"),
              "developer_instruction": eval_data.get(
                  "developer_instruction_text", ""
              ),
          }:
            return (
                False,
                "requirement fallback contradicts original task inputs",
            )
  expected_status = {
      dim: (
          DIMENSION_SCORED
          if dim in expected_dimensions
          else DIMENSION_NOT_APPLICABLE
      )
      for dim in _VERIFIER_DIMS
  }
  if eval_data.get(VERIFIER_DIMENSION_STATUS) != expected_status:
    return False, "verifier dimension status contradicts task applicability"

  votes = eval_data.get("verifier_votes")
  if (
      not isinstance(votes, list)
      or len(votes) != declared_number_of_verifier_votes
  ):
    return False, "verifier votes do not match the declared vote count"
  expected_vote_keys = {"voter_id", *expected_dimensions}
  for pass_ordinal, vote in enumerate(votes, start=1):
    if not isinstance(vote, dict) or set(vote) != expected_vote_keys:
      return False, f"verifier pass {pass_ordinal} has invalid dimensions"
    declared_voter_id = vote.get("voter_id")
    if type(declared_voter_id) is not int or declared_voter_id != pass_ordinal:
      return False, "verifier pass ordinals must be exactly 1 through N"
    for dim in expected_dimensions:
      dimension_vote = vote.get(dim)
      if not isinstance(dimension_vote, dict) or set(dimension_vote) != {
          "output_text",
          "verdict",
      }:
        return False, f"verifier pass {pass_ordinal} has an invalid {dim} vote"
      if not isinstance(dimension_vote.get("verdict"), bool):
        return False, (
            f"verifier pass {pass_ordinal} has no Boolean {dim} verdict"
        )
      result = dimension_vote.get("output_text")
      if not isinstance(result, str) or not result.strip():
        return False, f"verifier pass {pass_ordinal} has no {dim} rationale"
      if _VERDICT_PARSERS[dim](result) is not dimension_vote["verdict"]:
        return False, (
            f"verifier pass {pass_ordinal} has a {dim} rationale/verdict"
            " contradiction"
        )

  if fallback_provenance is not None:
    for fallback_pass in fallback_provenance["passes"]:
      vote = votes[fallback_pass["voter_id"] - 1]
      for dim, metadata in fallback_pass["dimensions"].items():
        if metadata.get("method") == "bounded_requirements_v1":
          checked_verdict = metadata["verdict"]
          if metadata["result"] != vote[dim]["output_text"]:
            return (
                False,
                f"{dim} requirement result contradicts its verifier vote",
            )
        else:
          checked_verdict = all(
              check["satisfied"] for check in metadata["checks"]
          )
        if checked_verdict is not vote[dim]["verdict"]:
          return False, f"{dim} fallback checks contradict its verifier vote"

  for dim in _VERIFIER_DIMS:
    output_text_key = f"verifier_{dim}_output_text"
    verdict_key = f"verifier_{dim}_verdict"
    representer_key = f"verifier_{dim}_majority_vote_verdict_representer"
    error_key = f"verifier_{dim}_error"
    if dim not in expected_dimensions:
      if any(
          key in eval_data
          for key in (output_text_key, verdict_key, representer_key, error_key)
      ):
        return False, f"not-applicable {dim} dimension has scoring outputs"
      continue

    verdicts = [vote[dim]["verdict"] for vote in votes]
    majority = sum(verdicts) * 2 > declared_number_of_verifier_votes
    representer = next(
        ordinal
        for ordinal, verdict in enumerate(verdicts, start=1)
        if verdict == majority
    )
    representative = votes[representer - 1][dim]
    if eval_data.get(verdict_key) is not majority:
      return False, f"{dim} scalar verdict contradicts verifier majority"
    stored_representer = eval_data.get(representer_key)
    if type(stored_representer) is not int or stored_representer != representer:
      return False, f"{dim} majority-pass provenance is inconsistent"
    if eval_data.get(output_text_key) != representative["output_text"]:
      return False, f"{dim} scalar rationale contradicts its majority pass"
    if error_key in eval_data:
      return False, f"scored {dim} dimension retains an error field"

  return True, ""


def _run_verifiers_inplace(
    eval_data: Dict[str, Any],
    resolved_model_name: str,
    evaluator_model: Optional[str] = None,
    agent_type: str = "bare_harness_agent",
    expected_dimensions: Optional[Tuple[str, ...]] = None,
    failure_details: Optional[Dict[str, Any]] = None,
    cancel_event=None,
    model_diff: Optional[str] = None,
) -> bool:
  """Run all LLM verifiers and stamp scoring outputs into eval_data.

  ``expected_dimensions`` is computed once by the voting caller from input
  applicability and shared by every vote. Returns False on a hard rater
  failure or any missing applicable verdict so the caller can avoid
  persisting a half-scored file.
  """
  if expected_dimensions is None:
    expected_dimensions = expected_verifier_dimensions(eval_data)
  expected = set(expected_dimensions)

  def fail(error_kind: str, reason: str, **extra: Any) -> bool:
    if failure_details is not None and not failure_details:
      failure_details.update({
          "error_kind": error_kind,
          "reason": reason,
          **extra,
      })
    return False

  def fail_api_error() -> bool:
    print(
        "OUTPUT_SKIPPED: LLM API error during evaluation (rate limit, quota,"
        " or other API issues)"
    )
    details = getattr(llm_evaluator, "_unresolved_failure", None) or {}
    return fail(
        str(details.get("error_kind") or "verifier_api_failure"),
        str(details.get("reason") or "verifier API call failed"),
        **{
            key: value
            for key, value in details.items()
            if key not in {"error_kind", "reason"}
        },
    )

  _raise_if_scoring_cancelled(cancel_event)
  print("Setting up evaluator...")
  llm_evaluator = setup_llm_evaluator(
      eval_data,
      evaluator_model=evaluator_model,
  )
  llm_evaluator._cancel_event = cancel_event

  print("Running LLM evaluation...")
  if (
      eval_data.get("trajectory") is not None
      and eval_data.get("initial_db_state") is not None
      and eval_data.get("final_db_state") is not None
      and eval_data.get("gold_db_diff") is not None
  ):
    _raise_if_scoring_cancelled(cancel_event)
    result = llm_evaluator.evaluate_model_data(
        dict(eval_data), model_diff=model_diff
    )
    _raise_if_scoring_cancelled(cancel_event)
    eval_data.update(result)
    fallback_metadata = getattr(llm_evaluator, "_fallback_metadata", None)
    if isinstance(fallback_metadata, dict) and fallback_metadata:
      eval_data.setdefault("verifier_context_fallback", {}).update(
          fallback_metadata
      )

  api_error_occurred = getattr(llm_evaluator, "_api_error_occurred", False)
  verifier_dblevel_output_text = (
      eval_data.get("verifier_dblevel_output_text", "") or ""
  )
  is_dblevel_empty = (
      not verifier_dblevel_output_text
      or verifier_dblevel_output_text.strip() == ""
  )
  if api_error_occurred:
    return fail_api_error()

  setup_errors = eval_data.get("setup_errors")
  has_setup_errors = setup_errors is not None and setup_errors
  if is_dblevel_empty and not has_setup_errors:
    print(
        "OUTPUT_SKIPPED: verifier_dblevel_output_text is empty (no setup errors"
        " detected)"
    )
    return fail(
        "verifier_empty_result",
        "database verifier returned no result",
    )

  # Dblevel rater answered but no verdict could be extracted: leave the
  # sample unscored (inputs_only) so the next scoring run re-rates it —
  # skipping the remaining raters, whose results wouldn't be persisted.
  dblevel_unscorable = getattr(llm_evaluator, "_unscorable_reason", None)
  if dblevel_unscorable:
    print(f"OUTPUT_SKIPPED: {dblevel_unscorable} — left unscored for re-rating")
    return fail("verifier_unparseable", str(dblevel_unscorable))

  # Verdicts the remaining raters return but we cannot parse. Collected (not
  # early-returned) so every rater still runs and logs its raw response.
  unscorable_reasons = []

  # Rubric scoring. Applicability was fixed before the first vote: no
  # applicable rubrics is an explicit N/A, while an applicable rubric that
  # produces no verdict is an error.
  if "instruction" in expected:
    _raise_if_scoring_cancelled(cancel_event)
    print("Running instruction verifier...")
    instruction_failure: Dict[str, Any] = {}
    instruction_result, success = evaluate_instruction_verifier(
        eval_data,
        evaluator_model=evaluator_model,
        failure_details=instruction_failure,
        **({"cancel_event": cancel_event} if cancel_event is not None else {}),
    )
    _raise_if_scoring_cancelled(cancel_event)
    if not success:
      print(f"Verifier error (instruction): {instruction_result}")
      eval_data["verifier_instruction_error"] = instruction_result
      unscorable_reasons.append(
          f"instruction verifier failed: {instruction_result}"
      )
      if (
          failure_details is not None
          and not failure_details
          and instruction_failure
      ):
        failure_details.update(instruction_failure)
    elif instruction_result:
      eval_data["verifier_instruction_output_text"] = instruction_result
      instruction_verdict = instruction_verifier_verdict_from_output_text(
          instruction_result
      )
      if instruction_verdict is not None:
        eval_data["verifier_instruction_verdict"] = instruction_verdict
      else:
        unscorable_reasons.append(
            "instruction verdict unparseable:"
            f" ...{instruction_result.strip()[-160:]!r}"
        )
      print("Instruction verification completed.")
    else:
      unscorable_reasons.append(
          "applicable instruction verifier returned no result"
      )
  else:
    print("Instruction verification not applicable (no applicable IF rubrics).")

  # Final response verification. Gated on a reference final
  # answer being present.
  reference_response = eval_data.get("reference_response")
  if "final_response" in expected:
    _raise_if_scoring_cancelled(cancel_event)
    print("Running final response verification...")
    final_response_rubrics = eval_data.get("rubrics")
    if isinstance(final_response_rubrics, dict):
      final_response_rubrics = "\n".join(
          str(rubric)
          for rubric in final_response_rubrics.get("FINAL_RESPONSE", [])
          if rubric
      )
    elif not isinstance(final_response_rubrics, str):
      final_response_rubrics = ""
    final_response_verifier_result = (
        llm_evaluator.evaluate_final_response_verifier(
            query_text=eval_data.get("query") or "",
            candidate_response=eval_data.get("final_response_text") or "",
            correct_response=reference_response,
            developer_instruction=(
                eval_data.get("developer_instruction_text") or ""
            ),
            rubrics=final_response_rubrics,
        )
    )
    _raise_if_scoring_cancelled(cancel_event)
    fallback_metadata = getattr(llm_evaluator, "_fallback_metadata", None)
    if isinstance(fallback_metadata, dict) and fallback_metadata:
      eval_data.setdefault("verifier_context_fallback", {}).update(
          fallback_metadata
      )
    eval_data["verifier_final_response_output_text"] = (
        final_response_verifier_result
    )
    if final_response_verifier_result:
      final_response_verifier_verdict = (
          final_response_verifier_verdict_from_output_text(
              final_response_verifier_result
          )
      )
      if final_response_verifier_verdict is not None:
        eval_data["verifier_final_response_verdict"] = (
            final_response_verifier_verdict
        )
      else:
        unscorable_reasons.append(
            "final response verdict unparseable:"
            f" ...{final_response_verifier_result.strip()[-160:]!r}"
        )

  # Late-stage rater infra failure (instruction and final response run after the first
  # api-error gate above): same contract — don't persist a half-scored file;
  # leave it inputs_only so a later run re-rates every dimension.
  if getattr(llm_evaluator, "_api_error_occurred", False):
    return fail_api_error()

  # Same contract for unparseable verdicts from the remaining raters.
  if unscorable_reasons:
    print(
        "OUTPUT_SKIPPED: rater verdict unparseable — left unscored for"
        f" re-rating: {unscorable_reasons}"
    )
    return fail(
        "verifier_unparseable",
        "; ".join(str(reason) for reason in unscorable_reasons),
    )

  # Final per-pass invariant: every dimension declared applicable before
  # voting must have a parseable Boolean verdict. This catches silent empty
  # paths (including final response verification) even when no exception was raised.
  missing_dimensions = [
      dim
      for dim in expected_dimensions
      if not isinstance(eval_data.get(f"verifier_{dim}_verdict"), bool)
  ]
  if missing_dimensions:
    print(
        "OUTPUT_SKIPPED: applicable verifier dimensions unresolved — left"
        f" unscored for re-rating: {missing_dimensions}"
    )
    return fail(
        "verifier_dimensions_missing",
        "applicable verifier dimensions produced no verdict: "
        + ", ".join(missing_dimensions),
    )

  _missing = object()
  print("\n=== Outcome summary ===")
  if eval_data.get("skipped", False):
    print(
        f"  SKIPPED: {eval_data.get('skip_reason') or '(no reason recorded)'}"
    )
  for k in _VERDICT_KEYS:
    val = eval_data.get(k, _missing)
    print(f"  {k}: {'N/A' if val is _missing else val}")
  print("=======================\n")

  return True


# One in-loop re-ask for judge-side failures that are not deterministic per
# call. Everything else (provider infra, deadline, context limit) still fails
# the vote on the first attempt so the sample is left inputs_only for re-rating.
_VOTE_ATTEMPTS = 2
_REASKABLE_VOTE_FAILURES = frozenset({
    "verifier_policy_block",
    "verifier_unparseable",
})


def _extract_vote(pass_data: Dict[str, Any], pass_index: int) -> Dict[str, Any]:
  """One pass's rater outputs as a self-contained vote object.

  Verdict and rationale live in the same per-dimension dict, so votes can
  never get cross-wired between passes. Dimensions the pass didn't rate
  (instruction without if_instructions, final response without a golden answer) are
  simply absent.
  """
  vote: Dict[str, Any] = {"voter_id": pass_index}
  for dim in _VERIFIER_DIMS:
    result = pass_data.get(f"verifier_{dim}_output_text")
    verdict = pass_data.get(f"verifier_{dim}_verdict")
    if result is None and verdict is None:
      continue
    vote[dim] = {"output_text": result, "verdict": verdict}
  return vote


def _add_verifier_usage(saved, new):
  """Combine saved and newly metered rounds using provider counter semantics."""
  calls = "number_of_model_calls_with_token_usage"
  if (
      not isinstance(saved, dict)
      or type(saved.get(calls)) is not int
      or new is None
  ):
    return None
  if saved[calls] == 0:
    return new
  if new[calls] == 0:
    return saved
  totals = sum_usage((saved, new))
  # sum_usage normally consumes individual calls. Each input here already
  # contains the sum of all model calls reported for its rounds.
  totals[calls] = saved[calls] + new[calls]
  return totals


def _run_verifiers_voting_inplace(
    eval_data: Dict[str, Any],
    resolved_model_name: str,
    evaluator_model: Optional[str] = None,
    agent_type: str = "bare_harness_agent",
    votes: int = NUMBER_OF_VERIFIER_VOTES,
    failure_details: Optional[Dict[str, Any]] = None,
    cancel_event=None,
    reuse_verifier_votes: bool = False,
) -> bool:
  """Complete the requested voting rounds and stamp their majority verdicts.

  All-or-nothing: every pass must succeed AND every dimension determined
  applicable from the inputs must carry a parseable verdict in ALL passes.
  Missing outputs never turn a dimension into N/A. On failure, only the
  auditable dimension-status plan is retained; partial verdicts are not.

  Passes run sequentially on a stripped shallow copy of eval_data (raters
  only add top-level verifier_* keys), each with a fresh Evaluator, so
  votes are independent and a failed pass leaks nothing into eval_data.
  """
  expected_dimensions = expected_verifier_dimensions(eval_data)
  collected = []
  fallback_passes = []
  retained_usage = None
  first_vote_usage = None
  if reuse_verifier_votes:
    # The worker checks scoring compatibility before staging this exact
    # source. Validate the original ballots against the rehydrated task too.
    valid, reason = validate_scoring_stamp(
        eval_data, expected_verifier_model=evaluator_model
    )
    if not valid:
      raise ValueError(f"Cannot reuse saved verifier votes: {reason}")
    previous_votes = eval_data["verifier_votes"]
    validate_verifier_votes(len(previous_votes))
    collected = previous_votes[:votes]
    fallback_passes = [
        entry
        for entry in eval_data.get("verifier_context_fallback", {}).get(
            "passes", []
        )
        if entry["voter_id"] <= len(collected)
    ]
    previous_usage = eval_data.get("verifier_token_usage")
    first_vote_usage = (
        previous_usage
        if len(previous_votes) == 1
        else eval_data.get("verifier_first_vote_token_usage")
    )
    retained_usage = (
        previous_usage
        if len(collected) == len(previous_votes)
        else first_vote_usage
    )
  reused = len(collected)

  # Drop any scoring outputs already in the payload (for example on a
  # --force_score re-vote) so stale verdicts from dimensions that aren't
  # re-rated this time can't survive into the fresh payload.
  for key in _VERIFIER_OUTPUT_KEYS:
    eval_data.pop(key, None)

  def mark_unresolved() -> None:
    # No verdicts are copied from pass_data until every pass succeeds, so
    # every applicable dimension is unresolved in the durable payload.
    eval_data[VERIFIER_DIMENSION_STATUS] = verifier_dimension_status(eval_data)

  new_calls = []
  # This cache belongs to this voting invocation. Never reuse a persisted
  # db_diff: --force_score must recompute it from the authoritative states.
  model_diff = None
  for pass_index in range(reused + 1, votes + 1):
    _raise_if_scoring_cancelled(cancel_event)
    print(f"\n=== Verifier vote {pass_index}/{votes} ===")
    pass_data = dict(eval_data)
    pass_failure: Dict[str, Any] = {}
    vote_ok = False
    for vote_attempt in range(1, _VOTE_ATTEMPTS + 1):
      pass_data = dict(eval_data)
      pass_data.pop("db_diff", None)
      pass_failure = {}
      with collect_usage(new_calls):
        vote_ok = _run_verifiers_inplace(
            pass_data,
            resolved_model_name,
            evaluator_model=evaluator_model,
            agent_type=agent_type,
            expected_dimensions=expected_dimensions,
            failure_details=pass_failure,
            cancel_event=cancel_event,
            model_diff=model_diff,
        )
      model_diff = pass_data.get("db_diff", model_diff)
      if vote_ok:
        break
      failure_kind = pass_failure.get("error_kind")
      if (
          vote_attempt < _VOTE_ATTEMPTS
          and failure_kind in _REASKABLE_VOTE_FAILURES
      ):
        # A judge-side safety block or an unparseable rationale is not
        # deterministic per call. Re-ask this one vote instead of
        # voiding the whole sample's scoring — each attempt builds a fresh
        # evaluator, so no latched state carries over.
        _raise_if_scoring_cancelled(cancel_event)
        print(
            f"Verifier vote {pass_index}/{votes} hit {failure_kind};"
            f" re-asking (attempt {vote_attempt + 1}/{_VOTE_ATTEMPTS})"
        )
        continue
      break
    if not vote_ok:
      print(
          f"OUTPUT_SKIPPED: verifier vote {pass_index}/{votes} failed —"
          " sample left unscored for a full re-vote"
      )
      mark_unresolved()
      if failure_details is not None and not failure_details:
        failure_details.update(
            pass_failure
            or {
                "error_kind": "verifier_vote_failed",
                "reason": "verifier vote failed without a detailed reason",
            }
        )
        failure_details["vote"] = pass_index
      return False
    _raise_if_scoring_cancelled(cancel_event)
    if pass_index == 1:
      first_vote_usage = token_usage_of_calls(new_calls)
    collected.append(_extract_vote(pass_data, pass_index))
    if pass_data.get("verifier_context_fallback"):
      fallback_passes.append({
          "voter_id": pass_index,
          "dimensions": pass_data["verifier_context_fallback"],
      })

  dims = list(expected_dimensions)
  for dim in dims:
    verdicts = [v.get(dim, {}).get("verdict") for v in collected]
    if any(not isinstance(o, bool) for o in verdicts):
      print(
          f"OUTPUT_SKIPPED: {dim} verdict missing or unparseable in at least"
          f" one of {votes} votes — left unscored for a full re-vote"
      )
      mark_unresolved()
      if failure_details is not None and not failure_details:
        failure_details.update({
            "error_kind": "verifier_vote_incomplete",
            "reason": (
                f"{dim} verdict was missing or unparseable in at least one"
                f" of {votes} votes"
            ),
        })
      return False

  if model_diff is not None:
    eval_data["db_diff"] = model_diff

  print("\n=== Majority-vote summary ===")
  for dim in dims:
    verdicts = [v[dim]["verdict"] for v in collected]
    majority = sum(1 for o in verdicts if o) * 2 > len(verdicts)
    representative = next(v for v in collected if v[dim]["verdict"] == majority)
    eval_data[f"verifier_{dim}_output_text"] = representative[dim][
        "output_text"
    ]
    eval_data[f"verifier_{dim}_verdict"] = majority
    eval_data[f"verifier_{dim}_majority_vote_verdict_representer"] = (
        representative["voter_id"]
    )
    agree = sum(1 for o in verdicts if o == majority)
    print(
        f"  {dim}: {majority} ({agree}/{len(verdicts)} votes, rationale from"
        f" pass {representative['voter_id']})"
    )
  print("=============================\n")

  eval_data["verifier_votes"] = collected
  if votes > 1:
    # A subsequent projection to one vote can report what that vote cost.
    eval_data["verifier_first_vote_token_usage"] = first_vote_usage
  if reused == votes:
    eval_data["verifier_token_usage"] = retained_usage
  else:
    new_usage = token_usage_of_calls(new_calls)
    eval_data["verifier_token_usage"] = (
        _add_verifier_usage(retained_usage, new_usage) if reused else new_usage
    )
  if fallback_passes:
    from .context_fallback import FALLBACK_VERSION

    eval_data["verifier_context_fallback"] = {
        "schema_version": FALLBACK_VERSION,
        "passes": fallback_passes,
    }
  eval_data[VERIFIER_DIMENSION_STATUS] = verifier_dimension_status(eval_data)
  return True


def verify_prepared_result(
    eval_data: Dict[str, Any],
    resolved_model_name: str,
    verifier_model: str,
    *,
    agent_type: str = "bare_harness_agent",
    votes: int = NUMBER_OF_VERIFIER_VOTES,
    cancel_event=None,
    reuse_verifier_votes: bool = False,
) -> VerificationRecord:
  """Run verifiers on a copy and return the payload persistence should use."""
  _raise_if_scoring_cancelled(cancel_event)
  validate_verifier_votes(votes)
  candidate = copy.deepcopy(eval_data)
  try:
    vote_failure: Dict[str, Any] = {}
    scoring_complete = _run_verifiers_voting_inplace(
        candidate,
        resolved_model_name,
        evaluator_model=verifier_model,
        agent_type=agent_type,
        votes=votes,
        failure_details=vote_failure,
        cancel_event=cancel_event,
        reuse_verifier_votes=reuse_verifier_votes,
    )
    _raise_if_scoring_cancelled(cancel_event)
  except ScoringCancelledError:
    raise
  except Exception as error:
    print(
        "OUTPUT_SKIPPED: unexpected verifier exception — left unscored for"
        f" re-rating: {type(error).__name__}: {error}"
    )
    for key in _VERIFIER_OUTPUT_KEYS:
      candidate.pop(key, None)
    candidate[VERIFIER_DIMENSION_STATUS] = verifier_dimension_status(candidate)
    scoring_complete = False
    vote_failure = {
        "error_kind": "scorer_exception",
        "reason": f"{type(error).__name__}: {error}",
        "exception_type": type(error).__name__,
    }

  if not scoring_complete:
    payload = filter_result_payload(candidate)
    payload["model_name"] = resolved_model_name
    return VerificationRecord(
        payload=payload,
        complete=False,
        failure_details=(
            vote_failure
            or {
                "error_kind": "scoring_incomplete",
                "reason": "scoring did not produce a complete verifier result",
            }
        ),
    )

  dimension_status = verifier_dimension_status(candidate)
  if any(state == DIMENSION_ERROR for state in dimension_status.values()):
    candidate[VERIFIER_DIMENSION_STATUS] = dimension_status
    payload = filter_result_payload(candidate)
    for key in _VERIFIER_OUTPUT_KEYS:
      if key != VERIFIER_DIMENSION_STATUS:
        payload.pop(key, None)
    payload["model_name"] = resolved_model_name
    return VerificationRecord(
        payload=payload,
        complete=False,
        failure_details={},
    )

  payload = filter_result_payload(candidate)
  payload["model_name"] = resolved_model_name
  payload["verifier_model"] = verifier_model
  payload[VERIFIER_MARKER] = utc_timestamp()
  stamp_valid, stamp_error = validate_scoring_stamp(
      payload,
      declared_number_of_verifier_votes=votes,
      expected_verifier_model=verifier_model,
  )
  if not stamp_valid:
    for key in _VERIFIER_OUTPUT_KEYS:
      payload.pop(key, None)
    payload[VERIFIER_DIMENSION_STATUS] = verifier_dimension_status(payload)
    return VerificationRecord(
        payload=payload,
        complete=False,
        failure_details={
            "error_kind": "scoring_stamp_invalid",
            "reason": stamp_error,
        },
    )
  return VerificationRecord(
      payload=payload,
      complete=True,
      failure_details={},
  )


def run_verifiers(
    file_path: str,
    verifier_model: str,
    agent_type: str = "bare_harness_agent",
    votes: int = NUMBER_OF_VERIFIER_VOTES,
    source_sample_path: Optional[str] = None,
    require_authoritative_source: bool = False,
    expected_sample_scoring_sha256: Optional[str] = None,
    failure_details: Optional[Dict[str, Any]] = None,
    cancel_event=None,
    *,
    reuse_verifier_votes: bool = False,
) -> bool:
  """Host-side: read a .json result file, run LLM scoring, write it back.

  Completes ``votes`` rounds (majority voting; see
  _run_verifiers_voting_inplace) and adds the aggregated verifier_* fields,
  the per-pass ``verifier_votes`` list, a ``verifier_model`` stamp, and a
  ``scored_at`` timestamp. Verdicts are all-or-nothing: a failed or
  partially-parseable vote persists only ``verifier_dimension_status``, not
  partial results/verdicts/votes/scored_at, so the file stays inputs_only and
  a later run re-votes from scratch. Idempotent on the
  ordinary fresh-scoring path. A worker that attests an existing score can
  reuse its numbered ballots and ask the rater only for the missing rounds.
  Returns False on a hard rater failure or unreadable input.

  ``verifier_model`` is the rater used for verifier LLM calls. The
  ``user_simulator_model`` stamp on disk is written by
  ``save_inference_result`` during inference; scoring doesn't touch it.
  """
  _raise_if_scoring_cancelled(cancel_event)
  try:
    with open(file_path, "r") as f:
      eval_data = json.load(f)
  except (OSError, json.JSONDecodeError) as e:
    print(f"Error reading {file_path}: {e}")
    if failure_details is not None:
      failure_details.update({
          "error_kind": "scoring_input_unreadable",
          "reason": f"scoring input could not be read: {type(e).__name__}",
      })
    return False

  if eval_data.get("skipped"):
    print(f"Skipping scoring for {file_path}: sample is marked skipped.")
    return False

  resolved_model_name = eval_data.get("model_name") or ""
  # Benchmark workers request strict binding: every task-owned verifier input
  # is overwritten from the exact host source. Standalone scoring is
  # best-effort and fills only missing inputs.
  try:
    rehydrate_scoring_context(
        eval_data,
        source_sample_path,
        authoritative=require_authoritative_source,
        expected_sample_scoring_sha256=expected_sample_scoring_sha256,
    )
  except ScoringContextError as error:
    print(f"OUTPUT_SKIPPED: {error.reason}")
    if failure_details is not None:
      failure_details.update({
          "error_kind": error.error_kind,
          "reason": error.reason,
      })
    return False
  _raise_if_scoring_cancelled(cancel_event)
  # Defensive: rebuild the input-derived fields before scoring runs, so a
  # file that lacks any of them is still scored on complete inputs.
  prepare_inference_inputs(eval_data)

  record = verify_prepared_result(
      eval_data,
      resolved_model_name,
      verifier_model,
      agent_type=agent_type,
      votes=votes,
      cancel_event=cancel_event,
      reuse_verifier_votes=reuse_verifier_votes,
  )
  if failure_details is not None and record.failure_details:
    failure_details.update(record.failure_details)

  _raise_if_scoring_cancelled(cancel_event)
  try:
    atomic_write_json(file_path, record.payload)
    if record.complete:
      print(f"Scored results saved to {file_path}")
    elif record.failure_details:
      print(f"Scoring incomplete; dimension status saved to {file_path}")
    return record.complete
  except OSError as error:
    if record.complete:
      error_kind = "scored_result_persist_failed"
      reason = f"scored result could not be saved: {error}"
      print(f"Error saving scored {file_path}: {error}")
    else:
      error_kind = "scoring_status_persist_failed"
      reason = f"incomplete scoring status could not be saved: {error}"
      print(f"Error saving incomplete scoring status {file_path}: {error}")
    if failure_details is not None:
      failure_details.update({
          "error_kind": error_kind,
          "reason": reason,
      })
    return False
