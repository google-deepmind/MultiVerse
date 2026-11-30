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

"""Pure normalization of benchmark task data before environment setup."""

from dataclasses import dataclass
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from multiverse.schema.task_schema import normalize_task


def transform_rubrics_from_sample(
    dataset: Dict[str, Any], developer_instructions: Optional[List[Dict]] = None
) -> Dict[str, List[str]]:
  """
  Extract and transform rubrics from a sample dataset into categorized format.

  Rubrics exist in two locations within the sample:
  1. verification.rubrics - direct rubrics
  2. developer_instructions[*].rubrics[*] (passed separately, from environment_config)

  Args:
      dataset: The sample dataset dictionary
      developer_instructions: Optional list of developer instruction chunks containing rubrics

  Returns:
      Dict with keys "TRACE", "DB", "FINAL_RESPONSE" containing formatted rubric strings
  """
  dataset = normalize_task(dataset)
  rubric_map: Dict[str, List[str]] = {
      "DB": [],
      "TRACE": [],
      "FINAL_RESPONSE": [],
  }
  seen_rubrics = set()

  def add_rubric(
      rubric_obj: Dict[str, Any], *, parent_applicable: bool = True
  ) -> None:
    """Add the canonical occurrence of a rubric to its verifier list(s)."""
    rubric_text = rubric_obj.get("rubric", "")
    # Handle both snake_case and camelCase keys
    verifier = rubric_obj.get("rubric_verifier") or rubric_obj.get(
        "rubricVerifier", "UNSPECIFIED"
    )

    if not rubric_text:
      return

    # A rubric can occur more than once. Select one canonical occurrence by
    # semantic identity, not by source/object identity. Record it even when
    # it is inapplicable so a later occurrence cannot resurrect a rubric
    # excluded by its canonical parent instruction.
    rubric_key = (verifier, rubric_text)
    if rubric_key in seen_rubrics:
      return
    seen_rubrics.add(rubric_key)

    if not parent_applicable or not rubric_obj.get("applicable", True):
      return

    formatted_rubric = f"{rubric_text} : {verifier}"

    target_list = rubric_map.get(verifier)
    if target_list is not None:
      target_list.append(formatted_rubric)
    else:
      # UNSPECIFIED or unknown verifiers go to all lists
      for key in rubric_map:
        rubric_map[key].append(formatted_rubric)

  # Source 1: verification.rubrics
  vfs = dataset.get("verification", {})
  for r in vfs.get("rubrics", []):
    add_rubric(r)

  # Source 2: the developer-instruction chunks associated with the
  # instructions actually supplied to the agent.
  if developer_instructions:
    for chunk in developer_instructions:
      for r in chunk.get("rubrics", []):
        add_rubric(r, parent_applicable=chunk.get("applicable", True))

  return rubric_map


@dataclass
class PreparedTask:
  """Normalized, non-executing inputs for one benchmark task."""

  user_simulation_metadata: Dict[str, Any]
  query_text: str
  global_context_variables: Any
  initial_conversation_history: List[Any]
  replay_only: bool
  multiturn_information: Optional[str]
  modules: List[str]
  is_cursor_sample: bool
  is_multiturn_sample: bool
  developer_instructions: Any
  developer_instruction_text: Any
  rubrics: Dict[str, List[str]]
  setup_cells: List[Any]
  final_assertion_cells: List[str]


def _multiturn_information(
    user_simulation_metadata: Dict[str, Any],
) -> Optional[str]:
  """Returns the user goals of a multi-turn task as text, or None."""
  if user_simulation_metadata.get("user_goals"):
    multiturn_info = []
    for goal in user_simulation_metadata["user_goals"]:
      goal_text = goal.get("goal", "")
      if goal_text:
        multiturn_info.append(goal_text)
      hidden_info = goal.get("hidden_information", {})
      for key, value in hidden_info.items():
        if key and value:
          multiturn_info.append(f"{key}: {value}")
    return "\n".join(multiturn_info)

  return None


def prepare_task(dataset: Dict[str, Any]) -> PreparedTask:
  """Normalize task data without executing setup code or constructing models."""
  dataset = normalize_task(dataset)
  user_simulation_metadata = dataset.get("user_simulation_metadata")
  query_text = user_simulation_metadata.get("query")
  global_context_variables = user_simulation_metadata.get(
      "global_context_variables", None
  )
  initial_conversation_history = dataset.get("initial_conversation_history", [])
  replay_only = dataset.get("replay_only", False)
  multiturn_information = _multiturn_information(user_simulation_metadata)

  environment_config = dataset.get("environment_config")
  environment_initialization = environment_config.get("initialization")

  modules = [
      item["connector"].lower()
      for item in environment_config["available_services"]
  ]

  is_cursor_sample = "cursor" in modules
  is_multiturn_sample = bool(multiturn_information)

  developer_instructions = environment_config.get(
      "developer_instruction", {}
  ).get("developer_instruction_chunks", None)
  developer_instruction_text = environment_config.get(
      "developer_instruction", {}
  ).get("instruction_text", None)
  rubrics = transform_rubrics_from_sample(dataset, developer_instructions)

  setup_cells = [
      environment_initialization.get(
          "install_dependencies_and_clone_repos_code"
      ),
      environment_initialization.get("setup_code"),
  ]

  final_assertion_cells = []
  verification = dataset.get("verification")
  if verification:
    final_assertion_code = verification.get("assertion_code", "")
    if final_assertion_code and final_assertion_code.strip():
      final_assertion_cells.append(final_assertion_code)

  return PreparedTask(
      user_simulation_metadata=user_simulation_metadata,
      query_text=query_text,
      global_context_variables=global_context_variables,
      initial_conversation_history=initial_conversation_history,
      replay_only=replay_only,
      multiturn_information=multiturn_information,
      modules=modules,
      is_cursor_sample=is_cursor_sample,
      is_multiturn_sample=is_multiturn_sample,
      developer_instructions=developer_instructions,
      developer_instruction_text=developer_instruction_text,
      rubrics=rubrics,
      setup_cells=setup_cells,
      final_assertion_cells=final_assertion_cells,
  )
