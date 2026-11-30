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

"""Evaluate instruction-following rubrics with the configured verifier LLM."""

import hashlib
import json
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
from typing import Tuple

from tenacity import RetryError

from multiverse.config import VERIFIER_DEADLINE_SECONDS
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import Model
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import SystemMessage
from multiverse.providers.model_factory import ModelFactory
from multiverse.utils.deadline import deadline_after
from multiverse.utils.deadline import monotonic_now
from multiverse.utils.misc_utils import get_text_from_response
from multiverse.utils.model_utils import invoke_with_retry
from multiverse.utils.timing import timing
from multiverse.verification.evaluator import format_database_diff_for_verifier
from multiverse.verification.execution_trace import serialize_execution_trace
from multiverse.verification.prompts import INSTRUCTION_FOLLOWING_VERIFIER_PROMPT

_EXCEPTION_TYPE_MAX_CHARS = 80


def _bounded_exception_type(exc: Optional[BaseException]) -> str:
  """Return a bounded diagnostic type name without exception-message prose."""
  name = type(exc).__name__ if exc is not None else "NoneType"
  return name[:_EXCEPTION_TYPE_MAX_CHARS] or "Exception"


def _unresolved_failure_record(
    exc: Optional[BaseException],
    *,
    provider: str,
    provider_reason: str,
    fallback_kind: str,
    fallback_reason: str,
) -> Dict[str, Any]:
  """Build verifier failure evidence from types/fields, never raw prose."""
  if (
      isinstance(exc, ScoreableModelError)
      and exc.error_kind == "context_window"
  ):
    return {
        "error_kind": "verifier_context_limit",
        "provider": provider,
        "phase": "model_call",
        "reason": "verifier input exceeded the model context limit",
        "exception_type": _bounded_exception_type(exc),
    }
  if isinstance(exc, UnscoredExecutionError):
    return {
        **exc.unresolved_failure_record(),
        "reason": "instruction verifier model call ended unresolved",
        "exception_type": _bounded_exception_type(exc),
    }
  disposition = (
      provider_infra_disposition_from_exception(
          exc, provider=provider, allow_generic_transport=True
      )
      if exc is not None
      else None
  )
  if disposition is not None:
    return {
        "error_kind": disposition["error_kind"],
        "provider": disposition.get("provider"),
        "http_status": disposition.get("http_status"),
        "reason": provider_reason,
        "exception_type": _bounded_exception_type(exc),
    }
  return {
      "error_kind": fallback_kind,
      "reason": fallback_reason,
      "exception_type": _bounded_exception_type(exc),
  }


