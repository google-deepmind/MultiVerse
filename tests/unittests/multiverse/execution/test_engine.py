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

"""Tests for the task execution engine."""

import os
import time
from types import SimpleNamespace
from unittest.mock import call
from unittest.mock import MagicMock
from unittest.mock import patch

from freezegun import freeze_time
import pytest

from multiverse.agents.adk_agent import AdkActionAgent
from multiverse.agents.harness_agent import HarnessAgent
from multiverse.agents.llm_agent import LLMAgent
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.engine import EvaluationConfig
from multiverse.execution.engine import EvaluationOrchestrator
from multiverse.execution.evaluation_state import evaluation_data
from multiverse.execution.prompt_composition import action_system_prompt_digest
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_developer_instruction_block
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.execution.prompts import CURSOR_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import MULTI_TURN_ACTION_INITIAL_USER_PROMPT
from multiverse.execution.prompts import MULTI_TURN_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_SYSTEM_PROMPT
from multiverse.execution.prompts import SINGLE_TURN_ACTION_USER_PROMPT
from multiverse.execution.task_runtime import PreparedTaskRuntime
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import HumanMessage
from multiverse.llm.messages import SystemMessage
from multiverse.llm.messages import ToolMessage
from multiverse.utils.model_utils import get_model_name


@pytest.fixture
def orchestrator():
  """Fixture to create a default EvaluationOrchestrator."""
  config = EvaluationConfig(model_name="gemini-1.5-pro", agent_type="llm_agent")
  dataset = "test_dataset"
  orc = EvaluationOrchestrator(config, dataset, "gemini-1.5-pro")
  # Mock dependencies that are not part of the core logic being tested
  orc.notebook_executor = MagicMock()
  return orc


def test_inactivity_watchdog_is_typed_transient_infrastructure(orchestrator):
  """A local hang must be retriable and must never become a model score."""
  from multiverse.utils import watchdog

  with (
      patch.object(watchdog, "start", return_value=True),
      patch.object(watchdog, "stop") as stop,
      patch.object(
          orchestrator,
          "setup_evaluation",
          side_effect=watchdog.WatchdogTimeout("no progress for 600s"),
      ),
  ):
    with pytest.raises(TransientInfrastructureError) as exc:
      orchestrator.run_evaluation("gemini-1.5-pro")

  assert exc.value.disposition == "transient_infra"
  assert exc.value.error_kind == "inactivity_watchdog"
  stop.assert_called_once()


def test_run_restores_working_directory_after_setup_failure(
    orchestrator, tmp_path
):
  original = os.getcwd()

  def enter_scratch_then_fail(*_args, **_kwargs):
    os.chdir(tmp_path)
    raise RuntimeError("setup failed after scratch activation")

  with (
      patch("multiverse.execution.engine.watchdog.start", return_value=False),
      patch.object(
          orchestrator,
          "setup_evaluation",
          side_effect=enter_scratch_then_fail,
      ),
  ):
    with pytest.raises(RuntimeError, match="scratch activation"):
      orchestrator.run_evaluation("gemini-1.5-pro")

  assert os.getcwd() == original


@pytest.fixture
def adk_orchestrator():
  """Fixture to create an EvaluationOrchestrator configured for ADK agent."""
  config = EvaluationConfig(model_name="gemini-1.5-pro", agent_type="adk_agent")
  dataset = "test_dataset"
  orc = EvaluationOrchestrator(config, dataset, "gemini-1.5-pro")
  orc.notebook_executor = MagicMock()
  return orc


def test_setup_evaluation_with_adk_agent_type(adk_orchestrator):
  """Tests that setup_evaluation uses the agent_type from the config."""
  # Arrange
  mock_modules = ["gridwell_chat"]
  mock_mt_config = {
      "action_agent": MagicMock(),
      "simulated_user_agent": MagicMock(),
  }
  with (
      patch(
          "multiverse.execution.engine.prepare_task_runtime",
          return_value=PreparedTaskRuntime(
              single_turn_configuration={},
              multi_turn_configuration=mock_mt_config,
              developer_instruction_text="dev_instruction",
              final_assertion_cells=[],
              modules=mock_modules,
              is_cursor_sample=False,
              is_multiturn_sample=True,
              initial_conversation_history=[],
              replay_only=False,
          ),
      ) as mock_prepare_runtime,
      patch("multiverse.execution.engine.create_agent") as mock_create_agent,
  ):
    mock_adk_agent_instance = MagicMock(spec=AdkActionAgent)
    mock_create_agent.return_value = mock_adk_agent_instance

    # Act
    adk_orchestrator.setup_evaluation("gemini-1.5-pro", agent_type="adk_agent")

    # Assert
    assert mock_create_agent.call_count == 2

    adk_agent_config_arg = mock_create_agent.call_args_list[0][0][0]
    assert adk_agent_config_arg["agent_type"] == "adk_agent"
    assert adk_agent_config_arg["is_multiturn_sample"] is True

    llm_agent_config_arg = mock_create_agent.call_args_list[1][0][0]
    assert llm_agent_config_arg["agent_type"] == "llm_agent"

    assert adk_orchestrator.agent == mock_adk_agent_instance
    assert adk_orchestrator.llm_agent == mock_adk_agent_instance


def test_execute_steps_for_adk_action_agent_with_tool_calls(adk_orchestrator):
  """Tests the MT flow's action agent step with ADK agent and tool calls.

  Faithful to the real ADK step(): _run_turn_async appends the intermediate
  AI(tool_calls) + ToolMessage pairs directly into the history list it was
  handed (action_agent_history on the MT path) and returns a CONTENT-ONLY
  model_response (no tool_calls). Those intermediates must be mirrored into
  conversation_history — otherwise number_of_api_calls (derived from the
  trajectory) reads 0 and tool-call rubrics all fail for ADK in MT.
  """
  # Arrange
  adk_orchestrator.agent = MagicMock(spec=AdkActionAgent)
  adk_orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  adk_orchestrator.state.conversation_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]

  intermediate_ai = AIMessage(
      content="",
      tool_calls=[{"name": "adk_tool_1", "args": {}, "id": "adk_call_1"}],
  )
  tool_msg = ToolMessage(
      content="result_1", tool_call_id="adk_call_1", name="adk_tool_1"
  )
  # Real ADK: model_response is content-only; tool calls live only in the
  # messages step() appended to the history + in the response dict.
  final_model_response = AIMessage(content="Final ADK response.")
  final_response_dict = {
      "function_call": True,
      "function_responses": [{
          "function_name": "adk_tool_1",
          "id": "adk_call_1",
          "response": "result_1",
          "status": "success",
      }],
      "tool_calls": [{"name": "adk_tool_1", "args": {}, "id": "adk_call_1"}],
  }

  def fake_step(history, call_type=None):
    history.append(intermediate_ai)
    history.append(tool_msg)
    return final_model_response, final_response_dict

  adk_orchestrator.agent.step.side_effect = fake_step

  # Act
  adk_orchestrator.execute_steps_for_action_agent()

  # Assert
  adk_orchestrator.agent.step.assert_called_once()
  calls = adk_orchestrator.agent.step.call_args_list
  assert calls[0].kwargs["call_type"] == "action_agent"

  ah = adk_orchestrator.state.action_agent_history
  ch = adk_orchestrator.state.conversation_history

  # action_agent_history: system, human, AI(tc), Tool, AI(final content)
  assert ah[-1].content == "Final ADK response."
  assert isinstance(ah[2], AIMessage) and len(ah[2].tool_calls) == 1
  assert isinstance(ah[3], ToolMessage)

  # conversation_history MUST also carry the intermediate AI(tool_calls) +
  # ToolMessage. With only the content-only summary in CH,
  # number_of_api_calls would read 0 for ADK in MT.
  assert len(ch) == 5, (
      f"conversation_history len={len(ch)}, expected 5 — intermediate "
      "AI(tool_calls) + ToolMessage missing from CH"
  )
  assert isinstance(ch[2], AIMessage) and len(ch[2].tool_calls) == 1
  assert ch[2].tool_calls[0]["name"] == "adk_tool_1"
  assert isinstance(ch[3], ToolMessage)
  assert isinstance(ch[4], AIMessage) and ch[4].content == "Final ADK response."

  # number_of_api_calls (derived from CH) must now count the tool call.
  from multiverse.execution.record import step_and_api_call_counts_from_history
  from multiverse.llm.messages import messages_to_dict

  _, api_calls = step_and_api_call_counts_from_history(messages_to_dict(ch))
  assert api_calls == 1, f"expected 1 api call derived from CH, got {api_calls}"


def test_execute_steps_for_harness_action_agent_mt_syncs_intermediates(
    orchestrator,
):
  """MT path: HarnessAgent's intermediate AI(tool_calls) + ToolMessages
  appended to action_agent_history must also be mirrored into
  conversation_history. Otherwise model_logs (built from
  conversation_history) is missing the tool calls."""
  # Arrange — make orchestrator look like a harness eval
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.state.action_agent_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]
  orchestrator.state.conversation_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]

  # Mock step() to mimic HarnessAgent: append intermediate messages to
  # the passed history list, then return final AIMessage with no tool_calls
  intermediate_ai = AIMessage(
      content="",
      tool_calls=[
          {"name": "gridwell_mail_send", "args": {"to": "x"}, "id": "c1"}
      ],
  )
  tool_msg = ToolMessage(
      content="ok", tool_call_id="c1", name="gridwell_mail_send"
  )
  final_response = AIMessage(content="Email sent.")

  def fake_step(history, call_type=None):
    history.append(intermediate_ai)
    history.append(tool_msg)
    return final_response, {
        "function_call": True,
        "function_responses": [{
            "function_name": "gridwell_mail_send",
            "id": "c1",
            "response": "ok",
            "status": "success",
        }],
        "tool_calls": [
            {"name": "gridwell_mail_send", "args": {"to": "x"}, "id": "c1"}
        ],
    }

  orchestrator.agent.step.side_effect = fake_step

  # Act
  orchestrator.execute_steps_for_action_agent()

  # Assert — intermediate messages must appear in BOTH histories
  ah = orchestrator.state.action_agent_history
  ch = orchestrator.state.conversation_history

  # action_agent_history (the one passed to step): system, human, AI(tc), Tool, AI(content)
  assert len(ah) == 5, f"action_agent_history len={len(ah)}, expected 5"
  assert isinstance(ah[2], AIMessage) and len(ah[2].tool_calls) == 1
  assert isinstance(ah[3], ToolMessage)
  assert isinstance(ah[4], AIMessage) and ah[4].content == "Email sent."

  # Conversation history includes intermediate messages and the final reply.
  assert len(ch) == 5, (
      f"conversation_history len={len(ch)}, expected 5 — "
      "intermediate AI(tool_calls) + ToolMessage missing from CH"
  )
  assert isinstance(ch[2], AIMessage) and len(ch[2].tool_calls) == 1
  assert ch[2].tool_calls[0]["name"] == "gridwell_mail_send"
  assert isinstance(ch[3], ToolMessage)
  assert isinstance(ch[4], AIMessage) and ch[4].content == "Email sent."


def test_execute_steps_harness_mt_preserves_intermediates_on_abort(
    orchestrator,
):
  """MT path: when step() appends its partial trajectory then RAISES (a turn cut
  off by a model-call limit or infrastructure abort), the recovered
  AI(tool_calls) + ToolMessage(s) must STILL be mirrored into
  conversation_history. Otherwise a budget-terminated turn saves zero tool calls
  (system + human only)."""
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.state.action_agent_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]
  orchestrator.state.conversation_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]

  intermediate_ai = AIMessage(
      content="",
      tool_calls=[
          {"name": "gridwell_mail_send", "args": {"to": "x"}, "id": "c1"}
      ],
  )
  tool_msg = ToolMessage(
      content="ok", tool_call_id="c1", name="gridwell_mail_send"
  )

  def fake_step_that_aborts(history, call_type=None):
    # HarnessAgent.step recovers the partial trajectory into the passed history
    # and THEN re-raises the scored model-call-cap abort.
    history.append(intermediate_ai)
    history.append(tool_msg)
    raise RuntimeError(
        "ADK model-call budget exceeded (budget: 320, used: 321)"
    )

  orchestrator.agent.step.side_effect = fake_step_that_aborts

  # Act — must NOT propagate (RuntimeError is caught + recorded) and must mirror.
  orchestrator.execute_steps_for_action_agent()

  ch = orchestrator.state.conversation_history
  assert any(
      isinstance(m, AIMessage) and m.tool_calls for m in ch
  ), "tool calls from the aborted turn were dropped from conversation_history"
  assert isinstance(ch[2], AIMessage)
  assert ch[2].tool_calls[0]["name"] == "gridwell_mail_send"
  assert isinstance(ch[3], ToolMessage)
  # The abort was still recorded as a scored model-execution error.
  assert "model-call budget exceeded" in (
      orchestrator.state.model_execution_error or ""
  )


def test_execute_steps_for_llm_agent_mt_unaffected(orchestrator):
  """LLM Agent's iterative MT path must be unchanged: step() does NOT
  append intermediates, conversation_history grows via the while loop."""
  # Arrange — default orchestrator uses llm_agent type
  orchestrator.agent = (
      MagicMock()
  )  # not isinstance of AdkActionAgent/HarnessAgent
  orchestrator.state.action_agent_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]
  orchestrator.state.conversation_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]

  # LLM Agent's step does NOT modify history — returns AI with tool_calls
  ai_with_tools = AIMessage(
      content="",
      tool_calls=[{"name": "gridwell_mail_send", "args": {}, "id": "c1"}],
  )
  ai_final = AIMessage(content="Done.")
  response_with_tools = {
      "function_call": True,
      "function_responses": [{
          "function_name": "gridwell_mail_send",
          "id": "c1",
          "response": "ok",
          "status": "success",
      }],
  }
  response_final = {"function_call": False, "function_responses": []}

  # Two calls: first returns tool_calls, second returns final response
  orchestrator.agent.step.side_effect = [
      (ai_with_tools, response_with_tools),
      (ai_final, response_final),
  ]

  # Act
  orchestrator.execute_steps_for_action_agent()

  # Assert — LLM Agent path: iterative loop appends AI(tc), Tool, AI(content)
  # to BOTH histories naturally
  ah = orchestrator.state.action_agent_history
  ch = orchestrator.state.conversation_history

  # Both should have the same length and content
  assert len(ah) == len(ch), f"ah={len(ah)} ch={len(ch)} mismatch"
  # System, Human, AI(tc), Tool, AI(content) = 5
  assert len(ch) == 5
  assert isinstance(ch[2], AIMessage) and len(ch[2].tool_calls) == 1
  assert isinstance(ch[3], ToolMessage)
  assert isinstance(ch[4], AIMessage) and ch[4].content == "Done."


def test_setup_evaluation_with_adk_agent(adk_orchestrator):
  """Tests that setup_evaluation correctly instantiates AdkActionAgent for MT samples."""
  # Arrange
  mock_modules = ["gridwell_chat"]
  mock_mt_config = {
      "action_agent": MagicMock(),  # Mock the actual agent instance
      "simulated_user_agent": MagicMock(),  # Mock the actual agent instance
  }
  with (
      patch(
          "multiverse.execution.engine.prepare_task_runtime",
          return_value=PreparedTaskRuntime(
              single_turn_configuration={},
              multi_turn_configuration=mock_mt_config,
              developer_instruction_text="dev_instruction",
              final_assertion_cells=[],
              modules=mock_modules,
              is_cursor_sample=False,
              is_multiturn_sample=True,
              initial_conversation_history=[],
              replay_only=False,
          ),
      ) as mock_prepare_runtime,
      patch("multiverse.execution.engine.create_agent") as mock_create_agent,
  ):
    mock_adk_agent_instance = MagicMock(spec=AdkActionAgent)
    mock_create_agent.return_value = mock_adk_agent_instance

    # Act
    adk_orchestrator.setup_evaluation("gemini-1.5-pro", agent_type="adk_agent")

    # Assert
    mock_prepare_runtime.assert_called_once()
    assert mock_create_agent.call_count == 2

    adk_agent_config_arg = mock_create_agent.call_args_list[0][0][0]
    assert adk_agent_config_arg["agent_type"] == "adk_agent"

    llm_agent_config_arg = mock_create_agent.call_args_list[1][0][0]
    assert llm_agent_config_arg["agent_type"] == "llm_agent"

    assert adk_orchestrator.agent == mock_adk_agent_instance
    assert adk_orchestrator.llm_agent == mock_adk_agent_instance
    assert adk_orchestrator.is_multiturn_sample is True


