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

"""Canonical execution-record and verification-state finalization."""

from multiverse.agents.end_user_harness_agent import EndUserHarnessAgent
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.connector_registry import loaded_connector_modules
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.record import build_execution_history
from multiverse.providers.messages import messages_to_dict
from multiverse.providers.terminal_outcome import is_normal_terminal_outcome


class FinalizationSupport:
  """Project the completed conversation and capture its final DB state."""

  def _last_action_agent_message(self):
    history = (
        self.state.action_agent_history
        if self.is_multiturn_sample
        else self.state.conversation_history
    )
    last_ai_message = next(
        (
            message
            for message in reversed(history)
            if getattr(message, "type", "") == "ai"
        ),
        None,
    )
    return last_ai_message

  def _extract_final_response_text(self):
    """Return the last action-agent response text, if one exists."""
    last_ai_message = self._last_action_agent_message()
    if last_ai_message is None:
      return None
    if isinstance(last_ai_message.content, str):
      return last_ai_message.content
    if isinstance(last_ai_message.content, list):
      text_parts = []
      for content in last_ai_message.content:
        if isinstance(content, str):
          text_parts.append(content)
        elif isinstance(content, dict) and content.get("type") == "text":
          text_parts.append(content.get("text", ""))
      return " ".join(text_parts) if text_parts else None
    return None

  def _final_response_has_normal_terminal_outcome(self) -> bool:
    """Whether the source channel proves the final AI turn completed normally."""
    message = self._last_action_agent_message()
    return message is not None and is_normal_terminal_outcome(
        getattr(message, "terminal_outcome", None)
    )

  def finalize_execution_record(self):
    """Build the canonical trajectory for the worker to persist."""
    elapsed_time = self.state.get_elapsed_time()
    agent_timer = getattr(self, "_agent_timer", None)
    if agent_timer is not None:
      # Evaluation tasks freeze Python's ordinary wall and monotonic clocks to
      # the sample date. AccumulatedTimer uses MultiVerse's unfrozen clock, so
      # it is the same trustworthy duration source used by
      # ``time_taken_minutes`` and must also feed the ``time_taken`` string
      # that the results viewer displays.
      minutes, seconds = divmod(int(agent_timer.elapsed), 60)
      elapsed_time = f"{minutes:02d}:{seconds:02d} minutes"
    history = build_execution_history(
        messages_to_dict(self.state.conversation_history),
        program_execution=self.state.program_execution,
        final_assertion_passed=self.state.final_assertion_passed,
        final_assertion_errors=self.state.final_assertion_errors,
        elapsed_time=elapsed_time,
        model_execution_error=self.state.model_execution_error,
    )
    evaluation_data["trajectory"] = history
    return history

  def _capture_db_state(self, modules, label):
    """Capture every requested connector DB from one consistent boundary."""
    if isinstance(self.agent, EndUserHarnessAgent):
      snapshot_stage = (
          "initial" if str(label).lower().startswith("initial") else "final"
      )
      state = self.agent.get_final_db_state(
          modules, snapshot_stage=snapshot_stage
      )
      print(f"Fetched {label} DB state from harness for {len(state)} modules")
      return state

    state = {}
    failures = []
    for module in modules:
      try:
        module_object = loaded_connector_modules.get(module)
        if not (
            module_object
            and hasattr(module_object, "SimulationEngine")
            and hasattr(module_object.SimulationEngine, "db")
        ):
          failures.append(f"{module}: module or SimulationEngine.db missing")
          continue
        db = module_object.SimulationEngine.db
        minifier = getattr(db, "get_minified_state", None)
        snapshot = minifier() if callable(minifier) else getattr(db, "DB", None)
        if not isinstance(snapshot, dict):
          failures.append(
              f"{module}: snapshot is {type(snapshot).__name__}, not an object"
          )
          continue
        state[module] = snapshot
      except Exception as exc:
        failures.append(f"{module}: {exc}")

    missing = [module for module in modules if module not in state]
    if failures or missing:
      if str(label).lower().startswith("initial"):
        raise SetupInfrastructureError(
            error_kind="initial_db_capture_incomplete",
            phase="setup",
            detail="initial DB capture omitted one or more requested modules",
        )
      raise UnscoredExecutionError(
          error_kind="final_db_capture_incomplete",
          phase="state_fetch",
          detail="final DB capture omitted one or more requested modules",
      )
    return state