class InstructionFollowingEvaluator:
  """Evaluate task-provided instruction-following rubrics."""

  def __init__(self, model_name: str = Model.GEMINI_3_1_PRO_HIGH.value):
    """Initialize the instruction-following evaluator.

    Args:
        model_name: Model name to use for instruction verification.
    """
    self.client = ModelFactory.get_llm(model_name)
    self.model_name = model_name
    self.unresolved_failure: Optional[Dict[str, Any]] = None
    self.fallback_metadata: Optional[Dict[str, Any]] = None
    self.cancel_event = None

  def _context_fallback(
      self,
      prompt,
      evidence,
      deadline,
      config,
      requirements,
      *,
      trigger="context_limit",
      preflight=None,
      prompt_context=None,
  ):
    from .context_fallback import run_context_fallback
    from .requirement_fallback import run_requirement_fallback

    if len(requirements) > 1:
      fallback = run_requirement_fallback(
          model_name=self.model_name,
          query=prompt_context["query"],
          developer_instruction=prompt_context["developer_instruction"],
          requirements=requirements,
          evidence=evidence,
          deadline=deadline,
          cancel_event=getattr(self, "cancel_event", None),
          config=config,
      )
    else:
      fallback = run_context_fallback(
          model_name=self.model_name,
          dimension="instruction",
          prompt=prompt,
          evidence=evidence,
          deadline=deadline,
          cancel_event=getattr(self, "cancel_event", None),
          config=config,
          requirements=requirements,
      )
    if fallback.failure is not None or not fallback.result:
      self.unresolved_failure = fallback.failure or {
          "error_kind": "verifier_fallback_incomplete",
          "reason": "context fallback returned no completed judgment",
      }
      return None
    self.unresolved_failure = None
    self.fallback_metadata = {
        **fallback.metadata,
        "trigger": trigger,
    }
    if preflight is not None:
      self.fallback_metadata["preflight"] = preflight
    return fallback.result

  def evaluate(
      self,
      query: str,
      developer_instruction_text: str,
      if_instructions: List[Dict[str, Any]],
      trajectory: str,
      db_diff: Any,
  ) -> Optional[str]:
    """Evaluate the applicable task rubrics.

    Args:
        query: The user query
        developer_instruction_text: The developer instruction text
        if_instructions: Instruction following data
        trajectory: Serialized execution trace
        db_diff: Database difference data

    Returns:
        Instruction verifier result or ``None`` if evaluation failed.
    """
    from .context_fallback import get_fallback_config
    from .context_fallback import should_preflight
    from .requirement_fallback import applicable_requirements

    self.unresolved_failure = None
    self.fallback_metadata = None
    config = get_fallback_config()
    deadline = deadline_after(VERIFIER_DEADLINE_SECONDS)
    fallback_prompt = None
    evidence = None
    prompt_context = {
        "query": query,
        "developer_instruction": developer_instruction_text,
    }
    try:
      all_rubrics = applicable_requirements(if_instructions)

      prompt_fields = dict(
          user_prompt=query,
          developer_instruction=developer_instruction_text,
          rubrics=json.dumps(all_rubrics, indent=2),
          per_rubric_score_format="",  # Empty - not used
      )
      evidence = {
          "execution_trace": trajectory,
          "model_diff": format_database_diff_for_verifier(db_diff),
      }
      prompt = INSTRUCTION_FOLLOWING_VERIFIER_PROMPT.format(
          **prompt_fields,
          logs=trajectory,
          delta_state=evidence["model_diff"],
      )
      fallback_prompt = INSTRUCTION_FOLLOWING_VERIFIER_PROMPT.format(
          **prompt_fields,
          logs="[Read complete evidence source: execution_trace]",
          delta_state="[Read complete evidence source: model_diff]",
      )
      if config.force or should_preflight(prompt, config):
        trigger = (
            "forced_validation" if config.force else "input_size_preflight"
        )
        preflight = (
            None
            if config.force
            else {
                "prompt_bytes": len(prompt.encode("utf-8")),
                "threshold_bytes": config.preflight_input_bytes,
                "prompt_sha256": (
                    hashlib.sha256(prompt.encode("utf-8")).hexdigest()
                ),
            }
        )
        if preflight is not None:
          print(
              "Fallback instruction: input_size_preflight; "
              f"{preflight['prompt_bytes']} prompt bytes >= "
              f"{preflight['threshold_bytes']} byte routing threshold.",
              flush=True,
          )
        return self._context_fallback(
            fallback_prompt,
            evidence,
            deadline,
            config,
            all_rubrics,
            trigger=trigger,
            preflight=preflight,
            prompt_context=prompt_context,
        )

      # Create messages for the LLM
      messages = [
          SystemMessage(
              content=(
                  "You are an expert evaluator for instruction following"
                  " assessment."
              )
          ),
          HumanMessage(content=prompt),
      ]

      with timing.time_phase("instruction_verifier_llm"):
        response = invoke_with_retry(self.client, messages, deadline=deadline)

      res = get_text_from_response(response)
      if not isinstance(res, str) or not res.strip():
        self.unresolved_failure = {
            "error_kind": "verifier_empty_response",
            "reason": "instruction verifier returned an empty response",
            "exception_type": type(res).__name__[:_EXCEPTION_TYPE_MAX_CHARS],
        }
        print("Instruction verification failed: empty verifier response")
        return None
      return res
    except RetryError as e:
      last_exc = e.last_attempt.exception()
      if monotonic_now() >= deadline:
        self.unresolved_failure = {
            "error_kind": "verifier_deadline",
            "provider": get_provider_for_model_ref(self.model_name),
            "phase": "model_call",
            "reason": "instruction verifier exceeded its total deadline",
            "exception_type": "TimeoutError",
        }
        print("Instruction verification failed: verifier deadline")
        return None
      if (
          isinstance(last_exc, ScoreableModelError)
          and last_exc.error_kind == "context_window"
      ):
        return self._context_fallback(
            fallback_prompt,
            evidence,
            deadline,
            config,
            all_rubrics,
            prompt_context=prompt_context,
        )
      self.unresolved_failure = _unresolved_failure_record(
          last_exc,
          provider=get_provider_for_model_ref(self.model_name),
          provider_reason=(
              "instruction verifier provider retries were exhausted"
          ),
          fallback_kind="verifier_retry_exhausted",
          fallback_reason=(
              "instruction verifier retries ended with an unclassified failure"
          ),
      )
      print(
          "Instruction verification failed after retries:"
          f" {_bounded_exception_type(last_exc)}"
      )
      return None
    except Exception as e:
      if (
          isinstance(e, ScoreableModelError)
          and e.error_kind == "context_window"
          and fallback_prompt is not None
      ):
        return self._context_fallback(
            fallback_prompt,
            evidence,
            deadline,
            config,
            all_rubrics,
            prompt_context=prompt_context,
        )
      self.unresolved_failure = _unresolved_failure_record(
          e,
          provider=get_provider_for_model_ref(self.model_name),
          provider_reason="instruction verifier provider call failed",
          fallback_kind="verifier_internal_error",
          fallback_reason=(
              "instruction verifier raised an unclassified exception"
          ),
      )
      print(f"Instruction verification failed: {_bounded_exception_type(e)}")
      return None


