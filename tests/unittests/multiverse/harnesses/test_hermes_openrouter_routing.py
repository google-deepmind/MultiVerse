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

"""Focused regressions for Hermes OpenRouter request routing."""

import hashlib
import json
import os
from pathlib import Path
import sys
from types import ModuleType
from types import SimpleNamespace
import unittest
from unittest.mock import Mock
from unittest.mock import patch

from multiverse_hermes_patches import gemini_parallel_fix
from multiverse_hermes_patches import openrouter_transport
from multiverse_hermes_patches import reasoning_effort

from multiverse.harnesses.hermes.backend import _openrouter_routing_json
from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.model_config import ModelInfo


class TestHermesRoutingEnvironment(unittest.TestCase):

  def test_openrouter_model_gets_provider_pin_and_broken_host_policy(self):
    routing = json.loads(
        _openrouter_routing_json("openrouter/openai/gpt-oss-120b")
    )
    self.assertEqual(routing["only"], ["deepinfra"])
    self.assertIn("DekaLLM", routing["ignore"])

  def test_non_openrouter_models_never_get_openrouter_request_fields(self):
    for model in (
        "google/gemini-3.5-flash",
        "openai/gpt-5.4",
        "anthropic/claude-sonnet-5",
    ):
      with self.subTest(model=model):
        self.assertEqual(_openrouter_routing_json(model), "")

  def test_openrouter_compression_gets_the_same_mandatory_route(self):
    config = build_hermes_config(
        model="openrouter/openai/gpt-oss-120b",
        mcp_url="http://localhost/sse",
    )
    self.assertEqual(
        config["auxiliary"]["compression"],
        {
            "provider": "auto",
            "extra_body": {
                "provider": {
                    "ignore": ["DekaLLM"],
                    "only": ["deepinfra"],
                },
                "reasoning": {"enabled": True, "effort": "high"},
            },
        },
    )

  def test_openrouter_compression_uses_the_selected_reasoning_effort(self):
    for effort in ("low", "medium", "high"):
      with self.subTest(effort=effort):
        config = build_hermes_config(
            model="openrouter/openai/gpt-oss-120b",
            mcp_url="http://localhost/sse",
            reasoning_effort=effort,
        )

        self.assertEqual(
            config["auxiliary"]["compression"]["extra_body"]["reasoning"],
            {"enabled": True, "effort": effort},
        )
    # gpt-oss-120b declares low/medium/high: minimal/xhigh are refused, not
    # forwarded.
    for effort in ("minimal", "xhigh"):
      with self.subTest(effort=effort):
        with self.assertRaisesRegex(
            ValueError, "outside the thinking_efforts ladder"
        ):
          build_hermes_config(
              model="openrouter/openai/gpt-oss-120b",
              mcp_url="http://localhost/sse",
              reasoning_effort=effort,
          )

  def test_passthrough_keeps_compression_route_without_reasoning_override(self):
    config = build_hermes_config(
        model="openrouter/openai/gpt-oss-120b",
        mcp_url="http://localhost/sse",
        reasoning_effort="passthrough",
    )

    extra_body = config["auxiliary"]["compression"]["extra_body"]
    self.assertEqual(
        extra_body["provider"],
        {
            "ignore": ["DekaLLM"],
            "only": ["deepinfra"],
        },
    )
    self.assertNotIn("reasoning", extra_body)

  def test_non_thinking_openrouter_model_does_not_gain_reasoning(self):
    model_info = ModelInfo(
        name="openai/gpt-oss-120b",
        provider="openrouter",
        api_key_env="OPENROUTER_API_KEY",
        supports_thinking=False,
    )

    config = build_hermes_config(
        model="openrouter/openai/gpt-oss-120b",
        model_info=model_info,
        mcp_url="http://localhost/sse",
    )

    self.assertNotIn(
        "reasoning", config["auxiliary"]["compression"]["extra_body"]
    )


class TestHermesAdaptiveOnlyPrefixesStaySynced(unittest.TestCase):
  """reasoning_effort.py runs inside the vendored Hermes container/venv and
  cannot import multiverse, so it reads the generated adaptive-only policy.
  Catch drift between the delivered policy and the live registry."""

  def test_hermes_patch_mirrors_model_config_exactly(self):
    self.assertEqual(
        reasoning_effort._ADAPTIVE_ONLY_CLAUDE_PREFIXES,
        tuple(build_hermes_policy()["adaptive_only_claude_prefixes"]),
    )


