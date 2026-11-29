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

"""
LLM Evaluator Module

Provides the LLM-based database, final-response, and rubric evaluators.
"""

import hashlib
import json
from typing import Any
from typing import Dict
from typing import Optional

from tenacity import RetryError

from multiverse.config import PROJECT_ROOT
from multiverse.config import VERIFIER_DEADLINE_SECONDS
from multiverse.credentials.environment import EnvConfig
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import Model
# Import Model Factory and Model
from multiverse.providers.model_factory import ModelFactory
from multiverse.utils.deadline import deadline_after
from multiverse.utils.deadline import monotonic_now
from multiverse.utils.misc_utils import get_text_from_response
from multiverse.utils.model_utils import invoke_with_retry
from multiverse.utils.model_utils import is_billing_error
from multiverse.utils.model_utils import is_rate_limit_error
from multiverse.utils.model_utils import is_retryable_transient
from multiverse.utils.timing import timing

from .diff_calculator import DiffCalculator
from .prompt_templates import PromptTemplate
from .prompt_templates import SimplePromptTemplate
from .prompts import DATABASE_STATE_VERIFIER_PROMPT
from .prompts import FINAL_RESPONSE_VERIFIER_PROMPT
from .verdicts import dblevel_verdict_from_output_text

# These connector modules intentionally expose the same in-memory Drive DB.
# A task that loads more than one of them therefore captures the same physical
# mutation once under each service name.  Preserve the raw states/diff for
# auditing, but do not repeat byte-identical aliases in the LLM rater prompt.
_SHARED_DATABASE_ALIAS_GROUPS = (
    {
        "gridwell_drive",
        "gridwell_docs",
        "gridwell_sheets",
        "gridwell_slides",
    },
)


def _json_values_identical(left: Any, right: Any) -> bool:
  """Compare JSON values without Python's ``1 == True`` coercion."""
  left_json = _strict_json_text(left)
  right_json = _strict_json_text(right)
  return left_json is not None and left_json == right_json


def _is_strict_json_value(value: Any) -> bool:
  """Return whether ``value`` uses only exact JSON data types."""
  if value is None or type(value) in (bool, int, float, str):
    return True
  if type(value) is list:
    return all(_is_strict_json_value(item) for item in value)
  if type(value) is dict:
    return all(
        type(key) is str and _is_strict_json_value(item)
        for key, item in value.items()
    )
  return False


def _strict_json_text(value: Any) -> Optional[str]:
  """Encode exact JSON data, rejecting Python-only lookalike types."""
  try:
    if not _is_strict_json_value(value):
      return None
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
  except (RecursionError, TypeError, ValueError):
    return None


def _strict_json_size(value: Any) -> Optional[int]:
  """Return canonical JSON size, or ``None`` for non-JSON evidence."""
  encoded = _strict_json_text(value)
  return len(encoded) if encoded is not None else None


def _whole_value_change(path: list, before: Any, after: Any) -> list:
  """Represent one exact before/after value without interpreting its shape."""
  return [{
      "path": path,
      "d1_content": before,
      "d2_content": after,
  }]


def _prefer_smaller_value_projection(
    *,
    path: list,
    before: Any,
    after: Any,
    candidates: list,
) -> list:
  """Use nested candidates only when strict JSON proves they are smaller."""
  parent = _whole_value_change(path, before, after)
  parent_size = _strict_json_size(parent)
  candidate_size = _strict_json_size(candidates)
  if (
      not candidates
      or parent_size is None
      or candidate_size is None
      or candidate_size >= parent_size
  ):
    return parent
  return candidates


