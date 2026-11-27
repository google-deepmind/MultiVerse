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

"""Prepare and persist inference records before any verifier calls."""

import json
import os
import stat
from typing import Any
from typing import Dict
from typing import Optional

from multiverse_cli.release import get_api_version

from multiverse.execution.evaluation_state import convert_tuple_keys
from multiverse.execution.task_preparation import prepare_task
from multiverse.models.model_config import get_provider_by_model_name
from multiverse.results.inference_identity import sample_input_digests_from_object
from multiverse.results.paths import result_path
from multiverse.results.persistence import atomic_write_json
from multiverse.schema.task_schema import normalize_task

from .diff_calculator import DiffCalculator
from .log_formatter import LogFormatter

# Rubrics and developer_instruction_text are verifier inputs and must survive
# the inference write. global_context_variables is not consumed by a rater;
# its relevant context already flows through the retained multiturn metadata.
_FILTERED_KEYS = ("global_context_variables",)


class ScoringContextError(RuntimeError):
  """A current scoring worker could not bind to its exact source task."""

  def __init__(self, error_kind: str, reason: str):
    super().__init__(reason)
    self.error_kind = error_kind
    self.reason = reason


def filter_result_payload(eval_data: Dict[str, Any]) -> Dict[str, Any]:
  return {k: v for k, v in eval_data.items() if k not in _FILTERED_KEYS}


def prepare_inference_inputs(
    eval_data: Dict[str, Any],
    resolved_model_name: str,
    agent_type: str = "llm_agent",
) -> None:
  """Add deterministic input-side fields without making any LLM calls.

  This is idempotent and is used both before the inference write and when a
  stored record has its derived fields rebuilt before scoring.
  """
  converted = convert_tuple_keys(eval_data)
  eval_data.clear()
  eval_data.update(converted)

  is_harness = agent_type == "harness_agent"
  log_provider = get_provider_by_model_name(resolved_model_name) or None

  logs_list = eval_data.get("model_logs")
  if logs_list is not None:
    formatted_logs = LogFormatter().format_logs(
        logs_list,
        resolved_model_name,
        provider=log_provider,
        is_harness=is_harness,
    )
    eval_data["parsed_logs"] = formatted_logs.get("logs", "").strip()
    if logs_list:
      execution_item = logs_list[-1]
      if (
          isinstance(execution_item, dict)
          and "execution_successful" in execution_item
      ):
        eval_data["final_assertion_outcome"] = execution_item.get(
            "execution_successful"
        )
      else:
        # Do not invent False when the terminal execution record is missing.
        existing_outcome = eval_data.get("final_assertion_outcome")
        eval_data["final_assertion_outcome"] = (
            existing_outcome if isinstance(existing_outcome, bool) else None
        )
      eval_data["setup_errors"] = execution_item.get("db_setup_errors") or None
      eval_data["final_assertion_errors"] = execution_item.get(
          "final_assertion_errors"
      )

  if (
      eval_data.get("initial_db_state") is not None
      and eval_data.get("gold_diff") is not None
  ):
    # The UI uses this for initial/golden/actual three-way diffs.
    eval_data["gold_final"] = DiffCalculator.apply_diff(
        eval_data["initial_db_state"], eval_data["gold_diff"]
    )


def save_inference_result(
    eval_name: str,
    resolved_model_name: str,
    evaluation_data: Dict[str, Any],
    user_simulator_model: Optional[str] = None,
    results_dir: Optional[str] = None,
    agent_type: str = "llm_agent",
) -> Optional[str]:
  """Write one prepared inputs-only inference record atomically."""
  prepare_inference_inputs(
      evaluation_data, resolved_model_name, agent_type=agent_type
  )

  out_dir, output_path = result_path(
      eval_name,
      resolved_model_name,
      evaluation_data.get("sample_id", ""),
      results_dir,
  )

  payload = filter_result_payload(evaluation_data)
  # Stamp provenance while the inference runtime knows it. Scoring-only runs
  # leave a missing/null value untouched; we must not invent provenance
  # after the fact.
  payload["api_version"] = get_api_version()
  payload["agent"] = agent_type
  payload["model_name"] = resolved_model_name
  if user_simulator_model is not None:
    payload["user_simulator_model"] = user_simulator_model

  try:
    os.makedirs(out_dir, exist_ok=True)
    atomic_write_json(output_path, payload)
    print(f"Wrote evaluation inputs to {output_path}")
    return output_path
  except OSError as error:
    print(f"Error writing inputs to {output_path}: {error}")
    return None