class TestHermesRuntimeRoutingPatch(unittest.TestCase):

  def test_openrouter_proxy_is_not_misidentified_as_local_ollama(self):
    fake_run_agent = ModuleType("run_agent")
    upstream = Mock(return_value=True)

    class FakeAgent:
      _is_ollama_glm_backend = upstream

    fake_run_agent.AIAgent = FakeAgent
    runtime_agent = FakeAgent()
    runtime_agent.provider = "openrouter"

    with patch.dict(sys.modules, {"run_agent": fake_run_agent}):
      openrouter_transport._install_openrouter_glm_stop_guard()

    self.assertFalse(runtime_agent._is_ollama_glm_backend())
    upstream.assert_not_called()

  def test_actual_ollama_glm_detection_is_unchanged(self):
    fake_run_agent = ModuleType("run_agent")
    upstream = Mock(return_value=True)

    class FakeAgent:
      _is_ollama_glm_backend = upstream

    fake_run_agent.AIAgent = FakeAgent
    runtime_agent = FakeAgent()
    runtime_agent.provider = "ollama"

    with patch.dict(sys.modules, {"run_agent": fake_run_agent}):
      openrouter_transport._install_openrouter_glm_stop_guard()

    self.assertTrue(runtime_agent._is_ollama_glm_backend())
    upstream.assert_called_once_with(runtime_agent)

  def test_passthrough_skips_every_reasoning_policy(self):
    fake_agent = ModuleType("agent")
    fake_agent_init = ModuleType("agent.agent_init")
    original_init_agent = Mock()
    fake_agent_init.init_agent = original_init_agent
    fake_agent.agent_init = fake_agent_init

    with (
        patch.dict(
            sys.modules,
            {"agent": fake_agent, "agent.agent_init": fake_agent_init},
        ),
        patch.dict(
            os.environ,
            {"MULTIVERSE_REASONING_EFFORT": "passthrough"},
            clear=False,
        ),
        patch.object(
            reasoning_effort, "_install_adaptive_only_guard"
        ) as adaptive_guard,
        patch.object(
            reasoning_effort, "_install_openrouter_reasoning_gate"
        ) as reasoning_gate,
        patch.object(
            reasoning_effort, "_install_chat_completions_effort_override"
        ) as effort_override,
    ):
      reasoning_effort.install()

    self.assertIs(fake_agent_init.init_agent, original_init_agent)
    self.assertEqual(
        fake_agent_init._multiverse_reasoning_effort_mode, "passthrough"
    )
    adaptive_guard.assert_not_called()
    reasoning_gate.assert_not_called()
    effort_override.assert_not_called()

  def test_transport_patch_loads_before_optional_reasoning_policy(self):
    patch_line = (
        Path(__file__).resolve().parents[4]
        / "docker/patches/hermes"
        / "multiverse_hermes_patches.pth"
    ).read_text(encoding="utf-8")

    self.assertLess(
        patch_line.index("multiverse_hermes_patches.openrouter_transport"),
        patch_line.index("multiverse_hermes_patches.reasoning_effort"),
    )

  def test_transport_and_reasoning_wrappers_compose_without_mixing_policy(self):
    fake_chat_completions = ModuleType("agent.transports.chat_completions")

    class FakeTransport:

      def build_kwargs(self, *_args, **_params):
        return {
            "extra_body": {"reasoning": {"enabled": True, "effort": "medium"}}
        }

    fake_chat_completions.ChatCompletionsTransport = FakeTransport
    fake_transports = ModuleType("agent.transports")
    fake_transports.chat_completions = fake_chat_completions
    fake_agent_init = ModuleType("agent.agent_init")
    fake_agent_init.init_agent = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.agent_init = fake_agent_init
    fake_agent.transports = fake_transports
    routing = '{"ignore":["DekaLLM"],"quantizations":["bf16"]}'

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.agent_init": fake_agent_init,
                "agent.transports": fake_transports,
                "agent.transports.chat_completions": fake_chat_completions,
            },
        ),
        patch.dict(
            os.environ,
            {
                "MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": routing,
                "MULTIVERSE_REASONING_EFFORT": "high",
            },
            clear=False,
        ),
    ):
      openrouter_transport._install_openrouter_provider_routing()
      reasoning_effort.install()
      request = FakeTransport().build_kwargs(
          "model", [], reasoning_config={"effort": "high"}
      )

    self.assertEqual(
        request["extra_body"]["provider"],
        {"ignore": ["DekaLLM"], "quantizations": ["bf16"]},
    )
    self.assertEqual(
        request["extra_body"]["reasoning"],
        {"enabled": True, "effort": "high"},
    )
    self.assertTrue(
        fake_chat_completions._multiverse_openrouter_provider_routing_installed
    )
    self.assertTrue(fake_chat_completions._multiverse_effort_override_installed)

  def test_passthrough_keeps_transport_route_without_reasoning_rewrite(self):
    fake_chat_completions = ModuleType("agent.transports.chat_completions")

    class FakeTransport:

      def build_kwargs(self, *_args, **_params):
        return {
            "extra_body": {"reasoning": {"enabled": True, "effort": "medium"}}
        }

    fake_chat_completions.ChatCompletionsTransport = FakeTransport
    fake_transports = ModuleType("agent.transports")
    fake_transports.chat_completions = fake_chat_completions
    fake_agent_init = ModuleType("agent.agent_init")
    fake_agent_init.init_agent = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.agent_init = fake_agent_init
    fake_agent.transports = fake_transports

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.agent_init": fake_agent_init,
                "agent.transports": fake_transports,
                "agent.transports.chat_completions": fake_chat_completions,
            },
        ),
        patch.dict(
            os.environ,
            {
                "MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": (
                    '{"ignore":["DekaLLM"]}'
                ),
                "MULTIVERSE_REASONING_EFFORT": "passthrough",
            },
            clear=False,
        ),
    ):
      openrouter_transport._install_openrouter_provider_routing()
      reasoning_effort.install()
      request = FakeTransport().build_kwargs("model", [])

    self.assertEqual(request["extra_body"]["provider"], {"ignore": ["DekaLLM"]})
    self.assertEqual(
        request["extra_body"]["reasoning"],
        {"enabled": True, "effort": "medium"},
    )
    self.assertFalse(
        getattr(
            fake_chat_completions,
            "_multiverse_effort_override_installed",
            False,
        )
    )

  def test_proxy_hostname_preserves_exact_reviewed_openrouter_reasoning_set(
      self,
  ):
    fake_run_agent = ModuleType("run_agent")

    class FakeAgent:

      _base_url_lower = "http://127.0.0.1:7104/api/v1"
      model = "z-ai/glm-5.2"

      def _supports_reasoning_extra_body(self):
        return False

    fake_run_agent.AIAgent = FakeAgent
    with (
        patch.dict(sys.modules, {"run_agent": fake_run_agent}),
        patch.dict(
            os.environ,
            {
                "MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": (
                    '{"ignore":["DekaLLM"]}'
                )
            },
            clear=False,
        ),
    ):
      reasoning_effort._install_openrouter_reasoning_gate()
      agent = FakeAgent()
      supported = agent._supports_reasoning_extra_body()
      self.assertTrue(supported)
      for model in (
          "openai/gpt-oss-120b",
          "z-ai/glm-5.2",
          "moonshotai/kimi-k3",
          "qwen/qwen3.6-35b-a3b",
          "deepseek/deepseek-v4-flash",
          "nvidia/nemotron-3-super-120b-a12b",
      ):
        with self.subTest(model=model):
          agent.model = model
          self.assertTrue(agent._supports_reasoning_extra_body())
      agent.model = "deepseek/unreviewed-future-model"
      self.assertFalse(agent._supports_reasoning_extra_body())

  def test_auxiliary_openrouter_client_uses_trusted_proxy_base(self):
    fake_auxiliary = ModuleType("agent.auxiliary_client")
    fake_auxiliary.OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
    fake_agent = ModuleType("agent")
    fake_agent.auxiliary_client = fake_auxiliary

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.auxiliary_client": fake_auxiliary,
            },
        ),
        patch.dict(
            os.environ,
            {"OPENROUTER_BASE_URL": "http://127.0.0.1:7104/api/v1/"},
            clear=False,
        ),
    ):
      openrouter_transport._install_openrouter_auxiliary_base_url()

    self.assertEqual(
        fake_auxiliary.OPENROUTER_BASE_URL,
        "http://127.0.0.1:7104/api/v1",
    )

  def test_proxy_hostname_does_not_add_an_extra_openrouter_recovery(self):
    fake_runtime_helpers = ModuleType("agent.agent_runtime_helpers")
    upstream = Mock(return_value=True)
    fake_runtime_helpers.try_recover_primary_transport = upstream
    fake_agent_module = ModuleType("agent")
    fake_agent_module.agent_runtime_helpers = fake_runtime_helpers
    runtime_agent = type(
        "RuntimeAgent",
        (),
        {
            "provider": "openrouter",
            "base_url": "http://127.0.0.1:7104/api/v1",
        },
    )()

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent_module,
            "agent.agent_runtime_helpers": fake_runtime_helpers,
        },
    ):
      openrouter_transport._install_openrouter_transport_recovery_guard()
      recovered = fake_runtime_helpers.try_recover_primary_transport(
          runtime_agent,
          RuntimeError("transient transport failure"),
          retry_count=10,
          max_retries=10,
      )

    self.assertFalse(recovered)
    upstream.assert_not_called()

  def test_registered_provider_path_does_not_require_is_openrouter_flag(self):
    fake_chat_completions = ModuleType("agent.transports.chat_completions")

    class FakeTransport:

      def build_kwargs(self, *_args, **_params):
        # This represents Hermes' registered-provider path: it returns request
        # kwargs without forwarding the ``is_openrouter`` flag.
        return {"model": "openai/gpt-oss-120b"}

    fake_chat_completions.ChatCompletionsTransport = FakeTransport
    fake_transports = ModuleType("agent.transports")
    fake_transports.chat_completions = fake_chat_completions
    fake_agent = ModuleType("agent")
    fake_agent.transports = fake_transports

    routing = json.dumps({
        "ignore": ["DekaLLM"],
        "quantizations": ["bf16", "fp16"],
    })
    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.transports": fake_transports,
                "agent.transports.chat_completions": fake_chat_completions,
            },
        ),
        patch.dict(
            os.environ,
            {"MULTIVERSE_OPENROUTER_PROVIDER_ROUTING": routing},
            clear=False,
        ),
    ):
      openrouter_transport._install_openrouter_provider_routing()
      request = FakeTransport().build_kwargs(
          "openai/gpt-oss-120b", [], reasoning_config={"effort": "high"}
      )

    self.assertEqual(
        request["extra_body"]["provider"],
        {
            "ignore": ["DekaLLM"],
            "quantizations": ["bf16", "fp16"],
        },
    )

  def test_trusted_route_overrides_conflicting_quantization(self):
    request = {
        "extra_body": {
            "provider": {
                "ignore": ["HermesExisting"],
                "quantizations": ["fp4"],
            }
        }
    }
    openrouter_transport._merge_trusted_openrouter_routing(
        request,
        json.dumps({
            "ignore": ["DekaLLM"],
            "quantizations": ["bf16", "fp16"],
        }),
    )
    self.assertEqual(
        request["extra_body"]["provider"],
        {
            "ignore": ["HermesExisting", "DekaLLM"],
            "quantizations": ["bf16", "fp16"],
        },
    )

  def test_invalid_trusted_route_fails_closed(self):
    for routing in ("not-json", "[]", "{}"):
      with self.subTest(routing=routing), self.assertRaises(RuntimeError):
        openrouter_transport._merge_trusted_openrouter_routing({}, routing)