def test_initialize_chat_history(orchestrator):
  """Tests the initialization of conversation history for ST."""
  # Act
  with patch(
      "multiverse.execution.engine.get_model_name",
      return_value="gemini-1.5-pro",
  ):
    orchestrator.initialize_chat_history("test query", "gemini-1.5-pro", False)

  # Assert
  assert len(orchestrator.state.conversation_history) == 2
  assert isinstance(orchestrator.state.conversation_history[0], SystemMessage)
  assert isinstance(orchestrator.state.conversation_history[1], HumanMessage)
  assert orchestrator.state.conversation_history[1].content == "test query"


def test_initialize_chat_history_with_global_context_variables(orchestrator):
  """Tests that global_context_variables are added to system message, not user message."""
  with patch(
      "multiverse.execution.engine.get_model_name",
      return_value="gemini-1.5-pro",
  ):
    orchestrator.initialize_chat_history(
        "test query",
        "gemini-1.5-pro",
        False,
        "test developer instruction",
        global_context_variables="User is a developer.",
    )

  conversation_history = orchestrator.state.conversation_history
  assert len(conversation_history) == 2
  assert isinstance(conversation_history[0], SystemMessage)
  assert isinstance(conversation_history[1], HumanMessage)
  # global_context_variables should be in the system message
  assert "User is a developer." in conversation_history[0].content
  assert "test developer instruction" in conversation_history[0].content
  # user message should be the query only, without global_context_variables
  assert conversation_history[1].content == "test query"
  assert "User is a developer." not in conversation_history[1].content


@pytest.mark.parametrize(
    "agent_class", [LLMAgent, AdkActionAgent], ids=["bare", "adk"]
)
def test_user_placement_moves_the_developer_instruction_off_the_st_system_prompt(
    orchestrator, monkeypatch, agent_class
):
  """Bare and ADK user placement put DI before the task query."""
  monkeypatch.setenv("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", "user")
  orchestrator.agent = MagicMock(spec=agent_class)

  with patch(
      "multiverse.execution.engine.get_model_name",
      return_value="gemini-1.5-pro",
  ):
    orchestrator.initialize_chat_history(
        "test query",
        "gemini-1.5-pro",
        False,
        "Always output [NEEDLE TEST] at the end of your response.",
    )

  system_message, user_message = orchestrator.state.conversation_history
  assert "[NEEDLE TEST]" not in system_message.content
  assert "ADDITIONAL MANDATORY INSTRUCTIONS" not in system_message.content
  assert user_message.content == (
      "\nADDITIONAL MANDATORY INSTRUCTIONS:\n\n"
      "Always output [NEEDLE TEST] at the end of your response.\n\n\n"
      "test query"
  )
  assert user_message.content.count("[NEEDLE TEST]") == 1


def test_system_placement_is_the_st_default(orchestrator, monkeypatch):
  monkeypatch.delenv(
      "MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", raising=False
  )

  with patch(
      "multiverse.execution.engine.get_model_name",
      return_value="gemini-1.5-pro",
  ):
    orchestrator.initialize_chat_history(
        "test query",
        "gemini-1.5-pro",
        False,
        "Always output [NEEDLE TEST] at the end of your response.",
    )

  system_message, user_message = orchestrator.state.conversation_history
  assert system_message.content.count("[NEEDLE TEST]") == 1
  assert user_message.content == "test query"


@pytest.mark.parametrize(
    "agent_class", [LLMAgent, AdkActionAgent], ids=["bare", "adk"]
)
@pytest.mark.parametrize("additional_data", ["additional data", None])
def test_user_placement_moves_the_developer_instruction_off_the_mt_system_prompt(
    orchestrator, monkeypatch, agent_class, additional_data
):
  """DI precedes the complete first user prompt, including additional data."""
  monkeypatch.setenv("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", "user")
  orchestrator.agent = MagicMock(spec=agent_class)

  orchestrator.initialize_action_agent_interaction(
      "user query",
      additional_data,
      "Always output [NEEDLE TEST] at the end of your response.",
  )

  system_message, user_message = orchestrator.state.action_agent_history
  assert system_message.content.startswith(MULTI_TURN_ACTION_SYSTEM_PROMPT)
  assert "[NEEDLE TEST]" not in system_message.content
  expected_query = (
      MULTI_TURN_ACTION_INITIAL_USER_PROMPT.format(
          "user query", additional_data
      )
      if additional_data
      else SINGLE_TURN_ACTION_USER_PROMPT.format(query="user query")
  )
  assert user_message.content == (
      "\nADDITIONAL MANDATORY INSTRUCTIONS:\n\n"
      "Always output [NEEDLE TEST] at the end of your response.\n\n\n"
      f"{expected_query}"
  )
  assert user_message.content.count("[NEEDLE TEST]") == 1
  # Both histories are seeded from the same two messages.
  assert [m.content for m in orchestrator.state.conversation_history] == [
      system_message.content,
      user_message.content,
  ]


def test_system_placement_is_the_mt_default(orchestrator, monkeypatch):
  monkeypatch.delenv(
      "MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", raising=False
  )

  orchestrator.initialize_action_agent_interaction(
      "user query",
      "additional data",
      "Always output [NEEDLE TEST] at the end of your response.",
  )

  system_message, user_message = orchestrator.state.action_agent_history
  assert system_message.content.count("[NEEDLE TEST]") == 1
  assert "[NEEDLE TEST]" not in user_message.content


@pytest.mark.parametrize(
    "harness_type", ["opencode", "hermes", "openclaw", "openhands"]
)
@pytest.mark.parametrize("placement", ["system", "user"])
@pytest.mark.parametrize(
    "developer_instruction", ["Follow [NEEDLE TEST].", None]
)
@pytest.mark.parametrize(
    "is_multiturn,is_cursor,additional_data,global_context",
    [
        (False, False, None, "timezone: UTC"),
        (False, True, None, "timezone: UTC"),
        (True, False, "Additional task data.", "timezone: UTC"),
        (True, False, None, None),
    ],
    ids=["single-turn", "cursor", "multi-turn-with-context", "multi-turn"],
)
def test_harness_and_bare_share_system_and_user_block_order(
    orchestrator,
    monkeypatch,
    harness_type,
    placement,
    developer_instruction,
    is_multiturn,
    is_cursor,
    additional_data,
    global_context,
):
  """Exercise engine composition and harness delivery together, without I/O."""
  monkeypatch.setenv("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", placement)
  model = "gemini_3_1_pro_high"
  agent = HarnessAgent(
      {
          "agent_type": "harness_agent",
          "model": model,
          "harness_type": harness_type,
          "is_multiturn_sample": is_multiturn,
          "is_cursor_sample": is_cursor,
          "developer_instruction_text": developer_instruction,
          "harness_system_prompt_digest": action_system_prompt_digest(
              build_action_system_prompt(
                  is_multiturn=is_multiturn,
                  is_cursor=is_cursor,
                  model_name=model,
                  developer_instruction_text=developer_instruction,
                  global_context_variables=global_context,
                  include_developer_instruction=placement == "system",
              )
          ),
          "global_context_variables": global_context,
      },
      tools=[],
  )
  orchestrator.agent = agent
  query = "Send an email."
  if is_multiturn:
    orchestrator.initialize_action_agent_interaction(
        query, additional_data, developer_instruction, global_context
    )
    history = orchestrator.state.action_agent_history
    expected_query = (
        MULTI_TURN_ACTION_INITIAL_USER_PROMPT.format(query, additional_data)
        if additional_data
        else SINGLE_TURN_ACTION_USER_PROMPT.format(query=query)
    )
    expected_parts = [MULTI_TURN_ACTION_SYSTEM_PROMPT]
  else:
    orchestrator.initialize_chat_history(
        query, model, is_cursor, developer_instruction, global_context
    )
    history = orchestrator.state.conversation_history
    expected_query = query
    expected_parts = [
        CURSOR_ACTION_SYSTEM_PROMPT.format(model=get_model_name(model))
        if is_cursor
        else SINGLE_TURN_ACTION_SYSTEM_PROMPT.format()
    ]

  # The evaluator's system message also represents the bare-model prompt.
  # The harness must deliver this identical block through its native channel.
  if global_context:
    expected_parts.append(global_context)
  if placement == "system" and developer_instruction:
    expected_parts.extend([
        "\nADDITIONAL MANDATORY INSTRUCTIONS:\n",
        developer_instruction,
        "\n",
    ])
  expected_system = "\n".join(expected_parts)
  if placement == "user" and developer_instruction:
    expected_query = (
        build_developer_instruction_block(developer_instruction)
        + "\n"
        + expected_query
    )
  assert history[0].content == expected_system
  assert agent._system_prompt == expected_system
  assert history[-1].content == expected_query
  assert bool(agent._developer_instruction_block) == (
      placement == "system" and bool(developer_instruction)
  )

  with (
      patch("multiverse.agents.harness_agent.requests") as requests,
      patch.object(
          agent, f"_send_to_{harness_type}", return_value="Done."
      ) as send,
      patch.object(agent, "_retrieve_tool_calls"),
      patch.object(agent, "_get_native_turns", return_value=[]),
  ):
    requests.delete.return_value = MagicMock(
        status_code=200, **{"json.return_value": {"status": "cleared"}}
    )
    agent.step(history)
    send.assert_called_once_with(expected_query)
    assert send.call_args.args[0].count("[NEEDLE TEST]") == int(
        placement == "user" and bool(developer_instruction)
    )

    followup = "  Check the result.\n"
    history.append(HumanMessage(content=followup))
    agent.step(history)
    assert send.call_count == 2
    send.assert_called_with(followup)


def test_the_recorded_placement_is_published_for_every_agent_type(monkeypatch):
  """Placement moves instruction-following scores, so a finished result must
  say which arm produced it -- bare-model runs included."""
  monkeypatch.setenv("MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT", "user")

  assert developer_instruction_placement() == "user"
  # The key has to exist in the published template, or the engine's write is
  # dropped before it reaches the result file.
  assert "developer_instruction_placement" in evaluation_data


def test_initialize_user_simulation_agent_interaction(orchestrator):
  """Tests the initialization of the user agent history for MT."""
  # Act
  orchestrator.initialize_user_simulation_agent_interaction(
      "You are a simulated user.", "initial user prompt"
  )

  # Assert
  assert len(orchestrator.state.user_agent_history) == 2
  assert isinstance(orchestrator.state.user_agent_history[0], SystemMessage)
  assert (
      orchestrator.state.user_agent_history[0].content
      == "You are a simulated user."
  )
  assert isinstance(orchestrator.state.user_agent_history[1], HumanMessage)
  assert (
      orchestrator.state.user_agent_history[1].content == "initial user prompt"
  )


def test_initialize_action_agent_interaction(orchestrator):
  """Tests the initialization of the action agent history for MT."""
  # Act
  orchestrator.initialize_action_agent_interaction(
      "user query", "additional data"
  )

  # Assert
  assert len(orchestrator.state.action_agent_history) == 2
  assert isinstance(orchestrator.state.action_agent_history[0], SystemMessage)
  assert orchestrator.state.action_agent_history[0].content.startswith(
      MULTI_TURN_ACTION_SYSTEM_PROMPT
  )
  assert isinstance(orchestrator.state.action_agent_history[1], HumanMessage)
  assert "user query" in orchestrator.state.action_agent_history[1].content


def test_execute_model_call(orchestrator):
  """Tests the ST flow's execute_model_call method."""
  # Arrange
  orchestrator.agent = MagicMock()
  orchestrator.state.conversation_history = [
      SystemMessage(content="System prompt"),
      HumanMessage(content="User query"),
  ]

  mock_model_response = AIMessage(
      content="I can help with that.",
      tool_calls=[
          {"name": "gridwell_chat_list_spaces", "args": {}, "id": "tool_123"}
      ],
  )
  mock_response = {"function_call": True, "function_responses": []}

  orchestrator.agent.step.return_value = (mock_model_response, mock_response)

  # Act
  model_response, response = orchestrator.execute_model_call()

  # Assert
  orchestrator.agent.step.assert_called_once_with(
      orchestrator.state.conversation_history
  )
  assert model_response == mock_model_response
  assert response == mock_response
  assert orchestrator.state.conversation_history[-1] == mock_model_response
  from multiverse.execution.record import function_calls_from_history
  from multiverse.llm.messages import messages_to_dict

  calls = function_calls_from_history(
      messages_to_dict(orchestrator.state.conversation_history)
  )
  assert [call["id"] for call in calls] == ["tool_123"]


def test_action_agent_invocation_returns_typed_step_and_forwards_call_type(
    orchestrator,
):
  from multiverse.execution.turn import AgentStepResult

  orchestrator.agent = MagicMock()
  history = [HumanMessage(content="hello")]
  response = AIMessage(content="done")
  orchestrator.agent.step.return_value = (response, {"function_call": False})

  step = orchestrator._invoke_action_agent(history, call_type="action_agent")

  assert isinstance(step, AgentStepResult)
  assert step.completed is True
  assert step.model_response is response
  orchestrator.agent.step.assert_called_once_with(
      history, call_type="action_agent"
  )


def test_execute_program_loop_for_st_success(orchestrator):
  """Tests the ST program loop finishing with a successful assertion."""
  # Arrange
  orchestrator.execute_model_call = MagicMock()

  # First call returns a tool call, second returns a final text response
  orchestrator.execute_model_call.side_effect = [
      (
          AIMessage(
              content="",
              tool_calls=[{"name": "mock_tool", "args": {}, "id": "tool_123"}],
          ),
          {
              "function_call": True,
              "function_responses": [
                  {"id": "tool_123", "response": "tool response"}
              ],
          },
      ),
      (AIMessage(content="Final answer."), {"function_call": False}),
  ]
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  # Act
  orchestrator.execute_program_loop_for_ST(["final_assertion_code"])

  # Assert
  assert orchestrator.execute_model_call.call_count == 2
  assert orchestrator.notebook_executor.execute_final_assertions.called
  assert orchestrator.state.final_assertion_passed is True
  assert (
      len(orchestrator.state.conversation_history) == 1
  )  # Only one ToolMessage is appended by the orchestrator logic
  assert orchestrator.state.steps == 2


# ---------------------------------------------------------------------------
# Step budget (model-invocation cap) enforcement
# ---------------------------------------------------------------------------


def test_model_calls_from_response_defaults_to_one():
  """LLM-agent responses (no model_calls key) count as one invocation."""
  # usage absent entirely (no usage_metadata attached)
  assert EvaluationOrchestrator._model_calls_from_response({}) == 1
  # usage present but no model_calls key (gemini usage_metadata shape)
  assert (
      EvaluationOrchestrator._model_calls_from_response(
          {"usage": {"total_tokens": 42}}
      )
      == 1
  )


def test_model_calls_from_response_uses_reported_count():
  """ADK / harness responses report the real internal invocation count."""
  assert (
      EvaluationOrchestrator._model_calls_from_response(
          {"usage": {"total_tokens": 9, "model_calls": 7}}
      )
      == 7
  )
  # Explicit zero (a step() that ran no model calls) is honored, not defaulted.
  assert (
      EvaluationOrchestrator._model_calls_from_response(
          {"usage": {"model_calls": 0}}
      )
      == 0
  )


def test_account_action_step_uses_shared_reported_call_count(orchestrator):
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  exceeded = orchestrator._account_action_step(
      {"usage": {"model_calls": 4}}, "test"
  )

  assert exceeded is False
  budget.add.assert_called_once_with(4)
  assert orchestrator.state.model_execution_error is None


def test_harness_step_accounting_records_count_evidence_completeness(
    orchestrator,
):
  orchestrator.config.agent_type = "harness_agent"
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator._last_action_step_completed = True
  orchestrator._account_action_step(
      {
          "usage": {
              "model_calls": 26,
              "model_calls_complete": True,
          }
      },
      "complete OpenClaw turn",
  )
  assert orchestrator._model_call_budget_evidence_complete is True

  # A later handled abort makes the cumulative count incomplete even if the
  # adapter retained a partial count. Completeness must never reset to true.
  orchestrator._last_action_step_completed = False
  orchestrator._account_action_step(
      {
          "usage": {
              "model_calls": 3,
              "model_calls_complete": False,
          }
      },
      "aborted OpenClaw turn",
  )
  assert orchestrator._model_call_budget_evidence_complete is False


