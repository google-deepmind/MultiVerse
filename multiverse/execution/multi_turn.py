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

"""Multi-turn user-simulation and action-agent conversation policy."""

from typing import Optional

from tenacity import RetryError

from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_user_prompt_with_developer_instruction
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.execution.prompts import MULTI_TURN_ACTION_FOLLOWUP_USER_PROMPT
from multiverse.execution.prompts import MULTI_TURN_ACTION_INITIAL_USER_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_USER_PROMPT
from multiverse.execution.prompts import USER_SIMULATOR_ACTION_RESPONSE_PROMPT
from multiverse.execution.response_normalization import response_text_for_user_simulator
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import BaseMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import SystemMessage
from multiverse.providers.messages import ToolMessage
from multiverse.utils.misc_utils import get_text_from_response
from multiverse.utils.model_utils import collect_usage
from multiverse.utils.timing import AccumulatedTimer
from multiverse.utils.timing import ModelCallBudget


def rewrap_ai_message(model_response) -> AIMessage:
  """Preserve provider audit attributes when persisting an MT response."""
  extras = {}
  for attr in (
      "usage_metadata",
      "stop_reason",
      "finish_reason",
      "summary",
      "reasoning_details",
      "responses_output",
      "gemini_replay",
      "served_by",
      "response_diagnostics",
      "terminal_outcome",
      "trace_projection_version",
      "native_turn_id",
      "native_turn_index",
      "projection_role",
      "semantic_batch_count",
  ):
    value = getattr(model_response, attr, None)
    if value is not None:
      extras[attr] = value
  return AIMessage(
      content=model_response.content,
      tool_calls=model_response.tool_calls,
      **extras,
  )


def flatten_user_sim_history(history):
  """Collapse user-simulator history into the configured single input turn."""
  system_msgs = [m for m in history if isinstance(m, SystemMessage)]
  rest = [m for m in history if not isinstance(m, SystemMessage)]
  if not rest:
    return history

  briefing = rest[0].content
  turns = []
  for message in rest[1:]:
    if isinstance(message, AIMessage):
      turns.append(f"SIMULATED USER (YOU):\n{message.content}")
    else:
      content = message.content
      prefix = "ACTION AGENT:\n"
      if content.startswith(prefix):
        content = content[len(prefix) :]
      turns.append(f"AGENT RESPONSE:\n{content}")

  body = briefing + "\n\nCONVERSATION HISTORY:\n" + "\n\n".join(turns)
  body += "\n\nSIMULATED USER (YOU):"
  return system_msgs + [HumanMessage(content=body)]