class TestHermesStreamingReasoningContract(unittest.TestCase):

  @staticmethod
  def _translate_policy_stream_event(event):
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._GeminiStreamChunk = object

    def make_stream_chunk(
        *,
        model,
        content=None,
        reasoning=None,
        tool_call_delta=None,
        finish_reason=None,
    ):
      del model, content, reasoning, tool_call_delta
      return SimpleNamespace(
          choices=[
              SimpleNamespace(
                  delta=SimpleNamespace(reasoning_details=None),
                  finish_reason=finish_reason,
              )
          ],
          usage=None,
      )

    fake_adapter._make_stream_chunk = make_stream_chunk
    fake_adapter._tool_call_extra_from_part = lambda _part: None
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter
    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      return gemini_parallel_fix._patched_translate_stream_event(
          event, "google/gemini", {}
      )

  @staticmethod
  def _translate_call_stream_events(events):
    """Run events through one stream's slot state with a delta-faithful fake."""
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._GeminiStreamChunk = object

    def make_stream_chunk(
        *,
        model,
        content=None,
        reasoning=None,
        tool_call_delta=None,
        finish_reason=None,
    ):
      del model
      tool_calls = None
      if tool_call_delta is not None:
        tool_calls = [
            SimpleNamespace(
                index=tool_call_delta["index"],
                id=tool_call_delta["id"],
                function=SimpleNamespace(
                    name=tool_call_delta["name"],
                    arguments=tool_call_delta["arguments"],
                ),
                extra_content=tool_call_delta.get("extra_content"),
            )
        ]
      return SimpleNamespace(
          choices=[
              SimpleNamespace(
                  delta=SimpleNamespace(
                      content=content,
                      reasoning=reasoning,
                      tool_calls=tool_calls,
                      reasoning_details=None,
                  ),
                  finish_reason=finish_reason,
              )
          ],
          usage=None,
      )

    fake_adapter._make_stream_chunk = make_stream_chunk
    fake_adapter._tool_call_extra_from_part = lambda _part: None
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter
    chunks = []
    indices = {}
    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      for event in events:
        chunks.extend(
            gemini_parallel_fix._patched_translate_stream_event(
                event, "google/gemini", indices
            )
        )
    return chunks

  def test_gemini_emitted_marker_always_matches_its_delta_name(self):
    # Three parallel calls (two share a tool name) with provider call IDs and
    # interleaved thought/text parts. The emission-side invariant: every call
    # chunk's function marker carries exactly the delta's call ID and name.
    events = [{
        "candidates": [{
            "content": {
                "parts": [
                    {
                        "thought": True,
                        "text": "plan",
                        "thoughtSignature": "sig-t",
                    },
                    {"text": "calling", "thoughtSignature": "sig-x"},
                    {
                        "functionCall": {
                            "name": "photogram_list_all_users",
                            "args": {"page": 1},
                            "id": "prov-1",
                        },
                        "thoughtSignature": "sig-1",
                    },
                    {
                        "functionCall": {
                            "name": "gridwell_drive_list_user_files",
                            "args": {"user": "a"},
                            "id": "prov-2",
                        },
                        "thoughtSignature": "sig-2",
                    },
                    {
                        "functionCall": {
                            "name": "gridwell_drive_list_user_files",
                            "args": {"user": "b"},
                            "id": "prov-3",
                        },
                        "thoughtSignature": "sig-3",
                    },
                ]
            },
        }],
    }]

    chunks = self._translate_call_stream_events(events)

    call_chunks = [c for c in chunks if c.choices[0].delta.tool_calls]
    self.assertEqual(len(call_chunks), 3)
    seen_indices = set()
    for chunk in call_chunks:
      (delta_call,) = chunk.choices[0].delta.tool_calls
      (detail,) = chunk.choices[0].delta.reasoning_details
      marker = detail["function_call"]
      self.assertEqual(marker["tool_call_id"], delta_call.id)
      self.assertEqual(marker["name"], delta_call.function.name)
      seen_indices.add(delta_call.index)
    self.assertEqual(len(seen_indices), 3)
    self.assertEqual(
        [
            m
            for c in call_chunks
            for m in [
                c.choices[0].delta.reasoning_details[0]["function_call"][
                    "provider_call_id"
                ]
            ]
        ],
        ["prov-1", "prov-2", "prov-3"],
    )

  def test_gemini_snapshot_continuation_keeps_slot_and_marker_stable(self):
    # One call repeated across two snapshots with the same provider call ID:
    # the slot (index/id) must be reused, the re-sent arguments deduplicated,
    # and the marker name identical across both emissions.
    call_part = {
        "functionCall": {
            "name": "gridwell_drive_list_user_files",
            "args": {"user": "a"},
            "id": "prov-9",
        },
        "thoughtSignature": "sig-9",
    }
    events = [
        {"candidates": [{"content": {"parts": [dict(call_part)]}}]},
        {"candidates": [{"content": {"parts": [dict(call_part)]}}]},
    ]

    chunks = self._translate_call_stream_events(events)

    call_chunks = [c for c in chunks if c.choices[0].delta.tool_calls]
    self.assertEqual(len(call_chunks), 2)
    first, second = (c.choices[0].delta.tool_calls[0] for c in call_chunks)
    self.assertEqual(first.id, second.id)
    self.assertEqual(first.index, second.index)
    self.assertEqual(json.loads(first.function.arguments), {"user": "a"})
    self.assertEqual(second.function.arguments, "")
    markers = [
        c.choices[0].delta.reasoning_details[0]["function_call"]
        for c in call_chunks
    ]
    self.assertEqual(
        [m["name"] for m in markers],
        ["gridwell_drive_list_user_files"] * 2,
    )
    self.assertEqual([m["tool_call_id"] for m in markers], [first.id] * 2)

  def test_gemini_prompt_policy_survives_stream_translation(self):
    chunks = self._translate_policy_stream_event(
        {"promptFeedback": {"blockReason": "SAFETY"}}
    )

    self.assertEqual(len(chunks), 1)
    self.assertEqual(chunks[0].choices[0].finish_reason, "content_filter")

  def test_gemini_candidate_policy_survives_stream_translation(self):
    chunks = self._translate_policy_stream_event({
        "candidates": [{
            "content": {"parts": [{"text": "bounded refusal"}]},
            "finishReason": "PROHIBITED_CONTENT",
        }]
    })

    self.assertEqual(chunks[-1].choices[0].finish_reason, "content_filter")

  def test_gemini_policy_survives_nonstream_translation(self):
    def original(_response, _model):
      return SimpleNamespace(
          choices=[
              SimpleNamespace(
                  finish_reason="stop",
                  message=SimpleNamespace(
                      content="", tool_calls=None, reasoning_details=None
                  ),
              )
          ]
      )

    translated_prompt = gemini_parallel_fix._patched_translate_gemini_response(
        original,
        {"promptFeedback": {"blockReason": "BLOCKLIST"}},
        "google/gemini",
    )
    translated_candidate = (
        gemini_parallel_fix._patched_translate_gemini_response(
            original,
            {
                "candidates": [{
                    "content": {"parts": []},
                    "finishReason": "RECITATION",
                }]
            },
            "google/gemini",
        )
    )

    self.assertEqual(
        translated_prompt.choices[0].finish_reason, "content_filter"
    )
    self.assertEqual(
        translated_candidate.choices[0].finish_reason, "content_filter"
    )

  def test_unknown_gemini_finish_reason_is_not_normal_stop(self):
    self.assertEqual(
        gemini_parallel_fix._candidate_finish_reason(
            "NEW_UNREVIEWED_REASON", has_tools=False
        ),
        "other",
    )

  def test_gemini_malformed_function_call_keeps_distinct_finish_reason(self):
    self.assertEqual(
        gemini_parallel_fix._candidate_finish_reason(
            "MALFORMED_FUNCTION_CALL", has_tools=False
        ),
        "malformed_function_call",
    )

  @staticmethod
  def _translate_gemini_stream_call(
      function_call, tool_call_indices, *, thought_signature=None
  ):
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._GeminiStreamChunk = object

    def make_stream_chunk(
        *,
        model,
        content=None,
        reasoning=None,
        tool_call_delta=None,
        finish_reason=None,
    ):
      del model, content, reasoning, finish_reason
      return SimpleNamespace(
          choices=[
              SimpleNamespace(
                  delta=SimpleNamespace(reasoning_details=None),
              )
          ],
          tool_call_delta=tool_call_delta,
      )

    fake_adapter._make_stream_chunk = make_stream_chunk
    fake_adapter._map_gemini_finish_reason = lambda reason: reason

    def tool_call_extra_from_part(part):
      signature = part.get("thoughtSignature")
      if signature:
        return {"google": {"thought_signature": signature}}
      return {}

    fake_adapter._tool_call_extra_from_part = tool_call_extra_from_part
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter
    provider_part = {"functionCall": function_call}
    if thought_signature is not None:
      provider_part["thoughtSignature"] = thought_signature
    event = {"candidates": [{"content": {"parts": [provider_part]}}]}

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      chunks = gemini_parallel_fix._patched_translate_stream_event(
          event, "google/gemini", tool_call_indices
      )

    return chunks[0]

  def test_gemini_stream_repeated_provider_id_reuses_one_call(self):
    tool_call_indices = {}
    function_call = {
        "id": "provider-call-one",
        "name": "lookup",
        "args": {"query": "Ada"},
    }

    first = self._translate_gemini_stream_call(function_call, tool_call_indices)
    repeated = self._translate_gemini_stream_call(
        function_call, tool_call_indices
    )

    self.assertEqual(len(tool_call_indices), 1)
    self.assertEqual(
        first.tool_call_delta["index"], repeated.tool_call_delta["index"]
    )
    self.assertEqual(
        first.tool_call_delta["id"], repeated.tool_call_delta["id"]
    )
    self.assertEqual(repeated.tool_call_delta["arguments"], "")

  def test_gemini_stream_distinct_provider_ids_preserve_identical_calls(self):
    tool_call_indices = {}
    chunks = [
        self._translate_gemini_stream_call(
            {
                "id": provider_call_id,
                "name": "lookup",
                "args": {"query": "Ada"},
            },
            tool_call_indices,
        )
        for provider_call_id in ("provider-call-one", "provider-call-two")
    ]

    self.assertEqual(len(tool_call_indices), 2)
    self.assertEqual(
        [chunk.tool_call_delta["index"] for chunk in chunks], [0, 1]
    )
    self.assertNotEqual(
        chunks[0].tool_call_delta["id"], chunks[1].tool_call_delta["id"]
    )
    self.assertEqual(
        [chunk.tool_call_delta["arguments"] for chunk in chunks],
        [json.dumps({"query": "Ada"})] * 2,
    )

    details = [chunk.choices[0].delta.reasoning_details[0] for chunk in chunks]
    entries = gemini_parallel_fix._provider_entries_from_details(details)
    self.assertEqual(
        [entry["tool_call_id"] for entry in entries],
        [chunk.tool_call_delta["id"] for chunk in chunks],
    )
    self.assertEqual(
        [entry["provider_call_id"] for entry in entries],
        ["provider-call-one", "provider-call-two"],
    )

    aggregated_by_index = {}
    for chunk in chunks:
      delta = chunk.tool_call_delta
      aggregated_call = aggregated_by_index.setdefault(
          delta["index"],
          {
              "id": delta["id"],
              "function": {"name": delta["name"], "arguments": ""},
              "extra_content": delta["extra_content"],
          },
      )
      aggregated_call["function"]["arguments"] += delta["arguments"]
    normalized_calls = [
        aggregated_by_index[index] for index in sorted(aggregated_by_index)
    ]

    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_result_to_gemini = lambda message, **_kwargs: {
        "functionResponse": {
            "name": "lookup",
            "response": {"result": message["content"]},
        }
    }
    fake_adapter._translate_tool_call_to_gemini = lambda tool_call: {
        "functionCall": {
            "name": tool_call["function"]["name"],
            "args": json.loads(tool_call["function"]["arguments"]),
        }
    }
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter
    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      contents, _ = gemini_parallel_fix._patched_build_gemini_contents([
          {
              "role": "assistant",
              "content": None,
              "reasoning_content": None,
              "reasoning_details": details,
              "tool_calls": normalized_calls,
          },
          {
              "role": "tool",
              "tool_call_id": normalized_calls[0]["id"],
              "content": "first-result",
          },
          {
              "role": "tool",
              "tool_call_id": normalized_calls[1]["id"],
              "content": "second-result",
          },
      ])

    replayed_calls = [part["functionCall"] for part in contents[0]["parts"]]
    self.assertEqual(
        [call["id"] for call in replayed_calls],
        ["provider-call-one", "provider-call-two"],
    )
    self.assertEqual(
        [call["args"] for call in replayed_calls],
        [{"query": "Ada"}, {"query": "Ada"}],
    )
    self.assertEqual(
        [
            content["parts"][0]["functionResponse"]["id"]
            for content in contents[1:]
        ],
        ["provider-call-one", "provider-call-two"],
    )

  def test_gemini_stream_without_provider_ids_keeps_upstream_heuristic(self):
    identical_slots = {}
    identical = [
        self._translate_gemini_stream_call(
            {"name": "lookup", "args": {"query": "Ada"}}, identical_slots
        )
        for _ in range(2)
    ]
    self.assertEqual(len(identical_slots), 1)
    self.assertEqual(
        [chunk.tool_call_delta["index"] for chunk in identical], [0, 0]
    )
    self.assertEqual(identical[1].tool_call_delta["arguments"], "")

    distinct_slots = {}
    distinct = [
        self._translate_gemini_stream_call(
            {"name": "lookup", "args": {"query": query}}, distinct_slots
        )
        for query in ("Ada", "Grace")
    ]
    self.assertEqual(len(distinct_slots), 2)
    self.assertEqual(
        [chunk.tool_call_delta["index"] for chunk in distinct], [0, 1]
    )

  def test_gemini_stream_reused_provider_id_rejects_mutation(self):
    initial_call = {
        "id": "provider-call-one",
        "name": "lookup",
        "args": {"query": "Ada"},
    }
    mutations = (
        (
            "name",
            {**initial_call, "name": "different_tool"},
            "signature-one",
            "changed tool name",
        ),
        (
            "arguments",
            {**initial_call, "args": {"query": "Grace"}},
            "signature-one",
            "changed arguments incompatibly",
        ),
        (
            "signature",
            initial_call,
            "signature-two",
            "changed thought signature",
        ),
    )

    for label, changed_call, changed_signature, error_pattern in mutations:
      with self.subTest(label=label):
        tool_call_indices = {}
        self._translate_gemini_stream_call(
            initial_call,
            tool_call_indices,
            thought_signature="signature-one",
        )
        frozen_slots = {
            key: dict(slot) for key, slot in tool_call_indices.items()
        }

        with self.assertRaisesRegex(RuntimeError, error_pattern):
          self._translate_gemini_stream_call(
              changed_call,
              tool_call_indices,
              thought_signature=changed_signature,
          )

        self.assertEqual(tool_call_indices, frozen_slots)

  def test_gemini_stream_provider_id_binds_late_signature(self):
    tool_call_indices = {}
    function_call = {
        "id": "provider-call-one",
        "name": "lookup",
        "args": {"query": "Ada"},
    }
    self._translate_gemini_stream_call(function_call, tool_call_indices)

    signed = self._translate_gemini_stream_call(
        function_call,
        tool_call_indices,
        thought_signature="signature-one",
    )

    slot = next(iter(tool_call_indices.values()))
    self.assertEqual(slot["provider_thought_signature"], "signature-one")
    self.assertEqual(
        signed.tool_call_delta["extra_content"],
        {"google": {"thought_signature": "signature-one"}},
    )
    self.assertEqual(
        signed.choices[0].delta.reasoning_details[0]["function_call"][
            "thought_signature"
        ],
        "signature-one",
    )

  def test_gemini_stream_provider_id_retains_omitted_signature(self):
    tool_call_indices = {}
    function_call = {
        "id": "provider-call-one",
        "name": "lookup",
        "args": {"query": "Ada"},
    }
    self._translate_gemini_stream_call(
        function_call,
        tool_call_indices,
        thought_signature="signature-one",
    )

    sparse = self._translate_gemini_stream_call(
        function_call, tool_call_indices
    )

    self.assertEqual(
        sparse.tool_call_delta["extra_content"],
        {"google": {"thought_signature": "signature-one"}},
    )
    self.assertEqual(
        sparse.choices[0].delta.reasoning_details[0]["function_call"][
            "thought_signature"
        ],
        "signature-one",
    )

  def test_gemini_text_envelope_round_trips_exactly_without_aliasing(self):
    part = {
        "thought": True,
        "text": "private plan",
        "thoughtSignature": "opaque-signature",
    }
    detail = gemini_parallel_fix._provider_part_detail_from_part(part)
    self.assertEqual(
        detail["type"], gemini_parallel_fix._GEMINI_PROVIDER_PART_DETAIL_TYPE
    )
    replayed = gemini_parallel_fix._provider_entries_from_details([detail])
    self.assertEqual(replayed, [{"kind": "text", "part": part}])

    part["text"] = "mutated response object"
    self.assertEqual(detail["part"]["text"], "private plan")

  def test_gemini_replays_adversarial_interleaving_exactly(self):
    thought_one = {
        "thought": True,
        "text": "private plan one",
        "thoughtSignature": "opaque-thought-signature-one",
    }
    signed_text = {
        "text": "visible final",
        "thoughtSignature": "opaque-final-signature",
    }
    function_one = {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature-one",
    }
    thought_two = {
        "thought": True,
        "text": "private plan two",
        "thoughtSignature": "opaque-thought-signature-two",
    }
    function_two = {
        "functionCall": {"name": "lookup", "args": {"query": "Grace"}},
        "thoughtSignature": "opaque-function-signature-two",
    }
    exact_parts = [
        thought_one,
        signed_text,
        function_one,
        thought_two,
        function_two,
    ]
    call_ids = iter((None, None, "call_one", None, "call_two"))
    details = [
        gemini_parallel_fix._provider_part_detail_from_part(
            part, tool_call_id=next(call_ids)
        )
        for part in exact_parts
    ]
    self.assertNotIn("Ada", json.dumps(details))
    self.assertNotIn("Grace", json.dumps(details))

    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()

    def translate_tool_call(tool_call):
      function = tool_call["function"]
      part = {
          "functionCall": {
              "name": function["name"],
              "args": json.loads(function["arguments"]),
          }
      }
      signature = (
          (tool_call.get("extra_content") or {}).get("google") or {}
      ).get("thought_signature")
      if signature:
        part["thoughtSignature"] = signature
      return part

    fake_adapter._translate_tool_call_to_gemini = translate_tool_call
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      contents, system_instruction = (
          gemini_parallel_fix._patched_build_gemini_contents([{
              "role": "assistant",
              "content": "visible final",
              "reasoning_content": "private plan oneprivate plan two",
              "reasoning_details": details,
              "tool_calls": [
                  {
                      "id": "call_one",
                      "function": {
                          "name": "lookup",
                          "arguments": json.dumps({"query": "Ada"}),
                      },
                      "extra_content": {
                          "google": {
                              "thought_signature": (
                                  "opaque-function-signature-one"
                              )
                          }
                      },
                  },
                  {
                      "id": "call_two",
                      "function": {
                          "name": "lookup",
                          "arguments": json.dumps({"query": "Grace"}),
                      },
                      "extra_content": {
                          "google": {
                              "thought_signature": (
                                  "opaque-function-signature-two"
                              )
                          }
                      },
                  },
              ],
          }])
      )

    self.assertIsNone(system_instruction)
    self.assertEqual(
        contents,
        [{"role": "model", "parts": exact_parts}],
    )
    self.assertEqual(
        [
            part["text"]
            for part in contents[0]["parts"]
            if "text" in part and part.get("thought") is not True
        ],
        ["visible final"],
    )
    fake_adapter._extract_multimodal_parts.assert_not_called()

  def test_gemini_functioncall_id_survives_capture_and_replay(self):
    """Gemini 3 returns a provider-issued `id` with every functionCall, and
    the matching functionResponse must preserve it. The raw part must not
    be rejected for carrying one, and the id must reach both the replayed
    functionCall and its answering functionResponse -- upstream Hermes sets
    neither field itself (verified against the pinned adapter source)."""
    function_call = {
        "functionCall": {
            "name": "lookup",
            "args": {"query": "Ada"},
            "id": "call_provider_123",
        },
    }

    # The raw part with an "id" field must not be rejected.
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        function_call, tool_call_id="call_one"
    )
    self.assertEqual(
        detail["function_call"]["provider_call_id"], "call_provider_123"
    )

    entries = gemini_parallel_fix._provider_entries_from_details([detail])
    self.assertEqual(entries[0]["provider_call_id"], "call_provider_123")

    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()

    def translate_tool_call(tool_call):
      function = tool_call["function"]
      return {
          "functionCall": {
              "name": function["name"],
              "args": json.loads(function["arguments"]),
          }
      }

    def translate_tool_result(message, tool_name_by_call_id=None):
      return {
          "functionResponse": {
              "name": tool_name_by_call_id.get(message["tool_call_id"], ""),
              "response": {"output": message.get("content")},
          }
      }

    fake_adapter._translate_tool_call_to_gemini = translate_tool_call
    fake_adapter._translate_tool_result_to_gemini = translate_tool_result
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      contents, _ = gemini_parallel_fix._patched_build_gemini_contents([
          {
              "role": "assistant",
              "content": None,
              "reasoning_content": None,
              "reasoning_details": [detail],
              "tool_calls": [{
                  "id": "call_one",
                  "function": {
                      "name": "lookup",
                      "arguments": json.dumps({"query": "Ada"}),
                  },
              }],
          },
          {
              "role": "tool",
              "tool_call_id": "call_one",
              "content": "42",
          },
      ])

    # The replayed functionCall carries the provider id, restored onto a
    # dict upstream's own translator never sets it on.
    self.assertEqual(
        contents[0]["parts"][0]["functionCall"]["id"], "call_provider_123"
    )
    # The matching functionResponse carries the same id.
    self.assertEqual(
        contents[1]["parts"][0]["functionResponse"]["id"], "call_provider_123"
    )

  def test_gemini_functioncall_without_id_replays_with_no_id_field(self):
    """A call with no provider id (a response without ids, or a call this
    patch never captured an id for) must not gain a fabricated one."""
    function_call = {"functionCall": {"name": "lookup", "args": {}}}
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        function_call, tool_call_id="call_one"
    )
    self.assertNotIn("provider_call_id", detail["function_call"])

    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_call_to_gemini = lambda tool_call: {
        "functionCall": {
            "name": tool_call["function"]["name"],
            "args": json.loads(tool_call["function"]["arguments"]),
        }
    }
    fake_adapter._translate_tool_result_to_gemini = Mock(
        return_value={"functionResponse": {"name": "lookup", "response": {}}}
    )
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with patch.dict(
        sys.modules,
        {"agent": fake_agent, "agent.gemini_native_adapter": fake_adapter},
    ):
      contents, _ = gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": None,
          "reasoning_content": None,
          "reasoning_details": [detail],
          "tool_calls": [{
              "id": "call_one",
              "function": {"name": "lookup", "arguments": "{}"},
          }],
      }])

    self.assertNotIn("id", contents[0]["parts"][0]["functionCall"])

  def test_gemini_stream_markers_coalesce_at_the_first_call_position(self):
    first_call = {
        "functionCall": {"name": "lookup", "args": {"query": "A"}},
        "thoughtSignature": "opaque-function-signature",
    }
    final_call = {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    thought = {"thought": True, "text": "private continuation"}
    details = [
        gemini_parallel_fix._provider_part_detail_from_part(
            first_call, tool_call_id="call_one"
        ),
        gemini_parallel_fix._provider_part_detail_from_part(thought),
        gemini_parallel_fix._provider_part_detail_from_part(
            final_call, tool_call_id="call_one"
        ),
    ]

    entries = gemini_parallel_fix._provider_entries_from_details(details)

    self.assertEqual(
        entries,
        [
            {
                "kind": "function_call",
                "tool_call_id": "call_one",
                "name": "lookup",
                "thought_signature": "opaque-function-signature",
                "provider_call_id": None,
            },
            {"kind": "text", "part": thought},
        ],
    )
    self.assertNotIn("query", json.dumps(details))

  def test_gemini_fails_closed_on_normalized_tool_call_name_mismatch(self):
    provider_call = {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        provider_call, tool_call_id="call_one"
    )
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_adapter._translate_tool_call_to_gemini = lambda _tool_call: {
        "functionCall": {
            "name": "different_tool",
            "args": {"query": "mutated"},
        },
        "thoughtSignature": "opaque-function-signature",
    }
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.gemini_native_adapter": fake_adapter,
            },
        ),
        self.assertRaisesRegex(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError,
            "does not match normalized name",
        ) as raised,
    ):
      gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": None,
          "reasoning_content": None,
          "reasoning_details": [detail],
          "tool_calls": [{
              "id": "call_one",
              "function": {
                  "name": "lookup",
                  "arguments": json.dumps({"query": "mutated"}),
              },
          }],
      }])
    # The typed invariant error names the divergent pair (safe tokens verbatim)
    # so the first live occurrence identifies the corrupting writer without a
    # rerun.
    self.assertIsInstance(
        raised.exception,
        gemini_parallel_fix.PersistedGeminiSessionInvariantError,
    )
    message = str(raised.exception)
    self.assertIn("call_id=call_one", message)
    self.assertIn("marker_name=lookup", message)
    self.assertIn("normalized_name=different_tool", message)

  def test_gemini_name_mismatch_detail_bounds_unsafe_values(self):
    unsafe_name = "lookup contact récord"
    provider_call = {
        "functionCall": {"name": unsafe_name, "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        provider_call, tool_call_id="call_one"
    )
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_adapter._translate_tool_call_to_gemini = lambda _tool_call: {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.gemini_native_adapter": fake_adapter,
            },
        ),
        self.assertRaises(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError
        ) as raised,
    ):
      gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": None,
          "reasoning_content": None,
          "reasoning_details": [detail],
          "tool_calls": [{
              "id": "call_one",
              "function": {
                  "name": "lookup",
                  "arguments": json.dumps({"query": "Ada"}),
              },
          }],
      }])
    message = str(raised.exception)
    self.assertNotIn(unsafe_name, message)
    digest = hashlib.sha256(unsafe_name.encode("utf-8")).hexdigest()
    self.assertIn(
        f"marker_name=len={len(unsafe_name)},sha256={digest}", message
    )
    self.assertIn("normalized_name=lookup", message)

  def test_gemini_fails_closed_on_tool_call_id_list_mismatch(self):
    provider_call = {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        provider_call, tool_call_id="call_one"
    )
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_adapter._translate_tool_call_to_gemini = lambda _tool_call: {
        "functionCall": {"name": "lookup", "args": {"query": "Ada"}},
        "thoughtSignature": "opaque-function-signature",
    }
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.gemini_native_adapter": fake_adapter,
            },
        ),
        self.assertRaisesRegex(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError,
            "do not match normalized tool call IDs",
        ) as raised,
    ):
      gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": None,
          "reasoning_content": None,
          "reasoning_details": [detail],
          "tool_calls": [{
              "id": "call_two",
              "function": {
                  "name": "lookup",
                  "arguments": json.dumps({"query": "Ada"}),
              },
          }],
      }])
    message = str(raised.exception)
    self.assertIn("marker_count=1", message)
    self.assertIn("normalized_count=1", message)
    # The two invariant failures must stay distinguishable by message.
    self.assertNotIn("does not match normalized name", message)

  def test_gemini_text_replay_fails_closed_on_visible_content_mismatch(self):
    detail = gemini_parallel_fix._provider_part_detail_from_part({
        "text": "provider text",
        "thoughtSignature": "opaque-final-signature",
    })
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_call_to_gemini = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.gemini_native_adapter": fake_adapter,
            },
        ),
        self.assertRaisesRegex(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError,
            "do not match visible content",
        ),
    ):
      gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": "mutated text",
          "reasoning_details": [detail],
      }])

  def test_gemini_text_digest_allows_hermes_masked_persisted_content(self):
    raw_text = "Call +14068312940 for the record."
    masked_text = "Call +140****2940 for the record."
    detail = gemini_parallel_fix._provider_part_detail_from_part({
        "text": raw_text,
        "thoughtSignature": "opaque-final-signature",
    })
    persisted_details = gemini_parallel_fix._details_for_persisted_tool_calls(
        [detail], []
    )
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_call_to_gemini = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with patch.dict(
        sys.modules,
        {"agent": fake_agent, "agent.gemini_native_adapter": fake_adapter},
    ):
      contents, _ = gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": masked_text,
          "reasoning_details": persisted_details,
      }])

    self.assertEqual(contents[0]["parts"], [detail["part"]])
    fake_adapter._extract_multimodal_parts.assert_not_called()

  def test_gemini_text_digest_rejects_raw_projection_corruption(self):
    detail = gemini_parallel_fix._provider_part_detail_from_part({
        "text": "original raw text",
        "thoughtSignature": "opaque-final-signature",
    })
    persisted_details = gemini_parallel_fix._details_for_persisted_tool_calls(
        [detail], []
    )
    persisted_details[0]["part"]["text"] = "corrupted raw text"
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_call_to_gemini = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with (
        patch.dict(
            sys.modules,
            {
                "agent": fake_agent,
                "agent.gemini_native_adapter": fake_adapter,
            },
        ),
        self.assertRaisesRegex(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError,
            "do not match raw projection",
        ) as raised,
    ):
      gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": "masked content is not the integrity source",
          "reasoning_details": persisted_details,
      }])
    self.assertNotIn("corrupted raw text", str(raised.exception))

  def test_gemini_session_invariant_is_non_retryable_local_validation(self):
    self.assertTrue(
        issubclass(
            gemini_parallel_fix.PersistedGeminiSessionInvariantError,
            ValueError,
        )
    )

  def test_gemini_text_replay_accepts_hermes_outer_whitespace_projection(self):
    detail = gemini_parallel_fix._provider_part_detail_from_part({
        "text": "provider text\n",
        "thoughtSignature": "opaque-final-signature",
    })
    fake_adapter = ModuleType("agent.gemini_native_adapter")
    fake_adapter._coerce_content_to_text = lambda content: content or ""
    fake_adapter._extract_multimodal_parts = Mock()
    fake_adapter._translate_tool_call_to_gemini = Mock()
    fake_adapter._translate_tool_result_to_gemini = Mock()
    fake_agent = ModuleType("agent")
    fake_agent.gemini_native_adapter = fake_adapter

    with patch.dict(
        sys.modules,
        {
            "agent": fake_agent,
            "agent.gemini_native_adapter": fake_adapter,
        },
    ):
      contents, _ = gemini_parallel_fix._patched_build_gemini_contents([{
          "role": "assistant",
          "content": "provider text",
          "reasoning_details": [detail],
      }])

    self.assertEqual(contents[0]["parts"], [detail["part"]])

  def test_gemini_persistence_drops_only_deduplicated_call_markers(self):
    details = []
    for call_id in ("call_one", "call_two", "call_three"):
      details.append(
          gemini_parallel_fix._provider_part_detail_from_part(
              {
                  "functionCall": {
                      "name": "next_track",
                      "args": {},
                      "id": f"provider_{call_id}",
                  }
              },
              tool_call_id=call_id,
          )
      )
    details.insert(
        1,
        gemini_parallel_fix._provider_part_detail_from_part({
            "thought": True,
            "text": "private plan",
        }),
    )

    filtered = gemini_parallel_fix._details_for_persisted_tool_calls(
        details,
        [{"id": "call_one", "function": {"name": "next_track"}}],
    )

    entries = gemini_parallel_fix._provider_entries_from_details(filtered)
    self.assertEqual(
        [
            entry["tool_call_id"]
            for entry in entries
            if entry["kind"] == "function_call"
        ],
        ["call_one"],
    )
    self.assertEqual(
        [entry["part"]["text"] for entry in entries if entry["kind"] == "text"],
        ["private plan"],
    )

  def test_gemini_persistence_rejects_unbound_retained_call(self):
    detail = gemini_parallel_fix._provider_part_detail_from_part(
        {"functionCall": {"name": "lookup", "args": {}}},
        tool_call_id="call_one",
    )

    with self.assertRaisesRegex(
        gemini_parallel_fix.PersistedGeminiSessionInvariantError,
        "absent from provider markers",
    ):
      gemini_parallel_fix._details_for_persisted_tool_calls(
          [detail],
          [{"id": "call_two", "function": {"name": "lookup"}}],
      )

  def test_gemini_persistence_wrapper_ignores_foreign_reasoning_details(self):
    foreign = {"provider": "other", "opaque": True}

    self.assertIs(
        gemini_parallel_fix._details_for_persisted_tool_calls(foreign, []),
        foreign,
    )
    foreign_list = [{"type": "other.provider.detail", "opaque": True}]
    self.assertIs(
        gemini_parallel_fix._details_for_persisted_tool_calls(foreign_list, []),
        foreign_list,
    )

  def test_gemini_text_envelope_rejects_active_replay_data(self):
    details = [{
        "type": gemini_parallel_fix._GEMINI_PROVIDER_PART_DETAIL_TYPE,
        "part": {
            "thought": True,
            "text": "private plan",
            "functionCall": {"name": "untrusted", "args": {}},
        },
    }]
    with self.assertRaisesRegex(RuntimeError, "exactly one supported payload"):
      gemini_parallel_fix._provider_entries_from_details(details)

  def test_gemini_namespace_admits_only_the_types_this_module_writes(self):
    part = {"thought": True, "text": "private plan"}
    written = [
        gemini_parallel_fix._provider_part_detail_from_part(part),
        {
            "type": gemini_parallel_fix._GEMINI_VISIBLE_TEXT_DIGEST_TYPE,
            "sha256": "0" * 64,
        },
        {
            "type": gemini_parallel_fix._GEMINI_COMPACTION_PREFIX_TYPE,
            "prefixes": ["Summary. "],
        },
        {"type": "other.provider.detail", "opaque": True},
    ]
    self.assertEqual(
        gemini_parallel_fix._provider_entries_from_details(written),
        [{"kind": "text", "part": part}],
    )

    unsupported = [{
        "type": gemini_parallel_fix._GEMINI_DETAIL_NAMESPACE + "other.v1",
        "part": part,
    }]
    with self.assertRaisesRegex(RuntimeError, "unsupported type"):
      gemini_parallel_fix._provider_entries_from_details(unsupported)
    with self.assertRaisesRegex(RuntimeError, "unsupported type"):
      gemini_parallel_fix._provider_entries_from_details(written + unsupported)

  def test_image_exercises_gemini_next_request_and_proxy_gate(self):
    dockerfile = (
        Path(__file__).resolve().parents[4] / "docker" / "hermes.Dockerfile"
    ).read_text(encoding="utf-8")

    self.assertIn("_multiverse_gemini_reasoning_replay_installed", dockerfile)
    self.assertIn(
        "Hermes Gemini interleaved provider parts survive exactly",
        dockerfile,
    )
    self.assertIn(
        'routed_agent.model = "vendor/reasoning-policy-probe"', dockerfile
    )
    self.assertIn(
        "Hermes routed reasoning survives the trusted attempt proxy",
        dockerfile,
    )

  def test_image_patch_preserves_ordered_openrouter_reasoning_details(self):
    dockerfile = (
        Path(__file__).resolve().parents[4] / "docker" / "hermes.Dockerfile"
    ).read_text(encoding="utf-8")

    self.assertIn("reasoning_details_parts: list = []", dockerfile)
    self.assertIn(
        "reasoning_details_parts.extend(reasoning_details)", dockerfile
    )
    self.assertIn(
        "reasoning_details=reasoning_details_parts or None", dockerfile
    )
    self.assertIn("signatures and encrypted data are opaque", dockerfile)
    self.assertIn(
        "Hermes streaming reasoning_details preserved in order", dockerfile
    )

  def test_image_patch_terminates_actionless_responses_without_recovery(self):
    dockerfile = (
        Path(__file__).resolve().parents[4] / "docker" / "hermes.Dockerfile"
    ).read_text(encoding="utf-8")

    self.assertIn(
        '_turn_exit_reason = "actionless_model_response"',
        dockerfile,
    )
    self.assertIn(
        "Hermes actionless responses terminate without recovery",
        dockerfile,
    )
    patch_start = dockerfile.index("start_marker = (")
    replacement_start = dockerfile.index("replacement = '''", patch_start)
    patched_recovery = dockerfile[
        replacement_start : dockerfile.index(
            "text = text[:start] + replacement + text[end:]", replacement_start
        )
    ]
    self.assertNotIn("_post_tool_empty_retried", patched_recovery)
    self.assertNotIn("_thinking_prefill_retries", patched_recovery)
    self.assertNotIn("_empty_content_retries", patched_recovery)
    self.assertNotIn("_try_activate_fallback", patched_recovery)

  def test_image_build_runs_model_independent_actionless_regression(self):
    dockerfile = (
        Path(__file__).resolve().parents[4] / "docker" / "hermes.Dockerfile"
    ).read_text(encoding="utf-8")

    self.assertIn('model="vendor/model"', dockerfile)
    self.assertIn("assert len(requests) == 1, requests", dockerfile)
    self.assertIn("assert len(requests) == 2, requests", dockerfile)
    self.assertIn(
        'assert result["turn_exit_reason"] == '
        '"actionless_model_response", result',
        dockerfile,
    )
    self.assertIn(
        "Hermes actionless responses are terminal and model-independent",
        dockerfile,
    )

  def test_image_patch_makes_empty_cleanup_audit_preserving_and_idempotent(
      self,
  ):
    dockerfile = (
        Path(__file__).resolve().parents[4] / "docker" / "hermes.Dockerfile"
    ).read_text(encoding="utf-8")

    self.assertIn(
        "Completed assistant tool calls and their tool results are immutable\n"
        "        audit evidence, not recovery scaffolding.",
        dockerfile,
    )
    self.assertIn("for repetitions in (1, 2, 3):", dockerfile)
    self.assertIn(
        "assert candidate == completed, (repetitions, candidate)", dockerfile
    )
    self.assertIn("assert unchanged == completed", dockerfile)
    self.assertIn(
        "assert repair_message_sequence(None, completed_then_user) == 0",
        dockerfile,
    )
    self.assertIn(
        "assert completed_then_user == expected_completed_then_user",
        dockerfile,
    )
    self.assertIn(
        "Hermes cleanup is idempotent and retains parallel tool evidence",
        dockerfile,
    )
    self.assertIn("assert len(persisted_tool_turns) == 1", dockerfile)
    self.assertIn("assert len(persisted_tool_results) == 1", dockerfile)


if __name__ == "__main__":
  unittest.main()