def _project_equal_shape_value_for_verifier(
    path: list,
    before: Any,
    after: Any,
    *,
    preserve_flat_record: bool = False,
) -> list:
  """Recursively expose exact replacements inside equal-shape JSON values.

  Dictionary keys and list lengths must match before recursion. Structural
  additions, deletions, or type changes remain represented by the complete
  immediate parent value. Each recursion level also keeps the parent unless
  the candidate evidence is strictly smaller, so compacting never expands a
  verifier prompt or guesses row identity.

  The caller first proves that the containing diff entry is strict JSON. This
  helper still uses the strict comparator at every node so ``1``, ``true``,
  ``1.0``, and signed zero remain distinguishable.
  """
  if _json_values_identical(before, after):
    return []

  candidates = []
  if type(before) is dict and type(after) is dict:
    if set(before) != set(after):
      return _whole_value_change(path, before, after)
    changed_keys = [
        key
        for key in before
        if not _json_values_identical(before[key], after[key])
    ]
    if preserve_flat_record and not any(
        (type(before[key]) is dict and type(after[key]) is dict)
        or (type(before[key]) is list and type(after[key]) is list)
        for key in changed_keys
    ):
      # The first projected list element is the verifier's row identity.
      # Preserve a flat changed record whole (for example a GitHub PR with
      # stable ``number`` and ``title`` fields); recurse only when that row is
      # hiding another structured collection such as a document table.
      return _whole_value_change(path, before, after)
    for key in sorted(before):
      candidates.extend(
          _project_equal_shape_value_for_verifier(
              [*path, key], before[key], after[key]
          )
      )
  elif type(before) is list and type(after) is list:
    if len(before) != len(after):
      return _whole_value_change(path, before, after)
    for index, (old, new) in enumerate(zip(before, after)):
      candidates.extend(
          _project_equal_shape_value_for_verifier([*path, index], old, new)
      )
  else:
    return _whole_value_change(path, before, after)

  return _prefer_smaller_value_projection(
      path=path,
      before=before,
      after=after,
      candidates=candidates,
  )


def _project_list_changes_for_verifier(diff: Any) -> Any:
  """Project list changes by index without changing persisted diffs.

  Database snapshots often store table rows in a list.  A one-row change then
  appears in the canonical diff as both the complete before list and the
  complete after list.  Repeating hundreds of unchanged rows in the verifier
  prompt can hide the actual change from the rater.

  Preserve exact common prefixes and suffixes. Equal-length middles are
  positional replacements: recurse through same-key dictionaries and
  same-length lists to expose a smaller exact nested value, while retaining
  the complete immediate parent for structural changes. One-sided top-level
  middles remain unambiguous insertions or deletions. Unequal mixed edits stay
  unprojected rather than guessing row identity. Persisted audit evidence
  remains byte-for-byte unchanged; only the verifier prompt receives this
  projection.
  """
  if not isinstance(diff, list):
    return diff

  projected = []
  for entry in diff:
    if not isinstance(entry, dict):
      projected.append(entry)
      continue
    path = entry.get("path")
    before = entry.get("d1_content")
    after = entry.get("d2_content")
    if (
        set(entry) != {"path", "d1_content", "d2_content"}
        or not isinstance(path, list)
        or not isinstance(before, list)
        or not isinstance(after, list)
    ):
      projected.append(entry)
      continue

    original_size = _strict_json_size([entry])
    if original_size is None:
      projected.append(entry)
      continue

    prefix_length = 0
    while (
        prefix_length < len(before)
        and prefix_length < len(after)
        and _json_values_identical(before[prefix_length], after[prefix_length])
    ):
      prefix_length += 1

    suffix_length = 0
    while (
        suffix_length < len(before) - prefix_length
        and suffix_length < len(after) - prefix_length
        and _json_values_identical(
            before[len(before) - suffix_length - 1],
            after[len(after) - suffix_length - 1],
        )
    ):
      suffix_length += 1

    before_end = len(before) - suffix_length
    after_end = len(after) - suffix_length
    before_middle = before[prefix_length:before_end]
    after_middle = after[prefix_length:after_end]
    candidates = []

    if len(before_middle) == len(after_middle):
      for offset, (old, new) in enumerate(zip(before_middle, after_middle)):
        if _json_values_identical(old, new):
          continue
        candidates.extend(
            _project_equal_shape_value_for_verifier(
                [*path, prefix_length + offset],
                old,
                new,
                preserve_flat_record=True,
            )
        )
    elif not before_middle:
      for offset, new in enumerate(after_middle):
        candidates.append({
            **entry,
            "path": [*path, prefix_length + offset],
            "d1_content": "<MISSING_IN_D1>",
            "d2_content": new,
        })
    elif not after_middle:
      for offset, old in enumerate(before_middle):
        candidates.append({
            **entry,
            "path": [*path, prefix_length + offset],
            "d1_content": old,
            "d2_content": "<MISSING_IN_D2>",
        })
    else:
      projected.append(entry)
      continue

    candidate_size = _strict_json_size(candidates)
    if (
        not candidates
        or original_size is None
        or candidate_size is None
        or candidate_size >= original_size
    ):
      projected.append(entry)
    else:
      projected.extend(candidates)
  return projected