def test_incomplete_harness_step_counts_only_its_appended_native_slice(
    orchestrator,
):
  """Resumed native ids cannot hide a newly recovered aborted generation."""
  orchestrator.config.agent_type = "harness_agent"
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent._last_usage = {
      "model_calls": 0,
      "model_calls_complete": False,
  }
  history = [
      HumanMessage(content="old turn"),
      AIMessage(
          content="",
          native_turn_id="reused-native-id",
          semantic_batch_index=0,
          semantic_batch_count=2,
      ),
      AIMessage(
          content="",
          native_turn_id="reused-native-id",
          semantic_batch_index=1,
          semantic_batch_count=2,
      ),
      HumanMessage(content="new turn"),
  ]

  def append_recovered_turn_then_abort(messages):
    messages.extend([
        AIMessage(
            content="partial",
            native_turn_id="reused-native-id",
            semantic_batch_index=0,
            semantic_batch_count=2,
        ),
        AIMessage(
            content="",
            native_turn_id="reused-native-id",
            semantic_batch_index=1,
            semantic_batch_count=2,
        ),
    ])
    raise UnscoredExecutionError(
        error_kind="turn_deadline",
        phase="model_call",
        detail="turn deadline exceeded: native turn persisted before abort",
    )

  orchestrator.agent.step.side_effect = append_recovered_turn_then_abort
  step = orchestrator._invoke_action_agent(history)

  assert step.completed is False
  # Counting whole-history after minus before would be zero because the native
  # id was reused. Normalizing only the appended slice preserves this turn.
  assert orchestrator._last_harness_history_model_call_delta == 1
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget
  orchestrator._account_action_step(step.response, "ST aborted harness")
  budget.add.assert_called_once_with(1)


def test_returned_incomplete_harness_step_proves_at_least_one_call(
    orchestrator,
):
  orchestrator.config.agent_type = "harness_agent"
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent.step.return_value = (
      AIMessage(content="answer"),
      {
          "usage": {
              "model_calls": 0,
              "model_calls_complete": False,
          }
      },
  )
  step = orchestrator._invoke_action_agent([HumanMessage(content="go")])
  assert step.completed is True

  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget
  orchestrator._account_action_step(step.response, "returned harness")

  budget.add.assert_called_once_with(1)
  assert orchestrator._model_call_budget_evidence_complete is False


def test_aborted_incomplete_zero_harness_step_does_not_invent_a_call(
    orchestrator,
):
  orchestrator.config.agent_type = "harness_agent"
  orchestrator._last_action_step_completed = False
  orchestrator._last_harness_history_model_call_delta = 0
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator._account_action_step(
      {"usage": {"model_calls": 0, "model_calls_complete": False}},
      "aborted before observable progress",
  )

  budget.add.assert_called_once_with(0)
  assert orchestrator._model_call_budget_evidence_complete is False


def test_complete_harness_step_keeps_exact_adapter_count(orchestrator):
  orchestrator.config.agent_type = "harness_agent"
  orchestrator._last_action_step_completed = True
  # A reconciled history can contain more scorer-visible entries than native
  # generations (and OpenHands can duplicate a terminal finish action). Exact
  # adapter accounting must remain authoritative for a completed step.
  orchestrator._last_harness_history_model_call_delta = 9
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator._account_action_step(
      {"usage": {"model_calls": 4, "model_calls_complete": True}},
      "completed harness",
  )

  budget.add.assert_called_once_with(4)
  assert orchestrator._model_call_budget_evidence_complete is True


def test_cumulative_harness_accounting_combines_exact_and_recovered_steps(
    orchestrator,
):
  """A later abort cannot make publication reinterpret prior wrappers."""
  from multiverse.execution.engine import resolve_number_of_model_calls

  orchestrator.config.agent_type = "harness_agent"
  budget = MagicMock()
  budget.used = 0
  budget.over.return_value = False

  def accumulate(value):
    budget.used += value

  budget.add.side_effect = accumulate
  orchestrator._model_call_budget = budget

  # Each completed one-tool harness turn took two real generations: one tool
  # call and one terminal answer. Its exact adapter count is authoritative,
  # irrespective of how those generations were projected into history.
  for _ in range(2):
    orchestrator._last_action_step_completed = True
    orchestrator._last_harness_history_model_call_delta = 1
    orchestrator._account_action_step(
        {"usage": {"model_calls": 2, "model_calls_complete": True}},
        "completed harness turn",
    )

  # The third turn aborted after one native generation persisted. No outer
  # response exists, so the per-step history slice supplies the lower bound.
  orchestrator._last_action_step_completed = False
  orchestrator._last_harness_history_model_call_delta = 1
  orchestrator._account_action_step(
      {"usage": {"model_calls": 0, "model_calls_complete": False}},
      "aborted harness turn",
  )

  assert budget.used == 5
  assert budget.add.call_args_list == [call(2), call(2), call(1)]
  # Publication trusts the already-folded per-step budget; it does not run a
  # second whole-history max that could reinterpret duplicated/projection AI.
  assert resolve_number_of_model_calls(budget.used, 99) == 5


def test_aborted_native_resync_folds_step_history_into_budget(
    orchestrator,
):
  """Persisted native calls cannot exclude one killed before persistence."""
  orchestrator.config.agent_type = "harness_agent"
  orchestrator._last_action_step_completed = False
  orchestrator._last_harness_history_model_call_delta = 5
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator._account_action_step(
      {
          "usage": {
              "model_calls": 3,
              # A native reader may enumerate three persisted calls exactly,
              # but the enclosing harness send did not complete.
              "model_calls_complete": True,
          }
      },
      "aborted native resync",
  )

  assert orchestrator._model_call_budget_evidence_complete is False
  budget.add.assert_called_once_with(5)


def test_pre_provider_exact_zero_abort_preserves_cumulative_exact_count(
    orchestrator,
):
  """A failed capacity/preflight gate cannot add or hide model calls."""
  orchestrator.config.agent_type = "harness_agent"
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator._last_action_step_completed = True
  orchestrator._account_action_step(
      {"usage": {"model_calls": 7, "model_calls_complete": True}},
      "completed turn",
  )
  orchestrator._last_action_step_completed = False
  orchestrator._account_action_step(
      {"usage": {"model_calls": 0, "model_calls_complete": True}},
      "capacity failed before provider",
  )

  assert budget.add.call_args_list == [call(7), call(0)]
  assert orchestrator._model_call_budget_evidence_complete is True


def test_typed_pre_provider_harness_failure_accounts_zero_not_default_one(
    orchestrator,
):
  orchestrator.config.agent_type = "harness_agent"
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent._last_usage = {
      "input_tokens": 0,
      "output_tokens": 0,
      "total_tokens": 0,
      "model_calls": 0,
      "model_calls_complete": True,
  }
  orchestrator.agent.step.side_effect = SetupInfrastructureError(
      error_kind="local_preflight",
      phase="harness_setup",
      detail="failed before provider invocation",
  )
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  step = orchestrator._invoke_action_agent([HumanMessage(content="hello")])
  assert step.completed is False
  orchestrator._account_action_step(step.response, "pre-provider failure")

  budget.add.assert_called_once_with(0)
  assert orchestrator._model_call_budget_evidence_complete is True
  assert orchestrator.state.failure_disposition["disposition"] == "setup_infra"


def test_mt_harness_abort_accounts_stashed_usage_without_fake_ai(orchestrator):
  """MT must retain abort-path adapter usage even when no response completed."""
  orchestrator.config.agent_type = "harness_agent"
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent._last_usage = {
      "input_tokens": 100,
      "output_tokens": 20,
      "total_tokens": 120,
      "model_calls": 7,
      "model_calls_complete": False,
  }
  orchestrator.agent.step.side_effect = UnscoredExecutionError(
      error_kind="turn_deadline",
      phase="model_call",
      detail="turn deadline exceeded: adapter stopped after progress",
  )
  user_message = HumanMessage(content="continue")
  orchestrator.state.action_agent_history = [user_message]
  orchestrator.state.conversation_history = [user_message]
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator.execute_steps_for_action_agent()

  budget.add.assert_called_once_with(7)
  assert orchestrator._model_call_budget_evidence_complete is False
  assert "turn deadline exceeded" in orchestrator.state.model_execution_error
  assert orchestrator.state.conversation_history == [user_message]


def test_mt_harness_abort_uses_recovered_native_history_lower_bound(
    orchestrator,
):
  orchestrator.config.agent_type = "harness_agent"
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent._last_usage = {
      "model_calls": 0,
      "model_calls_complete": False,
  }

  def recover_two_turns_then_abort(messages, *, call_type):
    assert call_type == "action_agent"
    messages.extend([
        AIMessage(content="native generation one"),
        AIMessage(content="native generation two"),
    ])
    raise UnscoredExecutionError(
        error_kind="turn_deadline",
        phase="model_call",
        detail="turn deadline exceeded: two native turns persisted",
    )

  orchestrator.agent.step.side_effect = recover_two_turns_then_abort
  user_message = HumanMessage(content="continue")
  orchestrator.state.action_agent_history = [user_message]
  orchestrator.state.conversation_history = [user_message]
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator.execute_steps_for_action_agent()

  budget.add.assert_called_once_with(2)
  assert orchestrator._model_call_budget_evidence_complete is False
  # The native audit trail is mirrored, but no synthetic empty outer response
  # is persisted for the failed turn.
  assert len(orchestrator.state.conversation_history) == 3
  assert all(
      message.content
      for message in orchestrator.state.conversation_history
      if isinstance(message, AIMessage)
  )


def test_mt_adk_abort_accounts_completed_usage_events(orchestrator):
  orchestrator.config.agent_type = "adk_agent"
  orchestrator.agent = MagicMock(spec=AdkActionAgent)
  orchestrator.agent._last_usage = {
      "input_tokens": 10,
      "output_tokens": 2,
      "total_tokens": 12,
      "model_calls": 2,
      "model_calls_complete": False,
  }
  orchestrator.agent.step.side_effect = UnscoredExecutionError(
      error_kind="turn_deadline",
      phase="model_call",
      detail="turn deadline exceeded: ADK stopped after progress",
  )
  user_message = HumanMessage(content="continue")
  orchestrator.state.action_agent_history = [user_message]
  orchestrator.state.conversation_history = [user_message]
  budget = MagicMock()
  budget.over.return_value = False
  orchestrator._model_call_budget = budget

  orchestrator.execute_steps_for_action_agent()

  budget.add.assert_called_once_with(2)
  assert orchestrator._model_call_budget_evidence_complete is False
  assert orchestrator.state.conversation_history == [user_message]


def test_agent_last_usage_preserves_exact_zero(orchestrator):
  """A pre-provider harness failure must not fabricate one model call."""
  orchestrator.agent = MagicMock()
  orchestrator.agent._last_usage = {
      "input_tokens": 0,
      "output_tokens": 0,
      "total_tokens": 0,
      "model_calls": 0,
      "model_calls_complete": True,
  }

  response = orchestrator._agent_last_usage_response()

  assert response["usage"]["model_calls"] == 0
  assert response["usage"]["model_calls_complete"] is True
  assert orchestrator._model_calls_from_response(response) == 0


@pytest.mark.parametrize(
    ("terminal_error", "disposition", "usage"),
    [
        (
            "call_log_reset_unavailable",
            "transient_infra",
            {"model_calls": 0, "model_calls_complete": True},
        ),
        (
            "provider connection failed",
            "transient_infra",
            {"model_calls": 17, "model_calls_complete": False},
        ),
        (
            "turn deadline exceeded: OpenClaw remained active",
            None,
            {"model_calls": 321, "model_calls_complete": False},
        ),
        (
            "OpenClaw model-call budget exceeded (budget: 320, used: 321)",
            None,
            {"model_calls": 321, "model_calls_complete": False},
        ),
    ],
)
def test_abort_accounting_preserves_existing_terminal_cause(
    orchestrator, terminal_error, disposition, usage
):
  """Post-hoc accounting cannot contradict the adapter's terminal cause."""
  orchestrator.config.agent_type = "harness_agent"
  orchestrator._last_action_step_completed = False
  orchestrator.state.model_execution_error = terminal_error
  orchestrator.state.failure_disposition = disposition
  budget = MagicMock()
  budget.over.return_value = True
  orchestrator._model_call_budget = budget

  exceeded = orchestrator._account_action_step({"usage": usage}, "abort")

  assert exceeded is False
  budget.add.assert_called_once_with(usage["model_calls"])
  assert orchestrator.state.model_execution_error == terminal_error
  assert orchestrator.state.failure_disposition == disposition


def test_finish_with_final_assertions_skips_unscored_terminal_outcomes(
    orchestrator,
):
  orchestrator._run_final_assertion_check = MagicMock()

  # A scoreable malformed/json failure still needs the task assertion verdict.
  orchestrator.state.model_execution_error = "ordinary agent failure"
  orchestrator._finish_with_final_assertions(["assertion"])
  orchestrator._run_final_assertion_check.assert_called_once()

  orchestrator._run_final_assertion_check.reset_mock()
  orchestrator.state.failure_disposition = {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
  }
  orchestrator._finish_with_final_assertions(["assertion"])
  orchestrator._run_final_assertion_check.assert_not_called()

  orchestrator.state.failure_disposition = None
  orchestrator.state.execution_failure = UnscoredExecutionError(
      error_kind="terminal_state_unknown",
      phase="model_call",
      detail="no scoreable terminal state",
  )
  orchestrator._finish_with_final_assertions(["assertion"])
  orchestrator._run_final_assertion_check.assert_not_called()

  orchestrator.state.execution_failure = None
  orchestrator.state.model_execution_error = "model-call budget exceeded"
  orchestrator._finish_with_final_assertions(["assertion"])
  orchestrator._run_final_assertion_check.assert_not_called()


def test_execute_program_loop_for_st_model_call_budget_exceeded(orchestrator):
  """ST loop force-fails (skips final assertions) when the LLM agent exceeds
  the per-task model-invocation budget."""
  orchestrator.config.max_model_calls_allowed = 2
  orchestrator.execute_model_call = MagicMock()
  # Never terminates on its own (always emits a tool call); only the step
  # budget can stop it. No usage key → one invocation per call.
  orchestrator.execute_model_call.return_value = (
      AIMessage(
          content="",
          tool_calls=[{"name": "mock_tool", "args": {}, "id": "t"}],
      ),
      {
          "function_call": True,
          "function_responses": [{"id": "t", "response": "r"}],
      },
  )

  orchestrator.execute_program_loop_for_ST(["final_assertion_code"])

  # budget=2, over() is `used > 2`: calls at used 1,2,3 — the third trips the
  # post-hoc over() check, so 3 invocations happen then the loop force-fails.
  assert orchestrator.execute_model_call.call_count == 3
  assert "model-call budget exceeded" in str(
      orchestrator.state.model_execution_error
  )
  # Final assertions are skipped on budget overage → run is a real failure.
  orchestrator.notebook_executor.execute_final_assertions.assert_not_called()
  assert orchestrator.state.final_assertion_passed is False
  assert orchestrator._model_call_budget.used == 3


@pytest.mark.parametrize(
    "archived_error",
    (
        "OpenHands model-call budget exceeded (budget: 320, used: 321)",
        "action_agent model-call budget exceeded (budget: 320, used: 322)",
    ),
)
def test_july31_exact_model_call_budget_records_remain_scored(
    orchestrator, archived_error
):
  """Model-call budget exhaustion remains in the scored denominator."""
  orchestrator.initial_conversation_history = [
      {"role": "human", "content": "task"}
  ]
  orchestrator.state.conversation_history = [
      HumanMessage(content="task"),
      AIMessage(content="partial answer"),
  ]

  def record_archived_budget(*_args, **_kwargs):
    orchestrator.state.model_execution_error = archived_error

  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=([], [], False, None, None),
      ),
      patch.object(orchestrator, "_initialize_from_conversation_history"),
      patch.object(
          orchestrator,
          "execute_program_loop_for_ST",
          side_effect=record_archived_budget,
      ),
      patch("multiverse.execution.engine.watchdog.start", return_value=False),
  ):
    record = orchestrator.run_evaluation("gemini-1.5-pro").to_dict()

  assert record["termination_error"] == archived_error
  assert record["termination_reason"] == "model_call_budget"
  assert record.get("skipped") is not True
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.execution_failure is None


