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

"""Tests for multiverse.agents.adk_agent."""

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from typing import AsyncGenerator
from typing import Optional
import unittest
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

# Skip entire module if google.adk is not available
google_adk = pytest.importorskip("google.adk")

from google.adk.models.base_llm import BaseLlm
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.lite_llm import LiteLLMClient as AdkLiteLLMClient
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.planners import built_in_planner
from google.genai import types as genai_types
from pydantic import Field

from multiverse.agents.adk_agent import _AdkModelTiming
from multiverse.agents.adk_agent import _DeterministicAdkLiteLLMClient
from multiverse.agents.adk_agent import _MultiVerseReflectAndRetryToolPlugin
from multiverse.agents.adk_agent import AdkActionAgent
from multiverse.agents.adk_agent import tool_executor
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import install_credential_snapshot
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.llm.litellm_runtime import litellm
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import HumanMessage
from multiverse.llm.messages import SystemMessage
from multiverse.utils.timing import timing


def test_adk_import_bootstraps_litellm_before_dotenv_autoload(tmp_path):
  (tmp_path / ".env").write_text(
      "MULTIVERSE_LITELLM_IMPORT_MARKER=ambient\nLITELLM_MODIFY_PARAMS=true\n",
      encoding="utf-8",
  )
  environment = os.environ.copy()
  for name in (
      "LITELLM_MODE",
      "LITELLM_MODIFY_PARAMS",
      "MULTIVERSE_LITELLM_IMPORT_MARKER",
  ):
    environment.pop(name, None)
  environment["GOOGLE_GENAI_USE_VERTEXAI"] = "true"
  project_root = Path(__file__).resolve().parents[4]
  environment["PYTHONPATH"] = os.pathsep.join(
      filter(None, (str(project_root), environment.get("PYTHONPATH", "")))
  )
  result = subprocess.run(
      [
          sys.executable,
          "-c",
          (
              "import json, os; import multiverse.agents.adk_agent; "
              "from multiverse.llm.litellm_runtime import litellm; "
              "print(json.dumps({'marker': os.getenv("
              "'MULTIVERSE_LITELLM_IMPORT_MARKER'), "
              "'mode': litellm.litellm_mode, "
              "'modify': litellm.modify_params, "
              "'vertex': os.getenv('GOOGLE_GENAI_USE_VERTEXAI')}))"
          ),
      ],
      cwd=tmp_path,
      env=environment,
      check=True,
      capture_output=True,
      text=True,
  )
  observed = json.loads(result.stdout.splitlines()[-1])
  assert observed == {
      "marker": None,
      "mode": "PRODUCTION",
      "modify": False,
      "vertex": None,
  }


def test_deterministic_adk_litellm_client_resets_globals_per_dispatch():
  client = _DeterministicAdkLiteLLMClient()
  with patch(
      "litellm.main.completion",
      return_value=MagicMock(),
  ) as litellm_dispatch:
    litellm.modify_params = True
    litellm.drop_params = True
    # Set this after client construction to prove per-dispatch policy removes
    # ambient Anthropic request settings before calling LiteLLM.
    os.environ["LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX"] = "true"
    asyncio.run(
        client.acompletion(
            model="anthropic/claude-shadow-test",
            messages=[{"role": "user", "content": "hi"}],
            tools=[],
            api_key="key",
            api_base="https://frozen-adk.example",
            max_tokens=4096,
        )
    )
  assert "LITELLM_ANTHROPIC_DISABLE_URL_SUFFIX" not in os.environ
  assert litellm.modify_params is False
  assert litellm.drop_params is False
  assert (
      litellm_dispatch.call_args.kwargs["api_base"]
      == "https://frozen-adk.example"
  )
  assert litellm_dispatch.call_args.kwargs["max_tokens"] == 4096


class MockLlm(BaseLlm):
  """A stateful mock LLM for testing that conforms to the ADK's BaseLlm interface."""

  model: str = "mock-llm"
  # Declare state fields for Pydantic
  yield_tool_call: bool = Field(default=False)
  final_text: str = Field(default="Mock response")
  tool_call_to_yield: Optional[genai_types.FunctionCall] = Field(default=None)

  async def generate_content_async(
      self, llm_request: LlmRequest, stream: bool = False
  ) -> AsyncGenerator[LlmResponse, None]:
    parts = []
    # On the first call for a tool test, yield ONLY the tool call.
    if self.yield_tool_call:
      if self.tool_call_to_yield:
        parts.append(genai_types.Part(function_call=self.tool_call_to_yield))
      # Immediately switch state so the next call yields text.
      self.yield_tool_call = False
    else:
      # On the second call (or for non-tool tests), yield the final text.
      parts.append(genai_types.Part(text=self.final_text))

    llm_response = LlmResponse(
        content=genai_types.Content(parts=parts, role="model"),
        finish_reason=genai_types.FinishReason.STOP,
    )
    yield llm_response


class _UsageMockLlm(MockLlm):
  """MockLlm that attaches usage_metadata to every response, so the agent's
  per-event model-invocation counting (the model-call budget unit) fires."""

  async def generate_content_async(
      self, llm_request: LlmRequest, stream: bool = False
  ) -> AsyncGenerator[LlmResponse, None]:
    async for r in MockLlm.generate_content_async(self, llm_request, stream):
      r.usage_metadata = genai_types.GenerateContentResponseUsageMetadata(
          prompt_token_count=5, candidates_token_count=3
      )
      yield r


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_tool_executor_payload_logging_is_debug_only(log_level, caplog, capsys):
  args = {"query": "private tool arguments"}
  result = {"records": ["tool response"]}
  with (
      caplog.at_level(log_level, logger="multiverse.agents.adk_agent"),
      patch(
          "multiverse.agents.adk_agent.execute_func", return_value=result
      ) as execute,
  ):
    assert tool_executor("test_tool_search", args, ["test_tool"]) is result

  execute.assert_called_once_with("test_tool", "search", args)
  assert capsys.readouterr().out == ""
  assert ("private tool arguments" in caplog.text) == (
      log_level == logging.DEBUG
  )


@pytest.mark.parametrize("log_level", [logging.INFO, logging.DEBUG])
def test_agent_initialization_diagnostics_are_debug_only(
    log_level, caplog, capsys
):
  schema = {
      "name": "test_tool_search",
      "description": "Searches for something.",
      "parameters": {"type": "object", "properties": {}},
  }
  with (
      caplog.at_level(log_level, logger="multiverse.agents.adk_agent"),
      patch("multiverse.agents.adk_agent.SchemaProcessor") as processor,
      patch(
          "multiverse.agents.adk_agent.build_action_system_prompt",
          return_value="private system prompt",
      ),
      patch(
          "multiverse.agents.adk_agent.json.dumps", wraps=json.dumps
      ) as dumps,
  ):
    processor.return_value.transform_schemas.return_value = [schema]
    model = MockLlm()
    agent = AdkActionAgent(
        {"model": "mock-llm", "model_obj": model}, ["test_tool"]
    )

  assert agent._adk_agent.instruction == "private system prompt"
  assert agent._adk_agent.model is model
  assert agent._adk_agent.tools[0].name == "test_tool_search"
  assert capsys.readouterr().out == ""
  is_debug = log_level == logging.DEBUG
  assert ("private system prompt" in caplog.text) == is_debug
  assert ("ADK Tool Schema Summary" in caplog.text) == is_debug
  assert (
      any(call.args and call.args[0] is schema for call in dumps.call_args_list)
      == is_debug
  )


@pytest.fixture(autouse=True)
def _standard_provider_keys(monkeypatch):
  """LiteLLM routes require the selected model's credential; provide test ones."""
  for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY"):
    monkeypatch.setenv(name, "test-key")