def rehydrate_scoring_context(
    eval_data: Dict[str, Any],
    source_sample_path: Optional[str],
    *,
    authoritative: bool = False,
    expected_sample_scoring_sha256: Optional[str] = None,
) -> None:
  """Restore verifier inputs from the source task.

  Standalone scoring is best-effort and fills missing rubrics and developer
  instructions. A benchmark worker sets ``authoritative=True``: every
  task-owned verifier input is overwritten from the exact source sample, and
  an unavailable or invalid source fails closed.
  """
  if authoritative:
    eval_data.update(
        _authoritative_scoring_context(
            source_sample_path,
            expected_sample_scoring_sha256=expected_sample_scoring_sha256,
        )
    )
    return

  needs_rubrics = eval_data.get("rubrics") is None
  needs_text = eval_data.get("developer_instruction_text") is None
  if not (needs_rubrics or needs_text):
    return
  missing_fields = ", ".join(
      name
      for name, missing in (
          ("rubrics", needs_rubrics),
          ("developer_instruction_text", needs_text),
      )
      if missing
  )
  if not source_sample_path:
    print(
        "WARNING: scoring context is incomplete"
        f" ({missing_fields}) and no source sample path was provided;"
        " proceeding without rehydrating those verifier inputs."
    )
    return
  if not os.path.exists(source_sample_path):
    print(
        "WARNING: scoring context is incomplete"
        f" ({missing_fields}) and source sample does not exist:"
        f" {source_sample_path}; proceeding without rehydrating those"
        " verifier inputs."
    )
    return
  try:
    with open(source_sample_path, "r") as file:
      task = json.load(file)
  except (OSError, json.JSONDecodeError) as error:
    print(
        "WARNING: scoring context is incomplete"
        f" ({missing_fields}) and source sample could not be read:"
        f" {source_sample_path}: {error}; proceeding without rehydrating those"
        " verifier inputs."
    )
    return
  env_config = task.get("environment_config") or {}
  dev_instr = env_config.get("developer_instruction") or {}
  if needs_text:
    eval_data["developer_instruction_text"] = dev_instr.get("instruction_text")
  if needs_rubrics:
    from multiverse.execution.task_preparation import transform_rubrics_from_sample

    eval_data["rubrics"] = transform_rubrics_from_sample(
        task, dev_instr.get("developer_instruction_chunks")
    )
  print(
      "Rehydrated scoring context from source sample"
      f" (rubrics={needs_rubrics}, developer_instruction_text={needs_text})"
  )


def _authoritative_scoring_context(
    source_sample_path: Optional[str],
    *,
    expected_sample_scoring_sha256: Optional[str],
) -> Dict[str, Any]:
  """Read and normalize every task-owned input consumed by current raters."""
  if not source_sample_path:
    raise ScoringContextError(
        "scoring_source_missing",
        "current scoring requires the exact source sample",
    )

  flags = os.O_RDONLY
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  try:
    descriptor = os.open(source_sample_path, flags)
  except FileNotFoundError as error:
    raise ScoringContextError(
        "scoring_source_missing",
        "the exact source sample was missing before scoring",
    ) from error
  except OSError as error:
    raise ScoringContextError(
        "scoring_source_unreadable",
        "the exact source sample could not be opened safely",
    ) from error

  try:
    source_stat = os.fstat(descriptor)
    if not stat.S_ISREG(source_stat.st_mode):
      raise ScoringContextError(
          "scoring_source_unreadable",
          "the exact source sample was not a regular file",
      )
    with os.fdopen(descriptor, "r", encoding="utf-8") as source_file:
      descriptor = -1
      task = json.load(source_file)
  except ScoringContextError:
    raise
  except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
    raise ScoringContextError(
        "scoring_source_unreadable",
        "the exact source sample was not readable JSON",
    ) from error
  finally:
    if descriptor >= 0:
      os.close(descriptor)

  if not isinstance(task, dict):
    raise ScoringContextError(
        "scoring_source_invalid",
        "the exact source sample was not a JSON object",
    )

  if not expected_sample_scoring_sha256:
    raise ScoringContextError(
        "scoring_source_identity_missing",
        "current scoring has no expected source-sample identity",
    )
  try:
    _inference_digest, actual_scoring_digest = sample_input_digests_from_object(
        task
    )
  except (TypeError, ValueError) as error:
    raise ScoringContextError(
        "scoring_source_invalid",
        "the exact source sample could not be hashed",
    ) from error
  if actual_scoring_digest != expected_sample_scoring_sha256:
    raise ScoringContextError(
        "scoring_source_identity_mismatch",
        "the exact source sample changed after scheduling",
    )

  try:
    # Check the exact source identity above before applying JSON aliases.
    task = normalize_task(task)
    prepared = prepare_task(task)
    verification = task.get("verification", {})
    if not isinstance(verification, dict):
      raise TypeError("verification must be an object")
    raw_gold_diff = verification.get("gold_db_diff", "")
    if raw_gold_diff:
      if not isinstance(raw_gold_diff, str):
        raise TypeError("gold_db_diff must be encoded JSON")
      gold_diff = json.loads(raw_gold_diff)
    else:
      gold_diff = {}
  except (
      AttributeError,
      KeyError,
      TypeError,
      ValueError,
      json.JSONDecodeError,
  ) as error:
    raise ScoringContextError(
        "scoring_source_invalid",
        "the exact source sample could not produce verifier inputs",
    ) from error

  return {
      "query": prepared.query_text,
      "developer_instructions": prepared.developer_instructions,
      "developer_instruction_text": prepared.developer_instruction_text,
      "rubrics": prepared.rubrics,
      "reference_response": verification.get("reference_response", None),
      "multiturn_info": prepared.multiturn_information or "",
      "gold_diff": gold_diff,
  }