def test_execute_program_loop_for_st_within_model_call_budget_completes(
    orchestrator,
):
  """A run that finishes inside the model-call budget is unaffected by it."""
  orchestrator.config.max_model_calls_allowed = 60
  orchestrator.execute_model_call = MagicMock()
  orchestrator.execute_model_call.side_effect = [
      (
          AIMessage(
              content="",
              tool_calls=[{"name": "mock_tool", "args": {}, "id": "t"}],
          ),
          {
              "function_call": True,
              "function_responses": [{"id": "t", "response": "r"}],
          },
      ),
      (AIMessage(content="Final answer."), {"function_call": False}),
  ]
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  orchestrator.execute_program_loop_for_ST(["final_assertion_code"])

  assert orchestrator.execute_model_call.call_count == 2
  assert orchestrator.state.final_assertion_passed is True
  # Both invocations (the tool-calling turn and the final text turn) counted.
  assert orchestrator._model_call_budget.used == 2


def test_execute_program_loop_for_mt_success(orchestrator):
  """Tests the MT program loop with a simple two-turn conversation."""
  # Arrange
  orchestrator.execute_steps_for_user_simulation_agent = MagicMock()
  orchestrator.execute_steps_for_action_agent = MagicMock()
  orchestrator.initialize_action_agent_interaction = MagicMock()

  # First turn uses raw query_text directly (no user sim LLM call)
  orchestrator.MT_configuration = {
      "query_text": "First user turn",
      "additional_data": "extra data",
  }

  # Second turn: user sim LLM returns None to end conversation
  orchestrator.execute_steps_for_user_simulation_agent.side_effect = [
      None,
  ]
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  # Act
  orchestrator.execute_program_loop_for_MT(
      "additional_data", ["final_assertion_code"], None, None
  )

  # Assert
  # User sim LLM is only called for subsequent turns (not first turn)
  assert orchestrator.execute_steps_for_user_simulation_agent.call_count == 1
  orchestrator.initialize_action_agent_interaction.assert_called_once()
  orchestrator.execute_steps_for_action_agent.assert_called_once()
  orchestrator.notebook_executor.execute_final_assertions.assert_called_once()
  assert orchestrator.state.final_assertion_passed is True


def test_execute_steps_for_user_simulation_agent(orchestrator):
  """Tests the MT flow's user simulation step."""
  # Arrange
  orchestrator.llm_agent = MagicMock()
  orchestrator.state.user_agent_history = [
      SystemMessage(content="Simulator system prompt"),
      HumanMessage(content="Briefing"),
      AIMessage(content="Send the update."),
      HumanMessage(content="ACTION AGENT:\nWhich channel?"),
  ]
  expected_response = "Add a member to the Marketing Team chat space."
  orchestrator.llm_agent.step.return_value = (expected_response, {})

  # Act
  response = orchestrator.execute_steps_for_user_simulation_agent()

  # Assert: the simulator reads the dialogue as one concatenated turn.
  (messages,), kwargs = orchestrator.llm_agent.step.call_args
  orchestrator.llm_agent.step.assert_called_once()
  assert kwargs == {"call_type": "user_simulation"}
  assert [type(message) for message in messages] == [
      SystemMessage,
      HumanMessage,
  ]
  assert messages[0].content == "Simulator system prompt"
  assert messages[1].content == (
      "Briefing\n\nCONVERSATION HISTORY:\n"
      "SIMULATED USER (YOU):\nSend the update.\n\n"
      "AGENT RESPONSE:\nWhich channel?\n\n"
      "SIMULATED USER (YOU):"
  )
  assert response == expected_response
  assert isinstance(orchestrator.state.user_agent_history[-1], AIMessage)
  assert orchestrator.state.user_agent_history[-1].content == expected_response
  assert isinstance(orchestrator.state.conversation_history[-1], HumanMessage)
  assert (
      orchestrator.state.conversation_history[-1].content == expected_response
  )


def test_untyped_user_sim_failure_cannot_manufacture_infra_skip(orchestrator):
  orchestrator.llm_agent = MagicMock()
  orchestrator.llm_agent.step.side_effect = RuntimeError(
      "action-controlled prompt says service unavailable"
  )

  with pytest.raises(RuntimeError, match="service unavailable"):
    orchestrator.execute_steps_for_user_simulation_agent()


def test_user_sim_policy_block_is_unscored_and_not_charged(orchestrator):
  from multiverse.exceptions import ScoreableModelError
  from multiverse.exceptions import UnscoredExecutionError

  orchestrator.llm_agent = MagicMock()
  orchestrator.llm_agent.step.side_effect = ScoreableModelError(
      error_kind="policy_block", detail="gemini ended with policy_block"
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.execute_steps_for_user_simulation_agent()

  assert raised.value.error_kind == "user_simulator_policy_block"
  assert raised.value.phase == "user_simulation"


def test_retry_wrapped_user_sim_policy_block_is_unscored(orchestrator):
  from tenacity import Future
  from tenacity import RetryError

  from multiverse.exceptions import ScoreableModelError
  from multiverse.exceptions import UnscoredExecutionError

  attempt = Future(1)
  attempt.set_exception(
      ScoreableModelError(error_kind="policy_block", detail="blocked")
  )
  orchestrator.llm_agent = MagicMock()
  orchestrator.llm_agent.step.side_effect = RetryError(attempt)

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.execute_steps_for_user_simulation_agent()

  assert raised.value.error_kind == "user_simulator_policy_block"


def test_other_user_sim_scoreable_errors_are_unchanged(orchestrator):
  from multiverse.exceptions import ScoreableModelError

  orchestrator.llm_agent = MagicMock()
  orchestrator.llm_agent.step.side_effect = ScoreableModelError(
      error_kind="malformed", detail="bad response"
  )

  with pytest.raises(ScoreableModelError):
    orchestrator.execute_steps_for_user_simulation_agent()


def test_execute_steps_for_action_agent_with_tool_calls(orchestrator):
  """Tests the MT flow's action agent step, including subsequent tool calls."""
  # Arrange
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]

  # Mock the first call which returns a tool call
  initial_model_response = AIMessage(
      content="",
      tool_calls=[
          {"name": "gridwell_chat_list_spaces", "args": {}, "id": "call_1"}
      ],
  )
  initial_response = {
      "function_call": True,
      "function_responses": [{
          "function_name": "gridwell_chat_list_spaces",
          "id": "call_1",
          "response": "{'spaces': []}",
          "status": "success",
      }],
  }

  # Mock the second call (after processing the first tool's response) which returns the final text
  final_model_response = AIMessage(content="Final response.")
  final_response = {"function_call": False}

  orchestrator.agent.step.side_effect = [
      (initial_model_response, initial_response),
      (final_model_response, final_response),
  ]

  # Act
  orchestrator.execute_steps_for_action_agent()

  # Assert
  assert orchestrator.agent.step.call_count == 2
  calls = orchestrator.agent.step.call_args_list

  # Check the first call to the agent
  assert calls[0].args[0] == orchestrator.state.action_agent_history
  assert calls[0].kwargs["call_type"] == "action_agent"

  # Check the second call to the agent
  history_for_second_call = calls[1].args[0]
  # The implementation appends the final AIMessage to the history list reference
  # before the test assertion can run. Therefore, we check the second-to-last
  # item to verify the state at the time of the call.
  assert isinstance(history_for_second_call[-2], ToolMessage)
  assert history_for_second_call[-2].tool_call_id == "call_1"
  assert calls[1].kwargs["call_type"] == "function_response"

  # Check final state
  assert (
      orchestrator.state.action_agent_history[-1].content == "Final response."
  )
  assert (
      orchestrator.state.conversation_history[-1].content == "Final response."
  )


def test_mt_harness_model_call_abort_is_scored_not_skipped(orchestrator):
  """Regression: a harness-raised RuntimeError in the MT action-agent step
  ("model-call budget exceeded") must be RECORDED on
  model_execution_error — a scored real-agent-failure — NOT re-raised and left
  to escape to main.py as an OUTPUT_SKIPPED sample. The ST path
  (execute_model_call) already catches RuntimeError this way; this guards that
  the MT path stays consistent (it was missing the handler, so MT harness
  model-call failures were wrongly skipped/excluded from the benchmark)."""
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  orchestrator.agent.step.side_effect = RuntimeError(
      "OpenCode model-call budget exceeded (budget: 100, used: 200)"
  )

  # Must NOT raise (would escape to main.py -> OUTPUT_SKIPPED).
  orchestrator.execute_steps_for_action_agent()

  assert orchestrator.state.model_execution_error is not None
  assert (
      "model-call budget exceeded" in orchestrator.state.model_execution_error
  )


def test_mt_active_harness_turn_deadline_is_unscored(orchestrator):
  """A source-owned deadline is retained as a retryable execution error."""
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  orchestrator.agent.step.side_effect = UnscoredExecutionError(
      error_kind="turn_deadline",
      phase="model_call",
      detail="turn deadline exceeded: OpenHands remained active at 7200s",
  )

  orchestrator.execute_steps_for_action_agent()

  assert orchestrator.state.model_execution_error is not None
  assert "turn deadline exceeded" in orchestrator.state.model_execution_error
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.execution_failure.unresolved_failure_record() == {
      "error_kind": "turn_deadline",
      "phase": "model_call",
  }


def test_july31_exact_opencode_7200s_deadline_remains_unscored(orchestrator):
  """The archived OpenCode deadline is retryable, never a model score."""
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  archived_detail = "OpenCode turn exceeded 7200s"
  orchestrator.agent.step.side_effect = UnscoredExecutionError(
      error_kind="turn_deadline",
      phase="opencode",
      detail=archived_detail,
  )

  orchestrator.execute_steps_for_action_agent()

  assert archived_detail in orchestrator.state.model_execution_error
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.execution_failure.unresolved_failure_record() == {
      "error_kind": "turn_deadline",
      "phase": "opencode",
  }


def test_mt_ambiguous_harness_turn_deadline_is_recorded_unscored(orchestrator):
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  orchestrator.agent.step.side_effect = HarnessInternalError(
      harness="openhands", error_kind="turn_deadline_no_progress"
  )

  orchestrator.execute_steps_for_action_agent()

  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.execution_failure.unresolved_failure_record() == {
      "error_kind": "turn_deadline_no_progress",
      "phase": "openhands_harness",
  }


def test_mt_untyped_timeout_text_is_not_trusted_as_infra(orchestrator):
  """Arbitrary exception prose cannot remove a task from the denominator."""
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="..."),
      HumanMessage(content="..."),
  ]
  orchestrator.agent.step.side_effect = RuntimeError(
      "OpenHands execution timed out"
  )

  with pytest.raises(RuntimeError, match="execution timed out"):
    orchestrator.execute_steps_for_action_agent()


def test_extract_final_response_text_st(orchestrator):
  """ST: the agent's final response is the last AI message in conversation history."""
  orchestrator.is_multiturn_sample = False
  orchestrator.state.conversation_history = [
      HumanMessage(content="Is it X?"),
      AIMessage(content="Candidate response"),
  ]

  assert orchestrator._extract_final_response_text() == "Candidate response"


def test_extract_final_response_text_mt_uses_action_agent_history(orchestrator):
  """MT: the final response is the last AI message in the action-agent history."""
  orchestrator.is_multiturn_sample = True
  orchestrator.state.action_agent_history = [
      HumanMessage(content="turn"),
      AIMessage(content="MT candidate"),
  ]

  assert orchestrator._extract_final_response_text() == "MT candidate"


def test_final_response_normal_terminal_uses_exact_last_action_message(
    orchestrator,
):
  orchestrator.is_multiturn_sample = False
  orchestrator.state.conversation_history = [
      AIMessage(
          content="earlier",
          terminal_outcome={"source": "gemini", "status": "safety"},
      ),
      HumanMessage(content="try again"),
      AIMessage(
          content="",
          terminal_outcome={"source": "gemini", "status": "stop"},
      ),
  ]

  assert orchestrator._final_response_has_normal_terminal_outcome() is True


def test_final_response_without_trusted_terminal_is_not_proven_normal(
    orchestrator,
):
  orchestrator.is_multiturn_sample = False
  orchestrator.state.conversation_history = [AIMessage(content="")]

  assert orchestrator._final_response_has_normal_terminal_outcome() is False


def _run_with_empty_final_response(orchestrator, terminal_record):
  orchestrator.initial_conversation_history = [
      {"role": "human", "content": "x"}
  ]
  orchestrator.state.conversation_history = [
      HumanMessage(content="x"),
      AIMessage(content="", terminal_outcome=terminal_record),
  ]
  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=([], [], False, None, None),
      ),
      patch.object(orchestrator, "_initialize_from_conversation_history"),
      patch.object(orchestrator, "execute_program_loop_for_ST"),
      patch("multiverse.execution.engine.watchdog.start", return_value=False),
  ):
    return orchestrator.run_evaluation("gemini-1.5-pro")


def test_proven_normal_empty_final_response_is_scoreable_malformed(
    orchestrator,
):
  record = _run_with_empty_final_response(
      orchestrator, {"source": "gemini", "status": "stop"}
  )

  assert record.to_dict()["termination_reason"] == "malformed"
  assert orchestrator.state.execution_failure is None


def test_proven_normal_opencode_empty_response_is_scoreable_malformed(
    orchestrator,
):
  record = _run_with_empty_final_response(
      orchestrator, {"source": "opencode", "status": "completed"}
  )

  assert record.to_dict()["termination_reason"] == "malformed"
  assert orchestrator.state.execution_failure is None


def test_unproven_empty_final_response_remains_unresolved(orchestrator):
  with pytest.raises(UnscoredExecutionError) as raised:
    _run_with_empty_final_response(orchestrator, None)

  assert raised.value.error_kind == "empty_final_response"


def _run_with_recorded_terminal_and_post_failure(
    orchestrator, terminal, post_failure
):
  orchestrator.ST_configuration = {"initial_prompt": "task"}
  orchestrator.state.conversation_history = [
      HumanMessage(content="task"),
      AIMessage(content="partial response"),
  ]

  def record_terminal(*_args, **_kwargs):
    orchestrator.state.model_execution_error = str(terminal)
    if isinstance(terminal, UnscoredExecutionError):
      orchestrator.state.execution_failure = terminal
    else:
      orchestrator.state.failure_disposition = terminal.disposition_record()
      orchestrator.state.failure_disposition_exception = terminal

  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=([], [], False, None, None),
      ),
      patch.object(orchestrator, "initialize_chat_history"),
      patch.object(
          orchestrator,
          "execute_program_loop_for_ST",
          side_effect=record_terminal,
      ),
      patch.object(orchestrator, "finalize_execution_record"),
      patch.object(
          orchestrator,
          "_freeze_final_db_state",
          side_effect=post_failure,
      ),
      patch("multiverse.execution.engine.watchdog.start", return_value=False),
  ):
    orchestrator.run_evaluation("gemini-1.5-pro")


def test_post_loop_state_fetch_cannot_mask_unresolved_terminal(orchestrator):
  terminal = UnscoredExecutionError(
      error_kind="terminal_state_unknown",
      phase="model_call",
      detail="source did not prove a terminal state",
  )
  secondary = TransientInfrastructureError(
      error_kind="state_fetch_transport",
      phase="final_state",
      detail="secondary control timeout",
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    _run_with_recorded_terminal_and_post_failure(
        orchestrator, terminal, secondary
    )

  assert raised.value is terminal
  assert raised.value.__cause__ is secondary


def test_post_loop_state_fetch_cannot_mask_setup_terminal(orchestrator):
  terminal = SetupInfrastructureError(
      error_kind="authentication",
      phase="model_call",
      detail="provider rejected configured credentials",
      http_status=401,
  )
  secondary = TransientInfrastructureError(
      error_kind="state_fetch_transport",
      phase="final_state",
      detail="secondary control timeout",
  )

  with pytest.raises(SetupInfrastructureError) as raised:
    _run_with_recorded_terminal_and_post_failure(
        orchestrator, terminal, secondary
    )

  assert raised.value is terminal
  assert raised.value.__cause__ is secondary


def test_post_loop_failure_does_not_replace_primary_action_cause(orchestrator):
  action_cause = ValueError("actual action failure")
  terminal = UnscoredExecutionError(
      error_kind="terminal_state_unknown",
      phase="model_call",
      detail="source did not prove a terminal state",
  )
  terminal.__cause__ = action_cause
  secondary = TransientInfrastructureError(
      error_kind="state_fetch_transport",
      phase="final_state",
      detail="secondary control timeout",
  )

  with pytest.raises(UnscoredExecutionError) as raised:
    _run_with_recorded_terminal_and_post_failure(
        orchestrator, terminal, secondary
    )

  assert raised.value is terminal
  assert raised.value.__cause__ is action_cause


def test_security_seal_still_overrides_recorded_unresolved(orchestrator):
  from multiverse.exceptions import HarnessSecurityError

  terminal = UnscoredExecutionError(
      error_kind="terminal_state_unknown",
      phase="model_call",
      detail="source did not prove a terminal state",
  )
  security = HarnessSecurityError("terminal_seal_invalid")
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent.seal_inference.side_effect = security
  orchestrator.state.conversation_history = [HumanMessage(content="task")]
  orchestrator.ST_configuration = {"initial_prompt": "task"}

  def record_terminal(*_args, **_kwargs):
    orchestrator.state.model_execution_error = str(terminal)
    orchestrator.state.execution_failure = terminal

  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=([], [], False, None, None),
      ),
      patch.object(orchestrator, "initialize_chat_history"),
      patch.object(
          orchestrator,
          "execute_program_loop_for_ST",
          side_effect=record_terminal,
      ),
      patch("multiverse.execution.engine.watchdog.start", return_value=False),
  ):
    with pytest.raises(HarnessSecurityError) as raised:
      orchestrator.run_evaluation("gemini-1.5-pro")

  assert raised.value is security


