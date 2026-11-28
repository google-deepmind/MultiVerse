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

"""Hermes request policy comes from the model registry, not the model name.

Covers the Anthropic thinking contract, the effort ladder, vision support, and
the iteration-limit summary call that bypasses Hermes' request builder.
"""

import dataclasses
import json
from pathlib import Path
import sys
import types

from multiverse_hermes_patches import gemini_thinking_level
from multiverse_hermes_patches import openrouter_transport
import pytest

from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort
from multiverse.model_registry import model_config as mc
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelConfig

_CONFIGS = Path(mc.__file__).parent / "configs"


def _registration(source, name, mutate):
  data = json.loads((_CONFIGS / f"{source}.json").read_text(encoding="utf-8"))
  data.pop("variants", None)
  data["name"] = name
  data["alias"] = "test_" + name.replace("-", "_")
  mutate(data)
  fields = {
      field.name: field
      for field in dataclasses.fields(mc.ModelRegistration)
      if field.init
  }
  return mc._registration_from_json(data, fields).to_model_info()


@pytest.mark.parametrize("dropped", ["max_output_tokens", "context_window"])
def test_anthropic_contract_does_not_need_declared_limits(dropped):
  info = _registration(
      "claude-opus-5-5",
      "claude-opus-test",
      lambda data: data["capabilities"].pop(dropped),
  )
  contract = build_hermes_policy(selected_model=info)["model_contracts"][
      "claude-opus-test"
  ]
  assert contract["enabled"] is True
  assert contract["contract"] == "adaptive"
  if dropped == "max_output_tokens":
    assert contract["max_tokens"] is None


def test_every_registered_anthropic_contract_is_emitted():
  registered = {
      info.name
      for info in ModelConfig.MODEL_CONFIGS.values()
      if info.provider == "anthropic" and info.provider_contract_version >= 2
  }
  assert registered
  assert set(build_hermes_policy()["model_contracts"]) == registered


@pytest.mark.parametrize(
    "alias,effort",
    [
        ("glm_5_3", "max"),
        ("deepseek_v4_1_flash", "max"),
        ("claude_opus_5_5", "max"),
        ("gpt_5_4", "xhigh"),
        ("gemini_4_argon", "low"),
    ],
)
def test_effort_inside_declared_ladder_is_accepted(alias, effort):
  info = get_model_configuration(alias)
  assert normalize_hermes_reasoning_effort(effort, info) == effort


@pytest.mark.parametrize(
    "alias,effort",
    [
        ("claude_opus_5_5", "minimal"),
        ("gemini_4_argon", "minimal"),
        ("gemini_4_argon", "xhigh"),
        ("glm_5_3", "medium"),
        ("gpt_6_1_sol", "minimal"),
    ],
)
def test_effort_outside_declared_ladder_is_refused(alias, effort):
  info = get_model_configuration(alias)
  with pytest.raises(
      ValueError, match=f"{effort}.*outside the thinking_efforts ladder"
  ):
    normalize_hermes_reasoning_effort(effort, info)
  # Passthrough leaves upstream Hermes behaviour; it is not an effort.
  assert normalize_hermes_reasoning_effort("passthrough", info) == "passthrough"


def _manual_budget_with_effort():
  """Opus 4.5: a manual budget and an effort. No built-in file has both."""
  return _registration(
      "claude-haiku-4-5-20251001",
      "claude-opus-4-5-20251101",
      lambda data: data["capabilities"].update(
          thinking_effort_with_manual_budget=True
      ),
  )


@pytest.mark.parametrize(
    "alias",
    ["claude_opus_4_6", "manual_budget_with_effort", "gemini_3_8_flash"],
)
@pytest.mark.parametrize("effort", ["minimal", "xhigh", "max"])
def test_undeclared_ladder_is_low_medium_high_for_every_provider(alias, effort):
  # Only low/medium/high are accepted by every model of every provider
  # (Anthropic has no minimal; Opus 4.5 has no max; Gemini has no xhigh).
  # max is refused for an undeclared Anthropic model too. Built-in files
  # always declare a ladder; records without one (models.json overrides,
  # unregistered references) keep the default.
  selected = (
      _manual_budget_with_effort()
      if alias == "manual_budget_with_effort"
      else get_model_configuration(alias)
  )
  assert selected.supports_thinking
  info = dataclasses.replace(selected, thinking_efforts=None)
  with pytest.raises(ValueError, match="outside the default effort ladder"):
    normalize_hermes_reasoning_effort(effort, info)


@pytest.mark.parametrize(
    "model,expected",
    [
        ("google/gemini-4-argon", True),
        ("anthropic/claude-opus-5-5", True),
        ("openrouter/z-ai/glm-5.3", False),
        ("openrouter/openai/gpt-oss-120b", False),
        ("openrouter/z-ai/glm-5.2", False),
    ],
)
def test_vision_support_comes_from_input_modalities(model, expected):
  config = build_hermes_config(model=model, mcp_url="http://localhost/sse")
  assert config["model"].get("supports_vision") == expected


def _stub_terminal_outcome(monkeypatch):
  calls = []
  terminal_outcome = types.ModuleType(
      "multiverse_hermes_patches.terminal_outcome"
  )

  def invoke_captured_agent_provider_call(agent, provider_call, /, *a, **kw):
    calls.append((a, kw))
    return "response"

  terminal_outcome.invoke_captured_agent_provider_call = (
      invoke_captured_agent_provider_call
  )
  package = types.ModuleType("multiverse_hermes_patches")
  package.__path__ = []
  package.terminal_outcome = terminal_outcome
  monkeypatch.setitem(sys.modules, "multiverse_hermes_patches", package)
  monkeypatch.setitem(
      sys.modules,
      "multiverse_hermes_patches.terminal_outcome",
      terminal_outcome,
  )
  return terminal_outcome, calls