def _collapse_shared_database_alias_entries(diff: Any) -> Any:
  """Remove exact duplicate diff entries from known shared-DB aliases.

  The first entry is retained in source order.  Entries are collapsed only
  when their path below the service name and both before/after values are
  byte-for-byte equivalent after deterministic JSON serialization.  A
  service-specific difference is therefore never discarded.
  """
  if not isinstance(diff, list):
    return diff

  service_to_group = {
      service: group_index
      for group_index, group in enumerate(_SHARED_DATABASE_ALIAS_GROUPS)
      for service in group
  }
  seen_service_by_change = {}
  collapsed = []
  for entry in diff:
    if not isinstance(entry, dict):
      collapsed.append(entry)
      continue
    path = entry.get("path")
    if not isinstance(path, list) or not path or not isinstance(path[0], str):
      collapsed.append(entry)
      continue
    group_index = service_to_group.get(path[0])
    if group_index is None:
      collapsed.append(entry)
      continue
    normalized = _strict_json_text({
        **entry,
        "path": path[1:],
    })
    if normalized is None:
      collapsed.append(entry)
      continue
    signature = (group_index, normalized)
    previous_service = seen_service_by_change.get(signature)
    if previous_service is not None and previous_service != path[0]:
      continue
    seen_service_by_change[signature] = path[0]
    collapsed.append(entry)
  return collapsed


def prepare_database_diff_for_verifier(diff: Any) -> Any:
  """Prepare a compact prompt-only DB diff while preserving raw evidence."""
  parsed = diff
  if isinstance(diff, str):
    try:
      parsed = json.loads(diff)
    except json.JSONDecodeError:
      return diff
    if not isinstance(parsed, (dict, list)):
      return diff
  return _collapse_shared_database_alias_entries(
      _project_list_changes_for_verifier(parsed)
  )


def format_database_diff_for_verifier(diff: Any) -> Any:
  """Serialize a DB diff for verifier prompts when it is structured JSON."""
  prepared = prepare_database_diff_for_verifier(diff)
  if isinstance(prepared, (dict, list)):
    return json.dumps(prepared, indent=2)
  return prepared


def _structured_rubrics_cover_applicable_instructions(
    instructions: Any,
) -> bool:
  """Whether every applicable structured instruction has a usable rubric.

  Structured task rubrics are evaluated against the typed execution trace and
  DB diff by the instruction-following verifier.  When that complete surface
  is present, also giving broad instruction prose to the changed-path-only DB
  rater creates a second, less-informed authority.  A record without that
  complete surface retains the prose fallback instead of silently dropping a
  rule.
  """
  if not isinstance(instructions, list):
    return False

  applicable_instructions = []
  for instruction in instructions:
    if not isinstance(instruction, dict) or not instruction.get(
        "applicable", True
    ):
      continue
    if not str(instruction.get("instruction", "")).strip():
      continue
    applicable_instructions.append(instruction)

  if not applicable_instructions:
    return False

  for instruction in applicable_instructions:
    rubrics = instruction.get("rubrics")
    if not isinstance(rubrics, list) or not any(
        isinstance(rubric, dict)
        and rubric.get("applicable", True)
        and str(rubric.get("rubric", "")).strip()
        for rubric in rubrics
    ):
      return False
  return True