def test_execute_program_loop_for_st_assertion_fails(orchestrator):
  """Tests the ST program loop when the final assertion fails."""
  # Arrange
  orchestrator.execute_model_call = MagicMock(
      return_value=(
          AIMessage(content="Final answer."),
          {"function_call": False},
      )
  )
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      False,
      "Assertion failed",
      42,
  )

  # Act
  orchestrator.execute_program_loop_for_ST(["final_assertion_code"])

  # Assert
  orchestrator.execute_model_call.assert_called_once()
  orchestrator.notebook_executor.execute_final_assertions.assert_called_once_with(
      ["final_assertion_code"]
  )
  assert orchestrator.state.final_assertion_passed is False
  assert "Assertion failed" in orchestrator.state.final_assertion_errors


def test_finalize_execution_record_populates_canonical_model_logs(orchestrator):
  from multiverse.execution.evaluation_state import evaluation_data

  orchestrator.state.conversation_history = [HumanMessage(content="hi")]
  orchestrator.state.program_execution = 1

  history = orchestrator.finalize_execution_record()

  assert evaluation_data["model_logs"] is history
  assert history[0]["type"] == "human"
  assert history[-1]["no_of_executions"] == 1


def test_finalize_execution_record_uses_unfrozen_agent_duration(orchestrator):
  """Frozen task time must not make a multi-minute run display as zero."""
  orchestrator.state.conversation_history = [HumanMessage(content="hi")]
  orchestrator._agent_timer = SimpleNamespace(elapsed=197.4)

  with freeze_time("2026-04-01T12:49:00Z"):
    orchestrator.state.start_time = time.time()
    orchestrator.state.end_time = time.time()
    assert orchestrator.state.get_elapsed_time() == "00:00 minutes"
    history = orchestrator.finalize_execution_record()

  assert history[-1]["time_taken"] == "03:17 minutes"


def test_finalize_execution_record_appends_error_marker_when_aborted(
    orchestrator,
):
  """When model_execution_error is set (timeout / model-call cap / harness
  RuntimeError), finalization appends a `system`-typed marker to the saved
  trajectory so the viewer surfaces the abort reason inline."""
  orchestrator.state.conversation_history = [
      HumanMessage(content="hi"),
      AIMessage(content="working on it"),
  ]
  orchestrator.state.program_execution = 1
  orchestrator.config.model_name = "test_model"
  orchestrator.state.model_execution_error = "OpenCode execution timed out"

  saved_data = orchestrator.finalize_execution_record()

  # `data` is history + result_obj; marker sits between the trajectory and
  # the trailing summary record.
  marker = saved_data[-2]
  assert marker["type"] == "system"
  assert "[run aborted]" in marker["data"]["content"]
  assert "OpenCode execution timed out" in marker["data"]["content"]
  # Sanity: a successful run gets no marker.
  assert saved_data[-1].get("other_errors") == "OpenCode execution timed out"


def test_finalize_execution_record_no_error_marker_on_success(
    orchestrator,
):
  """Successful runs (no model_execution_error) do not get the marker."""
  orchestrator.state.conversation_history = [
      HumanMessage(content="hi"),
      AIMessage(content="done"),
  ]
  orchestrator.state.program_execution = 1
  orchestrator.config.model_name = "test_model"
  orchestrator.state.model_execution_error = None

  saved_data = orchestrator.finalize_execution_record()

  # No system marker — only the original 2 messages + the trailing summary.
  assert len(saved_data) == 3
  assert not any(
      isinstance(m, dict)
      and m.get("type") == "system"
      and "[run aborted]" in (m.get("data", {}).get("content", "") or "")
      for m in saved_data
  )


# ---------------------------------------------------------------------------
# Fixtures for replay-with-hints tests
# ---------------------------------------------------------------------------


@pytest.fixture
def mt_orchestrator():
  """Fixture to create an orchestrator configured for multi-turn."""
  config = EvaluationConfig(model_name="gemini-1.5-pro", agent_type="llm_agent")
  orc = EvaluationOrchestrator(config, "test_dataset", "gemini-1.5-pro")
  orc.notebook_executor = MagicMock()
  orc.is_multiturn_sample = True
  orc.MT_configuration = {
      "user_agent_system_instruction": "Simulator system prompt",
      "formatted_user_agent_initial_prompt": "Initial MT prompt",
      "additional_data": "extra data",
  }
  return orc


def _make_history_dicts(*types_and_contents):
  """Helper: produce a list of message dicts from (type, content) pairs."""
  result = []
  for msg_type, content in types_and_contents:
    data = {"content": content}
    if msg_type == "ai":
      data["tool_calls"] = []
    result.append({"type": msg_type, "data": data})
  return result


# ---------------------------------------------------------------------------
# B. _initialize_from_conversation_history tests
# ---------------------------------------------------------------------------


def test_init_from_history_st_mode(orchestrator):
  """ST mode: sets conversation_history, does NOT touch action_agent or resumed flag."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = _make_history_dicts(
      ("system", "sys prompt"),
      ("human", "user query"),
      ("ai", "model response"),
  )

  orchestrator._initialize_from_conversation_history(modules=[])

  assert len(orchestrator.state.conversation_history) == 3
  assert isinstance(orchestrator.state.conversation_history[0], SystemMessage)
  assert isinstance(orchestrator.state.conversation_history[1], HumanMessage)
  assert isinstance(orchestrator.state.conversation_history[2], AIMessage)
  # ST mode should NOT set MT-specific state
  assert orchestrator.state.action_agent_history == []
  assert orchestrator.state.user_agent_history == []
  assert orchestrator.state.resumed_from_history is False


def test_init_from_history_mt_mode(mt_orchestrator):
  """MT mode: sets conversation + action history, calls reconstruct, sets resumed flag."""
  mt_orchestrator.initial_conversation_history = _make_history_dicts(
      ("system", "sys prompt"),
      ("human", "user query"),
      ("ai", "model response"),
  )

  with patch.object(
      mt_orchestrator, "_reconstruct_user_agent_history_from_conversation"
  ) as mock_reconstruct:
    mt_orchestrator._initialize_from_conversation_history(modules=[])

  assert len(mt_orchestrator.state.conversation_history) == 3
  assert len(mt_orchestrator.state.action_agent_history) == 3
  mock_reconstruct.assert_called_once()
  assert mt_orchestrator.state.resumed_from_history is True


def test_init_from_history_rejects_invalid_types(orchestrator):
  """Silently dropping unknown records can change replay semantics."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = [
      {"type": "system", "data": {"content": "sys"}},
      {"type": "execution_result", "data": {"content": "should be filtered"}},
      {"type": "human", "data": {"content": "query"}},
      {"type": "unknown_stuff", "data": {"content": "also filtered"}},
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator._initialize_from_conversation_history(modules=[])

  assert raised.value.error_kind == "replay_history_record_invalid"
  assert raised.value.phase == "replay"
  assert orchestrator.state.conversation_history == []


def test_init_from_history_empty(orchestrator):
  """Empty initial history results in empty conversation_history."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = []

  orchestrator._initialize_from_conversation_history(modules=[])

  assert orchestrator.state.conversation_history == []


def test_init_from_history_calls_replay_with_modules(orchestrator):
  """replay_tool_calls_from_history is called when modules list is non-empty."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = _make_history_dicts(
      ("system", "sys"),
      ("human", "query"),
  )

  with patch.object(
      orchestrator, "replay_tool_calls_from_history"
  ) as mock_replay:
    orchestrator._initialize_from_conversation_history(
        modules=["gridwell_chat"]
    )

  mock_replay.assert_called_once()
  assert mock_replay.call_args[0][1] == ["gridwell_chat"]


def test_init_from_history_no_replay_empty_modules(orchestrator):
  """replay_tool_calls_from_history is NOT called when modules list is empty."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = _make_history_dicts(
      ("system", "sys"),
      ("human", "query"),
  )

  with patch.object(
      orchestrator, "replay_tool_calls_from_history"
  ) as mock_replay:
    orchestrator._initialize_from_conversation_history(modules=[])

  mock_replay.assert_not_called()


def test_init_from_history_propagates_uncertified_tool_replay(orchestrator):
  """The restoration boundary must not swallow a replay certification error."""
  orchestrator.is_multiturn_sample = False
  orchestrator.initial_conversation_history = [{
      "type": "ai",
      "data": {
          "content": "",
          "tool_calls": [{
              "name": "gridwell_chat_list_spaces",
              "args": {},
              "id": "call-1",
          }],
      },
  }]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator._initialize_from_conversation_history(
        modules=["gridwell_chat"]
    )

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  assert raised.value.phase == "replay"


# ---------------------------------------------------------------------------
# C. _reconstruct_user_agent_history_from_conversation tests
# ---------------------------------------------------------------------------


def test_reconstruct_simple_two_turn(mt_orchestrator):
  """Full two-turn conversation is reconstructed into correct user_agent_history."""
  mt_orchestrator.state.conversation_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user turn 1"),
      AIMessage(content="agent response 1"),
      HumanMessage(content="user turn 2"),
      AIMessage(content="agent response 2"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  # [0] SystemMessage, [1] HumanMessage(initial), [2] AI(turn1),
  # [3] Human(agent resp 1), [4] AI(turn2), [5] Human(agent resp 2 trailing)
  assert len(history) == 6
  assert isinstance(history[0], SystemMessage)
  assert history[0].content == "Simulator system prompt"
  assert isinstance(history[1], HumanMessage)
  assert history[1].content == "Initial MT prompt"
  assert isinstance(history[2], AIMessage)
  assert history[2].content == "user turn 1"
  assert isinstance(history[3], HumanMessage)
  assert "agent response 1" in history[3].content
  assert isinstance(history[4], AIMessage)
  assert history[4].content == "user turn 2"
  assert isinstance(history[5], HumanMessage)
  assert "agent response 2" in history[5].content


def test_reconstruct_starts_with_system_and_initial_prompt(mt_orchestrator):
  """First two entries are SystemMessage and HumanMessage with correct content."""
  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  assert isinstance(history[0], SystemMessage)
  assert history[0].content == "Simulator system prompt"
  assert isinstance(history[1], HumanMessage)
  assert history[1].content == "Initial MT prompt"


def test_reconstruct_uses_the_task_selected_user_simulator_prompt(
    mt_orchestrator,
):
  """Resume must preserve the simulator prompt selected during task setup."""
  from multiverse.execution.prompts import USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT

  mt_orchestrator.MT_configuration["user_agent_system_instruction"] = (
      USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT
  )
  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1")
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  assert (
      mt_orchestrator.state.user_agent_history[0].content
      == USER_GOALS_USER_SIMULATOR_SYSTEM_PROMPT
  )


def test_reconstruct_human_msgs_become_ai(mt_orchestrator):
  """Human messages from conversation become AIMessages in user_agent_history."""
  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  # Index 2 should be the AIMessage for "user turn 1"
  assert isinstance(history[2], AIMessage)
  assert history[2].content == "user turn 1"


def test_reconstruct_ai_msgs_become_human_before_next_human(mt_orchestrator):
  """AI response is inserted as HumanMessage before the next user turn."""
  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1"),
      AIMessage(content="agent response"),
      HumanMessage(content="user turn 2"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  # [0] System, [1] Human(initial), [2] AI(turn1), [3] Human(agent resp), [4] AI(turn2)
  assert isinstance(history[3], HumanMessage)
  assert "agent response" in history[3].content
  assert "ACTION AGENT" in history[3].content


def test_reconstruct_trailing_action_response(mt_orchestrator):
  """Last AI response with no following human is appended as final HumanMessage."""
  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1"),
      AIMessage(content="final agent response"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  # Last entry should be HumanMessage with the trailing action response
  assert isinstance(history[-1], HumanMessage)
  assert "final agent response" in history[-1].content


def test_reconstruct_does_not_expose_openhands_no_output_marker(
    mt_orchestrator,
):
  """Harness bookkeeping text must not become simulated-user context."""
  from multiverse.harnesses.openhands.backend import OPENHANDS_NO_OUTPUT_SENTINEL

  mt_orchestrator.state.conversation_history = [
      HumanMessage(content="user turn 1"),
      AIMessage(content=OPENHANDS_NO_OUTPUT_SENTINEL),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  assert OPENHANDS_NO_OUTPUT_SENTINEL not in (
      mt_orchestrator.state.user_agent_history[-1].content
  )


def test_reconstruct_skips_system_and_tool(mt_orchestrator):
  """System and Tool messages from conversation are ignored during reconstruction."""
  mt_orchestrator.state.conversation_history = [
      SystemMessage(content="system msg"),
      HumanMessage(content="user turn 1"),
      AIMessage(
          content="agent with tools",
          tool_calls=[{"name": "tool", "args": {}, "id": "1"}],
      ),
      ToolMessage(content="tool result", tool_call_id="1"),
      HumanMessage(content="user turn 2"),
  ]

  mt_orchestrator._reconstruct_user_agent_history_from_conversation()

  history = mt_orchestrator.state.user_agent_history
  # System and Tool from conversation should not appear as separate entries.
  # Only: [0] System(user_agent_SI), [1] Human(initial), [2] AI(turn1),
  #        [3] Human(agent resp), [4] AI(turn2)
  types = [type(h).__name__ for h in history]
  assert "ToolMessage" not in types
  # Check that user turns appear as AIMessages
  ai_msgs = [h for h in history if isinstance(h, AIMessage)]
  assert len(ai_msgs) == 2
  assert ai_msgs[0].content == "user turn 1"
  assert ai_msgs[1].content == "user turn 2"


# ---------------------------------------------------------------------------
# D. replay_tool_calls_from_history tests
# ---------------------------------------------------------------------------


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_rejects_tool_call_history_before_execution(
    mock_execute_func, orchestrator
):
  """A conversation alone cannot certify which mutations actually ran."""
  messages = [
      AIMessage(
          content="",
          tool_calls=[{
              "name": "gridwell_chat_list_spaces",
              "args": {"query": "test"},
              "id": "1",
          }],
      ),
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  assert raised.value.phase == "replay"
  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_skips_non_ai_messages(mock_execute_func, orchestrator):
  """Non-AI messages do not trigger execute_func."""
  messages = [
      HumanMessage(content="hi"),
      SystemMessage(content="sys"),
      ToolMessage(content="result", tool_call_id="1"),
  ]

  orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_skips_ai_without_tool_calls(mock_execute_func, orchestrator):
  """AI messages without tool_calls do not trigger execute_func."""
  messages = [AIMessage(content="just text")]

  orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_rejects_multi_module_history(mock_execute_func, orchestrator):
  """Tool identity does not make an untrusted transcript replay-safe."""
  messages = [
      AIMessage(
          content="",
          tool_calls=[
              {
                  "name": "google_maps_search_places",
                  "args": {"q": "pizza"},
                  "id": "1",
              },
          ],
      ),
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.replay_tool_calls_from_history(
        messages, ["gridwell_chat", "google_maps"]
    )

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_rejects_multiple_calls_without_partial_execution(
    mock_execute_func, orchestrator
):
  """Fail closed before the first call, so replay cannot partly mutate state."""
  messages = [
      AIMessage(
          content="",
          tool_calls=[
              {"name": "gridwell_chat_create_space", "args": {}, "id": "1"},
          ],
      ),
      AIMessage(
          content="",
          tool_calls=[
              {"name": "gridwell_chat_list_spaces", "args": {}, "id": "2"},
          ],
      ),
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_rejects_unrecognized_tool_call_names(
    mock_execute_func, orchestrator
):
  """An unknown name is still evidence of an uncertified call history."""
  messages = [
      AIMessage(
          content="",
          tool_calls=[{"name": "unknown_function", "args": {}, "id": "1"}],
      ),
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_empty_messages(mock_execute_func, orchestrator):
  """Empty messages list results in no execute_func calls."""
  orchestrator.replay_tool_calls_from_history([], ["gridwell_chat"])

  mock_execute_func.assert_not_called()


@patch("multiverse.utils.model_utils.execute_func")
def test_replay_rejects_module_only_tool_name(mock_execute_func, orchestrator):
  """Malformed call names cannot be silently discarded during restoration."""
  messages = [
      AIMessage(
          content="",
          tool_calls=[{"name": "gridwell_chat", "args": {}, "id": "1"}],
      ),
  ]

  with pytest.raises(UnscoredExecutionError) as raised:
    orchestrator.replay_tool_calls_from_history(messages, ["gridwell_chat"])

  assert raised.value.error_kind == "replay_tool_history_uncertified"
  mock_execute_func.assert_not_called()


# ---------------------------------------------------------------------------
# E. execute_program_loop_for_MT resume behavior tests
# ---------------------------------------------------------------------------


def test_mt_resumed_skips_user_sim_first_turn(orchestrator):
  """When resumed_from_history=True, user sim is NOT called on first iteration."""
  orchestrator.is_multiturn_sample = True
  orchestrator.state.resumed_from_history = True
  orchestrator.execute_steps_for_user_simulation_agent = MagicMock()
  orchestrator.execute_steps_for_action_agent = MagicMock()
  orchestrator.initialize_action_agent_interaction = MagicMock()

  # Action agent triggers final assertions on its first call by ending the loop
  def action_side_effect():
    orchestrator.state.model_execution_error = "handled model error"

  orchestrator.execute_steps_for_action_agent.side_effect = action_side_effect
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  orchestrator.execute_program_loop_for_MT(
      "additional_data", ["final_assertion"], None, None
  )

  # User sim should NOT be called on resumed first turn
  orchestrator.execute_steps_for_user_simulation_agent.assert_not_called()
  # Action agent IS called
  orchestrator.execute_steps_for_action_agent.assert_called_once()


def test_mt_resumed_clears_flag(orchestrator):
  """resumed_from_history flag is cleared after first iteration."""
  orchestrator.is_multiturn_sample = True
  orchestrator.state.resumed_from_history = True
  orchestrator.execute_steps_for_user_simulation_agent = MagicMock(
      return_value=None
  )
  orchestrator.execute_steps_for_action_agent = MagicMock()
  orchestrator.initialize_action_agent_interaction = MagicMock()

  # Trigger exit after first turn: the action agent records a model error
  def action_side_effect():
    orchestrator.state.model_execution_error = "handled model error"

  orchestrator.execute_steps_for_action_agent.side_effect = action_side_effect
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  orchestrator.execute_program_loop_for_MT(
      "additional_data", ["assert"], None, None
  )

  assert orchestrator.state.resumed_from_history is False


def test_mt_resumed_subsequent_turns_use_user_sim(orchestrator):
  """After the resumed first turn, subsequent turns call user sim normally."""
  orchestrator.is_multiturn_sample = True
  orchestrator.state.resumed_from_history = True
  orchestrator.initialize_action_agent_interaction = MagicMock()

  call_count = {"user_sim": 0}

  def user_sim_side_effect():
    call_count["user_sim"] += 1
    if call_count["user_sim"] == 1:
      return "second turn user message"
    return None  # End conversation on third call

  orchestrator.execute_steps_for_user_simulation_agent = MagicMock(
      side_effect=user_sim_side_effect
  )
  orchestrator.execute_steps_for_action_agent = MagicMock()
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      True,
      "success",
      None,
  )

  orchestrator.execute_program_loop_for_MT(
      "additional_data", ["assert"], None, None
  )

  # User sim should be called on the second and third turns (not the first)
  assert orchestrator.execute_steps_for_user_simulation_agent.call_count == 2
  # Action agent: called on first (resumed) and second turns
  assert orchestrator.execute_steps_for_action_agent.call_count == 2
  # One turn counted per action-agent invocation (MT turn count).
  assert orchestrator.state.turns == 2


# ---------------------------------------------------------------------------
# F. setup_evaluation with new return values tests
# ---------------------------------------------------------------------------


def test_setup_evaluation_stores_conversation_history_and_replay(orchestrator):
  """setup_evaluation stores the task runtime's resume fields."""
  mock_history = [{"type": "system", "data": {"content": "test"}}]
  mock_modules = ["gridwell_chat"]
  with (
      patch(
          "multiverse.execution.engine.prepare_task_runtime",
          return_value=PreparedTaskRuntime(
              single_turn_configuration={
                  "initial_prompt": "query",
                  "agent": MagicMock(),
              },
              multi_turn_configuration={},
              developer_instruction_text="dev_instruction",
              final_assertion_cells=[],
              modules=mock_modules,
              is_cursor_sample=False,
              is_multiturn_sample=False,
              initial_conversation_history=mock_history,
              replay_only=True,
          ),
      ),
      patch(
          "multiverse.execution.engine.create_agent",
          return_value=MagicMock(),
      ),
  ):
    orchestrator.setup_evaluation("gemini-1.5-pro")

  assert orchestrator.initial_conversation_history == mock_history
  assert orchestrator.replay_only is True


