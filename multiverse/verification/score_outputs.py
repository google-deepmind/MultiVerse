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

"""Durable score-output fields and copied-result score cleanup."""

import json
from typing import Any
from typing import Dict

from multiverse.results.persistence import atomic_write_json

VERIFIER_MARKER = "scored_at"
VERIFIER_DIMENSION_STATUS = "verifier_dimension_status"
DIMENSION_SCORED = "scored"
DIMENSION_NOT_APPLICABLE = "not_applicable"
DIMENSION_ERROR = "error"

VERIFIER_DIMS = ("dblevel", "final_response", "instruction")

VERIFIER_OUTPUT_KEYS = tuple(
    f"verifier_{dim}_{suffix}"
    for dim in VERIFIER_DIMS
    for suffix in (
        "output_text",
        "verdict",
        "error",
        "majority_vote_verdict_representer",
    )
) + (
    "verifier_votes",
    "verifier_context_fallback",
    "verifier_model",
    "verifier_token_usage",
    "verifier_first_vote_token_usage",
    "verifier_vote_source_sha256",
    VERIFIER_MARKER,
    VERIFIER_DIMENSION_STATUS,
)


def has_verifier_outputs(eval_data: Dict[str, Any]) -> bool:
  """Whether a result contains completed score outputs."""
  if eval_data.get(VERIFIER_MARKER):
    return True
  return bool(eval_data.get("verifier_dblevel_output_text")) or bool(
      eval_data.get("verifier_instruction_output_text")
  )


def has_any_verifier_output_fields(eval_data: Dict[str, Any]) -> bool:
  """Whether any field owned by a scoring pass remains in the payload."""
  return any(key in eval_data for key in VERIFIER_OUTPUT_KEYS)


def strip_verifier_outputs(file_path: str) -> bool:
  """Atomically remove prior verifier outputs from one result copy."""
  try:
    with open(file_path, "r") as file:
      eval_data = json.load(file)
  except (OSError, json.JSONDecodeError) as error:
    print(f"Warning: could not read {file_path} for score cleanup: {error}")
    return False
  if not has_any_verifier_output_fields(eval_data):
    return False
  for key in VERIFIER_OUTPUT_KEYS:
    eval_data.pop(key, None)
  try:
    atomic_write_json(file_path, eval_data)
  except OSError as error:
    print(
        f"Warning: could not rewrite {file_path} during score cleanup: {error}"
    )
    return False
  return True