def setup_instruction_following_evaluator(
    evaluator_model: Optional[str] = None,
) -> InstructionFollowingEvaluator:
  """Build an instruction-following evaluator.

  Args:
      evaluator_model: Optional model name override for instruction verification.

  Returns:
      Configured instruction-following evaluator.
  """
  kwargs = {}
  if evaluator_model:
    kwargs["model_name"] = evaluator_model

  return InstructionFollowingEvaluator(**kwargs)


def evaluate_instruction_verifier(
    evaluation_data: Dict[str, Any],
    evaluator_model: Optional[str] = None,
    failure_details: Optional[Dict[str, Any]] = None,
    cancel_event=None,
) -> Tuple[Optional[str], bool]:
  """Evaluate instruction-following rubrics in one result record.

  Args:
      evaluation_data: Dictionary containing evaluation data

  Returns:
      Tuple of (result, success_flag) where success_flag is False on errors
  """
  # Check if if_instructions are available
  if_instructions = evaluation_data.get("developer_instructions")
  if if_instructions is None:
    return None, True  # Not an error, just no instructions available

  # Check if required data is available
  query = evaluation_data.get("query")
  raw_trajectory = evaluation_data.get("trajectory")
  trajectory = (
      serialize_execution_trace(raw_trajectory)
      if isinstance(raw_trajectory, list) and raw_trajectory
      else None
  )
  db_diff = evaluation_data.get("db_diff")
  developer_instruction_text = evaluation_data.get(
      "developer_instruction_text", ""
  )

  if not query or not trajectory:
    print(
        "Missing required data for instruction verification: query or"
        " trajectory"
    )
    return None, True  # Not an error, just missing data

  try:
    # Build the rater and evaluate the task-provided rubrics.
    evaluator = setup_instruction_following_evaluator(
        evaluator_model=evaluator_model
    )
    evaluator.cancel_event = cancel_event
    result = evaluator.evaluate(
        query=query,
        developer_instruction_text=developer_instruction_text,
        if_instructions=if_instructions,
        trajectory=trajectory,
        db_diff=db_diff,
    )

    if result is None:
      unresolved_failure = getattr(evaluator, "unresolved_failure", None) or {
          "error_kind": "verifier_empty_response",
          "reason": "instruction verifier returned no result",
          "exception_type": "NoneType",
      }
      if failure_details is not None:
        failure_details.update(unresolved_failure)
      # evaluate returns None when the rater fails after retries or returns
      # an empty response. The task has if_instructions (checked above), so
      # this is a rater failure, not "no applicable instructions" — report
      # failure so the caller leaves the sample unscored for re-rating
      # instead of silently dropping the instruction dimension.
      return (
          (
              "instruction verifier returned no result despite if_instructions"
              " being present (LLM failure after retries or empty response)"
          ),
          False,
      )
    fallback_metadata = getattr(evaluator, "fallback_metadata", None)
    if isinstance(fallback_metadata, dict):
      evaluation_data.setdefault("verifier_context_fallback", {})[
          "instruction"
      ] = fallback_metadata
    return result, True

  except Exception as e:
    provider = get_provider_for_model_ref(
        evaluator_model or Model.GEMINI_3_1_PRO_HIGH.value
    )
    unresolved_failure = _unresolved_failure_record(
        e,
        provider=provider,
        provider_reason="instruction verifier setup or orchestration failed",
        fallback_kind="verifier_internal_error",
        fallback_reason="instruction verifier setup or orchestration failed",
    )
    if failure_details is not None:
      failure_details.update(unresolved_failure)
    error_msg = (
        "Instruction verification failed: unclassified verifier failure"
        f" ({_bounded_exception_type(e)})"
    )
    print(error_msg)
    return error_msg, False