def test_setup_evaluation_defaults_empty_history(orchestrator):
  """setup_evaluation stores defaults (empty list, False) for new fields."""
  mock_modules = ["gridwell_chat"]
  with (
      patch(
          "multiverse.execution.engine.prepare_task_runtime",
          return_value=PreparedTaskRuntime(
              single_turn_configuration={
                  "initial_prompt": "query",
                  "agent": MagicMock(),
              },
              multi_turn_configuration={},
              developer_instruction_text="dev_instruction",
              final_assertion_cells=[],
              modules=mock_modules,
              is_cursor_sample=False,
              is_multiturn_sample=False,
              initial_conversation_history=[],
              replay_only=False,
          ),
      ),
      patch(
          "multiverse.execution.engine.create_agent",
          return_value=MagicMock(),
      ),
  ):
    orchestrator.setup_evaluation("gemini-1.5-pro")

  assert orchestrator.initial_conversation_history == []
  assert orchestrator.replay_only is False


# ---------------------------------------------------------------------------
# G. Replay-only run_evaluation tests
# ---------------------------------------------------------------------------


def _fake_db_module(state):
  """A module shaped like the real ones: SimulationEngine.db.get_minified_state."""
  module = MagicMock()
  module.SimulationEngine.db.get_minified_state.return_value = state
  return module


def test_replay_only_is_unscored_before_db_capture_or_assertions(orchestrator):
  """An uncertified reconstruction must never be scored against initial DB."""
  mock_modules = ["gridwell_chat"]
  mock_history = _make_history_dicts(
      ("system", "sys"),
      ("human", "query"),
      ("ai", "response"),
  )

  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=(["assert_cell"], mock_modules, False, None, None),
      ),
      patch.object(orchestrator, "_initialize_from_conversation_history"),
      patch.object(orchestrator, "execute_program_loop_for_ST") as mock_st,
      patch.object(orchestrator, "execute_program_loop_for_MT") as mock_mt,
      # A bare MagicMock registry makes get_minified_state() return a
      # MagicMock, which the snapshot contract rejects (a non-object
      # snapshot is not a successful capture). Give it a realistic
      # dict-returning module.
      patch(
          "multiverse.execution.finalization.loaded_connector_modules",
          {"gridwell_chat": _fake_db_module({"messages": {}})},
      ),
  ):
    orchestrator.replay_only = True
    orchestrator.initial_conversation_history = mock_history
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.run_evaluation("gemini-1.5-pro")

  assert raised.value.error_kind == "replay_mode_uncertified"
  assert raised.value.phase == "replay"
  mock_st.assert_not_called()
  mock_mt.assert_not_called()
  orchestrator.notebook_executor.execute_final_assertions.assert_not_called()


def test_replay_only_text_history_is_still_unscored(orchestrator):
  """Text-only history cannot authorize replay-only assertion scoring."""
  mock_modules = ["gridwell_chat"]

  with (
      patch.object(
          orchestrator,
          "setup_evaluation",
          return_value=(["assert_cell"], mock_modules, False, None, None),
      ),
      patch.object(orchestrator, "_initialize_from_conversation_history"),
      patch.object(orchestrator, "execute_program_loop_for_ST"),
      patch.object(orchestrator, "execute_program_loop_for_MT"),
      # A bare MagicMock registry makes get_minified_state() return a
      # MagicMock, which the snapshot contract rejects (a non-object
      # snapshot is not a successful capture). Give it a realistic
      # dict-returning module.
      patch(
          "multiverse.execution.finalization.loaded_connector_modules",
          {"gridwell_chat": _fake_db_module({"messages": {}})},
      ),
  ):
    orchestrator.replay_only = True
    orchestrator.is_multiturn_sample = False
    orchestrator.initial_conversation_history = _make_history_dicts(
        ("system", "sys"),
        ("human", "query"),
    )
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.run_evaluation("gemini-1.5-pro")

  assert raised.value.error_kind == "replay_mode_uncertified"
  orchestrator.notebook_executor.execute_final_assertions.assert_not_called()


# ---------------------------------------------------------------------------
# Agent-side model-error classification (malformed tool-call JSON / context
# window overflow). These bubble out of the action agent's step() as bare
# exceptions; we classify them as scored agent failures instead of letting
# them escape to main.py as SKIPPED samples (like infra errors).
# ---------------------------------------------------------------------------
import json as _json

from multiverse.execution.engine import classify_agent_model_error
from multiverse.execution.engine import termination_reason_from_error_text


def test_bare_json_decode_has_no_score_authority():
  try:
    _json.loads("{bad")
  except _json.JSONDecodeError as e:
    assert classify_agent_model_error(e) is None


def test_classify_agent_model_error_context_window_by_type():
  from multiverse.harnesses.opencode.backend import ContextWindowExceededError

  exc = ContextWindowExceededError("litellm.ContextWindowExceededError")
  assert classify_agent_model_error(exc) == "context_window"


def test_classify_agent_model_error_context_window_by_message_is_rejected():
  # Provider-shaped words in an untyped exception cannot choose the subtype.
  exc = Exception(
      "OpenAIException - Input length (197176) exceeds model's maximum"
      " context length (131072)."
  )
  assert classify_agent_model_error(exc) is None


def test_classify_agent_model_error_timeout_is_unclassified():
  # Request timeouts must stay None → re-raised → escape to main.py → SKIPPED.
  exc = Exception("litellm.Timeout: APITimeoutError - Request timed out.")
  assert classify_agent_model_error(exc) is None


def test_classify_agent_model_error_unknown_is_none():
  assert classify_agent_model_error(ValueError("something else")) is None


def test_termination_reason_from_error_text_recognizes_canonical_kinds():
  assert (
      termination_reason_from_error_text("json decode error: Invalid \\escape")
      == "json_decode"
  )
  # Context window arriving via RetryError keeps the raw provider message.
  assert (
      termination_reason_from_error_text(
          "litellm.BadRequestError: ... maximum context length (131072)"
      )
      == "context_window"
  )
  assert (
      termination_reason_from_error_text(
          "turn deadline exceeded: OpenCode remained active at 7200s"
      )
      == "turn_deadline"
  )
  for reason, text in (
      ("content_filter", "content filter: provider blocked this response"),
      ("output_limit", "output limit: provider stopped generation"),
      ("policy_block", "policy block: model refused this request"),
  ):
    assert termination_reason_from_error_text(text) == reason
  assert termination_reason_from_error_text("Request timed out") is None


def test_termination_reason_recognizes_openclaw_overflow_wordings():
  """An overflow response body and its error-gate exception must both produce
  a scored context_window outcome, not malformed or infrastructure failure."""
  assert (
      termination_reason_from_error_text(
          "Context overflow: prompt too large for the model. Try /reset (or"
          " /new) to start a fresh session, or use a larger-context model."
      )
      == "context_window"
  )
  assert (
      termination_reason_from_error_text(
          "context length exceeded ([error_gate] context_window):"
          " deterministic match on phrase: 'context overflow'"
      )
      == "context_window"
  )


def test_record_agent_model_error_rejects_bare_json_decode(orchestrator):
  try:
    _json.loads("{bad")
  except _json.JSONDecodeError as e:
    handled = orchestrator._record_agent_model_error(e)
  assert handled is False
  assert orchestrator.state.model_execution_error is None


def test_explicit_model_tool_json_decode_remains_scoreable(orchestrator):
  exc = ScoreableModelError(
      error_kind="json_decode", detail="model returned malformed tool JSON"
  )

  handled = orchestrator._record_agent_model_error(exc)

  assert handled is True
  assert orchestrator.state.execution_failure is None
  assert orchestrator.state.failure_disposition is None


def test_gemini_worker_protocol_json_cause_remains_infrastructure(orchestrator):
  from multiverse.llm.gemini_client import GeminiWorkerConnectionError

  try:
    _json.loads("{broken worker envelope")
  except _json.JSONDecodeError as cause:
    exc = GeminiWorkerConnectionError("worker returned malformed JSON")
    exc.__cause__ = cause

  handled = orchestrator._record_agent_model_error(exc)

  assert handled is True
  assert orchestrator.state.execution_failure is None
  assert orchestrator.state.failure_disposition == {
      "disposition": "transient_infra",
      "error_kind": "connection",
      "provider": "gemini",
      "phase": "model_call",
  }


def test_explicit_malformed_tool_output_remains_scoreable(orchestrator):
  exc = ScoreableModelError(
      error_kind="malformed", detail="provider rejected malformed tool JSON"
  )

  handled = orchestrator._record_agent_model_error(exc)

  assert handled is True
  assert orchestrator.state.execution_failure is None
  assert orchestrator.state.failure_disposition is None


def test_record_agent_model_error_records_context_window(orchestrator):
  from multiverse.harnesses.opencode.backend import ContextWindowExceededError

  exc = ContextWindowExceededError("ctx overflow")
  handled = orchestrator._record_agent_model_error(exc)
  assert handled is True
  assert orchestrator.state.execution_failure is None
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.model_execution_error.startswith(
      "context length exceeded:"
  )


def test_record_agent_model_error_passes_through_unknown(orchestrator):
  orchestrator.state.model_execution_error = None
  handled = orchestrator._record_agent_model_error(ValueError("boom"))
  assert handled is False
  # Unknown errors are left for the caller to re-raise; nothing recorded.
  assert orchestrator.state.model_execution_error is None


def test_runtime_exception_records_typed_disposition(orchestrator):
  from multiverse.exceptions import ProviderInfrastructureError

  exc = ProviderInfrastructureError(
      provider="gemini",
      error_kind="rate_limit",
      http_status=429,
      detail="trusted adapter record",
  )
  assert orchestrator._record_runtime_exception(exc) is True
  assert orchestrator.state.failure_disposition == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "gemini",
      "http_status": 429,
      "phase": "model_call",
  }
  assert not orchestrator.state.model_execution_error.startswith(
      "transient_infra"
  )


@pytest.mark.parametrize("status", [401, 403])
def test_broad_agent_boundary_does_not_attribute_local_http_auth(
    orchestrator, status
):
  import httpx

  response = httpx.Response(
      status, request=httpx.Request("POST", "http://localhost:4096/session")
  )
  error = httpx.HTTPStatusError(
      "local harness rejected request",
      request=response.request,
      response=response,
  )

  assert orchestrator._record_runtime_exception(error) is False
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.failure_disposition_exception is None


def test_broad_agent_boundary_does_not_attribute_local_http_timeout(
    orchestrator,
):
  import httpx

  error = httpx.ReadTimeout("local harness timed out")

  assert orchestrator._record_runtime_exception(error) is False
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.failure_disposition_exception is None


def test_raw_provider_sdk_failure_gets_bounded_typed_terminal(orchestrator):
  orchestrator.config.model_name = "gemini_3_1_pro_low"
  ProviderRateLimit = type(
      "ClientError", (RuntimeError,), {"__module__": "google.genai.errors"}
  )
  error = ProviderRateLimit("SECRET_SENTINEL provider prose")
  error.status_code = 429

  assert orchestrator._record_runtime_exception(error) is True
  retained = orchestrator.state.failure_disposition_exception
  assert retained is not error
  assert retained.disposition_record() == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "google",
      "http_status": 429,
      "phase": "model_call",
  }
  assert "SECRET_SENTINEL" not in str(retained)


