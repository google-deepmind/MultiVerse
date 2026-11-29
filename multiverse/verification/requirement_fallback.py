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

"""Fresh bounded evidence review for each original IF requirement.

Every child shares the original dimension deadline. A vote is complete only
after every requirement is complete; its verdict is their conjunction, never a
majority over requirements. The normal outer verifier voting stays unchanged.
"""

import hashlib
import json
from pathlib import Path
import re
import time
import uuid

from .context_fallback import FALLBACK_POLICY_SHA256
from .context_fallback import FALLBACK_VERSION
from .context_fallback import FallbackConfig
from .context_fallback import FallbackResult
from .context_fallback import run_context_fallback
from .context_fallback import validate_fallback_metadata
from .prompts import INSTRUCTION_FOLLOWING_VERIFIER_PROMPT
from .verdicts import instruction_verifier_verdict_from_output_text

REQUIREMENT_METHOD = "bounded_requirements_v1"


def _json(value):
  return json.dumps(value, ensure_ascii=True, separators=(",", ":"))


def _digest(value):
  return hashlib.sha256(value.encode()).hexdigest()


REQUIREMENT_POLICY_SHA256 = _digest(
    _json({
        "method": REQUIREMENT_METHOD,
        "child_policy_sha256": FALLBACK_POLICY_SHA256,
        "prompt_template": INSTRUCTION_FOLLOWING_VERIFIER_PROMPT,
        "protocol": (
            "all original requirements in order; fresh bounded review per"
            " requirement; full evidence; shared deadline/cancel; all children"
            " required; AND within vote; no raw child verdicts in aggregate"
            " text"
        ),
    })
)


def applicable_requirements(instructions):
  """Use exactly the original parent/child applicability and verifier suffix."""
  requirements = []
  for instruction in instructions:
    if not instruction.get("applicable", True):
      continue
    for rubric in instruction.get("rubrics", []):
      text = rubric.get("rubric", "")
      if rubric.get("applicable", True) and text:
        suffix = "DB" if rubric.get("rubric_verifier") == "DB" else "TRACE"
        requirements.append(text + ":" + suffix)
  return requirements


def requirement_prompt(context, requirements):
  """Build the ordinary template directly, without editing a rendered prompt."""
  return INSTRUCTION_FOLLOWING_VERIFIER_PROMPT.format(
      user_prompt=context["query"],
      developer_instruction=context["developer_instruction"],
      rubrics=json.dumps(requirements, indent=2),
      per_rubric_score_format="",
      logs="[Read complete evidence source: execution_trace]",
      delta_state="[Read complete evidence source: model_diff]",
  )


def aggregate_result(verdicts):
  # Neither task text nor model prose belongs here: either can contain a
  # reserved verdict label, and the ordinary parser checks every such label.
  lines = [
      f"Requirement {index}: {'satisfied' if verdict else 'not satisfied'}."
      for index, verdict in enumerate(verdicts, 1)
  ]
  label = (
      "SATISFIES_ALL_EXPECTATIONS"
      if all(verdicts)
      else "FAILS_TO_SATISFY_AT_LEAST_ONE_EXPECTATION"
  )
  return "\n".join(lines + ["", "Evaluation: " + label])


def validate_requirement_metadata(metadata, *, dimension, model_name):
  if not isinstance(metadata, dict):
    return False, "requirement metadata must be an object"
  for key, expected in {
      "schema_version": FALLBACK_VERSION,
      "method": REQUIREMENT_METHOD,
      "dimension": "instruction",
      "model_name": model_name,
      "policy_sha256": REQUIREMENT_POLICY_SHA256,
      "completed": True,
  }.items():
    if (
        type(metadata.get(key)) is not type(expected)
        or metadata[key] != expected
    ):
      return False, f"invalid requirement fallback {key}"
  if dimension != "instruction":
    return (
        False,
        "requirement fallback is only valid for the instruction verifier",
    )
  context, requirements = metadata.get("prompt_context"), metadata.get(
      "requirements"
  )
  if (
      not isinstance(context, dict)
      or set(context) != {"query", "developer_instruction"}
      or not all(isinstance(value, str) for value in context.values())
      or not isinstance(requirements, list)
      or not requirements
      or not all(isinstance(item, str) and item for item in requirements)
  ):
    return False, "invalid original requirement prompt inputs"
  if metadata.get("requirements_sha256") != _digest(_json(requirements)):
    return False, "requirement digest mismatch"
  if metadata.get("prompt_sha256") != _digest(
      requirement_prompt(context, requirements)
  ):
    return False, "original requirement prompt mismatch"
  if (
      re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("evidence_sha256", "")))
      is None
  ):
    return False, "invalid requirement evidence digest"
  reviews = metadata.get("reviews")
  if not isinstance(reviews, list) or len(reviews) != len(requirements):
    return False, "not every original requirement has a review"
  calls, attempts, verdicts = 0, 0, []
  for ordinal, (requirement, review) in enumerate(
      zip(requirements, reviews), 1
  ):
    if not isinstance(review, dict) or set(review) != {
        "ordinal",
        "result",
        "verdict",
        "metadata",
        "failure",
    }:
      return False, "invalid requirement review fields"
    if type(review["ordinal"]) is not int or review["ordinal"] != ordinal:
      return False, "requirement ordinals must be exactly 1 through N"
    child = review["metadata"]
    if (
        not isinstance(child, dict)
        or child.get("method") != "bounded_evidence_v1"
    ):
      return False, "invalid requirement child method"
    valid, reason = validate_fallback_metadata(
        child, dimension="instruction", model_name=model_name
    )
    if not valid:
      return False, "invalid requirement child: " + reason
    if (
        child["evidence_sha256"] != metadata["evidence_sha256"]
        or child["requirements_sha256"] != _digest(_json([requirement]))
        or child["prompt_sha256"]
        != _digest(requirement_prompt(context, [requirement]))
        or len(child["checks"]) != 1
        or review["failure"] is not None
        or type(review["verdict"]) is not bool
        or instruction_verifier_verdict_from_output_text(review["result"])
        is not review["verdict"]
        or child["checks"][0]["satisfied"] is not review["verdict"]
    ):
      return (
          False,
          "requirement child contradicts its original prompt or verdict",
      )
    calls += child["model_calls"]
    attempts += child["model_attempts"]
    verdicts.append(review["verdict"])
  if (
      type(metadata.get("model_calls")) is not int
      or metadata["model_calls"] != calls
  ):
    return False, "requirement model-call total mismatch"
  if (
      type(metadata.get("model_attempts")) is not int
      or metadata["model_attempts"] != attempts
  ):
    return False, "requirement model-attempt total mismatch"
  if type(metadata.get("verdict")) is not bool or metadata[
      "verdict"
  ] is not all(verdicts):
    return False, "requirement conjunction mismatch"
  if metadata.get("result") != aggregate_result(verdicts):
    return False, "requirement aggregate text mismatch"
  return True, ""


