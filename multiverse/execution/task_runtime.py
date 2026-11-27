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

"""Prepares the runtime of one evaluation task."""

from dataclasses import dataclass
import json
from typing import Any
from typing import Optional

# Import utility functions
# CRITICAL: Pre-import pandas before any other framework imports.
# This prevents a segfault caused by freezegun + pandas timestamp conflict
# when pandas is lazily imported inside exec() after freezegun is active.
# See: pandas._libs.tslibs.nattype C extension conflict with frozen time.
import pandas  # noqa: F401

# Import configuration and constants
from multiverse.config import CONTENT_DIR
from multiverse.config import PROJECT_ROOT
# Import environment configuration
from multiverse.credentials.environment import EnvConfig
# Import exceptions
from multiverse.exceptions import DBInitializationError
from multiverse.exceptions import OtherError
from multiverse.execution.connector_registry import loaded_connector_modules
from multiverse.execution.conversation_preparation import ConversationPreparer
from multiverse.execution.environment_runtime import EnvironmentRuntime
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.prompts import USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT
from multiverse.execution.schema_processing import SchemaProcessor
from multiverse.execution.task_preparation import prepare_task
from multiverse.models.model_config import get_model_configuration
# Import Model Factory
from multiverse.models.model_factory import ModelFactory
from multiverse.schema.task_schema import normalize_task
from multiverse.tool_server.simulation_time import configure_simulation_local_datetime
from multiverse.utils.exception_log import log_exception

# Import environment configuration


# Load environment configuration
env_path = PROJECT_ROOT / ".env"
EnvConfig.load(env_path)

# Set global variables
ROOT_FOLDER = str(CONTENT_DIR)


@dataclass(frozen=True)
class PreparedTaskRuntime:
  """Runtime objects and policy inputs prepared for one evaluation task."""

  single_turn_configuration: dict[Any, Any]
  multi_turn_configuration: dict[Any, Any]
  developer_instruction_text: Any
  final_assertion_cells: list[Any]
  modules: list[str]
  is_cursor_sample: bool
  is_multiturn_sample: bool
  initial_conversation_history: Any
  replay_only: bool