class Evaluator:
  """
  Evaluator for database state and final-response analysis.

  This class provides a single, streamlined interface for running complete evaluations.
  It handles LLM creation, diff calculation, and the active LLM verifier calls.
  """

  def __init__(
      self,
      database_prompt_template: Optional[PromptTemplate] = None,
      model_name: str = Model.GEMINI_3_1_PRO_HIGH.value,
      multiturn_info: str = "",
  ):
    """
    Initialize the evaluator.

    Args:
        database_prompt_template: Template for database level evaluation prompts
        model_name: Model name to use for evaluation
        multiturn_info: Multi-turn conversation context for DB verification
    """
    self.llm = ModelFactory.get_llm(model_name)
    self.model_name = model_name
    self.database_prompt = database_prompt_template
    self.multiturn_info = multiturn_info
    self.diff_calculator = DiffCalculator()
    # Set when a rater call dies on an API/infra error after retries, or
    # when a rater response carries no recognizable verdict. Either way the
    # caller must NOT persist a scored file — leave it inputs_only so a
    # later scoring run re-rates it.
    self._api_error_occurred = False
    self._unscorable_reason: Optional[str] = None
    self._unresolved_failure: Optional[Dict[str, Any]] = None
    self._verifier_deadline: Optional[float] = None
    self._cancel_event = None
    self._typed_context_limit = False
    self._fallback_metadata: Dict[str, Any] = {}

  def _invoke_llm(self, prompt: str) -> str:
    """
    Invoke the LLM with a prompt and return the response.

    Args:
        prompt: The prompt to send to the LLM

    Returns:
        The LLM's response as a string
    """
    from multiverse.providers.messages import HumanMessage

    messages = [HumanMessage(content=prompt)]
    self._typed_context_limit = False
    deadline = self._verifier_deadline or deadline_after(
        VERIFIER_DEADLINE_SECONDS
    )

    try:
      with timing.time_phase("evaluator_llm"):
        response = invoke_with_retry(self.llm, messages, deadline=deadline)

      return get_text_from_response(response)
    except RetryError as e:
      last_exc = e.last_attempt.exception()
      if deadline is not None and monotonic_now() >= deadline:
        self._record_deadline_failure()
        return "LLM_API_ERROR"
      return self._classify_llm_error(last_exc)
    except Exception as e:
      return self._classify_llm_error(e)

  def _classify_llm_error(self, exc: Exception) -> str:
    """Classify an LLM invocation error and set _api_error_occurred as needed."""
    error_str = str(exc).lower()
    provider = get_provider_for_model_ref(self.model_name)
    if (
        isinstance(exc, ScoreableModelError)
        and exc.error_kind == "context_window"
    ):
      self._typed_context_limit = True
      self._unresolved_failure = {
          "error_kind": "verifier_context_limit",
          "provider": provider,
          "phase": "model_call",
          "reason": "verifier input exceeded the model context limit",
          "exception_type": type(exc).__name__[:80] or "Exception",
      }
      self._api_error_occurred = True
      print("Verifier input exceeded the model context limit")
      return "TOKEN_LIMIT_ERROR"
    if isinstance(exc, ScoreableModelError) and exc.error_kind in {
        "policy_block",
        "content_filter",
    }:
      # A blocked verifier response is a judge-side condition, not an
      # action-model verdict. Keep it distinct from verifier_internal_error
      # so accounting can identify it and the vote loop can retry once.
      # The block is not deterministic per call.
      self._unresolved_failure = self._unresolved_failure or {
          "error_kind": "verifier_policy_block",
          "provider": provider,
          "phase": "model_call",
          "reason": "verifier model's own response was safety-blocked",
          "exception_type": type(exc).__name__[:80] or "Exception",
      }
      self._api_error_occurred = True
      print(f"Verifier response was safety-blocked ({exc.error_kind})")
      return "LLM_API_ERROR"
    if isinstance(exc, UnscoredExecutionError):
      self._unresolved_failure = {
          **exc.unresolved_failure_record(),
          "reason": "verifier model call ended without a scoreable outcome",
          "exception_type": type(exc).__name__,
      }
      self._api_error_occurred = True
      print(f"Unresolved verifier model call: {exc.phase}/{exc.error_kind}")
      return "LLM_API_ERROR"
    disposition = provider_infra_disposition_from_exception(
        exc, provider=provider, allow_generic_transport=True
    )
    if disposition is not None:
      self._unresolved_failure = {
          "error_kind": disposition["error_kind"],
          "provider": disposition.get("provider", provider),
          "reason": (
              f"verifier provider failure ({disposition['error_kind']}"
              + (
                  f", HTTP {disposition['http_status']}"
                  if disposition.get("http_status") is not None
                  else ""
              )
              + ")"
          ),
          "exception_type": type(exc).__name__,
      }
      if disposition.get("http_status") is not None:
        self._unresolved_failure["http_status"] = disposition["http_status"]
      print(f"LLM provider failure during verifier call: {exc}")
      self._api_error_occurred = True
      return "LLM_API_ERROR"
    # Check for token limit errors specifically
    if "exceeds the maximum number of tokens" in error_str:
      self._unresolved_failure = self._unresolved_failure or {
          "error_kind": "verifier_context_limit",
          "provider": provider,
          "reason": "verifier input exceeded the model context limit",
          "exception_type": type(exc).__name__,
      }
      print(f"LLM Token Limit Error: {exc}")
      self._api_error_occurred = True
      return "TOKEN_LIMIT_ERROR"
    # Check for billing (402) or rate limit (429) errors via status code
    if is_billing_error(exc) or is_rate_limit_error(exc):
      self._unresolved_failure = self._unresolved_failure or {
          "error_kind": "billing" if is_billing_error(exc) else "rate_limit",
          "provider": provider,
          "reason": "verifier provider billing or rate-limit failure",
          "exception_type": type(exc).__name__,
      }
      print(f"LLM API Error: {exc}")
      self._api_error_occurred = True
      return "LLM_API_ERROR"
    # Check for other API errors by keyword
    if any(
        keyword in error_str
        for keyword in [
            "api key",
            "authentication",
        ]
    ):
      self._unresolved_failure = self._unresolved_failure or {
          "error_kind": "authentication",
          "provider": provider,
          "reason": "verifier provider authentication/configuration failure",
          "exception_type": type(exc).__name__,
      }
      print(f"LLM API Error: {exc}")
      self._api_error_occurred = True
      return "LLM_API_ERROR"
    # Transient errors that survived the full retry policy (timeouts, 5xx,
    # connection drops) are infra, not a verdict: flag them so the sample is
    # left unscored (inputs_only) and a later run re-rates it without
    # re-running the agent.
    if is_retryable_transient(exc):
      self._unresolved_failure = self._unresolved_failure or {
          "error_kind": "transient_provider_failure",
          "provider": provider,
          "reason": "verifier provider retries were exhausted",
          "exception_type": type(exc).__name__,
      }
      print(f"LLM transient/infra error (retries exhausted): {exc}")
      self._api_error_occurred = True
      return "LLM_API_ERROR"
    # Exceptions are adapter/SDK/internal control flow, never verifier model
    # output. Returning their prose here lets a message such as
    # ``CORRECT_CHANGES`` or a verdict-shaped JSON fragment pass directly into
    # the score parser. Unknown exceptions therefore remain unscored just like
    # every classified verifier failure; the diagnostic excludes the exception
    # message so it cannot become scoring input or leak provider details.
    self._unresolved_failure = self._unresolved_failure or {
        "error_kind": "verifier_internal_error",
        **({"provider": provider} if provider != "unknown" else {}),
        "reason": "verifier model invocation raised an unclassified error",
        "exception_type": type(exc).__name__,
    }
    self._api_error_occurred = True
    print(f"Unclassified verifier invocation error: {type(exc).__name__}")
    return "LLM_API_ERROR"

  def _record_deadline_failure(self) -> None:
    """Record total verifier-budget exhaustion as unresolved infrastructure."""
    self._api_error_occurred = True
    self._unresolved_failure = {
        "error_kind": "verifier_deadline",
        "provider": get_provider_for_model_ref(
            getattr(self, "model_name", Model.GEMINI_3_1_PRO_HIGH.value)
        ),
        "phase": "model_call",
        "reason": "verifier model operation exceeded its total deadline",
        "exception_type": "TimeoutError",
    }

  def _invoke_dimension(
      self,
      dimension: str,
      prompt: str,
      fallback_prompt,
      evidence: Dict[str, str],
  ) -> str:
    """Route explicit large-input policies or typed context overflows."""
    from .context_fallback import get_fallback_config
    from .context_fallback import run_context_fallback
    from .context_fallback import should_preflight

    config = get_fallback_config()
    previous_deadline = getattr(self, "_verifier_deadline", None)
    deadline = previous_deadline or deadline_after(VERIFIER_DEADLINE_SECONDS)
    self._verifier_deadline = deadline
    try:
      if config.force:
        trigger = "forced_validation"
      elif should_preflight(prompt, config):
        trigger = "input_size_preflight"
      else:
        trigger = "context_limit"
      if trigger == "context_limit":
        result = self._invoke_llm(prompt)
        if not getattr(self, "_typed_context_limit", False):
          return result
      elif trigger == "input_size_preflight":
        print(
            f"Fallback {dimension}: input_size_preflight; "
            f"{len(prompt.encode('utf-8'))} prompt bytes >= "
            f"{config.preflight_input_bytes} byte routing threshold.",
            flush=True,
        )
      fallback = run_context_fallback(
          model_name=self.model_name,
          dimension=dimension,
          prompt=fallback_prompt(),
          evidence=evidence,
          deadline=deadline,
          cancel_event=getattr(self, "_cancel_event", None),
          config=config,
      )
      if fallback.failure is not None or not fallback.result:
        self._api_error_occurred = True
        self._unresolved_failure = fallback.failure or {
            "error_kind": "verifier_fallback_incomplete",
            "reason": "context fallback returned no completed judgment",
        }
        return "LLM_API_ERROR"
      # Clear this dimension's failure state only after a complete review.
      # Other native errors never trigger fallback; preflight routes before
      # the native request and does not claim that an overflow occurred.
      self._api_error_occurred = False
      self._unresolved_failure = None
      self._unscorable_reason = None
      self._typed_context_limit = False
      if not hasattr(self, "_fallback_metadata"):
        self._fallback_metadata = {}
      self._fallback_metadata[dimension] = {
          **fallback.metadata,
          "trigger": trigger,
      }
      if trigger == "input_size_preflight":
        self._fallback_metadata[dimension]["preflight"] = {
            "prompt_bytes": len(prompt.encode("utf-8")),
            "threshold_bytes": config.preflight_input_bytes,
            "prompt_sha256": hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
        }
      return fallback.result
    finally:
      self._verifier_deadline = previous_deadline

  def _calculate_diff(
      self, initial_state: Dict[str, Any], final_state: Dict[str, Any]
  ) -> str:
    """
    Calculate the difference between initial and final database states.

    Args:
        initial_state: Initial database state
        final_state: Final database state

    Returns:
        JSON string representing the differences
    """
    return self.diff_calculator.calculate_database_diff(
        initial_state, final_state
    )

  def _run_database_evaluation_with_timeout(
      self,
      query_text: str,
      model_diff: Dict[str, Any],
      golden_diff: Dict[str, Any],
      db_rubrics: str = "",
      developer_instruction: str = "",
  ) -> str:
    """Run the database verifier under one end-to-end absolute deadline."""
    previous_deadline = self._verifier_deadline
    self._verifier_deadline = deadline_after(VERIFIER_DEADLINE_SECONDS)
    try:
      return self.evaluate_database_level(
          query_text,
          model_diff,
          golden_diff,
          db_rubrics,
          developer_instruction,
      )
    finally:
      self._verifier_deadline = previous_deadline

  def evaluate_database_level(
      self,
      query_text: str,
      model_diff: Dict[str, Any],
      golden_diff: Dict[str, Any],
      rubrics: str = "",
      developer_instruction: str = "",
  ) -> str:
    """
    Evaluate the database changes made by an LLM agent.

    Args:
        query_text: The original query given to the agent
        model_diff: The database changes made by the model
        golden_diff: The expected database changes
        rubrics: Optional rubrics for evaluation guidance

    Returns:
        Evaluation result as a string

    Raises:
        ValueError: If database_prompt is not set
    """
    if not self.database_prompt:
      raise ValueError(
          "database_prompt_template must be provided to evaluate database level"
      )

    # Convert diffs to JSON strings for the prompt.  Multiple Google
    # Workspace connectors can expose the same Drive DB object; avoid sending
    # exact alias copies of one physical mutation to the verifier.
    model_diff_str = format_database_diff_for_verifier(model_diff)
    golden_diff_str = format_database_diff_for_verifier(golden_diff)

    prompt_fields = dict(
        query_text=query_text,
        rubrics=rubrics,
        developer_instruction=developer_instruction,
        context_text=self.multiturn_info,  # Multi-turn goal + hidden info
        per_rubric_score_format="",  # Ignore
    )
    prompt = self.database_prompt.format(
        **prompt_fields,
        model_diff=model_diff_str,
        golden_diff=golden_diff_str,
    )

    def fallback_prompt():
      return self.database_prompt.format(
          **prompt_fields,
          model_diff="[Read complete evidence source: model_diff]",
          golden_diff="[Read complete evidence source: golden_diff]",
      )

    result = self._invoke_dimension(
        "dblevel",
        prompt,
        fallback_prompt,
        {"model_diff": model_diff_str, "golden_diff": golden_diff_str},
    )
    if result == "TOKEN_LIMIT_ERROR":
      return (
          "Error: Database exceeds the maximum number of tokens allowed for"
          " evaluation"
      )
    elif result == "LLM_API_ERROR":
      return ""

    # ``invoke_with_retry`` already owns transport retries. An empty successful
    # response is a verifier-contract failure, not permission to make up to 50
    # additional untracked model calls.
    return result

  def evaluate_final_response_verifier(
      self,
      query_text: str,
      candidate_response: str,
      correct_response: str,
      developer_instruction: str = "",
      rubrics: str = "",
  ) -> str:
    """Compare the agent's final response against the golden answer.

    Mirrors the model-based golden-answer verifier: it asks the evaluator
    model whether the candidate and correct responses convey the same answer.

    Returns:
        The raw LLM response (JSON with a "responses_are_same" key).
    """
    prompt_fields = dict(
        developer_instruction=developer_instruction or "",
        query_text=query_text or "",
        rubrics=rubrics or "",
        context_text=self.multiturn_info,
    )
    prompt = FINAL_RESPONSE_VERIFIER_PROMPT.format(
        **prompt_fields,
        correct_response=correct_response or "",
        candidate_response=candidate_response or "",
    )

    def fallback_prompt():
      return FINAL_RESPONSE_VERIFIER_PROMPT.format(
          **prompt_fields,
          correct_response="[Read complete evidence source: correct_response]",
          candidate_response=(
              "[Read complete evidence source: candidate_response]"
          ),
      )

    return self._invoke_dimension(
        "final_response",
        prompt,
        fallback_prompt,
        {
            "candidate_response": candidate_response or "",
            "correct_response": correct_response or "",
        },
    )

  def evaluate_model_data(
      self,
      model_data: Dict[str, Any],
      row_index: Optional[int] = None,
      *,
      model_diff: Optional[str] = None,
  ) -> Dict[str, Any]:
    """
    Run the complete evaluation workflow on model data.

    This is the main method for evaluating model data. It automatically:
    - Extracts the query and verifier inputs from the data
    - Calculates database diffs if state data is available
    - Runs database-level evaluation
    - Returns the updated data with evaluation results

    Args:
        model_data: Dictionary containing all model evaluation data with keys:
            - query_text: The original query
            - logs: The execution logs
            - initial_state: Initial database state (optional)
            - final_state: Final database state (optional)
            - gold_final_db_state: Golden final state (optional)
        row_index: Row index for logging purposes (optional)
        model_diff: Diff already computed from these states in this voting
            invocation; persisted diffs must not be supplied here.

    Returns:
        Updated model_data with evaluation results added:
            - dblevel_result: Result of database level evaluation
    """
    try:
      # Get required data from model_data
      query_text = model_data.get("query", "")
      rubrics = model_data.pop("rubrics", None)
      developer_instruction = model_data.get("developer_instruction_text", "")
      if _structured_rubrics_cover_applicable_instructions(
          model_data.get("developer_instructions")
      ):
        # The trace-aware instruction verifier owns structured instruction
        # compliance.  The DB verifier still receives concrete DB rubrics,
        # but not broad prose it cannot ground from changed paths alone.
        developer_instruction = ""

      # Extract DB rubrics for the database evaluator. TRACE-labelled rubrics
      # remain inputs to the separate instruction-following rubric evaluator.
      # Rubrics should come pre-transformed from task preparation as:
      # {"TRACE": [...], "DB": [...], "FINAL_RESPONSE": [...]}
      db_rubrics = ""

      if rubrics:
        if isinstance(rubrics, dict):
          # Pre-transformed format from task preparation
          db_rubrics_list = rubrics.get("DB", [])
          db_rubrics = "\n".join(db_rubrics_list) if db_rubrics_list else ""
        elif isinstance(rubrics, str):
          # A plain string is passed to the DB verifier unchanged.
          db_rubrics = rubrics

      # Validate required data
      if not query_text.strip():
        if row_index is not None:
          print(f"Warning: Missing required data for row {row_index}")
        return model_data

      # Check if we have database state data for concurrent evaluation
      has_database_data = (
          "initial_db_state" in model_data
          and "final_db_state" in model_data
          and "gold_db_diff" in model_data
      )

      if has_database_data:
        if model_diff is None:
          model_diff = self._calculate_diff(
              model_data["initial_db_state"], model_data["final_db_state"]
          )

        model_data["db_diff"] = model_diff

        golden_diff = model_data["gold_db_diff"]

        # Run the database evaluation; catch errors per-rater.
        try:
          dblevel_result = self._run_database_evaluation_with_timeout(
              query_text,
              json.loads(model_diff),
              golden_diff,
              db_rubrics,
              developer_instruction,
          )
          model_data["verifier_dblevel_output_text"] = dblevel_result
          dblevel_verdict = dblevel_verdict_from_output_text(dblevel_result)
          if dblevel_verdict is not None:
            model_data["verifier_dblevel_verdict"] = dblevel_verdict
          elif isinstance(dblevel_result, str) and dblevel_result.strip():
            # Non-empty rater text but no recognizable verdict: mark the
            # sample unscorable instead of recording a False outcome.
            # (Empty results are handled by the is_dblevel_empty gate.)
            self._unscorable_reason = (
                "dblevel verdict unparseable:"
                f" ...{dblevel_result.strip()[-160:]!r}"
            )
        except Exception as e:
          import traceback as _tb

          err = f"{type(e).__name__}: {e}"
          print(f"Verifier error (dblevel): {err}")
          _tb.print_exc()
          model_data["verifier_dblevel_error"] = err
      else:
        print(
            "Database evaluation skipped: required state data is unavailable."
        )

      return model_data

    except Exception as e:
      # Log error but don't fail completely, print full traceback
      import traceback

      error_msg = f"Error in evaluation"
      if row_index is not None:
        error_msg += f" for row {row_index}"
      error_msg += f": {e}"
      print(error_msg)
      traceback.print_exc()

      if model_data.get("verifier_dblevel_output_text") is not None:
        model_data["verifier_dblevel_output_text"] = error_msg

      return model_data


def setup_llm_evaluator(
    evaluation_data: Dict[str, Any],
    evaluator_model: Optional[str] = None,
):
  """Initialize the LLM evaluator with verification prompts."""
  # Standalone scoring still needs to load the repository environment. The
  # benchmark runner instead resolves this call from its installed immutable
  # credential snapshot.
  env_path = PROJECT_ROOT / ".env"
  EnvConfig.load(env_path)

  # ModelFactory validates the credential required by the selected verifier,
  # including native Gemini's public API-key requirement. Do not impose a
  # provider-independent Gemini precondition here.
  # Use the verification prompt templates directly
  db_prompt = DATABASE_STATE_VERIFIER_PROMPT
  database_template = SimplePromptTemplate(db_prompt)

  # Extract multiturn context for DB verification
  multiturn_info = evaluation_data.get("multiturn_info", "")

  model_kwargs = {}
  if evaluator_model:
    model_kwargs["model_name"] = evaluator_model

  evaluator = Evaluator(
      database_prompt_template=database_template,
      multiturn_info=multiturn_info,
      **model_kwargs,
  )

  return evaluator