def test_raw_provider_reason_survives_runtime_exception_reconstruction(
    orchestrator,
):
  from google.genai import errors as genai_errors

  orchestrator.config.model_name = "gemini_3_1_pro_low"
  error = genai_errors.ClientError(
      400,
      {
          "error": {
              "code": 400,
              "message": "opaque",
              "status": "INVALID_ARGUMENT",
              "details": [{"reason": "API_KEY_INVALID"}],
          }
      },
  )

  assert orchestrator._record_runtime_exception(error) is True
  retained = orchestrator.state.failure_disposition_exception
  assert retained.provider_reason == "api_key_invalid"
  assert retained.disposition_record() == orchestrator.state.failure_disposition


def test_runtime_security_exception_retains_original_diagnostic(orchestrator):
  from multiverse.exceptions import HarnessSecurityError

  error = HarnessSecurityError(
      "native_parent_invalid",
      diagnostic={
          "harness": "openclaw",
          "record_id": "record-2",
          "parent_id": "record-1",
      },
  )

  assert orchestrator._record_runtime_exception(error) is True
  assert orchestrator.state.failure_disposition_exception is error
  assert error.diagnostic_record() == {
      "version": 1,
      "error_kind": "native_parent_invalid",
      "evidence": {
          "harness": "openclaw",
          "record_id": "record-2",
          "parent_id": "record-1",
      },
  }


def test_unclassified_agent_exception_escapes_unresolved(orchestrator):
  orchestrator.agent = MagicMock()
  orchestrator.agent.step.side_effect = ValueError(
      "validator echoed service unavailable"
  )
  with pytest.raises(ValueError, match="validator echoed service unavailable"):
    orchestrator.execute_model_call()
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.model_execution_error is None


def test_unclassified_runtime_error_escapes_unresolved(orchestrator):
  orchestrator.agent = MagicMock()
  orchestrator.agent.step.side_effect = RuntimeError(
      "internal serialization bug"
  )
  with pytest.raises(RuntimeError, match="internal serialization bug"):
    orchestrator.execute_model_call()
  assert orchestrator.state.model_execution_error is None


def test_classify_agent_model_error_gemini_token_count_prose_is_untrusted():
  # Provider error prose alone is not trusted typed classification evidence.
  # The saved error text can still identify a scored context-window outcome.
  exc = Exception(
      "ClientError: 400 INVALID_ARGUMENT. {'error': {'code': 400, 'message':"
      " 'The input token count exceeds the maximum number of tokens allowed"
      " 1048576.', 'status': 'INVALID_ARGUMENT'}}"
  )
  assert classify_agent_model_error(exc) is None
  assert termination_reason_from_error_text(str(exc)) == "context_window"


def test_classify_agent_model_error_moderation_requires_machine_code():
  # An OpenAI moderation rejection is a scored model failure.
  # There is deliberately no dedicated
  # content_policy category (only the OpenAI route could populate one —
  # an unevenly-covered per-provider column is worse than none): classify
  # recognizes it as the generic "malformed" disposition, and the save-time
  # chain's fall-through labels the recorded text malformed.
  class BadRequestError(Exception):
    pass

  BadRequestError.__module__ = "openai"
  exc = BadRequestError("diagnostic text is not inspected")
  exc.body = {"error": {"code": "invalid_prompt"}}
  assert classify_agent_model_error(exc) == "malformed"
  # No dedicated reason: falls through to "malformed" at the save site.
  assert termination_reason_from_error_text(str(exc)) is None


def test_moderation_rejection_not_matched_by_infra_phrases():
  # The final classification block consults find_transient_infra_phrase
  # BEFORE the fall-through; a moderation message must not collide with any
  # transient-infra phrase or it would skip instead of scoring malformed.
  from multiverse.utils.error_gate import find_transient_infra_phrase

  msg = (
      "BadRequestError: Error code: 400 - Invalid prompt: your prompt was"
      " flagged as potentially violating our usage policy."
  )
  assert find_transient_infra_phrase(msg) is None
  assert termination_reason_from_error_text(msg) is None


def test_record_agent_model_error_rejects_policy_prose(orchestrator):
  exc = RuntimeError(
      "Invalid prompt: your prompt was flagged as potentially violating our"
      " usage policy."
  )
  assert orchestrator._record_agent_model_error(exc) is False
  assert orchestrator.state.model_execution_error is None


def test_provider_exception_creates_structured_disposition_not_text_marker():
  from google.genai import errors as genai_errors

  from multiverse.exceptions import provider_infra_disposition_from_exception
  from multiverse.execution.engine import provider_aware_error_text
  from multiverse.utils.error_gate import find_transient_infra_phrase
  from multiverse.utils.error_gate import is_infra_marked_error

  exc = genai_errors.ClientError(
      429,
      {
          "error": {
              "code": 429,
              "message": (
                  "You exceeded your current quota, please check your plan"
                  " and billing details. For more information on this error,"
                  " head to: https://ai.google.dev/gemini-api/docs/rate-limits."
                  " To monitor your current usage, head to:"
                  " https://aistudio.google.com/usage. To request a quota"
                  " increase, head to:"
                  " https://cloud.google.com/docs/quotas/help/request_increase."
              ),
          }
      },
  )
  text = provider_aware_error_text(exc)
  assert text == str(exc)
  assert not is_infra_marked_error(text)
  disposition = provider_infra_disposition_from_exception(
      exc, provider="gemini"
  )
  assert disposition == {
      "disposition": "transient_infra",
      "error_kind": "rate_limit",
      "provider": "gemini",
      "phase": "model_call",
      "http_status": 429,
  }
  assert find_transient_infra_phrase(str(exc)) is None


def test_openai_and_anthropic_authentication_are_setup_infra():
  import anthropic
  import httpx
  import openai

  from multiverse.exceptions import provider_infra_disposition_from_exception

  for provider, error_type in (
      ("openai", openai.AuthenticationError),
      ("anthropic", anthropic.AuthenticationError),
      # OpenRouter uses the OpenAI SDK with a custom base URL.
      ("openrouter", openai.AuthenticationError),
  ):
    request = httpx.Request("POST", "https://provider.invalid/v1/messages")
    response = httpx.Response(
        401,
        request=request,
        json={"error": {"code": "invalid_api_key"}},
    )
    error = error_type("opaque", response=response, body=response.json())
    assert provider_infra_disposition_from_exception(
        error, provider=provider
    ) == {
        "disposition": "setup_infra",
        "error_kind": "authentication",
        "provider": provider,
        "phase": "model_call",
        "http_status": 401,
        "provider_reason": "invalid_api_key",
    }


def test_local_missing_key_precheck_does_not_create_setup_infra():
  from multiverse.exceptions import provider_infra_disposition_from_exception
  from multiverse.models.exceptions import APIKeyMissingError

  assert (
      provider_infra_disposition_from_exception(
          APIKeyMissingError("openrouter"), provider="openrouter"
      )
      is None
  )


def test_google_authentication_is_setup_infra():
  from google.api_core import exceptions as google_exceptions

  from multiverse.exceptions import provider_infra_disposition_from_exception

  error = google_exceptions.Unauthenticated("opaque")
  assert provider_infra_disposition_from_exception(
      error, provider="gemini"
  ) == {
      "disposition": "setup_infra",
      "error_kind": "authentication",
      "provider": "gemini",
      "phase": "model_call",
      "http_status": 401,
  }


def test_gemini_invalid_api_key_400_is_setup_infra_from_structured_code():
  from google.genai import errors as genai_errors

  from multiverse.exceptions import provider_infra_disposition_from_exception

  error = genai_errors.ClientError(
      400,
      {
          "error": {
              "code": 400,
              "message": "opaque and deliberately not inspected",
              "status": "INVALID_ARGUMENT",
              "details": [{"reason": "API_KEY_INVALID"}],
          }
      },
  )
  assert provider_infra_disposition_from_exception(
      error, provider="gemini"
  ) == {
      "disposition": "setup_infra",
      "error_kind": "authentication",
      "provider": "gemini",
      "phase": "model_call",
      "http_status": 400,
      "provider_reason": "api_key_invalid",
  }


def test_gemini_unknown_400_is_not_inferred_from_message_prose():
  from google.genai import errors as genai_errors

  from multiverse.exceptions import provider_infra_disposition_from_exception

  error = genai_errors.ClientError(
      400,
      {
          "error": {
              "code": 400,
              "message": "API key invalid",
              "status": "INVALID_ARGUMENT",
          }
      },
  )
  assert (
      provider_infra_disposition_from_exception(error, provider="gemini")
      is None
  )


def test_provider_aware_error_text_keeps_scored_kinds_unmarked():
  # Scored agent failures must keep their own termination reasons: the
  # provider-infra marker would win at save time (the infra branch runs
  # first), so moderation-rejection / context_window exceptions stay
  # unmarked.
  from multiverse.execution.engine import provider_aware_error_text
  from multiverse.utils.error_gate import is_infra_marked_error

  moderation = Exception(
      "Invalid prompt: your prompt was flagged as potentially violating our"
      " usage policy."
  )
  ctx_overflow = Exception(
      "The input token count exceeds the maximum number of tokens allowed"
      " 1048576."
  )
  unknown = ValueError("boom")
  for exc in (moderation, ctx_overflow, unknown):
    text = provider_aware_error_text(exc)
    assert text == str(exc)
    assert not is_infra_marked_error(text)
  # Moderation rejections carry no dedicated reason — the save-time chain'''s
  # fall-through labels them "malformed".
  assert (
      termination_reason_from_error_text(provider_aware_error_text(moderation))
      is None
  )
  assert (
      termination_reason_from_error_text(
          provider_aware_error_text(ctx_overflow)
      )
      == "context_window"
  )


# --- timeout-path usage capture (real model_calls/tokens, not the 1-call est) ---


def test_agent_last_usage_response_surfaces_real_usage(orchestrator):
  """When the agent stashed real usage, surface the true counts."""
  orchestrator.agent = MagicMock()
  orchestrator.agent._last_usage = {
      "input_tokens": 210932,
      "output_tokens": 281,
      "total_tokens": 1547855,
      "model_calls": 11,
  }
  resp = orchestrator._agent_last_usage_response()
  assert resp["usage"]["model_calls"] == 11
  assert resp["usage"]["total_tokens"] == 1547855
  # _model_calls_from_response reads it as the real count, not the default 1.
  assert orchestrator._model_calls_from_response(resp) == 11


def test_agent_last_usage_response_empty_when_no_usage(orchestrator):
  """No usable usage (no agent attr, or zero tokens) → {} so the default-1
  behaviour for the LLM agent is unchanged."""
  orchestrator.agent = MagicMock(spec=[])  # no _last_usage attribute
  assert orchestrator._agent_last_usage_response() == {}
  orchestrator.agent = MagicMock()
  orchestrator.agent._last_usage = {"total_tokens": 0, "model_calls": 0}
  assert orchestrator._agent_last_usage_response() == {}
  assert orchestrator._model_calls_from_response({}) == 1  # default unchanged


def test_execute_model_call_unscored_deadline_reports_real_model_calls(
    orchestrator,
):
  """An unscored harness deadline must retain the agent's real
  usage, so number_of_model_calls reflects the work done, not a 1-call estimate.
  """
  orchestrator.agent = MagicMock()
  orchestrator.agent._last_usage = {
      "input_tokens": 210932,
      "output_tokens": 281,
      "total_tokens": 1547855,
      "model_calls": 11,
  }
  orchestrator.agent.step.side_effect = UnscoredExecutionError(
      error_kind="turn_deadline",
      phase="model_call",
      detail="turn deadline exceeded: Hermes remained active at 7200s",
  )
  model_response, response = orchestrator.execute_model_call()
  assert model_response.content == ""
  assert orchestrator.state.failure_disposition is None
  assert orchestrator.state.execution_failure.error_kind == "turn_deadline"
  assert "turn deadline exceeded" in orchestrator.state.model_execution_error
  # The real internal count is surfaced instead of the default of 1.
  assert orchestrator._model_calls_from_response(response) == 11


def test_finalize_execution_record_writes_no_sidecar_files(
    orchestrator, tmp_path
):
  """Execution finalization produces one in-memory canonical record only."""
  from multiverse.execution.evaluation_state import evaluation_data

  orchestrator.state.conversation_history = [HumanMessage(content="hello")]

  history = orchestrator.finalize_execution_record()

  assert evaluation_data["model_logs"] is history
  assert history[-1]["chat_length"] == 1
  assert list(tmp_path.iterdir()) == []


def test_resolve_number_of_model_calls_prefers_authoritative_runtime_count():
  """Semantic-batch expansion must not inflate OpenClaw model-call telemetry."""
  from multiverse.execution.engine import resolve_number_of_model_calls as f

  # One native OpenClaw generation can contain a parallel batch. Canonical
  # reconciliation emits one AI history entry per semantic call, so this real
  # run had 26 runtime generations but 49 reconstructed AI entries.
  assert f(26, 49) == 26
  # Presence, not truthiness, establishes authority: a genuine zero must not
  # be replaced by unrelated or stale reconstructed history.
  assert f(0, 129) == 0
  # The same precedence remains correct for non-harness agents.
  assert f(80, 120) == 80
  assert f(17, 17) == 17


def test_resolve_number_of_model_calls_trusts_recovered_budget():
  """Per-step recovery happens before publication, never over mixed history."""
  from multiverse.execution.engine import resolve_number_of_model_calls as f

  assert f(129, 200) == 129
  assert f(50, 40) == 50


def test_aborted_openclaw_history_collapses_semantic_batches():
  """An unfinished native turn counts once despite semantic projection."""
  from multiverse.execution.engine import harness_model_call_count_from_history
  from multiverse.execution.engine import resolve_number_of_model_calls as f

  # Aborted harness steps do not append the outer final response wrapper. The
  # recovered native turn can still be projected into several scorer-visible
  # semantic batches. All three fragments below came from one generation.
  expanded_history = [
      {
          "type": "ai",
          "data": {
              "content": "working",
              "tool_calls": [{"id": "call-1"}],
              "native_turn_id": "native-turn-1",
              "semantic_batch_index": batch_index,
              "semantic_batch_count": 3,
          },
      }
      for batch_index in range(3)
  ]
  normalized = harness_model_call_count_from_history(expanded_history)

  assert normalized == 1
  # _account_action_step folds this per-step lower bound into the budget.
  assert f(normalized, 99) == 1


def test_harness_history_count_keeps_unsplit_and_untagged_turns():
  from multiverse.execution.engine import harness_model_call_count_from_history

  history = [
      {"type": "human", "data": {"content": "go"}},
      {"type": "ai", "data": {"content": "untagged turn"}},
      {
          "type": "ai",
          "data": {
              "native_turn_id": "native-turn-2",
              "semantic_batch_index": 0,
              "semantic_batch_count": 2,
          },
      },
      {
          "type": "ai",
          "data": {
              "native_turn_id": "native-turn-2",
              "semantic_batch_index": 1,
              "semantic_batch_count": 2,
          },
      },
      {"type": "ai", "data": {"content": "outer final wrapper"}},
  ]

  assert harness_model_call_count_from_history(history) == 3


def test_resumed_openclaw_history_baseline_collapses_49_to_26():
  from multiverse.execution.engine import resolve_number_of_model_calls
  from multiverse.execution.engine import resumed_model_call_publication_baseline

  # Shape of the observed OpenClaw artifact: 23 native generations projected
  # into two semantic batches, two unsplit native generations, and one outer
  # terminal response wrapper. 49 scorer-visible AI entries represent 26
  # model calls.
  history = []
  for turn_index in range(23):
    for batch_index in range(2):
      history.append({
          "type": "ai",
          "data": {
              "native_turn_id": f"turn-{turn_index}",
              "semantic_batch_index": batch_index,
              "semantic_batch_count": 2,
          },
      })
  history.extend([
      {"type": "ai", "data": {"content": "native unsplit 1"}},
      {"type": "ai", "data": {"content": "native unsplit 2"}},
      {"type": "ai", "data": {"content": "outer terminal response"}},
  ])

  assert len(history) == 49
  baseline = resumed_model_call_publication_baseline("harness_agent", history)
  assert baseline == 26
  # The prefix is publication-only: three newly budgeted calls produce a full
  # trajectory report of 29 without charging those 26 calls to the new cap.
  assert resolve_number_of_model_calls(baseline + 3, len(history)) == 29


def test_resumed_llm_history_uses_one_ai_entry_per_prior_call():
  from multiverse.execution.engine import resumed_model_call_publication_baseline

  history = [
      {"type": "human", "data": {"content": "go"}},
      {"type": "ai", "data": {"content": "one"}},
      {"type": "tool", "data": {"content": "result"}},
      {"type": "ai", "data": {"content": "two"}},
  ]

  assert resumed_model_call_publication_baseline("llm_agent", history) == 2