def run_requirement_fallback(
    *,
    model_name,
    query,
    developer_instruction,
    requirements,
    evidence,
    deadline,
    cancel_event=None,
    config=None,
):
  """Review all requirements sequentially, preserving one vote's time bound."""
  config = config or FallbackConfig()
  context = {"query": query, "developer_instruction": developer_instruction}
  metadata = {
      "schema_version": FALLBACK_VERSION,
      "method": REQUIREMENT_METHOD,
      "dimension": "instruction",
      "model_name": model_name,
      "policy_sha256": REQUIREMENT_POLICY_SHA256,
      "evidence_sha256": _digest(_json(evidence)),
      "prompt_context": context,
      "requirements": list(requirements),
      "requirements_sha256": _digest(_json(requirements)),
      "prompt_sha256": _digest(requirement_prompt(context, requirements)),
      "completed": False,
      "reviews": [],
      "model_calls": 0,
      "model_attempts": 0,
  }
  started = time.monotonic()
  result, failure = None, None

  def stop_failure():
    if cancel_event is not None and cancel_event.is_set():
      return {
          "error_kind": "verifier_cancelled",
          "reason": "requirement fallback scoring cancelled",
      }
    if time.monotonic() >= deadline:
      return {
          "error_kind": "verifier_deadline",
          "reason": (
              "requirement fallback exceeded the shared verifier deadline"
          ),
      }
    return None

  if not requirements:
    failure = {
        "error_kind": "verifier_fallback_incomplete",
        "reason": "no applicable requirements supplied",
    }
  for ordinal, requirement in enumerate(requirements, 1):
    failure = stop_failure()
    if failure is not None:
      break
    child = run_context_fallback(
        model_name=model_name,
        dimension="instruction",
        prompt=requirement_prompt(context, [requirement]),
        evidence=evidence,
        deadline=deadline,
        cancel_event=cancel_event,
        config=config,
        requirements=[requirement],
    )
    verdict = instruction_verifier_verdict_from_output_text(child.result)
    metadata["reviews"].append({
        "ordinal": ordinal,
        "result": child.result,
        "verdict": verdict,
        "metadata": child.metadata,
        "failure": child.failure,
    })
    calls = child.metadata.get("model_calls", 0)
    if type(calls) is int and calls >= 0:
      metadata["model_calls"] += calls
    attempts = child.metadata.get("model_attempts", 0)
    if type(attempts) is int and attempts >= 0:
      metadata["model_attempts"] += attempts
    valid, reason = validate_fallback_metadata(
        child.metadata, dimension="instruction", model_name=model_name
    )
    if child.failure is not None or verdict is None or not valid:
      failure = child.failure or {
          "error_kind": "verifier_fallback_incomplete",
          "reason": reason or "requirement review has no complete verdict",
      }
      failure = {**failure, "requirement_ordinal": ordinal}
      break
  if failure is None:
    failure = stop_failure()
  if failure is None and len(metadata["reviews"]) == len(requirements):
    verdicts = [review["verdict"] for review in metadata["reviews"]]
    result = aggregate_result(verdicts)
    metadata.update(completed=True, verdict=all(verdicts), result=result)
    valid, reason = validate_requirement_metadata(
        metadata, dimension="instruction", model_name=model_name
    )
    if not valid:
      result = None
      metadata["completed"] = False
      failure = {"error_kind": "verifier_fallback_incomplete", "reason": reason}
  metadata["elapsed_seconds"] = time.monotonic() - started
  if config.audit_dir:
    directory = Path(config.audit_dir)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / f"requirement-review-{uuid.uuid4().hex}.json").write_text(
        json.dumps(
            {"metadata": metadata, "result": result, "failure": failure},
            ensure_ascii=True,
            indent=2,
        )
    )
  return FallbackResult(result=result, metadata=metadata, failure=failure)