def test_summary_call_gets_trusted_openrouter_route(monkeypatch):
  terminal_outcome, calls = _stub_terminal_outcome(monkeypatch)
  monkeypatch.setenv(
      "MULTIVERSE_OPENROUTER_PROVIDER_ROUTING",
      '{"ignore":["DekaLLM"],"quantizations":["fp8"]}',
  )
  openrouter_transport._install_openrouter_direct_call_routing()
  openrouter_transport._install_openrouter_direct_call_routing()
  agent = types.SimpleNamespace(provider="openrouter")

  terminal_outcome.invoke_captured_agent_provider_call(
      agent,
      None,
      model="z-ai/glm-5.3",
      messages=[],
      extra_body={
          "reasoning": {"effort": "high"},
          "provider": {"ignore": ["X"]},
      },
  )
  # Anthropic/Responses summaries pass one positional request; untouched.
  terminal_outcome.invoke_captured_agent_provider_call(agent, None, {"x": 1})

  assert calls[0][1]["extra_body"] == {
      "reasoning": {"effort": "high"},
      "provider": {"ignore": ["X", "DekaLLM"], "quantizations": ["fp8"]},
  }
  assert calls[1] == (({"x": 1},), {})
  assert len(calls) == 2


def test_summary_call_without_route_is_unchanged(monkeypatch):
  terminal_outcome, calls = _stub_terminal_outcome(monkeypatch)
  monkeypatch.delenv("MULTIVERSE_OPENROUTER_PROVIDER_ROUTING", raising=False)
  openrouter_transport._install_openrouter_direct_call_routing()
  terminal_outcome.invoke_captured_agent_provider_call(
      types.SimpleNamespace(provider="gemini"), None, model="m", messages=[]
  )
  assert calls == [((), {"model": "m", "messages": []})]


class _FakeChatCompletions:
  """The three pinned helpers the summary path reuses."""

  @staticmethod
  def _build_gemini_thinking_config(model, reasoning_config):
    if not str(model).startswith("gemini") or reasoning_config is None:
      return None
    return {"includeThoughts": True, "thinkingLevel": "high"}

  @staticmethod
  def _snake_case_gemini_thinking_config(config):
    return {"include_thoughts": True, "thinking_level": config["thinkingLevel"]}

  @staticmethod
  def _is_gemini_openai_compat_base_url(base_url):
    return str(base_url).endswith("/openai")


def _agent(provider, model="gemini-4-argon", base_url="https://x/v1beta"):
  return types.SimpleNamespace(
      provider=provider,
      model=model,
      base_url=base_url,
      reasoning_config={"effort": "high", "enabled": True},
  )


@pytest.mark.parametrize(
    "agent,expected",
    [
        (
            _agent("gemini"),
            {
                "tags": [1],
                "thinking_config": {
                    "includeThoughts": True,
                    "thinkingLevel": "high",
                },
            },
        ),
        (
            _agent("google-gemini-cli"),
            {
                "tags": [1],
                "thinking_config": {
                    "includeThoughts": True,
                    "thinkingLevel": "high",
                },
            },
        ),
        (
            _agent("gemini", base_url="https://x/v1beta/openai"),
            {
                "tags": [1],
                "extra_body": {
                    "google": {
                        "thinking_config": {
                            "include_thoughts": True,
                            "thinking_level": "high",
                        }
                    }
                },
            },
        ),
        (_agent("gemini", model="gemma-4-31b-it"), {"tags": [1]}),
        (_agent("openrouter"), {"tags": [1]}),
    ],
)
def test_summary_call_gets_gemini_thinking_config(agent, expected):
  shared = {"tags": [1]}
  request = {"model": agent.model, "messages": [], "extra_body": shared}
  gemini_thinking_level.add_direct_call_thinking_config(
      agent, request, _FakeChatCompletions
  )
  assert request["extra_body"] == expected
  assert shared == {"tags": [1]}


def test_summary_gemini_wrapper_only_shapes_chat_requests(monkeypatch):
  terminal_outcome, calls = _stub_terminal_outcome(monkeypatch)
  gemini_thinking_level._install_direct_call_thinking(_FakeChatCompletions)
  gemini_thinking_level._install_direct_call_thinking(_FakeChatCompletions)
  agent = _agent("gemini")
  terminal_outcome.invoke_captured_agent_provider_call(
      agent, None, model="gemini-4-argon", messages=[]
  )
  terminal_outcome.invoke_captured_agent_provider_call(agent, None, {"x": 1})
  assert calls[0][1]["extra_body"]["thinking_config"]["thinkingLevel"] == "high"
  assert calls[1] == (({"x": 1},), {})
  assert terminal_outcome._multiverse_gemini_direct_thinking_installed is True


def test_summary_gemini_wrapper_refuses_drifted_helpers(monkeypatch):
  _stub_terminal_outcome(monkeypatch)
  drifted = types.SimpleNamespace(
      _build_gemini_thinking_config=_FakeChatCompletions._build_gemini_thinking_config
  )
  with pytest.raises(SystemExit, match="_snake_case_gemini_thinking_config"):
    gemini_thinking_level._install_direct_call_thinking(drifted)
