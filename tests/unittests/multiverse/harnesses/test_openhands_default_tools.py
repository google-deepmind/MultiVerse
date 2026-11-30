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

"""Fresh OpenHands agents omit ThinkTool but retain reasoning and MCP tools."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytest.importorskip("openhands.sdk")

from litellm import ModelResponse
from litellm.types.llms.openai import ResponsesAPIResponse
from mcp.types import Tool as MCPTool
from openhands.sdk import Agent
from openhands.sdk import Conversation
from openhands.sdk import LLM
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.tool import MCPToolDefinition
from openhands.sdk.mcp.utils import DefaultMCPToolProvider

from multiverse.harnesses.openhands.backend import _build_openhands_agent_with_shared_llm
from multiverse.harnesses.openhands.backend import build_openhands_eval_environment
from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime
from multiverse.model_registry.model_config import get_model_configuration


def test_fresh_default_does_not_change_a_persisted_agents_tools(tmp_path):
  llm = LLM(model="gpt-4o", api_key="offline-placeholder")
  persisted = Conversation(
      agent=Agent(
          llm=llm, tools=[], include_default_tools=["FinishTool", "ThinkTool"]
      ),
      workspace=tmp_path,
      persistence_dir=tmp_path / "saved",
      visualizer=None,
  )
  persisted.send_message("Keep this conversation's original tools.")
  conversation_id = persisted.id
  persisted.close()

  agent = _build_openhands_agent_with_shared_llm(
      agent_class=Agent,
      condenser_class=LLMSummarizingCondenser,
      llm=llm,
      mcp_config={},
  )
  assert agent.include_default_tools == ["FinishTool"]

  resumed = Conversation(
      agent=persisted.agent,
      conversation_id=conversation_id,
      workspace=tmp_path,
      persistence_dir=tmp_path / "saved",
      visualizer=None,
  )
  try:
    assert resumed.agent.include_default_tools == ["FinishTool", "ThinkTool"]
  finally:
    resumed.close()


@pytest.mark.parametrize(
    "action_model",
    [
        "gemini_4_argon",
        "google/gemini-4-argon",
        "gemini_3_5_flash",
        "gemini_3_8_flash",
        "claude_fable_5_1",
        "claude_opus_5_5",
        "claude_sonnet_5_5",
        "gpt_5_6_sol",
        "gpt_6_1_sol",
        "gpt_6_astra",
        "kimi_k3",
        "glm_5_3",
        "deepseek_v4_1_flash",
    ],
)
def test_runtime_tool_declarations_and_reasoning(
    monkeypatch, tmp_path, action_model
):
  """Exercise execute's real SDK construction with offline provider/MCP I/O."""
  environment = build_openhands_eval_environment(
      action_model=action_model,
      mcp_port=7019,
      credential_snapshot=SimpleNamespace(
          primary_key_for_model=lambda _model: "offline-placeholder"
      ),
  )
  for name, value in environment.items():
    monkeypatch.setenv(name, value)
  monkeypatch.delenv("OPENHANDS_BASE_URL", raising=False)

  client = MagicMock(spec=MCPClient)
  client.tools = MCPToolDefinition.create(
      MCPTool(
          name="gridwell_drive_list_user_files",
          description="List the user's files.",
          inputSchema={"type": "object", "properties": {}},
      ),
      client,
  )
  monkeypatch.setattr(
      DefaultMCPToolProvider, "create_tools", lambda *args, **kwargs: client
  )
  monkeypatch.setattr(
      "openhands.sdk.Conversation",
      lambda **kwargs: Conversation(
          **kwargs, workspace=tmp_path, visualizer=None, max_iteration_per_run=2
      ),
  )
  calls = []

  def transport(self, **kwargs):
    calls.append(kwargs)
    return ModelResponse(
        model=self.model,
        choices=[{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [{
                    "id": "finish-1",
                    "type": "function",
                    "function": {
                        "name": "finish",
                        "arguments": '{"message":"Completed."}',
                    },
                }],
            },
        }],
        usage={"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    )

  monkeypatch.setattr(LLM, "_transport_call", transport)

  def responses_transport(**kwargs):
    calls.append(kwargs)
    return ResponsesAPIResponse(
        id="response-1",
        created_at=0,
        model=kwargs["model"],
        object="response",
        status="completed",
        output=[{
            "id": "finish-1",
            "type": "function_call",
            "call_id": "finish-1",
            "name": "finish",
            "arguments": '{"message":"Completed."}',
            "status": "completed",
        }],
        usage={"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
    )

  monkeypatch.setattr(
      "openhands.sdk.llm.llm.litellm_responses", responses_transport
  )
  runtime = OpenHandsTurnRuntime(turn_deadline=30, max_model_calls=2)
  try:
    assert runtime.execute("Finish this offline check.") == "Completed."
    assert len(calls) == 1
    expected_tools = {"finish", "gridwell_drive_list_user_files"}
    assert {
        tool.get("function", tool)["name"] for tool in calls[0]["tools"]
    } == expected_tools
    provider = get_model_configuration(action_model).provider
    if provider == "openai":
      assert calls[0]["reasoning"]["effort"] == "high"
    elif provider == "anthropic":
      assert calls[0]["thinking"] == {"type": "adaptive"}
      assert calls[0]["output_config"]["effort"] == "high"
    else:
      assert calls[0]["reasoning_effort"] == "high"
    assert runtime.agent.llm is runtime.llm
    assert runtime.agent.condenser.llm is runtime.llm
    assert set(runtime.conversation.agent.tools_map) == expected_tools
  finally:
    if runtime.conversation is not None:
      runtime.conversation.close()