def test_resumed_adk_history_does_not_invent_prior_exact_count():
  from multiverse.execution.engine import resumed_model_call_publication_baseline

  # ADK can project a single provider response into multiple AI tool-call
  # fragments plus an outer wrapper. A serialized history contains no exact
  # count, so the baseline is zero instead of the raw AI entry count.
  history = [
      {"type": "ai", "data": {"tool_calls": [{"id": str(index)}]}}
      for index in range(5)
  ]

  assert resumed_model_call_publication_baseline("adk_agent", history) == 0


def test_resolve_number_of_model_calls_history_fallback():
  """Without a ModelCallBudget the history-derived count is reported."""
  from multiverse.execution.engine import resolve_number_of_model_calls as f

  assert f(None, 129) == 129
  assert f(None, 7) == 7


@pytest.mark.parametrize(
    ("label", "expected_stage"),
    [("initial", "initial"), ("final (pre-assertion)", "final")],
)
def test_capture_db_state_harness_reads_from_harness_server(
    orchestrator, label, expected_stage
):
  """Harness agents capture DB state via get_final_db_state (-> /_db_state,
  which serves get_minified_state()) for BOTH initial and final snapshots."""
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent.get_final_db_state.return_value = {
      "gridwell_mail": {"x": 1}
  }

  out = orchestrator._capture_db_state(["gridwell_mail"], label)

  assert out == {"gridwell_mail": {"x": 1}}
  orchestrator.agent.get_final_db_state.assert_called_once_with(
      ["gridwell_mail"], snapshot_stage=expected_stage
  )


def test_capture_db_state_inprocess_uses_get_minified_state(orchestrator):
  """In-process ADK/LLM agents capture DB state via get_minified_state() — the
  SAME minified representation the harness /_db_state now serves, so the dblevel
  diff is symmetric."""
  orchestrator.agent = MagicMock(spec=AdkActionAgent)  # not a HarnessAgent
  fake_db = MagicMock()
  fake_db.get_minified_state.return_value = {"records": {"r1": 1}}
  fake_module = MagicMock()
  fake_module.SimulationEngine.db = fake_db

  with patch(
      "multiverse.execution.finalization.loaded_connector_modules"
  ) as mreg:
    mreg.get.return_value = fake_module
    out = orchestrator._capture_db_state(["gridwell_mail"], "final")

  assert out == {"gridwell_mail": {"records": {"r1": 1}}}
  fake_db.get_minified_state.assert_called_once_with()


def test_final_db_state_is_frozen_before_inprocess_assertions(orchestrator):
  """Verifier mutations must not appear in the scoring DB snapshot."""
  record = {"final_db_state": None}
  live_state = {"records": {"agent-created": True}}
  orchestrator._evaluation_modules = ("gridwell_mail",)
  orchestrator._capture_db_state = MagicMock(
      side_effect=lambda _modules, _label: {"gridwell_mail": live_state}
  )

  def mutate_live_state(_cells):
    live_state["records"]["verifier-created"] = True
    return True, "success", None

  orchestrator.notebook_executor.execute_final_assertions.side_effect = (
      mutate_live_state
  )

  orchestrator._run_final_assertion_check(["assertion"], record)

  assert record["final_db_state"] == {
      "gridwell_mail": {"records": {"agent-created": True}}
  }
  assert live_state["records"]["verifier-created"] is True
  orchestrator._capture_db_state.assert_called_once_with(
      ("gridwell_mail",), "final (pre-assertion)"
  )


def test_program_error_detail_is_persisted_with_failing_line(orchestrator):
  record = {"final_db_state": None}
  orchestrator._evaluation_modules = ()
  orchestrator.notebook_executor.execute_final_assertions.return_value = (
      False,
      "KeyError: 'missing' (line 4)",
      4,
  )

  orchestrator._run_final_assertion_check(["assertion"], record)

  assert orchestrator.state.final_assertion_errors == [
      "KeyError: 'missing' (line 4)"
  ]
  assert record["assertion_failing_line"] == 4


def test_harness_seals_then_freezes_state_before_assertions(orchestrator):
  """The harness boundary must be terminal before its scoring snapshot."""
  events = []
  record = {"final_db_state": None}
  orchestrator._evaluation_modules = ("gridwell_mail",)
  orchestrator.agent = MagicMock(spec=HarnessAgent)
  orchestrator.agent.seal_inference.side_effect = lambda: events.append("seal")
  orchestrator._capture_db_state = MagicMock(
      side_effect=lambda _modules, _label: (
          events.append("snapshot") or {"gridwell_mail": {"x": 1}}
      )
  )
  orchestrator.agent.run_final_assertions.side_effect = lambda _cells: (
      events.append("assertion") or (True, "success", None)
  )

  orchestrator._run_final_assertion_check(["assertion"], record)
  orchestrator._freeze_final_db_state(record)

  assert events == ["seal", "snapshot", "assertion"]
  assert record["final_db_state"] == {"gridwell_mail": {"x": 1}}
  orchestrator._capture_db_state.assert_called_once()


def test_runtime_wrapper_message_alone_cannot_create_provider_disposition():
  from multiverse.exceptions import provider_infra_disposition_from_exception
  from multiverse.execution.engine import provider_aware_error_text
  from multiverse.utils.error_gate import find_transient_infra_phrase
  from multiverse.utils.error_gate import is_infra_marked_error

  class ConversationRunError(RuntimeError):
    pass

  payload = (
      "Conversation run failed for id=00000000-0000-4000-8000-000000000001:"
      " litellm.RateLimitError: AnthropicException -"
      ' {"type":"error","error":{"type":"rate_limit_error","message":"This'
      " request would exceed your organization's rate limit of 12,000,000"
      " input tokens per minute (org: 00000000-0000-4000-8000-000000000002,"
      " model: claude-sonnet-5). For details, refer to:"
      " https://docs.claude.com/en/api/rate-limits. You can see the response"
      " headers for current usage. Reduce the prompt length or the maximum"
      " tokens requested, or try again later. View your current limits at"
      " https://console.anthropic.com/settings/limits. You may also contact"
      " sales at https://claude.com/contact-sales to discuss your options for a"
      ' rate limit increase."},"request_id":"req_000000000000000000000000"}'
  )
  assert len(payload) > 320  # the error-body gate rejects it as a phrase scan
  # The error text is recorded raw: no phrase match and no marker, so the
  # wrapper message alone creates no provider disposition.
  assert find_transient_infra_phrase(payload) is None
  assert not is_infra_marked_error(payload)
  recorded = provider_aware_error_text(ConversationRunError(payload))
  assert recorded == payload
  assert not is_infra_marked_error(recorded)
  assert (
      provider_infra_disposition_from_exception(
          ConversationRunError(payload), provider="anthropic"
      )
      is None
  )

  class RateLimitError(Exception):
    pass

  RateLimitError.__module__ = "litellm.exceptions"
  cause = RateLimitError("opaque")
  cause.status_code = 429
  wrapped = ConversationRunError("conversation failed")
  wrapped.__cause__ = cause
  structured = provider_infra_disposition_from_exception(
      wrapped, provider="anthropic"
  )
  assert structured["error_kind"] == "rate_limit"
  assert structured["http_status"] == 429
  # Scored harness aborts pass through byte-identical.
  for scored in (
      "model-call budget exceeded (budget: 3, used: 4)",
      "OpenCode execution timed out",
  ):
    assert provider_aware_error_text(RuntimeError(scored)) == scored


def test_untrusted_numeric_status_cannot_create_provider_disposition():
  from multiverse.exceptions import provider_infra_disposition_from_exception

  class SimulatorError(RuntimeError):
    pass

  for status in (401, 403, 429, 500, 503, 504):
    error = SimulatorError("model-influenced simulator failure")
    error.status_code = status
    assert (
        provider_infra_disposition_from_exception(error, provider="anthropic")
        is None
    )


def _ai_msg_with_tool_call(name, args):
  msg = AIMessage(content="")
  msg.tool_calls = [{"name": name, "args": args, "id": "call_1"}]
  return msg


def test_replay_error_prose_alone_does_not_create_infra(orchestrator):
  """Untrusted replay is rejected before model-visible prose is inspected."""
  messages = [_ai_msg_with_tool_call("generic_media_play", {"query": "x"})]
  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=Exception(
          "RESOURCE_EXHAUSTED: embedding API failed after 5 retries"
      ),
  ) as execute:
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  execute.assert_not_called()


def test_replay_does_not_invoke_structural_provider_failure(orchestrator):
  """Provider classification is unreachable until replay is certified."""

  class APITimeoutError(Exception):
    pass

  APITimeoutError.__module__ = "openai"

  messages = [_ai_msg_with_tool_call("generic_media_play", {"query": "x"})]
  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=APITimeoutError("The operation did not complete."),
  ) as execute:
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  execute.assert_not_called()


def test_replay_long_error_prose_still_cannot_create_infra(orchestrator):
  long_err = (
      "RESOURCE_EXHAUSTED: embedding API failed after 5 retries. "
      + "For more information visit https://ai.google.dev/gemini-api/docs/"
      + "x" * 400
  )
  messages = [_ai_msg_with_tool_call("generic_media_play", {"query": "x"})]
  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=Exception(long_err),
  ) as execute:
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  execute.assert_not_called()


def test_replay_never_imports_connector_disposition(orchestrator):
  class RateLimitError(Exception):
    pass

  RateLimitError.__module__ = "anthropic"

  messages = [_ai_msg_with_tool_call("generic_media_play", {"query": "x"})]
  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=RateLimitError("opaque provider error"),
  ) as execute:
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  execute.assert_not_called()


@pytest.mark.parametrize("typed_kind", ["unresolved", "setup"])
def test_replay_rejects_before_typed_tool_failure_can_run(
    orchestrator, typed_kind
):
  from multiverse.exceptions import HarnessInternalError
  from multiverse.exceptions import SetupInfrastructureError

  error = (
      HarnessInternalError(harness="connector", error_kind="tool_state_unknown")
      if typed_kind == "unresolved"
      else SetupInfrastructureError(
          error_kind="connector_authentication",
          phase="tool_call",
          detail="trusted connector rejected its configured credential",
          http_status=401,
      )
  )
  messages = [_ai_msg_with_tool_call("generic_media_play", {"query": "x"})]
  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=error,
  ) as execute:
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  execute.assert_not_called()


def test_replay_rejects_before_any_non_infra_connector_error(orchestrator):
  """No call may mutate state before uncertified replay is rejected."""
  messages = [
      _ai_msg_with_tool_call("generic_media_play", {"query": "x"}),
      _ai_msg_with_tool_call("generic_media_pause", {}),
  ]
  calls = []

  def fake_execute(module, fn, args):
    calls.append(fn)
    if fn == "play":
      raise ValueError("no results found for query")

  with patch(
      "multiverse.utils.model_utils.execute_func",
      side_effect=fake_execute,
  ):
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator.replay_tool_calls_from_history(messages, ["generic_media"])
  assert raised.value.error_kind == "replay_tool_history_uncertified"
  assert calls == []


def _mutating_step(cid):
  """One assistant turn whose tool ALREADY ran inside step()."""
  call = {"name": "gridwell_mail_send", "args": {"to": cid}, "id": cid}
  return (
      AIMessage(content="", tool_calls=[call]),
      {
          "function_call": True,
          "function_responses": [{
              "function_name": "gridwell_mail_send",
              "id": cid,
              "response": "sent",
              "status": "success",
          }],
          "tool_calls": [call],
          "usage": {"total_tokens": 1000},
      },
  )


def _prime(orchestrator):
  orchestrator.agent = MagicMock()
  orchestrator.state.action_agent_history = [
      SystemMessage(content="sys"),
      HumanMessage(content="user query"),
  ]
  orchestrator.state.conversation_history = list(
      orchestrator.state.action_agent_history
  )


def _tool_response_ids(history):
  return [m.tool_call_id for m in history if isinstance(m, ToolMessage)]


def test_executed_turn_survives_model_call_budget_termination(orchestrator):
  _prime(orchestrator)
  orchestrator.agent.step.side_effect = [
      _mutating_step("c1"),
      _mutating_step("c2"),
  ]
  budget = MagicMock()
  budget.over.side_effect = [False, True]
  budget.reason.return_value = "model call budget exceeded"
  orchestrator._model_call_budget = budget

  orchestrator.execute_steps_for_action_agent()

  recorded = [
      tc["id"]
      for message in orchestrator.state.conversation_history
      if isinstance(message, AIMessage)
      for tc in message.tool_calls or []
  ]
  assert "c2" in recorded, f"budget-killed executed turn lost: {recorded}"
  assert "c2" in _tool_response_ids(orchestrator.state.conversation_history)


def test_history_alternates_ai_then_tool_on_the_happy_path(orchestrator):
  """The restructure must not reorder an ordinary trajectory."""
  _prime(orchestrator)
  final = (
      AIMessage(content="done", tool_calls=[]),
      {
          "function_call": False,
          "function_responses": [],
          "tool_calls": [],
          "usage": {},
      },
  )
  orchestrator.agent.step.side_effect = [
      _mutating_step("c1"),
      _mutating_step("c2"),
      final,
  ]
  orchestrator._model_call_budget = None

  orchestrator.execute_steps_for_action_agent()

  kinds = [
      type(m).__name__
      for m in orchestrator.state.conversation_history
      if isinstance(m, (AIMessage, ToolMessage))
  ]
  # Every tool message is immediately preceded by an AI message.
  for i, kind in enumerate(kinds):
    if kind == "ToolMessage":
      assert kinds[i - 1] == "AIMessage", kinds
  ids = _tool_response_ids(orchestrator.state.conversation_history)
  assert ids == ["c1", "c2"], ids


# --- In-process DB capture must be all-or-nothing --------------------------


def test_in_process_capture_raises_when_a_module_fails(orchestrator):
  """Two failed captures must not become {} vs {}, an empty diff.

  An empty diff is indistinguishable from "the model changed nothing", so a
  swallowed capture failure would silently become a scored verdict.
  """
  good = MagicMock()
  good.SimulationEngine.db.get_minified_state.return_value = {"x": 1}
  bad = MagicMock()
  bad.SimulationEngine.db.get_minified_state.side_effect = RuntimeError("boom")

  with patch.dict(
      "multiverse.execution.finalization.loaded_connector_modules",
      {"good": good, "bad": bad},
      clear=False,
  ):
    orchestrator.agent = MagicMock()
    with pytest.raises(UnscoredExecutionError) as raised:
      orchestrator._capture_db_state(["good", "bad"], "final")
    assert raised.value.error_kind == "final_db_capture_incomplete"
    assert raised.value.phase == "state_fetch"


def test_in_process_capture_raises_when_a_module_is_absent(orchestrator):
  """The exact requested module set must be present, not just non-empty."""
  good = MagicMock()
  good.SimulationEngine.db.get_minified_state.return_value = {"x": 1}

  with patch.dict(
      "multiverse.execution.finalization.loaded_connector_modules",
      {"good": good},
      clear=True,
  ):
    orchestrator.agent = MagicMock()
    with pytest.raises(SetupInfrastructureError) as raised:
      orchestrator._capture_db_state(["good", "missing"], "initial")
    assert raised.value.error_kind == "initial_db_capture_incomplete"
    assert raised.value.phase == "setup"


def test_in_process_capture_returns_full_state_on_success(orchestrator):
  m = MagicMock()
  m.SimulationEngine.db.get_minified_state.return_value = {"x": 1}
  with patch.dict(
      "multiverse.execution.finalization.loaded_connector_modules",
      {"a": m, "b": m},
      clear=True,
  ):
    orchestrator.agent = MagicMock()
    state = orchestrator._capture_db_state(["a", "b"], "final")
  assert set(state) == {"a", "b"}


def test_native_final_assertions_use_the_shared_harness_budget():
  """Native and tool-server harness paths share one assertion budget."""
  from multiverse.agents import harness_agent
  from multiverse.config import FINAL_ASSERTION_BUDGET_SECONDS
  from multiverse.execution import engine

  assert harness_agent.FINAL_ASSERTION_BUDGET_SECONDS is (
      FINAL_ASSERTION_BUDGET_SECONDS
  )
  with patch.object(
      engine,
      "execute_assertion_code_within_budget",
      return_value=(True, "success", None),
  ) as budgeted:
    assert engine.NotebookExecutor.execute_final_assertions(["assert 1"]) == (
        True,
        "success",
        None,
    )
  budgeted.assert_called_once_with(["assert 1"], FINAL_ASSERTION_BUDGET_SECONDS)
