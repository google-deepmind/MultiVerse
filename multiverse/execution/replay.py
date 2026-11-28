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

"""Conversation-history restoration for resumed evaluation tasks."""

from typing import List

from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.prompts import USER_SIMULATOR_ACTION_RESPONSE_PROMPT
from multiverse.execution.response_normalization import response_text_for_user_simulator
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import BaseMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import messages_from_dict
from multiverse.providers.messages import SystemMessage


class ReplaySupport:
  """Restore conversation state and replay prior MultiVerse mutations."""

  def _initialize_from_conversation_history(self, modules: List[str]) -> None:
    """Initialize conversation state from history and replay tool calls."""
    print("\n### Initializing from existing conversation history ###\n")

    valid_message_types = {"system", "human", "ai", "tool"}
    if any(
        not isinstance(msg, dict) or msg.get("type") not in valid_message_types
        for msg in self.initial_conversation_history
    ):
      raise UnscoredExecutionError(
          error_kind="replay_history_record_invalid",
          phase="replay",
          detail="conversation history contains an unknown record type",
      )

    converted_messages = messages_from_dict(self.initial_conversation_history)
    self.state.conversation_history = list(converted_messages)
    print(
        f"Loaded {len(self.state.conversation_history)} messages from history"
    )

    if self.is_multiturn_sample:
      self.state.action_agent_history = list(converted_messages)
      print(
          f"Loaded {len(self.state.action_agent_history)} messages into"
          " action_agent_history for MT mode"
      )
      self._reconstruct_user_agent_history_from_conversation()
      self.state.resumed_from_history = True

    if modules:
      self.replay_tool_calls_from_history(
          self.state.conversation_history, modules
      )

  def _reconstruct_user_agent_history_from_conversation(self) -> None:
    """Rebuild the simulated user's MT history after a resumed prefix."""
    self.state.user_agent_history.append(
        SystemMessage(
            content=self.MT_configuration["user_agent_system_instruction"]
        )
    )
    self.state.user_agent_history.append(
        HumanMessage(
            content=self.MT_configuration["formatted_user_agent_initial_prompt"]
        )
    )

    pending_action_response = None
    for msg in self.state.conversation_history:
      msg_type = getattr(msg, "type", "")
      if msg_type == "human":
        if pending_action_response is not None:
          self.state.user_agent_history.append(
              HumanMessage(
                  content=USER_SIMULATOR_ACTION_RESPONSE_PROMPT.format(
                      response_text_for_user_simulator(pending_action_response)
                  )
              )
          )
          pending_action_response = None
        self.state.user_agent_history.append(AIMessage(content=msg.content))
      elif msg_type == "ai":
        pending_action_response = (
            msg.content if isinstance(msg.content, str) else str(msg.content)
        )

    if pending_action_response is not None:
      self.state.user_agent_history.append(
          HumanMessage(
              content=USER_SIMULATOR_ACTION_RESPONSE_PROMPT.format(
                  response_text_for_user_simulator(pending_action_response)
              )
          )
      )

    print(
        "Reconstructed user_agent_history with"
        f" {len(self.state.user_agent_history)} messages"
    )

  def replay_tool_calls_from_history(
      self, messages: List[BaseMessage], modules: List[str]
  ) -> None:
    """Reject uncertified mutation replay while allowing text-only resume.

    A serialized conversation does not certify the order in which parallel
    calls reached MultiVerse, whether a call without a result ever executed, or
    whether a model-visible error string represents a mutation. Re-executing
    those calls can silently construct a different DB and then score it.
    Canonical tasks do not use resumed tool histories, so fail closed until an
    adapter-owned execution sequence is persisted and validated.
    """
    del modules
    for msg in messages:
      if getattr(msg, "type", "") == "ai" and getattr(msg, "tool_calls", None):
        raise UnscoredExecutionError(
            error_kind="replay_tool_history_uncertified",
            phase="replay",
            detail="resumed tool history lacks a trusted execution sequence",
        )
