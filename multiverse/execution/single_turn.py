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

"""Single-turn evaluation policy."""

from multiverse.agents.adk_agent import AdkActionAgent
from multiverse.agents.harness_agent import HarnessAgent
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import ToolMessage
from multiverse.utils.timing import AccumulatedTimer
from multiverse.utils.timing import ModelCallBudget


class SingleTurnPolicy:
  """Run one task under MultiVerse's single-turn conversation policy."""

  def execute_program_loop_for_ST(self, final_assertion_cells):
    agent_timer = AccumulatedTimer("task_execution_loop")
    self._agent_timer = agent_timer
    self._model_call_budget = ModelCallBudget(
        "action_agent", self.config.max_model_calls_allowed
    )
    while self.state.program_execution <= self.config.max_program_executions:
      print(f"Program execution no {self.state.program_execution}...\n")
      run_program = True

      while run_program:
        if self._model_call_gate() is not None:
          model_response, response = AIMessage(content=""), {}
          should_run_final_assertions = True
        else:
          with agent_timer.tick():
            model_response, response = self.execute_model_call()
          self._account_action_step(response, "post-hoc")
          should_run_final_assertions = (
              not model_response.tool_calls
              or isinstance(self.agent, (AdkActionAgent, HarnessAgent))
              or self.state.model_execution_error
          )

        if should_run_final_assertions:
          self._finish_with_final_assertions(final_assertion_cells)
          run_program = False
        else:
          for fc in response["function_responses"]:
            self.state.conversation_history.append(
                ToolMessage(
                    content=str(fc["response"]),
                    tool_call_id=fc["id"],
                    name=fc.get("function_name", ""),
                )
            )
          self.state.steps += 1

      if self.state.final_assertion_passed or not run_program:
        break
      self.state.program_execution += 1

    if self.state.program_execution > self.config.max_program_executions:
      self.state.program_execution = self.config.max_program_executions