class TaskRuntimePreparer:
  """Prepare connector state, schemas, agents, and task policy inputs."""

  def __init__(self, model_name, dataset):
    self.env_setup = EnvironmentRuntime(
        root_folder=ROOT_FOLDER,
        module_registry=loaded_connector_modules,
    )
    self.schema_processor = SchemaProcessor()
    self.conversation_preparer = ConversationPreparer()
    self.model_name = model_name
    self.dataset = dataset

  def prepare(
      self,
      model: str,
      user_simulator_model: Optional[str] = None,
      agent_type: str = "llm_agent",
  ) -> PreparedTaskRuntime:
    """Prepare the complete runtime state needed by the execution engine.

    Args:
        model: The primary model to evaluate.
        user_simulator_model: The model that plays the user in multi-turn tasks.
        agent_type: Type of agent to use.
    """
    print(
        f"TaskRuntimePreparer.prepare called with model: {model},"
        f" agent_type: {agent_type}, user_simulator_model:"
        f" {user_simulator_model}"
    )

    try:
      dataset = normalize_task(self.dataset)
      prepared = prepare_task(dataset)
      user_simulation_metadata = prepared.user_simulation_metadata
      query_text = prepared.query_text
      additional_data = None
      global_context_variables = prepared.global_context_variables
      configure_simulation_local_datetime(global_context_variables)
      initial_conversation_history = prepared.initial_conversation_history
      replay_only = prepared.replay_only
      multiturn_information = prepared.multiturn_information
      modules = prepared.modules
      is_cursor_sample = prepared.is_cursor_sample
      is_multiturn_sample = prepared.is_multiturn_sample
      developer_instruction_text = prepared.developer_instruction_text
      setup_cells = prepared.setup_cells
      final_assertion_cells = prepared.final_assertion_cells

      # Set evaluation data
      evaluation_data["query_domain"] = dataset.get("task_properties", {}).get(
          "task_domain", None
      )
      evaluation_data["sample_category"] = dataset.get(
          "task_properties", {}
      ).get("task_category", None)
      evaluation_data["edge_case_category"] = dataset.get(
          "task_properties", {}
      ).get("edge_case_category", None)
      evaluation_data["context_description"] = dataset.get(
          "user_simulation_metadata", {}
      ).get("global_context_variables", None)
      evaluation_data["global_context_variables"] = global_context_variables

      evaluation_data["query"] = query_text
      # Pass multiturn context for DB verification (formatted dialog turns)
      evaluation_data["multiturn_info"] = multiturn_information or ""

      evaluation_data["case_description"] = user_simulation_metadata.get(
          "expected_outcome", None
      )
      evaluation_data["developer_instructions"] = (
          prepared.developer_instructions
      )
      evaluation_data["developer_instruction_text"] = developer_instruction_text
      evaluation_data["global_context_variables"] = global_context_variables

      evaluation_data["rubrics"] = prepared.rubrics

      # The reference response gates and feeds the inspection verifier, which
      # runs later during scoring.
      evaluation_data["reference_response"] = dataset.get(
          "verification", {}
      ).get("reference_response", None)

      # Set base boolean and sample id on evaluation_data.
      # sample_id is injected by the benchmark runner and is unique per task;
      # task_id is the identifier stored in the dataset.
      task_id = dataset.get("task_id", "")
      evaluation_data["sample_id"] = dataset.get("sample_id", task_id)
      evaluation_data["base"] = "base" in task_id

      # Keep the saved-result gold_diff contract while reading canonical tasks.
      reference_db_diff = dataset.get("verification", {}).get(
          "gold_db_diff", ""
      )
      evaluation_data["gold_diff"] = (
          json.loads(reference_db_diff) if reference_db_diff else {}
      )

      # Set available_apis and number_of_api_services
      evaluation_data["available_apis"] = modules
      evaluation_data["number_of_api_services"] = len(modules)

      # Check if thinking was used based on model configuration
      model_info = get_model_configuration(self.model_name)
      evaluation_data["with_thinking"] = model_info.supports_thinking

      print("Modules: ", modules)

      modules.sort(key=lambda x: x.count("_"), reverse=True)

      if final_assertion_cells:
        evaluation_data["assertion_code"] = final_assertion_cells[0]

      # evaluation_data["final_assertion_with_inspection"] = len(
      #     final_assertion_cells) > 0
      try:
        self.env_setup.setup_file_system(setup_cells)
      except Exception as e:
        log_exception(e, "setup", {"step": "file_system_setup"})
        raise OtherError(str(e))

      # Step 5: Initialize database
      try:
        db_init = self.env_setup.prepare_db_init_script(
            setup_cells, is_cursor_sample
        )
        self.env_setup.initialize_database(db_init)
      except Exception as e:
        log_exception(e, "setup", {"step": "db_init"})
        raise DBInitializationError(str(e))

      # Step 6: Import modules
      try:
        self.env_setup.import_modules(modules)
      except Exception as e:
        log_exception(e, "setup", {"step": "module_import"})
        raise OtherError(str(e))

      # Module discovery and DB initialization may rely
      # on the content directory. Once those trusted setup stages are done,
      # move relative tool-produced files into the confined per-task root.
      # Direct LLM/replay file consumers are brokered from this same root.
      try:
        self.env_setup.activate_agent_file_root()
      except Exception as e:
        log_exception(e, "setup", {"step": "agent_file_root"})
        raise OtherError(str(e))

      # Step 8: Transform schemas
      try:
        transformed_schema = self.schema_processor.transform_schemas(
            modules, model
        )
      except Exception as e:
        log_exception(e, "setup", {"step": "schema_transform"})
        raise OtherError(str(e))

      ST_configuration = {}
      MT_configuration = {}

      if multiturn_information:
        MT_configuration["additional_data"] = additional_data
        MT_configuration["user_agent_system_instruction"] = (
            USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT
        )

        # Step 9: Create simulated user and action agents
        try:
          # Simulated User agent
          MT_configuration["simulated_user_agent"] = (
              ModelFactory.get_llm(user_simulator_model or model)
              if agent_type != "gold_replay"
              else None
          )

          # Only the LLM agent takes its client from this configuration.
          MT_configuration["action_agent"] = (
              (ModelFactory.get_llm(model).bind_tools(transformed_schema))
              if agent_type == "llm_agent"
              else None
          )

          # The goals and the context become a briefing block; the dialogue is
          # concatenated into one turn by flatten_user_sim_history in
          # multi_turn.py. The initial query is injected into the goal JSON (it
          # carries cross-turn conditions) and also appears as the first
          # SIMULATED USER turn.
          user_goals = [
              dict(g) for g in user_simulation_metadata.get("user_goals") or []
          ]
          if user_goals and query_text:
            # This label is part of the simulator prompt, not a task-schema
            # key.
            user_goals[0]["initial_query"] = query_text
          goals_json = json.dumps(user_goals, indent=4, ensure_ascii=False)
          briefing_parts = [f"USER GOALS AND HIDDEN INFORMATION:\n{goals_json}"]
          # Include ADDITIONAL CONTEXT only when it is populated.
          if additional_data and str(additional_data).strip():
            briefing_parts.append(f"ADDITIONAL CONTEXT:\n{additional_data}")
          briefing_parts.append(
              f"GLOBAL CONTEXT VARIABLE:\n{global_context_variables or ''}"
          )
          MT_configuration["formatted_user_agent_initial_prompt"] = "\n\n".join(
              briefing_parts
          )
          MT_configuration["query_text"] = query_text
        except Exception as e:
          log_exception(e, "setup", {"step": "mt_agent_setup"})
          raise OtherError(str(e))
      else:
        # Step 9: Prepare query and setup LLM
        try:
          ST_configuration["initial_prompt"] = (
              self.conversation_preparer.prepare_query(
                  query_text, additional_data
              )
          )

          # Only the LLM agent takes its client from this configuration.
          ST_configuration["agent"] = (
              ModelFactory.get_llm(model).bind_tools(transformed_schema)
              if agent_type == "llm_agent"
              else None
          )
        except Exception as e:
          log_exception(e, "setup", {"step": "st_agent_setup"})
          raise OtherError(str(e))

      return PreparedTaskRuntime(
          single_turn_configuration=ST_configuration,
          multi_turn_configuration=MT_configuration,
          developer_instruction_text=developer_instruction_text,
          final_assertion_cells=final_assertion_cells,
          modules=modules,
          is_cursor_sample=is_cursor_sample,
          is_multiturn_sample=is_multiturn_sample,
          initial_conversation_history=initial_conversation_history,
          replay_only=replay_only,
      )

    except Exception as e:
      evaluation_data["setup_errors"] = str(e)

      print(f"Environment setup failed: {e}")
      raise


def prepare_task_runtime(
    dataset,
    model: str,
    user_simulator_model: Optional[
        str
    ] = None,  # used for both user (if MT) and evaluation model
    agent_type: str = "llm_agent",
) -> PreparedTaskRuntime:
  """Prepare one task's runtime through the execution-owned entrypoint.

  Args:
      dataset: The dataset containing user simulation metadata and environment configuration.
      model: model (the Action Model) for:
         * Schema transformation (adapting tools to the specific model under test).
         * Initializing MT_configuration["action_agent"].
         * Initializing ST_configuration["agent"].
      user_simulator_model: The model to be used for the simulated user agent (if multiturn).
         * Initializing MT_configuration["simulated_user_agent"]. fallback to model if not provided
      agent_type: Type of agent to use ("llm_agent", "harness_agent" or
         "gold_replay").

  """
  preparer = TaskRuntimePreparer(model, dataset)
  return preparer.prepare(
      model,
      user_simulator_model=user_simulator_model,
      agent_type=agent_type,
  )