class TestAdkActionAgent(unittest.TestCase):

  def setUp(self):
    # This patch is still needed because SchemaProcessor is used in __init__
    self.schema_patcher = patch("multiverse.agents.adk_agent.SchemaProcessor")
    self.mock_schema_processor = self.schema_patcher.start()
    self.mock_schema_processor.return_value.transform_schemas.return_value = [{
        "name": "test_tool_search",
        "description": "Searches for something.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
        },
    }]

    self.mock_llm = MockLlm()

  def tearDown(self):
    self.schema_patcher.stop()

  def test_registered_claude_alias_uses_litellm_with_declared_budget(self):
    for alias in ("claude_sonnet_4_5",):
      with self.subTest(alias=alias):
        self.mock_schema_processor.return_value.transform_schemas.reset_mock()
        app_p, runner_p = self._patch_runner_app()
        with (
            patch("multiverse.agents.adk_agent.AdkLlmAgent"),
            patch("multiverse.agents.adk_agent.LiteLlm") as mock_litellm,
            patch(
                "multiverse.agents.adk_agent._resolve_litellm_anthropic_base",
                return_value=None,
            ),
            app_p,
            runner_p,
        ):
          AdkActionAgent(config={"model": alias}, tools=[])

        kwargs = mock_litellm.call_args.kwargs
        self.assertEqual(
            kwargs["model"], "anthropic/claude-sonnet-4-5-20250929"
        )
        self.assertEqual(
            kwargs["thinking"], {"type": "enabled", "budget_tokens": 48000}
        )
        self.mock_schema_processor.return_value.transform_schemas.assert_called_once_with(
            [], model_name=alias
        )

  def test_registered_openrouter_alias_keeps_openrouter_wire_prefix(self):
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent"),
        patch("multiverse.agents.adk_agent.LiteLlm") as mock_litellm,
        app_p,
        runner_p,
    ):
      AdkActionAgent(config={"model": "gpt_oss_120b"}, tools=[])

    self.assertEqual(
        mock_litellm.call_args.kwargs["model"],
        "openrouter/openai/gpt-oss-120b",
    )

  def test_openai_models_use_the_responses_bridge_client(self):
    # ADK's chat-completion calls reach OpenAI's Responses API through
    # MultiVerse's bridge client, so GPT-6 runs on ADK too.
    from multiverse.agents.adk_agent import _ResponsesAdkLiteLLMClient

    for model in ("gpt_6_astra", "litellm/openai/gpt-6-astra"):
      with self.subTest(model=model):
        app_p, runner_p = self._patch_runner_app()
        with (
            patch("multiverse.agents.adk_agent.AdkLlmAgent"),
            patch(
                "multiverse.agents.adk_agent._ResponsesLiteLlm"
            ) as mock_litellm,
            app_p,
            runner_p,
        ):
          AdkActionAgent(config={"model": model}, tools=[])
        self.assertEqual(
            mock_litellm.call_args.kwargs["model"], "openai/gpt-6-astra"
        )
        self.assertNotIn("allowed_openai_params", mock_litellm.call_args.kwargs)
        self.assertIsInstance(
            mock_litellm.return_value.llm_client, _ResponsesAdkLiteLLMClient
        )

  def test_registered_openai_alias_uses_adk_litellm_connector(self):
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent"),
        patch("multiverse.agents.adk_agent._ResponsesLiteLlm") as mock_litellm,
        app_p,
        runner_p,
    ):
      AdkActionAgent(config={"model": "gpt_5_4"}, tools=[])

    self.assertEqual(mock_litellm.call_args.kwargs["model"], "openai/gpt-5.4")

  def test_custom_api_key_env_reaches_the_litellm_client(self):
    from dataclasses import replace

    from multiverse.models.model_config import get_model_configuration

    custom = replace(
        get_model_configuration("gpt_5_4"), api_key_env="AUDIT_CUSTOM_KEY"
    )
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent"),
        patch("multiverse.agents.adk_agent._ResponsesLiteLlm") as mock_litellm,
        patch(
            "multiverse.agents.adk_agent.get_model_configuration",
            return_value=custom,
        ),
        patch(
            "multiverse.agents.adk_agent.resolve_api_keys",
            side_effect=lambda name: (
                ["custom-key"] if name == "AUDIT_CUSTOM_KEY" else ["standard"]
            ),
        ),
        app_p,
        runner_p,
    ):
      AdkActionAgent(config={"model": "gpt_5_4"}, tools=[])

    self.assertEqual(mock_litellm.call_args.kwargs["api_key"], "custom-key")

  @staticmethod
  def _patch_runner_app():
    """Patch App/InMemoryRunner for tests that mock AdkLlmAgent.

    App is a pydantic model that validates root_agent as a real BaseAgent,
    so it rejects the MagicMock those tests inject.
    """
    return (
        patch("multiverse.agents.adk_agent.App"),
        patch(
            "multiverse.agents.adk_agent.InMemoryRunner",
            **{"return_value.session_service.create_session": AsyncMock()},
        ),
    )

  def test_initialization_st(self):
    """Test agent initialization with a Single-Turn configuration."""
    st_config = {
        "model": "gemini-1.5-pro",
        "model_obj": self.mock_llm,
        "is_multiturn_sample": False,
        "is_cursor_sample": False,
        "developer_instruction_text": "Follow these ST instructions.",
    }
    # We need to patch the AdkLlmAgent to inspect its init call
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent") as MockAdkLlmAgent,
        app_p,
        runner_p,
    ):
      agent = AdkActionAgent(config=st_config, tools=[])
      init_kwargs = MockAdkLlmAgent.call_args.kwargs
      self.assertIn("Follow these ST instructions.", init_kwargs["instruction"])
      self.assertNotIn(
          "action_agent_system_instruction", init_kwargs["instruction"]
      )

  def test_initialization_st_with_global_context_variables(self):
    """Test ST agent initialization includes global_context_variables in system prompt."""
    st_config = {
        "model": "gemini-1.5-pro",
        "model_obj": self.mock_llm,
        "is_multiturn_sample": False,
        "is_cursor_sample": False,
        "developer_instruction_text": "Follow these ST instructions.",
        "global_context_variables": "User is a developer.",
    }
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent") as MockAdkLlmAgent,
        app_p,
        runner_p,
    ):
      agent = AdkActionAgent(config=st_config, tools=[])
      init_kwargs = MockAdkLlmAgent.call_args.kwargs
      self.assertIn("Follow these ST instructions.", init_kwargs["instruction"])
      self.assertIn("User is a developer.", init_kwargs["instruction"])

  def test_initialization_mt(self):
    """Test agent initialization with a Multi-Turn configuration."""
    mt_config = {
        "model": "gemini-1.5-pro",
        "model_obj": self.mock_llm,
        "is_multiturn_sample": True,
        "MT_configuration": {},
        "developer_instruction_text": "Follow these MT instructions.",
        "global_context_variables": "User is a developer.",
    }
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent") as MockAdkLlmAgent,
        app_p,
        runner_p,
    ):
      agent = AdkActionAgent(config=mt_config, tools=[])
      init_kwargs = MockAdkLlmAgent.call_args.kwargs
      self.assertIn("Follow these MT instructions.", init_kwargs["instruction"])
      self.assertIn("User is a developer.", init_kwargs["instruction"])

  def test_user_placement_omits_the_developer_instruction_from_the_adk_prompt(
      self,
  ):
    """ADK honours the same placement option as every other agent type; under
    "user" the engine prepends the block to the first turn, so leaving it in the
    instruction here would deliver it twice."""
    st_config = {
        "model": "gemini-1.5-pro",
        "model_obj": self.mock_llm,
        "is_multiturn_sample": False,
        "is_cursor_sample": False,
        "developer_instruction_text": "Follow these ST instructions.",
    }
    app_p, runner_p = self._patch_runner_app()
    with (
        patch.dict(
            os.environ, {"MULTIVERSE_DEVELOPER_INSTRUCTION_PLACEMENT": "user"}
        ),
        patch("multiverse.agents.adk_agent.AdkLlmAgent") as MockAdkLlmAgent,
        app_p,
        runner_p,
    ):
      AdkActionAgent(config=st_config, tools=[])

    instruction = MockAdkLlmAgent.call_args.kwargs["instruction"]
    self.assertNotIn("Follow these ST instructions.", instruction)
    self.assertNotIn("ADDITIONAL MANDATORY INSTRUCTIONS", instruction)

  def test_step_text_response(self):
    """Test a simple text response from the agent's step method."""
    self.mock_llm.final_text = "Hello, world!"

    config = {"model": "mock", "model_obj": self.mock_llm}
    agent = AdkActionAgent(config=config, tools=[])

    conversation_history = [HumanMessage(content="Hi")]
    model_response, response_dict = agent.step(conversation_history)

    self.assertEqual(model_response.content, "Hello, world!")
    self.assertEqual(len(model_response.tool_calls), 0)
    self.assertFalse(response_dict["function_call"])
    self.assertEqual(len(response_dict["function_responses"]), 0)

  def test_non_human_input_raises_typed_internal_error_with_exact_zero(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )

    with self.assertRaises(HarnessInternalError) as raised:
      agent.step([AIMessage(content="not a new user turn")])

    self.assertEqual(raised.exception.harness, "adk")
    self.assertEqual(
        raised.exception.error_kind, "invalid_conversation_history"
    )
    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  def test_step_text_response_records_model_timing_and_heartbeats(self):
    """ADK model calls must appear in the shared timing/watchdog stream."""
    self.mock_llm.final_text = "Hello, world!"
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )

    timing.reset()
    try:
      with patch("multiverse.utils.timing._watchdog.heartbeat") as heartbeat:
        agent.step([HumanMessage(content="Hi")])
      with timing._data_lock:
        entries = list(timing._entries)
      self.assertEqual([label for label, _ in entries], ["llm:mock-llm"])
      self.assertGreaterEqual(heartbeat.call_count, 2)
    finally:
      timing.reset()

  @patch(
      "multiverse.agents.adk_agent.tool_executor",
      return_value="Search successful.",
  )
  def test_step_tool_call_response(self, mock_tool_executor):
    """Test a response involving a tool call."""
    # Configure the mock to first yield a tool call, then a final text response
    self.mock_llm.yield_tool_call = True
    self.mock_llm.tool_call_to_yield = genai_types.FunctionCall(
        name="test_tool_search", args={"query": "testing"}
    )
    self.mock_llm.final_text = "I have performed the search."

    config = {"model": "mock", "model_obj": self.mock_llm}
    tools = ["test_tool"]
    agent = AdkActionAgent(config=config, tools=tools)

    conversation_history = [HumanMessage(content="Search for 'testing'")]
    model_response, response_dict = agent.step(conversation_history)

    # The final text content from the model
    self.assertEqual(model_response.content, "I have performed the search.")

    # Final AIMessage carries content only — tool_calls live on intermediate
    # AIMessages appended to conversation_history (1:1 paired format,
    # matching LLMAgent + HarnessAgent).
    self.assertEqual(len(model_response.tool_calls), 0)

    # conversation_history should have intermediate messages appended:
    # [HumanMessage, AI(tool_call), ToolMessage(result)]
    from multiverse.llm.messages import ToolMessage

    self.assertEqual(len(conversation_history), 3)
    ai_intermediate = conversation_history[1]
    self.assertIsInstance(ai_intermediate, AIMessage)
    self.assertEqual(ai_intermediate.content, "")
    self.assertEqual(len(ai_intermediate.tool_calls), 1)
    self.assertEqual(ai_intermediate.tool_calls[0]["name"], "test_tool_search")
    self.assertEqual(
        ai_intermediate.tool_calls[0]["args"], {"query": "testing"}
    )
    self.assertIsInstance(conversation_history[2], ToolMessage)
    self.assertEqual(conversation_history[2].content, "Search successful.")

    # The response carries execution results; calls live in canonical history.
    self.assertTrue(response_dict["function_call"])
    self.assertEqual(len(response_dict["function_responses"]), 1)
    self.assertEqual(
        response_dict["function_responses"][0]["function_name"],
        "test_tool_search",
    )
    self.assertEqual(
        response_dict["function_responses"][0]["response"], "Search successful."
    )

  def test_typed_tool_outcomes_escape_adk_by_identity(self):
    cases = (
        SetupInfrastructureError(
            error_kind="invalid_key",
            phase="tool_call",
            detail="provider rejected configured key",
        ),
        UnscoredExecutionError(
            error_kind="connector_protocol",
            phase="tool_call",
            detail="connector did not produce a trusted result",
        ),
    )
    for error in cases:
      with self.subTest(error_type=type(error).__name__):
        llm = MockLlm()
        llm.yield_tool_call = True
        llm.tool_call_to_yield = genai_types.FunctionCall(
            name="test_tool_search", args={"query": "testing"}
        )

        with (
            patch(
                "multiverse.agents.adk_agent.tool_executor",
                side_effect=error,
            ) as mocked_executor,
        ):
          agent = AdkActionAgent(
              config={"model": "mock", "model_obj": llm},
              tools=["test_tool"],
          )
          with self.assertRaises(type(error)) as raised:
            agent.step([HumanMessage(content="Search")])

        self.assertIs(raised.exception, error)
        mocked_executor.assert_called_once()

  def test_adk_plugin_still_reflects_ordinary_tool_error(self):
    plugin = _MultiVerseReflectAndRetryToolPlugin(
        max_retries=3, throw_exception_if_retry_exceeded=False
    )
    tool = SimpleNamespace(name="test_tool_search")
    tool_context = SimpleNamespace(invocation_id="invocation-1")

    result = asyncio.run(
        plugin.on_tool_error_callback(
            tool=tool,
            tool_args={"query": "bad"},
            tool_context=tool_context,
            error=ValueError("invalid tool argument"),
        )
    )

    self.assertEqual(
        result["response_type"], "ERROR_HANDLED_BY_REFLECT_AND_RETRY_PLUGIN"
    )
    self.assertEqual(result["retry_count"], 1)

  @patch(
      "multiverse.agents.adk_agent.tool_executor",
      return_value="Search successful.",
  )
  def test_step_tool_turn_records_each_model_and_tool_timing(
      self, _mock_tool_executor
  ):
    """A tool turn is two generations around one executed tool call."""
    llm = _UsageMockLlm()
    llm.yield_tool_call = True
    llm.tool_call_to_yield = genai_types.FunctionCall(
        name="test_tool_search", args={"query": "testing"}
    )
    llm.final_text = "done"
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": llm}, tools=["test_tool"]
    )

    timing.reset()
    try:
      with patch("multiverse.utils.timing._watchdog.heartbeat") as heartbeat:
        _, response_dict = agent.step([HumanMessage(content="Search")])
      with timing._data_lock:
        labels = [label for label, _ in timing._entries]
      self.assertEqual(labels.count("llm:mock-llm"), 2)
      self.assertEqual(labels.count("tool:test_tool_search"), 1)
      self.assertEqual(response_dict["usage"]["model_calls"], 2)
      self.assertGreaterEqual(heartbeat.call_count, 6)
    finally:
      timing.reset()

  def test_model_timing_waits_for_final_stream_chunk(self):
    """A partial ADK response must not close the logical model interval."""
    bridge = _AdkModelTiming("llm:streaming-model")
    timing.reset()
    try:
      with patch("multiverse.utils.timing._watchdog.heartbeat") as heartbeat:
        bridge.before_model(callback_context=None, llm_request=None)
        bridge.after_model(
            callback_context=None,
            llm_response=MagicMock(partial=True),
        )
        with timing._data_lock:
          self.assertEqual(timing._entries, [])
        bridge.after_model(
            callback_context=None,
            llm_response=MagicMock(partial=False),
        )
      with timing._data_lock:
        entries = list(timing._entries)
      self.assertEqual([label for label, _ in entries], ["llm:streaming-model"])
      self.assertEqual(bridge.started_calls, 1)
      self.assertEqual(heartbeat.call_count, 2)
    finally:
      bridge.close_pending()
      timing.reset()

  def test_model_boundary_scrubs_late_vertex_routing_mutation(self):
    bridge = _AdkModelTiming("llm:gemini")
    timing.reset()
    try:
      with patch.dict(
          os.environ, {"GOOGLE_GENAI_USE_VERTEXAI": "true"}, clear=False
      ):
        bridge.before_model(callback_context=None, llm_request=None)
        self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", os.environ)
    finally:
      bridge.close_pending()
      timing.reset()

  def test_step_reports_model_calls_in_usage(self):
    """ADK counts model entry even when usage_metadata is absent."""
    llm = MockLlm()
    llm.final_text = "done"
    config = {"model": "mock", "model_obj": llm}
    agent = AdkActionAgent(config=config, tools=[])

    _, response_dict = agent.step([HumanMessage(content="hi")])

    self.assertIn("model_calls", response_dict["usage"])
    # One text-only response → one model invocation counted.
    self.assertEqual(response_dict["usage"]["model_calls"], 1)
    self.assertIs(response_dict["usage"]["model_calls_complete"], True)

  @patch(
      "multiverse.agents.adk_agent.tool_executor",
      return_value="ok",
  )
  def test_no_usage_tool_then_final_counts_two_model_entries(
      self, _mock_tool_executor
  ):
    llm = MockLlm()
    llm.yield_tool_call = True
    llm.tool_call_to_yield = genai_types.FunctionCall(
        name="test_tool_search", args={"query": "x"}
    )
    llm.final_text = "done"
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": llm}, tools=["test_tool"]
    )

    _, response_dict = agent.step([HumanMessage(content="search")])

    self.assertEqual(response_dict["usage"]["model_calls"], 2)
    self.assertEqual(response_dict["usage"]["total_tokens"], 0)
    self.assertIs(response_dict["usage"]["model_calls_complete"], True)

  def test_model_entry_before_runner_error_is_retained_as_incomplete(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )

    async def run_async(**_kwargs):
      agent._model_timing.before_model(None, None)
      raise RuntimeError("provider response parser failed")
      yield  # pragma: no cover - makes this an async generator

    agent._runner.run_async = run_async
    with self.assertRaisesRegex(RuntimeError, "parser failed"):
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(agent._last_usage["model_calls"], 1)
    self.assertEqual(agent._last_usage["total_tokens"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], False)

  def test_runner_failure_before_model_entry_preserves_exact_zero(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )

    async def run_async(**_kwargs):
      raise RuntimeError("runner failed before model entry")
      yield  # pragma: no cover - makes this an async generator

    agent._runner.run_async = run_async
    with self.assertRaisesRegex(RuntimeError, "before model entry"):
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  def test_structured_adk_terminal_errors_are_typed(self):
    """Model-owned limit/refusal terminals are scoreable failures; execution-
    owned conflicts, failures, and cancellations remain unscored."""
    cases = (
        (
            {"finish_reason": genai_types.FinishReason.MAX_TOKENS},
            "output_limit",
            ScoreableModelError,
        ),
        (
            {"finish_reason": genai_types.FinishReason.SAFETY},
            "policy_block",
            ScoreableModelError,
        ),
        (
            {
                "finish_reason": genai_types.FinishReason.MAX_TOKENS,
                "error_message": "provider supplied additional detail",
            },
            "output_limit",
            ScoreableModelError,
        ),
        (
            {
                "finish_reason": genai_types.FinishReason.SAFETY,
                "error_message": "provider supplied additional detail",
            },
            "policy_block",
            ScoreableModelError,
        ),
        (
            {
                "finish_reason": genai_types.FinishReason.STOP,
                "error_code": "upstream_failed",
            },
            "terminal_metadata_conflict",
            UnscoredExecutionError,
        ),
        (
            {"error_code": "upstream_failed"},
            "model_call_failed",
            UnscoredExecutionError,
        ),
        (
            {"error_message": "provider detail"},
            "model_call_failed",
            UnscoredExecutionError,
        ),
        (
            {"interrupted": True},
            "model_call_cancelled",
            UnscoredExecutionError,
        ),
    )
    for event_fields, error_kind, expected_class in cases:
      with self.subTest(error_kind=error_kind):
        agent = AdkActionAgent(
            config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
        )
        fields = {
            "usage_metadata": None,
            "content": genai_types.Content(
                role="model",
                parts=[genai_types.Part.from_text(text="partial")],
            ),
            "finish_reason": None,
            "error_code": None,
            "error_message": None,
            "interrupted": None,
            **event_fields,
        }
        event = SimpleNamespace(**fields)

        async def run_async(**_kwargs):
          agent._model_timing.before_model(None, None)
          yield event

        agent._runner.run_async = run_async
        with self.assertRaises(expected_class) as raised:
          agent.step([HumanMessage(content="hi")])

        self.assertEqual(raised.exception.error_kind, error_kind)
        if expected_class is UnscoredExecutionError:
          self.assertEqual(raised.exception.phase, "model_call")

  def test_missing_adk_terminal_callback_is_unresolved(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )
    event = SimpleNamespace(
        usage_metadata=None,
        content=genai_types.Content(
            role="model", parts=[genai_types.Part.from_text(text="partial")]
        ),
        finish_reason=None,
        error_code=None,
        error_message=None,
        interrupted=None,
    )

    async def run_async(**_kwargs):
      agent._model_timing.before_model(None, None)
      yield event

    agent._runner.run_async = run_async

    with self.assertRaises(UnscoredExecutionError) as raised:
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(
        raised.exception.error_kind, "adk_terminal_callback_missing"
    )

  def test_adk_terminal_callback_without_status_is_unresolved(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )
    event = SimpleNamespace(
        usage_metadata=None,
        content=genai_types.Content(
            role="model", parts=[genai_types.Part.from_text(text="partial")]
        ),
        finish_reason=None,
        error_code=None,
        error_message=None,
        interrupted=None,
        partial=False,
    )

    async def run_async(**_kwargs):
      agent._model_timing.before_model(None, None)
      agent._model_timing.after_model(None, event)
      yield event

    agent._runner.run_async = run_async

    with self.assertRaises(UnscoredExecutionError) as raised:
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(raised.exception.error_kind, "terminal_status_missing")

  def test_gemini_malformed_tool_finish_remains_scoreable(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )
    event = SimpleNamespace(
        usage_metadata=None,
        content=None,
        finish_reason="MALFORMED_FUNCTION_CALL",
        error_code=None,
        error_message=None,
        interrupted=None,
    )

    async def run_async(**_kwargs):
      agent._model_timing.before_model(None, None)
      agent._model_timing.after_model(None, event)
      yield event

    agent._runner.run_async = run_async

    with self.assertRaises(ScoreableModelError) as raised:
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(raised.exception.error_kind, "malformed")

  def test_model_call_counter_is_scoped_per_mt_turn(self):
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )

    _, first = agent.step([HumanMessage(content="turn one")])
    _, second = agent.step([HumanMessage(content="turn two")])

    self.assertEqual(first["usage"]["model_calls"], 1)
    self.assertEqual(second["usage"]["model_calls"], 1)
    self.assertEqual(agent._model_timing.started_calls, 2)

  def test_model_call_cap_is_cumulative_across_mt_turns(self):
    agent = AdkActionAgent(
        config={
            "model": "mock",
            "model_obj": self.mock_llm,
            "max_model_calls_allowed": 1,
        },
        tools=[],
    )

    _, first = agent.step([HumanMessage(content="turn one")])
    self.assertEqual(first["usage"]["model_calls"], 1)

    with self.assertRaisesRegex(RuntimeError, r"budget: 1, used: 2"):
      agent.step([HumanMessage(content="turn two")])
    self.assertEqual(agent._last_usage["model_calls"], 1)
    self.assertIs(agent._last_usage["model_calls_complete"], False)

  @patch(
      "multiverse.agents.adk_agent.tool_executor",
      return_value="ok",
  )
  def test_step_aborts_when_model_call_budget_exceeded(
      self, _mock_tool_executor
  ):
    """ADK raises a model-call budget RuntimeError mid-loop once its model
    invocations exceed max_model_calls_allowed — the force-fail path used by
    evaluate.py."""
    llm = _UsageMockLlm()
    llm.yield_tool_call = True
    llm.tool_call_to_yield = genai_types.FunctionCall(
        name="test_tool_search", args={"query": "x"}
    )
    llm.final_text = "done"
    # Budget of 1: the first response (tool call) is allowed; the second
    # response (final text) makes model_calls=2 > 1 and trips the abort.
    config = {"model": "mock", "model_obj": llm, "max_model_calls_allowed": 1}
    agent = AdkActionAgent(config=config, tools=["test_tool"])

    with self.assertRaises(RuntimeError) as ctx:
      agent.step([HumanMessage(content="search")])
    self.assertIn("model-call budget exceeded", str(ctx.exception))
    self.assertEqual(agent._last_usage["model_calls"], 2)
    self.assertIs(agent._last_usage["model_calls_complete"], False)

  def test_deadline_accounts_usage_from_just_completed_event(self):
    """Usage arriving just after the wall deadline must survive the abort."""
    agent = AdkActionAgent(
        config={"model": "mock", "model_obj": self.mock_llm}, tools=[]
    )
    # An already-expired deadline exercises the same production branch without
    # monkey-patching ``time.monotonic`` globally (asyncio uses that same
    # module object for its event-loop clock).
    agent._turn_deadline = -1
    event = MagicMock()
    event.usage_metadata = MagicMock(
        prompt_token_count=13,
        candidates_token_count=5,
    )
    event.content = None

    async def run_async(**_kwargs):
      # The real ADK runner fires before_model before emitting the completed
      # usage-bearing event. Preserve that boundary in this runner stub.
      agent._model_timing.before_model(None, None)
      yield event

    agent._runner.run_async = run_async
    with self.assertRaises(TransientInfrastructureError):
      agent.step([HumanMessage(content="hi")])

    self.assertEqual(agent._last_usage["input_tokens"], 13)
    self.assertEqual(agent._last_usage["output_tokens"], 5)
    self.assertEqual(agent._last_usage["total_tokens"], 18)
    self.assertEqual(agent._last_usage["model_calls"], 1)
    self.assertIs(agent._last_usage["model_calls_complete"], False)

  @patch(
      "multiverse.agents.adk_agent.tool_executor",
      return_value="ok",
  )
  def test_step_flushes_partial_tool_calls_on_budget_abort(
      self, _mock_tool_executor
  ):
    """Regression: when ADK aborts mid-loop on a budget, the tool calls it
    already completed must be flushed into the trajectory (the `finally` in
    _run_turn_async) rather than dropped. Without it, a budget-cut ADK turn
    saves only system+human and the viewer / number_of_api_calls (both projected
    from the trajectory) show zero tool calls."""
    from multiverse.llm.messages import ToolMessage

    llm = _UsageMockLlm()
    llm.yield_tool_call = True
    llm.tool_call_to_yield = genai_types.FunctionCall(
        name="test_tool_search", args={"query": "x"}
    )
    llm.final_text = "done"
    # Budget of 1: the first response (tool call) is allowed and executes; the
    # second response trips the abort AFTER that call has completed.
    config = {"model": "mock", "model_obj": llm, "max_model_calls_allowed": 1}
    agent = AdkActionAgent(config=config, tools=["test_tool"])

    conversation_history = [HumanMessage(content="search")]
    with self.assertRaises(RuntimeError) as ctx:
      agent.step(conversation_history)
    self.assertIn("budget exceeded", str(ctx.exception))

    # The completed tool call survives in the trajectory despite the abort.
    ai_with_calls = [
        m
        for m in conversation_history
        if isinstance(m, AIMessage) and m.tool_calls
    ]
    self.assertTrue(
        ai_with_calls,
        "tool call completed before the abort was dropped from history",
    )
    self.assertEqual(ai_with_calls[0].tool_calls[0]["name"], "test_tool_search")
    self.assertTrue(
        any(isinstance(m, ToolMessage) for m in conversation_history)
    )

  def test_step_unsupported_message_type(self):
    """Unsupported history is a typed zero-call adapter failure."""
    config = {"model": "mock", "model_obj": self.mock_llm}
    agent = AdkActionAgent(config=config, tools=[])

    conversation_history = [
        SystemMessage(content="This is not a human message.")
    ]
    with self.assertRaises(HarnessInternalError) as raised:
      agent.step(conversation_history)

    self.assertEqual(
        raised.exception.error_kind, "invalid_conversation_history"
    )
    self.assertEqual(agent._last_usage["model_calls"], 0)
    self.assertIs(agent._last_usage["model_calls_complete"], True)

  @patch("multiverse.agents.adk_agent.get_model_configuration")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  def test_initialization_without_model_obj_google_provider(
      self, MockAdkLlmAgent, _MockApp, _MockRunner, mock_get_model_config
  ):
    """Test model initialization for a Google provider when no model_obj is passed."""
    mock_model_info = MagicMock()
    mock_model_info.provider = "google"
    mock_model_info.transport = "native"
    mock_model_info.name = "gemini-1.5-pro-test"
    mock_model_info.supports_thinking = True
    mock_model_info.thinking_level = "HIGH"
    mock_model_info.default_temperature = None
    mock_model_info.max_tokens = None
    mock_model_info.request_output_cap.return_value = None
    mock_get_model_config.return_value = mock_model_info

    config = {"model": "gemini-test"}  # No model_obj
    with patch.dict(
        os.environ, {"GOOGLE_GENAI_USE_VERTEXAI": "true"}, clear=False
    ):
      agent = AdkActionAgent(config=config, tools=[])
      self.assertNotIn("GOOGLE_GENAI_USE_VERTEXAI", os.environ)

    # Verify that the model name string was passed to the ADK Agent
    init_kwargs = MockAdkLlmAgent.call_args.kwargs
    self.assertEqual(init_kwargs["model"], "gemini-1.5-pro-test")

    # Native Gemini path gets the planner with the model's thinking_level
    # (unified HIGH policy), not a dynamic thinking_budget=-1.
    planner = MockAdkLlmAgent.return_value.planner
    self.assertEqual(planner.thinking_config.thinking_level, "HIGH")
    self.assertTrue(planner.thinking_config.include_thoughts)

  @patch.dict(os.environ, {"OPENAI_BASE_URL": ""})
  @patch("multiverse.agents.adk_agent._ResponsesLiteLlm")
  @patch("multiverse.agents.adk_agent.get_model_configuration")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  def test_initialization_without_model_obj_litellm_provider(
      self,
      MockAdkLlmAgent,
      _MockApp,
      _MockRunner,
      mock_get_model_config,
      MockLiteLlm,
  ):
    """Test model initialization for a non-Google (LiteLLM) provider."""
    mock_model_info = MagicMock()
    mock_model_info.provider = "openai"
    mock_model_info.transport = "litellm"
    mock_model_info.litellm_model_name = "openai/gpt-4-test"
    mock_model_info.name = "gpt-4-test"
    mock_model_info.api_key_env = "OPENAI_API_KEY"
    mock_model_info.supports_thinking = True
    mock_model_info.thinking_level = "HIGH"
    mock_model_info.default_temperature = None
    mock_model_info.max_tokens = None
    mock_model_info.request_output_cap.return_value = None
    mock_get_model_config.return_value = mock_model_info

    mock_litellm_instance = MockLiteLlm.return_value

    config = {"model": "litellm/openai/gpt-4-test"}  # No model_obj
    agent = AdkActionAgent(config=config, tools=[])

    # Verify LiteLlm was called with the correct model name, the unified
    # per-call timeout (LiteLLM-routed models don't get the google.genai
    # HttpOptions.timeout), and the unified reasoning effort (the ADK
    # LiteLlm ignores planner thinking_config, so effort rides the kwargs).
    MockLiteLlm.assert_called_once_with(
        model="openai/gpt-4-test",
        api_base="https://api.openai.com/v1",
        timeout=LLM_CALL_TIMEOUT_SECONDS,
        reasoning_effort="high",
        api_key="test-key",
    )

    # Verify that the LiteLlm instance was passed to the ADK Agent
    init_kwargs = MockAdkLlmAgent.call_args.kwargs
    self.assertEqual(init_kwargs["model"], mock_litellm_instance)

    # LiteLLM path must NOT get the (ignored) BuiltInPlanner.
    self.assertNotIsInstance(
        MockAdkLlmAgent.return_value.planner,
        built_in_planner.BuiltInPlanner,
    )

  def test_explicit_native_openai_reference_is_not_silently_rerouted(self):
    model_info = MagicMock()
    model_info.provider = "openai"
    model_info.transport = "native"

    with (
        patch(
            "multiverse.agents.adk_agent.get_model_configuration",
            return_value=model_info,
        ) as get_configuration,
        self.assertRaisesRegex(ValueError, "use llm_agent.*litellm/openai"),
    ):
      AdkActionAgent(config={"model": "openai/gpt-5.4-mini"}, tools=[])

    get_configuration.assert_called_once_with(
        "openai/gpt-5.4-mini", vllm_profile=None
    )

  def test_registered_claude_alias_uses_declared_adk_connector(self):
    app_p, runner_p = self._patch_runner_app()
    with (
        patch("multiverse.agents.adk_agent.AdkLlmAgent"),
        patch("multiverse.agents.adk_agent.LiteLlm") as mock_litellm,
        patch(
            "multiverse.agents.adk_agent._resolve_litellm_anthropic_base",
            return_value=None,
        ),
        app_p,
        runner_p,
    ):
      AdkActionAgent(config={"model": "claude_sonnet_5"}, tools=[])

    self.assertEqual(
        mock_litellm.call_args.kwargs["model"], "anthropic/claude-sonnet-5"
    )
    self.assertEqual(
        mock_litellm.call_args.kwargs["thinking"]["type"], "adaptive"
    )

  @patch("multiverse.agents.adk_agent.LiteLlm")
  @patch("multiverse.agents.adk_agent.get_model_configuration")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  def test_vllm_hosted_profile_gets_explicit_scoped_base(
      self,
      _MockAdkLlmAgent,
      _MockApp,
      _MockRunner,
      mock_get_model_config,
      MockLiteLlm,
  ):
    model_info = MagicMock()
    model_info.provider = "vllm"
    model_info.transport = "vllm"
    model_info.vllm_profile = "hosted"
    model_info.name = "qwen3.6-35b-a3b"
    model_info.api_key_env = "HOSTED_VLLM_API_KEY"
    model_info.api_base_env = "HOSTED_VLLM_API_BASE"
    model_info.supports_thinking = False
    model_info.thinking_level = None
    model_info.default_temperature = 0.0
    model_info.max_tokens = 16000
    model_info.request_output_cap.return_value = 16000
    mock_get_model_config.return_value = model_info

    json_schema = {
        "type": "object",
        "properties": {
            "operation": {
                "anyOf": [
                    {"type": "string", "const": "insert"},
                    {"type": "string", "const": "replace"},
                ]
            }
        },
        "additionalProperties": False,
    }
    self.mock_schema_processor.return_value.transform_schemas.return_value = [{
        "name": "test_tool_search",
        "description": "Searches for something.",
        "parameters": json_schema,
        "_gemini_parameters": genai_types.Schema(type="OBJECT"),
    }]

    with (
        patch.dict(
            "os.environ",
            {
                "HOSTED_VLLM_API_BASE": "http://127.0.0.1:8777/v1",
                "HOSTED_VLLM_API_KEY": "scoped-inference-key",
            },
        ),
        patch(
            "multiverse.agents.adk_agent.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
    ):
      agent = AdkActionAgent(
          config={
              "model": "vllm/qwen3.6-35b-a3b",
              "vllm_profile": "hosted",
          },
          tools=[],
      )

    agent._model_timing.observe_terminal(
        SimpleNamespace(
            finish_reason=genai_types.FinishReason.MAX_TOKENS,
            error_code=None,
            error_message="provider supplied additional detail",
            interrupted=None,
        )
    )
    with self.assertRaises(ScoreableModelError) as terminal_error:
      agent._model_timing.raise_for_terminal_errors()
    self.assertEqual(terminal_error.exception.error_kind, "output_limit")

    MockLiteLlm.assert_called_once_with(
        model="openai/qwen3.6-35b-a3b",
        timeout=LLM_CALL_TIMEOUT_SECONDS,
        api_base="http://127.0.0.1:8777/v1",
        api_key="scoped-inference-key",
        allowed_openai_params=["reasoning_effort"],
    )
    self.mock_schema_processor.return_value.transform_schemas.assert_called_once_with(
        [], model_name="vllm/qwen3.6-35b-a3b"
    )
    adk_tool = _MockAdkLlmAgent.call_args.kwargs["tools"][0]
    self.assertEqual(
        adk_tool._function_declaration.parameters_json_schema, json_schema
    )
    self.assertIsNone(adk_tool._function_declaration.parameters)
    generation_config = _MockAdkLlmAgent.call_args.kwargs[
        "generate_content_config"
    ]
    self.assertEqual(generation_config.max_output_tokens, 16000)

  def test_vllm_hosted_profile_missing_scoped_endpoint_fails_closed(self):
    model_info = MagicMock()
    model_info.provider = "vllm"
    model_info.transport = "vllm"
    model_info.vllm_profile = "hosted"
    model_info.name = "qwen3.6-35b-a3b"
    model_info.api_key_env = "HOSTED_VLLM_API_KEY"
    model_info.api_base_env = "HOSTED_VLLM_API_BASE"
    model_info.supports_thinking = False
    model_info.thinking_level = None
    model_info.default_temperature = 0.0
    model_info.max_tokens = 16000
    model_info.request_output_cap.return_value = 16000

    with (
        patch(
            "multiverse.agents.adk_agent.get_model_configuration",
            return_value=model_info,
        ),
        patch(
            "multiverse.agents.adk_agent.resolve_api_keys",
            return_value=["scoped-inference-key"],
        ),
        patch("multiverse.agents.adk_agent.LiteLlm") as lite_llm,
        patch.dict("os.environ", {}, clear=True),
        self.assertRaises(SetupInfrastructureError) as caught,
    ):
      AdkActionAgent(
          config={
              "model": "vllm/qwen3.6-35b-a3b",
              "vllm_profile": "hosted",
          },
          tools=[],
      )

    self.assertEqual(caught.exception.error_kind, "missing_endpoint")
    lite_llm.assert_not_called()

  def test_vllm_hosted_profile_missing_scoped_key_fails_closed(self):
    model_info = MagicMock()
    model_info.provider = "vllm"
    model_info.transport = "vllm"
    model_info.vllm_profile = "hosted"
    model_info.name = "qwen3.6-35b-a3b"
    model_info.api_key_env = "HOSTED_VLLM_API_KEY"
    model_info.api_base_env = "HOSTED_VLLM_API_BASE"
    model_info.supports_thinking = False
    model_info.thinking_level = None
    model_info.default_temperature = 0.0
    model_info.max_tokens = 16000
    model_info.request_output_cap.return_value = 16000

    with (
        patch(
            "multiverse.agents.adk_agent.get_model_configuration",
            return_value=model_info,
        ),
        patch("multiverse.agents.adk_agent.resolve_api_keys", return_value=[]),
        patch("multiverse.agents.adk_agent.LiteLlm") as lite_llm,
        patch.dict(
            "os.environ",
            {"HOSTED_VLLM_API_BASE": "http://127.0.0.1:8777/v1"},
            clear=True,
        ),
        self.assertRaises(SetupInfrastructureError) as caught,
    ):
      AdkActionAgent(
          config={
              "model": "vllm/qwen3.6-35b-a3b",
              "vllm_profile": "hosted",
          },
          tools=[],
      )

    self.assertEqual(caught.exception.error_kind, "missing_credential")
    lite_llm.assert_not_called()

  @patch("multiverse.agents.adk_agent.LiteLlm")
  @patch("multiverse.agents.adk_agent.get_model_configuration")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  def test_vllm_local_profile_keyless_route_preserves_openai_tool_schema(
      self,
      MockAdkLlmAgent,
      _MockApp,
      _MockRunner,
      mock_get_model_config,
      MockLiteLlm,
  ):
    """User-managed vLLM uses its scoped base without requiring a key."""
    model_info = MagicMock()
    model_info.provider = "vllm"
    model_info.transport = "vllm"
    model_info.vllm_profile = "local"
    model_info.name = "Qwen/CaseSensitive-Model"
    model_info.api_key_env = "LOCAL_VLLM_API_KEY"
    model_info.api_base_env = "LOCAL_VLLM_API_BASE"
    model_info.supports_thinking = False
    model_info.thinking_level = None
    model_info.default_temperature = 0.0
    model_info.max_tokens = None
    model_info.request_output_cap.return_value = None
    mock_get_model_config.return_value = model_info
    json_schema = {
        "type": "object",
        "properties": {
            "operation": {
                "anyOf": [
                    {"type": "string", "const": "insert"},
                    {"type": "string", "const": "replace"},
                ]
            }
        },
        "additionalProperties": False,
    }
    self.mock_schema_processor.return_value.transform_schemas.return_value = [{
        "name": "test_tool_search",
        "description": "Searches for something.",
        "parameters": json_schema,
        "_gemini_parameters": genai_types.Schema(type="OBJECT"),
    }]

    with (
        patch.dict(
            "os.environ",
            {"LOCAL_VLLM_API_BASE": "http://127.0.0.1:18777/v1"},
            clear=True,
        ),
        patch("multiverse.agents.adk_agent.resolve_api_keys", return_value=[]),
    ):
      AdkActionAgent(
          config={
              "model": "vllm/Qwen/CaseSensitive-Model",
              "vllm_profile": "local",
          },
          tools=[],
      )

    MockLiteLlm.assert_called_once_with(
        model="openai/Qwen/CaseSensitive-Model",
        timeout=LLM_CALL_TIMEOUT_SECONDS,
        api_base="http://127.0.0.1:18777/v1",
        api_key="not-needed",
        allowed_openai_params=["reasoning_effort"],
    )
    self.mock_schema_processor.return_value.transform_schemas.assert_called_once_with(
        [], model_name="vllm/Qwen/CaseSensitive-Model"
    )
    adk_tool = MockAdkLlmAgent.call_args.kwargs["tools"][0]
    self.assertEqual(
        adk_tool._function_declaration.parameters_json_schema, json_schema
    )
    self.assertIsNone(adk_tool._function_declaration.parameters)

  @patch("multiverse.agents.adk_agent.LiteLlm")
  @patch("multiverse.agents.adk_agent.get_model_configuration")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  def test_initialization_without_model_obj_claude_litellm_provider(
      self,
      MockAdkLlmAgent,
      _MockApp,
      _MockRunner,
      mock_get_model_config,
      MockLiteLlm,
  ):
    """Claude via LiteLLM gets litellm-1.80-safe native anthropic params."""
    mock_model_info = MagicMock()
    mock_model_info.provider = "anthropic"
    mock_model_info.transport = "litellm"
    mock_model_info.litellm_model_name = "anthropic/claude-shadow-test"
    mock_model_info.name = "claude-shadow-test"
    mock_model_info.api_key_env = "ANTHROPIC_API_KEY"
    mock_model_info.api_base_env = None
    mock_model_info.supports_thinking = True
    mock_model_info.thinking_level = "HIGH"
    mock_model_info.default_temperature = None
    mock_model_info.max_tokens = None
    mock_model_info.request_output_cap.return_value = None
    mock_get_model_config.return_value = mock_model_info

    model_name = "litellm/anthropic/claude-shadow-test"
    config = {"model": model_name}
    with tempfile.TemporaryDirectory() as temp_dir:
      source = Path(temp_dir) / ".env"
      source.write_text(
          "GEMINI_API_KEY=framework-key\n"
          "ANTHROPIC_API_KEY=frozen-key\n"
          "ANTHROPIC_API_BASE=https://frozen-litellm.example//\n"
          "ANTHROPIC_BASE_URL=https://native-shadow.example\n",
          encoding="utf-8",
      )
      snapshot = create_credential_snapshot(
          [model_name], env_path=source, environ={}
      )
      self.assertEqual(
          snapshot.api_base_for_model(model_name),
          "https://frozen-litellm.example",
      )
      self.assertIsNotNone(
          snapshot.scoring_route_fingerprint_for_model(model_name)
      )
      with patch.dict(os.environ, {}, clear=False):
        install_credential_snapshot(snapshot)
        try:
          os.environ["ANTHROPIC_API_BASE"] = "https://changed.example"
          os.environ["ANTHROPIC_BASE_URL"] = "https://also-changed.example"
          litellm.modify_params = True
          litellm.drop_params = True
          AdkActionAgent(config=config, tools=[])
        finally:
          snapshot.cleanup()

    MockLiteLlm.assert_called_once_with(
        model="anthropic/claude-shadow-test",
        timeout=LLM_CALL_TIMEOUT_SECONDS,
        max_tokens=4096,
        api_base="https://frozen-litellm.example",
        thinking={"type": "adaptive", "display": "summarized"},
        output_config={"effort": "high"},
        allowed_openai_params=["output_config"],
        api_key="frozen-key",
    )
    self.assertFalse(litellm.modify_params)
    self.assertFalse(litellm.drop_params)
    self.assertIsInstance(
        MockLiteLlm.return_value.llm_client,
        _DeterministicAdkLiteLLMClient,
    )
    generation_config = MockAdkLlmAgent.call_args.kwargs[
        "generate_content_config"
    ]
    self.assertEqual(generation_config.max_output_tokens, 4096)

  @patch(
      "multiverse.execution.prompt_composition.get_model_name",
      return_value="mock-gemini-model",
  )
  @patch("multiverse.agents.adk_agent.AdkLlmAgent")
  @patch(
      "multiverse.agents.adk_agent.InMemoryRunner",
      **{"return_value.session_service.create_session": AsyncMock()},
  )
  @patch("multiverse.agents.adk_agent.App")
  def test_initialization_st_cursor_sample(
      self, _MockApp, _MockRunner, MockAdkLlmAgent, mock_get_model_name
  ):
    """Test agent initialization for ST with a cursor sample and no developer instructions."""
    st_config = {
        "model": "gemini-1.5-pro",
        "model_obj": self.mock_llm,
        "is_multiturn_sample": False,
        "is_cursor_sample": True,
        "developer_instruction_text": None,  # Crucial for this test path
    }
    agent = AdkActionAgent(config=st_config, tools=[])

    # The Cursor action prompt includes the resolved provider model name.
    init_kwargs = MockAdkLlmAgent.call_args.kwargs
    expected_prompt_part = (
        "You are an AI coding assistant, powered by mock-gemini-model. You"
        " operate in cursor."
    )
    self.assertIn(expected_prompt_part, init_kwargs["instruction"])
    self.assertNotIn(
        "action_agent_system_instruction", init_kwargs["instruction"]
    )


class TestToolExecutor(unittest.TestCase):

  @patch("multiverse.agents.adk_agent.execute_func")
  def test_tool_executor_success(self, mock_execute_func):
    """Test successful parsing and execution of a tool function."""
    mock_execute_func.return_value = "Success"

    full_function_name = "gridwell_mail_send_email"
    args = {"to": "test@example.com", "body": "Hello"}
    modules = ["gridwell_mail", "calendar"]

    result = tool_executor(full_function_name, args, modules)

    self.assertEqual(result, "Success")
    mock_execute_func.assert_called_once_with(
        "gridwell_mail", "send_email", args
    )

  def test_tool_executor_invalid_format(self):
    """Test that the executor handles an invalid function name format."""
    full_function_name = "send_email"  # Missing module prefix
    args = {"to": "test@example.com", "body": "Hello"}
    modules = ["gridwell_mail", "calendar"]

    result = tool_executor(full_function_name, args, modules)

    self.assertEqual(result, "Invalid function name format: send_email")

  @patch("multiverse.agents.adk_agent.execute_func")
  def test_tool_executor_selects_correct_module(self, mock_execute_func):
    """Test that the executor selects the correct module from a list."""
    mock_execute_func.return_value = "Calendar Event Created"

    full_function_name = "calendar_create_event"
    args = {"title": "Meeting", "time": "10am"}
    modules = ["gridwell_mail", "calendar", "contacts"]

    tool_executor(full_function_name, args, modules)

    mock_execute_func.assert_called_once_with("calendar", "create_event", args)

  @patch("multiverse.agents.adk_agent.execute_func")
  def test_tool_executor_substring_module_collision(self, mock_execute_func):
    """Test that a module whose name is a substring of the tool name doesn't match incorrectly.

    e.g. "messages" should not match "whatsup_list_messages" — only "whatsup" should.
    """
    mock_execute_func.return_value = "Messages listed"

    full_function_name = "whatsup_list_messages"
    args = {"chat_jid": "123"}
    modules = ["messages", "whatsup"]

    tool_executor(full_function_name, args, modules)

    mock_execute_func.assert_called_once_with("whatsup", "list_messages", args)

  @patch("multiverse.agents.adk_agent.execute_func")
  def test_tool_executor_prefix_sharing_modules(self, mock_execute_func):
    """Test that longer module names are matched before shorter prefix-sharing ones.

    e.g. "google_maps_live" should match before "google_maps" for
    "google_maps_live_get_directions".
    """
    mock_execute_func.return_value = "Directions found"

    full_function_name = "google_maps_live_get_directions"
    args = {"origin": "A", "destination": "B"}
    modules = ["google_maps", "google_maps_live"]

    tool_executor(full_function_name, args, modules)

    mock_execute_func.assert_called_once_with(
        "google_maps_live", "get_directions", args
    )


if __name__ == "__main__":
  unittest.main()


def test_openrouter_adk_route_sends_no_output_cap():
  app_p, runner_p = TestAdkActionAgent._patch_runner_app()
  with (
      patch("multiverse.agents.adk_agent.AdkLlmAgent") as adk_agent,
      patch("multiverse.agents.adk_agent.LiteLlm") as mock_litellm,
      app_p,
      runner_p,
  ):
    AdkActionAgent(config={"model": "grok_4_7"}, tools=[])
  assert "max_tokens" not in mock_litellm.call_args.kwargs
  config = adk_agent.call_args.kwargs["generate_content_config"]
  assert config.max_output_tokens is None


def test_missing_selected_key_fails_instead_of_using_another(monkeypatch):
  from dataclasses import replace

  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.models.model_config import get_model_configuration

  custom = replace(
      get_model_configuration("grok_4_7"), api_key_env="AUDIT_SELECTED_KEY"
  )
  app_p, runner_p = TestAdkActionAgent._patch_runner_app()
  with (
      patch("multiverse.agents.adk_agent.AdkLlmAgent"),
      patch("multiverse.agents.adk_agent.LiteLlm") as mock_litellm,
      patch(
          "multiverse.agents.adk_agent.get_model_configuration",
          return_value=custom,
      ),
      app_p,
      runner_p,
  ):
    with pytest.raises(SetupInfrastructureError) as error:
      AdkActionAgent(config={"model": "grok_4_7"}, tools=[])
  assert error.value.error_kind == "missing_credential"
  mock_litellm.assert_not_called()


@pytest.mark.parametrize("provider", ["ollama", "bedrock", "groq", "azure"])
def test_generic_litellm_auth_is_delegated_when_no_key_variable_is_declared(
    provider,
):
  app_p, runner_p = TestAdkActionAgent._patch_runner_app()
  with (
      patch("multiverse.agents.adk_agent.AdkLlmAgent"),
      patch("multiverse.agents.adk_agent.LiteLlm") as client,
      app_p,
      runner_p,
  ):
    AdkActionAgent(config={"model": f"litellm/{provider}/custom"}, tools=[])
  assert "api_key" not in client.call_args.kwargs


@pytest.mark.parametrize("wire_provider", ["openai", "together_ai"])
def test_adk_openai_alias_uses_its_litellm_wire_route(
    monkeypatch, wire_provider
):
  from multiverse.models.model_config import ModelInfo

  info = ModelInfo(
      name="review",
      provider="openai",
      transport="litellm",
      litellm_model_name=f"{wire_provider}/meta/review",
      api_key_env="SELECTED_KEY",
  )
  monkeypatch.setenv("OPENAI_BASE_URL", "https://openai.example/v1")
  app_p, runner_p = TestAdkActionAgent._patch_runner_app()
  with (
      patch("multiverse.agents.adk_agent.AdkLlmAgent"),
      patch(
          "multiverse.agents.adk_agent.get_model_configuration",
          return_value=info,
      ),
      patch(
          "multiverse.agents.adk_agent.resolve_api_keys",
          return_value=["offline"],
      ),
      patch("multiverse.agents.adk_agent.LiteLlm") as chat,
      patch("multiverse.agents.adk_agent._ResponsesLiteLlm") as responses,
      app_p,
      runner_p,
  ):
    AdkActionAgent(config={"model": "review"}, tools=[])
  selected, other = (
      (responses, chat) if wire_provider == "openai" else (chat, responses)
  )
  other.assert_not_called()
  assert selected.call_args.kwargs["model"] == f"{wire_provider}/meta/review"
  assert selected.call_args.kwargs.get("api_base") == (
      "https://openai.example/v1" if wire_provider == "openai" else None
  )