class MultiTurnPolicy:
  """Run one task under MultiVerse's simulated-user conversation policy."""

  def initialize_user_simulation_agent_interaction(self, si: str, query: str):
    self.state.user_agent_history.append(SystemMessage(content=si))
    self.state.user_agent_history.append(HumanMessage(content=query))

  def initialize_action_agent_interaction(
      self,
      query: str,
      additional_data,
      developer_instruction_text: Optional[str] = None,
      global_context_variables: Optional[str] = None,
  ):
    # Under "user" placement the DI block rides the first user turn. MT
    # follow-up turns carry it in neither.
    system_instruction = build_action_system_prompt(
        is_multiturn=True,
        is_cursor=False,
        model_name="",
        developer_instruction_text=developer_instruction_text,
        global_context_variables=global_context_variables,
        include_developer_instruction=developer_instruction_in_system(),
    )
    if additional_data:
      initial_prompt = MULTI_TURN_ACTION_INITIAL_USER_PROMPT.format(
          query, additional_data
      )
    else:
      initial_prompt = SINGLE_TURN_ACTION_USER_PROMPT.format(query=query)
    initial_prompt = build_user_prompt_with_developer_instruction(
        initial_prompt, developer_instruction_text
    )

    self.state.action_agent_history.append(
        SystemMessage(content=system_instruction)
    )
    self.state.action_agent_history.append(HumanMessage(content=initial_prompt))
    self.state.conversation_history.append(
        SystemMessage(content=system_instruction)
    )
    self.state.conversation_history.append(HumanMessage(content=initial_prompt))

  def execute_steps_for_user_simulation_agent(self):
    try:
      # The simulator reads the dialogue as one concatenated turn.
      n_before = len(self.state.user_agent_history)
      messages = flatten_user_sim_history(self.state.user_agent_history)
      flattened_block = messages[-1].content if messages else ""
      print(
          f"[CONCAT_USER_SIM] flattened user-sim history: {n_before}"
          f" messages -> {len(messages)} (system + 1 concatenated turn)\n"
          "[CONCAT_USER_SIM] ===== FLATTENED USER-SIM INPUT (single"
          f" block) =====\n{flattened_block}\n[CONCAT_USER_SIM] ====="
          " END FLATTENED USER-SIM INPUT ====="
      )
      with collect_usage(self.state.user_simulator_usages):
        response, _ = self.bare_harness_agent.step(
            messages, call_type="user_simulation"
        )
      content = response if response else ""
      BaseMessage(
          content=content, type="User Simulation Model Response"
      ).pretty_print()
      self.state.user_agent_history.append(AIMessage(content))
      self.state.conversation_history.append(HumanMessage(content))
      if "</completed>" in content:
        return ""
      return content
    except Exception as e:
      print(f"User-sim failure after retries: {e}")
      disposition = provider_infra_disposition_from_exception(
          e, provider=get_provider_for_model_ref(self.user_simulator_model)
      )
      if disposition:
        raise ProviderInfrastructureError(
            provider=disposition.get("provider", "unknown"),
            error_kind=disposition["error_kind"],
            http_status=disposition.get("http_status"),
            phase="user_simulation",
            disposition=disposition.get("disposition"),
            failure_scope=disposition.get("failure_scope"),
            failure_subtype=disposition.get("failure_subtype"),
            provider_reason=disposition.get("provider_reason"),
            detail=str(e)[:500],
        ) from e
      cause = e
      if isinstance(e, RetryError) and e.last_attempt.failed:
        cause = e.last_attempt.exception()
      if (
          isinstance(cause, ScoreableModelError)
          and cause.error_kind == "policy_block"
      ):
        # The simulator's own safety stop says nothing about the action
        # model: keep the sample unscored and retryable, never charged to it.
        raise UnscoredExecutionError(
            error_kind="user_simulator_policy_block",
            phase="user_simulation",
            detail="the user-simulator model stopped on a policy block",
            provider=get_provider_for_model_ref(self.user_simulator_model),
        ) from e
      raise

  def _mirror_action_agent_intermediates(self, start_len: int) -> None:
    if not isinstance(self.agent, EndUserHarnessAgent):
      return
    new_intermediates = self.state.action_agent_history[start_len:]
    if new_intermediates:
      self.state.conversation_history.extend(new_intermediates)

  def execute_steps_for_action_agent(self):
    action_history_len_before = len(self.state.action_agent_history)
    step = self._invoke_action_agent(
        self.state.action_agent_history,
        call_type="action_agent",
        runtime_context=" (MT action agent)",
    )
    self._mirror_action_agent_intermediates(action_history_len_before)
    if not step.completed:
      # A handled harness abort may still carry a trusted, stashed
      # model-call count from the adapter. Account that partial step without
      # persisting the synthetic empty AI response returned by the exception
      # path. The engine marks its evidence incomplete, so normalized native
      # history remains the fallback if the stash itself was partial/missing.
      self._account_action_step(step.response, "MT aborted action agent")
      return

    model_response = step.model_response
    response = step.response
    ai_message = self._persist_executed_turn(model_response, response)
    if self._account_action_step(response, "MT action agent"):
      return

    print("\nAction Agent Response\n")
    ai_message.pretty_print()
    if not isinstance(self.agent, EndUserHarnessAgent) and len(
        model_response.tool_calls
    ):
      while True:
        try:
          step = self._invoke_action_agent(
              self.state.action_agent_history,
              call_type="function_response",
          )
          if not step.completed:
            self._account_action_step(step.response, "MT aborted inner step")
            return
          model_response = step.model_response
          response = step.response
          ai_message = self._persist_executed_turn(model_response, response)
          if self._account_action_step(response, "MT inner"):
            return
          print("\nAction Function Call Execution Response\n")
          ai_message.pretty_print()
          if not len(model_response.tool_calls):
            break
        except RetryError as e:
          original_exception = e.last_attempt.exception()
          if not self._record_expected_agent_exception(original_exception):
            raise
          print(
              "Handled model execution error:"
              f" {self.state.model_execution_error}"
          )
          return
        except Exception as e:
          if not self._record_expected_agent_exception(e):
            raise
          return

    self.state.user_agent_history.append(
        HumanMessage(
            content=USER_SIMULATOR_ACTION_RESPONSE_PROMPT.format(
                response_text_for_user_simulator(
                    get_text_from_response(model_response)
                )
            )
        )
    )

  def execute_program_loop_for_MT(
      self,
      additional_data,
      final_assertion_cells,
      developer_instruction_text: Optional[str] = None,
      global_context_variables: Optional[str] = None,
  ):
    agent_timer = AccumulatedTimer("task_execution_loop")
    self._agent_timer = agent_timer
    self._model_call_budget = ModelCallBudget(
        "action_agent", self.config.max_model_calls_allowed
    )
    while self.state.program_execution <= self.config.max_program_executions:
      print(f"Program execution no {self.state.program_execution}...\n")
      run_program = True
      started = self.state.resumed_from_history
      if started:
        print(
            "Resuming from conversation history - action agent already"
            " initialized"
        )

      while run_program:
        model_call_limit_hit = self._model_call_gate() is not None
        print(f"\n### Step no {self.state.steps} ###\n")
        resuming_this_turn = self.state.resumed_from_history
        if model_call_limit_hit:
          user_simulation_agent_response = None
        elif resuming_this_turn:
          self.state.resumed_from_history = False
          user_simulation_agent_response = None
        elif not started:
          user_simulation_agent_response = self.MT_configuration["query_text"]
          self.state.user_agent_history.append(
              AIMessage(content=user_simulation_agent_response)
          )
        else:
          with agent_timer.tick("user_sim_llm"):
            user_simulation_agent_response = (
                self.execute_steps_for_user_simulation_agent()
            )

        if model_call_limit_hit or (
            not user_simulation_agent_response and not resuming_this_turn
        ):
          should_run_final_assertions = True
        else:
          if user_simulation_agent_response:
            if not started:
              self.initialize_action_agent_interaction(
                  user_simulation_agent_response,
                  additional_data,
                  developer_instruction_text,
                  global_context_variables,
              )
              started = True
            else:
              self.state.action_agent_history.append(
                  HumanMessage(
                      MULTI_TURN_ACTION_FOLLOWUP_USER_PROMPT.format(
                          user_simulation_agent_response
                      )
                  )
              )

          with agent_timer.tick("action_agent"):
            self.execute_steps_for_action_agent()
          self.state.turns += 1
          should_run_final_assertions = (
              self.state.model_execution_error is not None
          )

        if should_run_final_assertions:
          self._finish_with_final_assertions(final_assertion_cells)
          run_program = False
        else:
          self.state.steps += 1

      if self.state.final_assertion_passed or not run_program:
        break
      self.state.program_execution += 1

    if self.state.program_execution > self.config.max_program_executions:
      self.state.program_execution = self.config.max_program_executions

  def _append_tool_messages(self, response):
    for function_response in (response or {}).get(
        "function_responses", []
    ) or []:
      tool_message = ToolMessage(
          content=str(function_response["response"]),
          tool_call_id=function_response["id"],
          name=function_response["function_name"],
          status=function_response["status"],
      )
      self.state.action_agent_history.append(tool_message)
      self.state.conversation_history.append(tool_message)

  def _persist_executed_turn(self, model_response, response):
    ai_message = rewrap_ai_message(model_response)
    self.state.action_agent_history.append(ai_message)
    self.state.conversation_history.append(ai_message)
    if not isinstance(self.agent, EndUserHarnessAgent):
      self._append_tool_messages(response)
    return ai_message
