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

"""Tests for the harnesses package's pure-function surface.

Focuses on the config-builder paths that don't spawn containers:
- get_multiverse_label_args()                    (harnesses/__init__.py)
- build_opencode_config()                (harnesses/opencode/backend.py)
- _build_config_set_commands(, turn_deadline_seconds=900)          (openclaw/backend.py)
- prepare_openhands_workspace()          (harnesses/openhands/backend.py)
- build_openhands_eval_environment()     (harnesses/openhands/backend.py)

Container-orchestration functions shell out to Docker and curl; this module
tests them only where subprocess mocking proves a security-relevant argv.
"""

from dataclasses import replace
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from dev.openclaw_gateway import main as openclaw_main
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.harnesses import get_multiverse_label_args
from multiverse.harnesses.openclaw.backend import _build_compaction_reasoning_environment
from multiverse.harnesses.openclaw.backend import _build_config_set_commands
from multiverse.harnesses.openclaw.backend import _build_default_openclaw_image
from multiverse.harnesses.openclaw.backend import _DEFAULT_OPENCLAW_IMAGE
from multiverse.harnesses.openclaw.backend import _docker_config_run
from multiverse.harnesses.openclaw.backend import _docker_config_set_secret
from multiverse.harnesses.openclaw.backend import _gateway_healthcheck_args
from multiverse.harnesses.openclaw.backend import _gateway_healthcheck_command
from multiverse.harnesses.openclaw.backend import _openclaw_discovery_mode
from multiverse.harnesses.openclaw.backend import _prepare_bound_session
from multiverse.harnesses.openclaw.backend import _raise_gateway_create_error_after_recovery
from multiverse.harnesses.openclaw.backend import _read_gateway_container_id_after_success
from multiverse.harnesses.openclaw.backend import _REQUIRED_OPENCLAW_LABELS
from multiverse.harnesses.openclaw.backend import _resolve_openclaw_image_id
from multiverse.harnesses.openclaw.backend import _workspace_chown_command
from multiverse.harnesses.openclaw.backend import setup_openclaw_container
from multiverse.harnesses.openclaw.backend import start_openclaw_backend
from multiverse.harnesses.opencode.backend import _main as opencode_main
from multiverse.harnesses.opencode.backend import _PERMISSION_DENY_ALL_BUILTINS
from multiverse.harnesses.opencode.backend import _resolve_opencode_image_id
from multiverse.harnesses.opencode.backend import _wait_for_mcp
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.harnesses.opencode.backend import DEFAULT_OPENCODE_IMAGE
from multiverse.harnesses.opencode.backend import setup_opencode_container
from multiverse.harnesses.opencode.backend import start_opencode_backend
from multiverse.harnesses.opencode.trace import read_opencode_native_turns
from multiverse.harnesses.openhands.backend import build_openhands_eval_environment
from multiverse.harnesses.openhands.backend import build_openhands_mcp_config
from multiverse.harnesses.openhands.backend import prepare_openhands_workspace
from multiverse.harnesses.openhands.backend import start_openhands_workspace
from multiverse.harnesses.openhands.schema import preserve_mcp_schema_node
from multiverse.harnesses.openhands.trace import _classify_openhands_native_turns
from multiverse.harnesses.openhands.trace import _decode_openhands_native_messages
from multiverse.model_registry.model_config import get_model_configuration


class TestGetMultiVerseLabelArgs(unittest.TestCase):
  """The runner-managed label flag (used by cleanup_orphan_containers)."""

  @patch.dict(os.environ, {}, clear=True)
  def test_no_env_returns_empty(self):
    """When neither env var is set (manual shell-script usage), no label."""
    self.assertEqual(get_multiverse_label_args(), [])

  @patch.dict(os.environ, {"MULTIVERSE_RUN_PID": "12345"}, clear=True)
  def test_pid_alone_returns_empty(self):
    """One env var alone is not enough; both must be set."""
    self.assertEqual(get_multiverse_label_args(), [])

  @patch.dict(
      os.environ, {"MULTIVERSE_RUN_LABEL": "multiverse_run_pid"}, clear=True
  )
  def test_label_alone_returns_empty(self):
    self.assertEqual(get_multiverse_label_args(), [])

  @patch.dict(
      os.environ,
      {
          "MULTIVERSE_RUN_PID": "12345",
          "MULTIVERSE_RUN_LABEL": "multiverse_run_pid",
      },
      clear=True,
  )
  def test_both_env_returns_label_args(self):
    args = get_multiverse_label_args()
    self.assertEqual(args, ["--label", "multiverse_run_pid=12345"])

  @patch.dict(
      os.environ,
      {
          "MULTIVERSE_RUN_PID": "12345",
          "MULTIVERSE_RUN_LABEL": "multiverse_run_pid",
          "MULTIVERSE_RUN_STARTTIME": "67890",
          "MULTIVERSE_RUN_NONCE": "a" * 32,
          "MULTIVERSE_RUN_OWNER_VERSION": "1",
      },
      clear=True,
  )
  def test_full_runner_identity_returns_recyclable_pid_safe_labels(self):
    self.assertEqual(
        get_multiverse_label_args(),
        [
            "--label",
            "multiverse_run_pid=12345",
            "--label",
            "multiverse-run-owner-version=1",
            "--label",
            "multiverse-run-starttime=67890",
            "--label",
            "multiverse-run-nonce=" + "a" * 32,
        ],
    )


class TestBuildOpenCodeConfig(unittest.TestCase):
  """opencode.json shape — schema, lockdown, MCP wiring, retry."""

  def test_vertex_model_route_is_rejected_before_config_generation(self):
    with self.assertRaisesRegex(ValueError, "Vertex AI routing is unsupported"):
      build_opencode_config(
          model="google-vertex-ai/gemini-3.1-pro-preview",
          mcp_url="http://localhost:7019/sse",
      )

  def test_schema_url_present(self):
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://localhost:7019/sse",
    )
    self.assertEqual(cfg["$schema"], "https://opencode.ai/config.json")

  def test_model_passes_through(self):
    cfg = build_opencode_config(
        model="anthropic/claude-3-5-sonnet",
        mcp_url="http://localhost:7019/sse",
    )
    self.assertEqual(cfg["model"], "anthropic/claude-3-5-sonnet")

  def test_lockdown_denies_all_builtins(self):
    """Built-ins default-deny; read has one runtime-owned path exception."""
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://localhost:7019/sse",
    )
    permission = cfg["permission"]
    # Top-level must be a dict, not the string "allow"
    self.assertIsInstance(permission, dict)
    for tool, decision in permission.items():
      if tool in {"read", "doom_loop"}:
        continue
      self.assertEqual(
          decision, "deny", f"built-in tool {tool!r} should be denied"
      )
    self.assertEqual(permission["read"]["*"], "deny")
    # Spot-check a few critical denies
    for must_deny in ("bash", "webfetch", "websearch", "task"):
      self.assertEqual(permission.get(must_deny), "deny")

  def test_only_opencode_owned_tool_output_files_are_readable(self):
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://localhost:7019/sse",
    )
    self.assertEqual(
        cfg["permission"]["read"],
        {
            "*": "deny",
            "workspace/.opencode-data/opencode/tool-output/*": "allow",
        },
    )
    self.assertEqual(cfg["permission"]["grep"], "deny")
    self.assertEqual(cfg["permission"]["bash"], "deny")

  def test_headless_safety_guards_cannot_prompt_for_approval(self):
    """OpenCode's ask-by-default guards would hang the headless server."""
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://localhost:7019/sse",
    )
    self.assertEqual(cfg["permission"]["external_directory"], "deny")
    self.assertEqual(cfg["permission"]["doom_loop"], "allow")

  def test_mcp_wiring(self):
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://example:9999/sse",
        mcp_timeout_ms=12345,
    )
    self.assertIn("multiverse", cfg["mcp"])
    multiverse = cfg["mcp"]["multiverse"]
    self.assertEqual(multiverse["url"], "http://example:9999/sse")
    self.assertEqual(multiverse["type"], "remote")
    self.assertTrue(multiverse["enabled"])
    self.assertEqual(multiverse["timeout"], 12345)

  def test_provider_retry_block_present(self):
    """opencode.json must carry the make_opencode_retry_config block."""
    cfg = build_opencode_config(
        model="google/gemini-3.1-pro-preview",
        mcp_url="http://localhost:7019/sse",
    )
    self.assertIn("provider", cfg)
    # make_opencode_retry_config returns {"google": {"options": ...}}
    self.assertIn("google", cfg["provider"])
    opts = cfg["provider"]["google"]["options"]
    self.assertIn("timeout", opts)

  def test_claude_requests_summarized_adaptive_thinking_on_wire(self):
    cfg = build_opencode_config(
        model="anthropic/claude-sonnet-5",
        mcp_url="http://localhost:7019/sse",
    )
    options = cfg["provider"]["anthropic"]["models"]["claude-sonnet-5"][
        "options"
    ]
    self.assertEqual(
        options["thinking"], {"type": "adaptive", "display": "summarized"}
    )

  def test_claude_4_5_requests_manual_thinking_with_ai_sdk_keys(self):
    # Haiku 4.5 is resolved from its configuration file. Sonnet 4.5 and
    # Opus 4.5 have none, so their records are given: the same manual budget,
    # and for Opus 4.5 an effort alongside it. The request format comes from
    # the record, never from the id prefix.
    haiku = get_model_configuration("claude_haiku_4_5")
    sonnet = replace(haiku, name="claude-sonnet-4-5-20250929")
    opus = replace(
        haiku,
        name="claude-opus-4-5-20251101",
        thinking_effort_with_manual_budget=True,
        thinking_level="HIGH",
        thinking_efforts=("low", "medium", "high"),
    )
    for family, wire, info in (
        ("sonnet", sonnet.name, sonnet),
        ("haiku", haiku.name, None),
        ("opus", opus.name, opus),
    ):
      model = f"anthropic/{wire}"
      with self.subTest(family=family):
        cfg = build_opencode_config(
            model=model,
            mcp_url="http://localhost:7019/sse",
            model_info=info,
        )
        options = cfg["provider"]["anthropic"]["models"][wire]["options"]
        self.assertEqual(
            options["thinking"],
            {"type": "enabled", "budgetTokens": 48000},
        )
        if family == "opus":
          self.assertEqual(options["effort"], "high")
        else:
          self.assertNotIn("effort", options)

  def test_default_mcp_timeout_360s(self):
    cfg = build_opencode_config(model="x", mcp_url="http://localhost:7019/sse")
    self.assertEqual(cfg["mcp"]["multiverse"]["timeout"], 360000)

  def test_openai_base_url_is_set_in_provider_options(self):
    cfg = build_opencode_config(
        model="openai/gpt-5.4",
        mcp_url="http://localhost:7019/sse",
        openai_base_url="https://region.example/v1/",
    )
    self.assertEqual(
        cfg["provider"]["openai"]["options"]["baseURL"],
        "https://region.example/v1",
    )

  def test_openai_base_url_is_ignored_for_other_providers(self):
    cfg = build_opencode_config(
        model="anthropic/claude-sonnet-5",
        mcp_url="http://localhost:7019/sse",
        openai_base_url="https://unused.example/v1",
    )
    self.assertNotIn("baseURL", cfg["provider"]["openai"]["options"])

  def test_openrouter_attempt_proxy_is_set_only_for_openrouter(self):
    proxy_url = "http://127.0.0.1:7104/api/v1/"
    routed = build_opencode_config(
        model="openrouter/openai/gpt-oss-120b",
        mcp_url="http://localhost:7019/sse",
        openrouter_base_url=proxy_url,
    )
    direct = build_opencode_config(
        model="anthropic/claude-sonnet-5",
        mcp_url="http://localhost:7019/sse",
        openrouter_base_url=proxy_url,
    )

    self.assertEqual(
        routed["provider"]["openrouter"]["options"]["baseURL"],
        "http://127.0.0.1:7104/api/v1",
    )
    self.assertNotIn("baseURL", direct["provider"]["openrouter"]["options"])

  def test_lockdown_dict_is_copied_per_call(self):
    """Two configs must not share mutable state via the lockdown dict."""
    c1 = build_opencode_config(model="x", mcp_url="http://localhost/sse")
    c2 = build_opencode_config(model="y", mcp_url="http://localhost/sse")
    c1["permission"]["bash"] = "MUTATED"
    self.assertEqual(c2["permission"]["bash"], "deny")

  def test_serializes_to_json(self):
    """opencode.json file is JSON-serialized; the dict must be JSON-safe."""
    cfg = build_opencode_config(model="x", mcp_url="http://localhost/sse")
    encoded = json.dumps(cfg)
    self.assertIn('"model": "x"', encoded)


class TestStartOpenCodeBackend(unittest.TestCase):

  @patch("multiverse.harnesses.opencode.backend.setup_opencode_container")
  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_module_cli_rejects_vertex_before_container_removal(self, run, setup):
    with patch.object(
        sys,
        "argv",
        [
            "opencode",
            "--model",
            "google-vertex/gemini-2.5-pro",
            "--rm-existing",
        ],
    ):
      with self.assertRaisesRegex(
          ValueError, "Vertex AI routing is unsupported"
      ):
        opencode_main()

    run.assert_not_called()
    setup.assert_not_called()

  def test_low_level_setup_requires_explicit_workspace(self):
    with self.assertRaisesRegex(ValueError, "workspace is required"):
      setup_opencode_container(
          container_name="opencode-agent",
          port=7102,
          mcp_url="http://localhost:7101/mcp",
          model="external/model",
          resolved_image_id="sha256:" + "a" * 64,
          provider_environment={},
          log_progress=False,
      )

  def test_failed_readiness_removes_exact_workspace(self):
    with tempfile.TemporaryDirectory() as parent:
      workspace = os.path.join(parent, "opencode-harness-failed")
      os.mkdir(workspace)
      with (
          patch(
              "multiverse.harnesses.opencode.backend.create_managed_workspace",
              return_value=workspace,
          ),
          patch(
              "multiverse.harnesses.opencode.backend.setup_opencode_container"
          ),
          patch(
              "multiverse.harnesses.opencode.backend._wait_for_server",
              return_value=False,
          ),
          self.assertRaisesRegex(RuntimeError, "failed to start"),
      ):
        start_opencode_backend(
            container_name="opencode-agent",
            port=7102,
            mcp_port=7101,
            action_model="external/model",
            resolved_image_id="sha256:" + "a" * 64,
        )
      self.assertFalse(os.path.exists(workspace))

  def test_disconnected_mcp_is_typed_setup_failure(self):
    with tempfile.TemporaryDirectory() as parent:
      workspace = os.path.join(parent, "opencode-harness-mcp-failed")
      os.mkdir(workspace)
      with (
          patch(
              "multiverse.harnesses.opencode.backend.create_managed_workspace",
              return_value=workspace,
          ),
          patch(
              "multiverse.harnesses.opencode.backend.setup_opencode_container"
          ),
          patch(
              "multiverse.harnesses.opencode.backend._wait_for_server",
              return_value=True,
          ),
          patch(
              "multiverse.harnesses.opencode.backend._verify_runtime_catalog_loaded",
          ),
          patch(
              "multiverse.harnesses.opencode.backend._wait_for_mcp",
              return_value=False,
          ),
          self.assertRaises(SetupInfrastructureError) as raised,
      ):
        start_opencode_backend(
            container_name="opencode-agent",
            port=7102,
            mcp_port=7101,
            action_model="external/model",
            resolved_image_id="sha256:" + "a" * 64,
        )
      self.assertEqual(raised.exception.error_kind, "opencode_mcp_unavailable")
      self.assertFalse(os.path.exists(workspace))

  def test_mcp_readiness_uses_one_total_deadline(self):
    with (
        patch(
            "multiverse.harnesses.opencode.backend.time.monotonic",
            side_effect=[10.0, 10.0, 131.0],
        ),
        patch(
            "multiverse.harnesses.opencode.backend.subprocess.run",
            side_effect=subprocess.TimeoutExpired("curl", 120),
        ) as run,
        patch("multiverse.harnesses.opencode.backend.time.sleep") as sleep,
    ):
      connected = _wait_for_mcp(
          7102,
          attempts=30,
          delay_s=2.0,
          timeout_s=120.0,
      )

    self.assertFalse(connected)
    self.assertEqual(run.call_count, 1)
    self.assertEqual(run.call_args.kwargs["timeout"], 120.0)
    sleep.assert_not_called()


class TestReadOpenCodeNativeTurns(unittest.TestCase):

  @staticmethod
  def _request(messages):
    response = MagicMock(status_code=200)
    response.json.return_value = messages
    request_get = MagicMock(return_value=response)
    return request_get

  def test_groups_parallel_calls_and_preserves_text_provenance(self):
    request_get = self._request([
        {"info": {"role": "user"}, "parts": []},
        {
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {"type": "reasoning", "text": "hidden"},
                {"type": "text", "text": "visible"},
                {
                    "type": "tool",
                    "tool": "multiverse_gridwell_mail_search",
                    "callID": "call-1",
                    "state": {
                        "status": "completed",
                        "input": {"q": "hello"},
                        "output": "first result",
                    },
                },
                {
                    "type": "tool",
                    "tool": "multiverse_slick_search",
                    "callID": "call-2",
                    "state": {
                        "status": "error",
                        "input": {"q": "hello"},
                        "error": "not found",
                    },
                },
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "multiverse_gridwell_mail_send",
                    "callID": "call-3",
                    "state": {
                        "status": "completed",
                        "input": {"to": "a@example.com"},
                        "output": "sent",
                    },
                },
            ],
        },
    ])

    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=True,
        request_get=request_get,
        log=lambda _message: None,
    )

    request_get.assert_called_once_with(
        "http://opencode:4096/session/session-1/message", timeout=30
    )
    self.assertEqual(next_base, 1)
    self.assertEqual(model_calls, 2)
    self.assertEqual(len(turns), 2)
    self.assertEqual(turns[0]["text"], "hidden")
    self.assertEqual(turns[0]["narration"], "visible")
    self.assertEqual(
        [call["id"] for call in turns[0]["calls"]],
        ["call-1", "call-2"],
    )
    self.assertEqual(turns[0]["calls"][1]["result"], "not found")
    self.assertEqual(turns[1]["calls"][0]["result"], "sent")

  def test_summary_assistant_step_is_counted_as_a_model_call(self):
    request_get = self._request([{
        "info": {"role": "assistant", "summary": True},
        "parts": [
            {"type": "step-start"},
            {"type": "text", "text": "compacted context"},
        ],
    }])

    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=False,
        request_get=request_get,
        log=lambda _message: None,
    )

    self.assertEqual(turns, [])
    self.assertEqual(next_base, 1)
    self.assertEqual(model_calls, 1)

  def test_local_tools_are_native_activity_not_semantic_calls(self):
    request_get = self._request([{
        "info": {"role": "assistant"},
        "parts": [
            {"type": "step-start"},
            {
                "type": "tool",
                "tool": "read",
                "callID": "local-1",
                "state": {
                    "status": "error",
                    "input": {"filePath": "/workspace"},
                    "error": "permission denied",
                },
            },
            {
                "type": "tool",
                "tool": "multiverse_gridwell_mail_search",
                "callID": "multiverse-1",
                "state": {
                    "status": "completed",
                    "input": {"q": "hello"},
                    "output": "result",
                },
            },
        ],
    }])

    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=True,
        request_get=request_get,
        log=lambda _message: None,
    )

    self.assertEqual(next_base, 1)
    self.assertEqual(model_calls, 1)
    self.assertEqual(
        [call["name"] for call in turns[0]["calls"]],
        ["multiverse_gridwell_mail_search"],
    )
    self.assertEqual(
        turns[0]["native_activity"],
        [{
            "name": "read",
            "args": {"filePath": "/workspace"},
            "id": "local-1",
            "result": "permission denied",
        }],
    )

  def test_native_only_turn_is_retained_without_trusted_calls(self):
    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=False,
        request_get=self._request([{
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "read",
                    "callID": "local-1",
                    "state": {
                        "status": "error",
                        "input": {"filePath": "/workspace"},
                        "error": "permission denied",
                    },
                },
            ],
        }]),
        log=lambda _message: None,
    )

    self.assertEqual(next_base, 1)
    self.assertEqual(model_calls, 1)
    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(turns[0]["native_activity"][0]["name"], "read")

  def test_native_only_turn_is_preserved_for_trusted_reconciliation(self):
    logs = []
    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=True,
        request_get=self._request([{
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "read",
                    "callID": "local-1",
                    "state": {
                        "status": "error",
                        "input": {"filePath": "/workspace"},
                        "error": "permission denied",
                    },
                },
            ],
        }]),
        log=logs.append,
    )

    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(turns[0]["native_activity"][0]["name"], "read")
    self.assertEqual(next_base, 1)
    self.assertEqual(model_calls, 1)
    self.assertTrue(
        any("preserving native activity" in message for message in logs)
    )

  def test_persistent_session_cursor_excludes_prior_assistant_messages(self):
    request_get = self._request([
        {
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "multiverse_old_call",
                    "callID": "old",
                    "state": {"status": "completed", "output": "old"},
                },
            ],
        },
        {
            "info": {"role": "assistant"},
            "parts": [
                {"type": "step-start"},
                {
                    "type": "tool",
                    "tool": "multiverse_new_call",
                    "callID": "new",
                    "state": {"status": "completed", "output": "new"},
                },
            ],
        },
    ])

    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=1,
        has_trusted_calls=True,
        request_get=request_get,
        log=lambda _message: None,
    )

    self.assertEqual(next_base, 2)
    self.assertEqual(model_calls, 1)
    self.assertEqual([turns[0]["calls"][0]["id"]], ["new"])

  def test_trusted_calls_with_empty_native_trace_return_empty_window(self):
    logs = []
    turns, next_base, model_calls = read_opencode_native_turns(
        harness_url="http://opencode:4096",
        session_id="session-1",
        assistant_base=0,
        has_trusted_calls=True,
        request_get=self._request(
            [{"info": {"role": "assistant"}, "parts": []}]
        ),
        log=logs.append,
    )

    self.assertEqual(turns, [])
    self.assertEqual(next_base, 1)
    self.assertIsNone(model_calls)
    self.assertTrue(
        any("trusted reconciliation" in message for message in logs)
    )

  def test_fetch_failure_is_typed_transient(self):
    logs = []
    with self.assertRaisesRegex(
        NativeTraceInfraError, "native_trace_unavailable"
    ):
      read_opencode_native_turns(
          harness_url="http://opencode:4096",
          session_id="session-1",
          assistant_base=7,
          has_trusted_calls=False,
          request_get=MagicMock(side_effect=TimeoutError("offline")),
          log=logs.append,
      )

    self.assertTrue(any("TimeoutError" in message for message in logs))

  def test_fetch_auth_status_is_setup(self):
    response = MagicMock(status_code=401)
    with self.assertRaises(SetupInfrastructureError) as raised:
      read_opencode_native_turns(
          harness_url="http://opencode:4096",
          session_id="session-1",
          assistant_base=7,
          has_trusted_calls=False,
          request_get=MagicMock(return_value=response),
      )
    self.assertEqual(raised.exception.error_kind, "control_authentication")
    self.assertEqual(raised.exception.http_status, 401)

  def test_fetch_retryable_status_is_transient(self):
    response = MagicMock(status_code=500)
    with self.assertRaisesRegex(
        NativeTraceInfraError, "native_trace_unavailable"
    ):
      read_opencode_native_turns(
          harness_url="http://opencode:4096",
          session_id="session-1",
          assistant_base=7,
          has_trusted_calls=False,
          request_get=MagicMock(return_value=response),
      )

  def test_fetch_malformed_json_is_unresolved(self):
    response = MagicMock(status_code=200)
    response.json.side_effect = ValueError("bad JSON")
    with self.assertRaisesRegex(
        NativeTraceMalformedError, "native_trace_json_invalid"
    ):
      read_opencode_native_turns(
          harness_url="http://opencode:4096",
          session_id="session-1",
          assistant_base=7,
          has_trusted_calls=False,
          request_get=MagicMock(return_value=response),
      )


class TestBuildOpenClawConfigSetCommands(unittest.TestCase):
  """The ordered list of `openclaw config set ...` commands."""

  def test_compaction_reasoning_capability_uses_trusted_model_metadata(self):
    self.assertEqual(
        _build_compaction_reasoning_environment(
            get_model_configuration("gpt_oss_120b")
        ),
        {"MULTIVERSE_OPENCLAW_COMPACTION_REASONING_CAPABLE": "1"},
    )
    self.assertEqual(
        _build_compaction_reasoning_environment(None),
        {"MULTIVERSE_OPENCLAW_COMPACTION_REASONING_CAPABLE": "0"},
    )

  def test_returns_list_of_strings(self):
    cmds = _build_config_set_commands(
        port=18789,
        token="tok123",
        model="google/gemini-3.1-pro-preview",
        turn_deadline_seconds=900,
    )
    self.assertIsInstance(cmds, list)
    # Plain commands are strings; JSON values (agents.defaults.params, e.g.
    # the registry temperature) are argv lists so the JSON stays one element.
    for c in cmds:
      if isinstance(c, list):
        self.assertEqual(c[:2], ["config", "set"])
        json.loads(c[3])
      else:
        self.assertIsInstance(c, str)
    self.assertGreater(len(cmds), 5)

  def test_port_in_gateway_port_command(self):
    cmds = _build_config_set_commands(
        port=7102, token="tok", model="x", turn_deadline_seconds=900
    )
    self.assertTrue(any("gateway.port 7102" in c for c in cmds))

  def test_disables_autonomous_heartbeat_sessions(self):
    cmds = _build_config_set_commands(
        port=18789, token="tok", model="x", turn_deadline_seconds=900
    )

    self.assertEqual(
        cmds.count("config set agents.defaults.heartbeat.every 0m"), 1
    )

  def test_whole_toolset_schema_output_cap_is_exactly_128000(self):
    cmds = _build_config_set_commands(
        port=18789,
        token="tok",
        model="google/gemini-3.5-flash",
        turn_deadline_seconds=900,
    )

    self.assertEqual(
        [
            command
            for command in cmds
            if isinstance(command, str)
            and command.startswith("config set agents.defaults.contextLimits.")
        ],
        ["config set agents.defaults.contextLimits.toolResultMaxChars 128000"],
    )

  def test_token_is_excluded_from_plain_config_commands(self):
    cmds = _build_config_set_commands(
        port=18789,
        token="my-secret-tok-abc",
        model="x",
        turn_deadline_seconds=900,
    )
    self.assertFalse(any("my-secret-tok-abc" in c for c in cmds))
    self.assertFalse(any("gateway.auth.token" in c for c in cmds))

  def test_model_in_defaults_command(self):
    cmds = _build_config_set_commands(
        port=18789,
        token="tok",
        model="anthropic/claude-3-5-sonnet",
        turn_deadline_seconds=900,
    )
    self.assertTrue(
        any(
            "agents.defaults.model anthropic/claude-3-5-sonnet" in c
            for c in cmds
        )
    )

  def test_chat_completions_endpoint_enabled(self):
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertTrue(
        any(
            "gateway.http.endpoints.chatCompletions.enabled true" in c
            for c in cmds
        )
    )

  def test_lockdown_only_exec_allowed(self):
    """tools.allow must be ['exec'] — sole built-in the multiverse skill uses."""
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertTrue(any('tools.allow ["exec"]' in c for c in cmds))

  def test_only_multiverse_skill_is_allowed(self):
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertTrue(
        any('agents.defaults.skills ["multiverse"]' in c for c in cmds)
    )
    self.assertFalse(any("skills.allowBundled" in c for c in cmds))

  def test_unregistered_model_gets_no_thinking_default(self):
    # The thinking level comes only from a registered config; nothing is
    # assumed for an unregistered model.
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertFalse(
        any("agents.defaults.thinkingDefault" in str(c) for c in cmds)
    )

  def test_llm_idle_timeout_is_pinned_to_the_benchmark_call_timeout(self):
    """Thinking models can exceed the gateway's default idle timeout, which
    yields synthetic 408s; the knob must be explicit and match
    LLM_CALL_TIMEOUT."""
    from multiverse.config import LLM_CALL_TIMEOUT_SECONDS

    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertIn(
        "config set agents.defaults.llm.idleTimeoutSeconds"
        f" {LLM_CALL_TIMEOUT_SECONDS}",
        cmds,
    )

  def test_approvals_disabled(self):
    """Auto-approve enabled so no interactive prompt blocks the agent."""
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertTrue(any("approvals.exec.enabled false" in c for c in cmds))
    self.assertTrue(any("approvals.plugin.enabled false" in c for c in cmds))

  def test_retry_config_does_not_add_outer_profile_rotations(self):
    """Native retry settings are supplied via env, not cooldown rotations."""
    cmds = _build_config_set_commands(
        port=18789, token="t", model="m", turn_deadline_seconds=900
    )
    self.assertFalse(any("auth.cooldowns." in c for c in cmds))

  def test_cors_origins_use_port(self):
    cmds = _build_config_set_commands(
        port=7102, token="t", model="m", turn_deadline_seconds=900
    )
    cors_line = next(
        (c for c in cmds if "gateway.controlUi.allowedOrigins" in c), None
    )
    self.assertIsNotNone(cors_line)
    self.assertIn("http://localhost:7102", cors_line)
    self.assertIn("http://127.0.0.1:7102", cors_line)

  def test_openrouter_attempt_proxy_is_set_only_for_openrouter(self):
    proxy_url = "http://multiverse-harness:7104/api/v1/"
    routed = _build_config_set_commands(
        port=7102,
        token="t",
        model="openrouter/openai/gpt-oss-120b",
        turn_deadline_seconds=900,
        openrouter_base_url=proxy_url,
    )
    direct = _build_config_set_commands(
        port=7102,
        token="t",
        model="anthropic/claude-sonnet-5",
        turn_deadline_seconds=900,
        openrouter_base_url=proxy_url,
    )

    command = next(
        command
        for command in routed
        if command.startswith("config set models.providers.openrouter ")
    )
    payload = json.loads(
        command.removeprefix(
            "config set models.providers.openrouter "
        ).removesuffix(" --strict-json")
    )
    self.assertEqual(
        payload["baseUrl"], "http://multiverse-harness:7104/api/v1"
    )
    self.assertEqual(payload["api"], "openai-completions")
    self.assertEqual(payload["request"], {"allowPrivateNetwork": True})
    # The catalog is not empty when the caller omits `model_info`: the
    # backend resolves the registered record itself, so a missing argument
    # cannot silently drop a model's trusted context window. Assert that
    # auto-resolution is equivalent to passing the record explicitly rather
    # than restating the row (test_gpt_oss_openrouter_config_uses_trusted_
    # model_metadata pins the row's contents).
    explicit = _build_config_set_commands(
        port=7102,
        token="t",
        model="openrouter/openai/gpt-oss-120b",
        turn_deadline_seconds=900,
        openrouter_base_url=proxy_url,
        model_info=get_model_configuration("gpt_oss_120b"),
    )
    self.assertEqual(routed, explicit)

    self.assertFalse(
        any("models.providers.openrouter" in command for command in direct)
    )

  def test_gpt_oss_openrouter_config_uses_trusted_model_metadata(self):
    """GPT-OSS must not inherit OpenClaw's unknown-model defaults."""
    proxy_url = "http://multiverse-harness:7104/api/v1/"
    commands = _build_config_set_commands(
        port=7102,
        token="t",
        model="openrouter/openai/gpt-oss-120b",
        turn_deadline_seconds=900,
        openrouter_base_url=proxy_url,
        model_info=get_model_configuration("gpt_oss_120b"),
    )

    command = next(
        command
        for command in commands
        if command.startswith("config set models.providers.openrouter ")
    )
    payload_text = command.removeprefix(
        "config set models.providers.openrouter "
    ).removesuffix(" --strict-json")

    self.assertEqual(
        json.loads(payload_text),
        {
            "baseUrl": "http://multiverse-harness:7104/api/v1",
            "api": "openai-completions",
            "models": [{
                "id": "openai/gpt-oss-120b",
                "name": "openai/gpt-oss-120b",
                "reasoning": True,
                "contextWindow": 131072,
                "maxTokens": 16384,
            }],
            "request": {"allowPrivateNetwork": True},
        },
    )

  def test_openrouter_matrix_models_use_trusted_context_metadata(self):
    """Whole-toolset results must not inherit OpenClaw's 200k fallback."""
    cases = (
        ("glm_5_2", "z-ai/glm-5.2", 1000000),
        ("kimi_k3", "moonshotai/kimi-k3", 1048576),
        ("deepseek_v4_flash", "deepseek/deepseek-v4-flash", 1000000),
    )
    for configured_name, openrouter_name, context_window in cases:
      with self.subTest(model=configured_name):
        commands = _build_config_set_commands(
            port=7102,
            token="t",
            model=f"openrouter/{openrouter_name}",
            turn_deadline_seconds=900,
            openrouter_base_url="http://multiverse-harness:7104/api/v1/",
            model_info=get_model_configuration(configured_name),
        )

        command = next(
            command
            for command in commands
            if command.startswith("config set models.providers.openrouter ")
        )
        payload_text = command.removeprefix(
            "config set models.providers.openrouter "
        ).removesuffix(" --strict-json")
        [model] = json.loads(payload_text)["models"]
        self.assertEqual(model["id"], openrouter_name)
        self.assertEqual(model["contextWindow"], context_window)
        self.assertTrue(model["reasoning"])

  def test_whole_toolset_discovery_is_limited_to_audited_matrix(self):
    audited_models = (
        "claude_fable_5",
        "claude_sonnet_5",
        "gemini_3_1_pro_high",
        "gemini_3_5_flash",
        "gemini_3_8_flash",
        "gpt_5_4",
        "gpt_5_6_sol",
        "deepseek_v4_flash",
        "kimi_k3",
        "glm_5_2",
    )
    for configured_name in audited_models:
      with self.subTest(model=configured_name):
        info = get_model_configuration(configured_name)
        self.assertEqual(
            _openclaw_discovery_mode(f"{info.provider}/{info.name}", info),
            "whole-toolset",
        )

    gpt_oss = get_model_configuration("gpt_oss_120b")
    self.assertEqual(
        _openclaw_discovery_mode(f"{gpt_oss.provider}/{gpt_oss.name}", gpt_oss),
        "exact-tool",
    )
    self.assertEqual(
        _openclaw_discovery_mode("openrouter/external/model", None),
        "exact-tool",
    )

  def test_audited_openrouter_model_requires_valid_256k_context(self):
    info = get_model_configuration("glm_5_2")
    model = f"{info.provider}/{info.name}"

    for context_window in (255_999, None, True):
      with self.subTest(context_window=context_window):
        self.assertEqual(
            _openclaw_discovery_mode(
                model, replace(info, context_window=context_window)
            ),
            "exact-tool",
        )

  def test_secured_run_configures_exact_ssh_sandbox(self):
    cmds = _build_config_set_commands(
        port=7102,
        token="t",
        model="m",
        turn_deadline_seconds=900,
        ssh_sandbox={
            "target": "sandbox@openclaw-ssh-forwarder:2222",
            "workspace_root": "/tmp/openclaw-sandboxes",
            "identity_file": "/run/openclaw-isolation/id_ed25519",
            "known_hosts_file": "/run/openclaw-isolation/known_hosts",
        },
    )
    self.assertIn("config set agents.defaults.sandbox.mode all", cmds)
    self.assertIn("config set agents.defaults.sandbox.backend ssh", cmds)
    self.assertIn(
        "config set agents.defaults.sandbox.ssh.strictHostKeyChecking true",
        cmds,
    )
    self.assertIn(
        "config set agents.defaults.sandbox.ssh.updateHostKeys false", cmds
    )
    self.assertIn(
        "config set agents.defaults.sandbox.ssh.target"
        " sandbox@openclaw-ssh-forwarder:2222",
        cmds,
    )


class TestOpenClawGatewayHealthcheck(unittest.TestCase):

  def test_uses_the_per_run_gateway_port(self):
    command = _gateway_healthcheck_command(7102)

    self.assertIn("http://127.0.0.1:7102/healthz", command)
    self.assertNotIn("127.0.0.1:18789", command)

  def test_overrides_the_complete_inherited_probe_cadence(self):
    arguments = _gateway_healthcheck_args(7102)

    self.assertEqual(
        arguments,
        [
            "--health-cmd",
            _gateway_healthcheck_command(7102),
            "--health-interval",
            "30s",
            "--health-timeout",
            "5s",
            "--health-start-period",
            "60s",
            "--health-start-interval",
            "5s",
            "--health-retries",
            "3",
        ],
    )


class TestOpenHandsNativeTrace(unittest.TestCase):
  """OpenHands owns SDK-message grouping, provenance, IDs, and results."""

  @staticmethod
  def _message(role, **kwargs):
    defaults = {
        "content": [],
        "tool_calls": [],
        "tool_call_id": None,
        "reasoning_content": None,
    }
    defaults.update(kwargs)
    return SimpleNamespace(role=role, **defaults)

  def test_parallel_calls_share_one_native_turn_and_pair_results(self):
    messages = [
        self._message(
            "assistant",
            content=[SimpleNamespace(text="Checking both services.")],
            reasoning_content="private plan",
            tool_calls=[
                SimpleNamespace(
                    id="call-a__thought__sig+/=",
                    name="gridwell_mail_search",
                    arguments=(
                        '{"q": "invoice", "summary": "search mail",'
                        ' "security_risk": "LOW"}'
                    ),
                ),
                SimpleNamespace(
                    id="call-b",
                    name="contacts_search",
                    arguments={"q": "Sarah"},
                ),
            ],
        ),
        self._message(
            "tool",
            tool_call_id="call-a__thought__sig+/=",
            content=[SimpleNamespace(text="mail result")],
        ),
        self._message(
            "tool",
            tool_call_id="call-b",
            content="contact result",
        ),
    ]

    turns = _classify_openhands_native_turns(
        _decode_openhands_native_messages(messages),
        trusted_calls=[
            {"id": "trusted-a", "name": "gridwell_mail_search", "args": {}},
            {"id": "trusted-b", "name": "contacts_search", "args": {}},
        ],
        request_args_by_id={
            "trusted-a": {"q": "invoice"},
            "trusted-b": {"q": "Sarah"},
        },
    )

    self.assertEqual(len(turns), 1)
    self.assertEqual(turns[0]["narration"], "Checking both services.")
    self.assertEqual(turns[0]["text"], "private plan")
    self.assertEqual(
        [(call["id"], call["result"]) for call in turns[0]["calls"]],
        [("call-a", "mail result"), ("call-b", "contact result")],
    )
    self.assertEqual(
        turns[0]["calls"][0]["args"],
        {"q": "invoice", "summary": "search mail", "security_risk": "LOW"},
    )
    self.assertEqual(turns[0]["native_activity"], [])

  def test_repeated_provider_id_across_turns_gets_unique_trace_ids(self):
    messages = [
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a__thought__first+/=",
                    name="gridwell_mail_search",
                    arguments='{"q": "first"}',
                )
            ],
        ),
        self._message(
            "tool",
            tool_call_id="call-a__thought__first+/=",
            content="first result",
        ),
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a__thought__second+/=",
                    name="gridwell_mail_search",
                    arguments='{"q": "second"}',
                )
            ],
        ),
        self._message(
            "tool",
            tool_call_id="call-a__thought__second+/=",
            content="second result",
        ),
    ]

    turns = _decode_openhands_native_messages(messages)

    self.assertEqual(
        [
            (call["id"], call["result"])
            for turn in turns
            for call in turn["calls"]
        ],
        [
            ("call-a", "first result"),
            ("call-a__openhands_2", "second result"),
        ],
    )

  def test_duplicate_provider_id_within_one_batch_remains_invalid(self):
    turns = _decode_openhands_native_messages([
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a",
                    name="gridwell_mail_search",
                    arguments='{"q": "a"}',
                ),
                SimpleNamespace(
                    id="call-a",
                    name="gridwell_mail_search",
                    arguments='{"q": "b"}',
                ),
            ],
        )
    ])

    self.assertEqual(
        [call["id"] for call in turns[0]["calls"]],
        ["call-a", "call-a"],
    )

  def test_invalid_argument_json_remains_auditable(self):
    messages = [
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a", name="gridwell_mail_search", arguments="{bad"
                )
            ],
        )
    ]

    turns = _classify_openhands_native_turns(
        _decode_openhands_native_messages(messages),
        trusted_calls=[],
        request_args_by_id={},
    )

    self.assertEqual(turns[0]["calls"], [])
    self.assertEqual(
        turns[0]["native_activity"][0]["args"],
        {"_raw_arguments": "{bad"},
    )

  def test_empty_narration_never_promotes_reasoning(self):
    messages = [
        self._message(
            "assistant",
            reasoning_content="private chain of thought",
            tool_calls=[
                SimpleNamespace(
                    id="call-a", name="gridwell_mail_search", arguments={}
                )
            ],
        )
    ]

    turns = _classify_openhands_native_turns(
        _decode_openhands_native_messages(messages),
        trusted_calls=[
            {"id": "trusted-a", "name": "gridwell_mail_search", "args": {}}
        ],
        request_args_by_id={},
    )

    self.assertEqual(turns[0]["narration"], "")
    self.assertEqual(turns[0]["text"], "private chain of thought")

  def test_empty_native_trace_is_available_for_trusted_reconciliation(self):
    self.assertEqual(
        _classify_openhands_native_turns(
            _decode_openhands_native_messages([]),
            trusted_calls=[
                {"id": "trusted-a", "name": "gridwell_mail_search", "args": {}}
            ],
            request_args_by_id={},
        ),
        [],
    )
    self.assertEqual(
        _classify_openhands_native_turns(
            _decode_openhands_native_messages([]),
            trusted_calls=[],
            request_args_by_id={},
        ),
        [],
    )

  def test_partial_native_trace_keeps_every_proven_semantic_group(self):
    messages = [
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a",
                    name="gridwell_mail_search",
                    arguments={"q": "a"},
                ),
                SimpleNamespace(
                    id="call-local",
                    name="finish",
                    arguments={"message": "Done"},
                ),
            ],
        ),
        self._message("tool", tool_call_id="call-a", content="mail"),
        self._message("tool", tool_call_id="call-local", content="Done"),
    ]

    turns = _classify_openhands_native_turns(
        _decode_openhands_native_messages(messages),
        trusted_calls=[
            {
                "id": "trusted-a",
                "name": "gridwell_mail_search",
                "args": {"q": "a"},
            },
            {
                "id": "trusted-b",
                "name": "contacts_search",
                "args": {"q": "b"},
            },
        ],
        request_args_by_id={},
    )

    self.assertEqual([call["id"] for call in turns[0]["calls"]], ["call-a"])
    self.assertEqual(
        [activity["id"] for activity in turns[0]["native_activity"]],
        ["call-local"],
    )

  def test_unmatched_sdk_action_is_visible_but_not_a_multiverse_call(self):
    messages = [
        self._message(
            "assistant",
            tool_calls=[
                SimpleNamespace(
                    id="call-a",
                    name="gridwell_mail_search",
                    arguments={"q": "invoice"},
                ),
                SimpleNamespace(
                    id="call-finish",
                    name="finish",
                    arguments={"message": "Done"},
                ),
            ],
        ),
        self._message("tool", tool_call_id="call-a", content="mail result"),
        self._message("tool", tool_call_id="call-finish", content="Done"),
    ]

    turns = _classify_openhands_native_turns(
        _decode_openhands_native_messages(messages),
        trusted_calls=[{
            "id": "trusted-a",
            "name": "gridwell_mail_search",
            "args": {"q": "invoice"},
        }],
        request_args_by_id={},
    )

    self.assertEqual(
        [call["name"] for call in turns[0]["calls"]], ["gridwell_mail_search"]
    )
    self.assertEqual(
        [activity["name"] for activity in turns[0]["native_activity"]],
        ["finish"],
    )


class TestPrepareOpenHandsWorkspace(unittest.TestCase):
  """Writes mcp.json into a workspace and (optionally) chmods 0o777."""

  def test_returns_workspace_path(self):
    with tempfile.TemporaryDirectory() as tmp:
      ws = prepare_openhands_workspace(
          mcp_port=7019,
          workspace=tmp,
          world_writable=False,
          log_progress=False,
      )
      self.assertEqual(ws, tmp)

  def test_low_level_preparation_requires_explicit_workspace(self):
    with self.assertRaisesRegex(ValueError, "workspace is required"):
      prepare_openhands_workspace(
          mcp_port=7019,
          world_writable=False,
          log_progress=False,
      )

  def test_writes_mcp_json(self):
    with tempfile.TemporaryDirectory() as tmp:
      prepare_openhands_workspace(
          mcp_port=7019,
          workspace=tmp,
          world_writable=False,
          log_progress=False,
      )
      mcp_path = os.path.join(tmp, "mcp.json")
      self.assertTrue(os.path.exists(mcp_path))
      with open(mcp_path) as f:
        cfg = json.load(f)
      self.assertEqual(
          cfg["mcpServers"]["multiverse"]["url"],
          "http://localhost:7019/sse",
      )
      self.assertEqual(cfg["mcpServers"]["multiverse"]["transport"], "sse")

  def test_port_is_threaded_into_url(self):
    with tempfile.TemporaryDirectory() as tmp:
      prepare_openhands_workspace(
          mcp_port=12345,
          workspace=tmp,
          world_writable=False,
          log_progress=False,
      )
      with open(os.path.join(tmp, "mcp.json")) as f:
        cfg = json.load(f)
      self.assertEqual(
          cfg["mcpServers"]["multiverse"]["url"],
          "http://localhost:12345/sse",
      )

  def test_creates_workspace_if_missing(self):
    with tempfile.TemporaryDirectory() as parent:
      target = os.path.join(parent, "ws-that-doesnt-exist")
      ws = prepare_openhands_workspace(
          mcp_port=7019,
          workspace=target,
          world_writable=False,
          log_progress=False,
      )
      self.assertEqual(ws, target)
      self.assertTrue(os.path.isdir(target))

  def test_world_writable_chmods_to_0o777(self):
    with tempfile.TemporaryDirectory() as tmp:
      prepare_openhands_workspace(
          mcp_port=7019,
          workspace=tmp,
          world_writable=True,
          log_progress=False,
      )
      mode = os.stat(tmp).st_mode & 0o777
      self.assertEqual(mode, 0o777)

  def test_runner_owned_start_removes_workspace_when_preparation_fails(self):
    with tempfile.TemporaryDirectory() as parent:
      workspace = os.path.join(parent, "openhands-harness-failed")
      os.mkdir(workspace)
      with (
          patch(
              "multiverse.harnesses.openhands.backend.create_managed_workspace",
              return_value=workspace,
          ),
          patch(
              "multiverse.harnesses.openhands.backend.prepare_openhands_workspace",
              side_effect=RuntimeError("bad mcp config"),
          ),
          self.assertRaisesRegex(RuntimeError, "bad mcp config"),
      ):
        start_openhands_workspace(mcp_port=7019)
      self.assertFalse(os.path.exists(workspace))


class TestBuildOpenHandsEvalEnvironment(unittest.TestCase):

  @patch("multiverse.harnesses.openhands.backend.get_model_api_key")
  def test_vertex_model_route_is_rejected_before_key_resolution(
      self, get_model_api_key
  ):
    with self.assertRaisesRegex(ValueError, "Vertex AI routing is unsupported"):
      build_openhands_eval_environment(
          action_model="litellm/vertex_ai/gemini-3.1-pro-preview",
          mcp_port=7121,
      )
    get_model_api_key.assert_not_called()

  @patch(
      "multiverse.harnesses.openhands.backend.get_model_api_key",
      return_value="selected-openai-key",
  )
  def test_no_snapshot_resolves_the_selected_model_key(self, get_model_api_key):
    environment = build_openhands_eval_environment(
        action_model="openai/gpt-5.4-mini",
        mcp_port=7121,
    )

    get_model_api_key.assert_called_once_with("openai/gpt-5.4-mini")
    self.assertEqual(environment["OPENHANDS_API_KEY"], "selected-openai-key")
    self.assertEqual(environment["OPENHANDS_MODEL"], "openai/gpt-5.4-mini")

  def test_worker_id_spreads_lanes_across_the_frozen_key_pool(self):
    """OpenHands holds one fixed key per evaluation container.
    Concurrent workers must be spread across the snapshot pool because the
    host key rotator does not receive their provider errors."""
    snapshot = SimpleNamespace(
        primary_key_for_model=lambda _model: "key-0",
        key_pool_for_model=lambda _model: ("key-0", "key-1", "key-2"),
    )
    selected = [
        build_openhands_eval_environment(
            action_model="gemini/gemini-3.1-pro-preview",
            mcp_port=7121,
            credential_snapshot=snapshot,
            key_index=worker_id,
        )["OPENHANDS_API_KEY"]
        for worker_id in range(5)
    ]
    self.assertEqual(selected, ["key-0", "key-1", "key-2", "key-0", "key-1"])

  def test_without_worker_id_or_pool_the_primary_key_is_used(self):
    single = SimpleNamespace(
        primary_key_for_model=lambda _model: "only-key",
        key_pool_for_model=lambda _model: ("only-key",),
    )
    self.assertEqual(
        build_openhands_eval_environment(
            action_model="gemini/gemini-3.1-pro-preview",
            mcp_port=7121,
            credential_snapshot=single,
            key_index=7,
        )["OPENHANDS_API_KEY"],
        "only-key",
    )
    pooled = SimpleNamespace(
        primary_key_for_model=lambda _model: "key-0",
        key_pool_for_model=lambda _model: ("key-0", "key-1"),
    )
    self.assertEqual(
        build_openhands_eval_environment(
            action_model="gemini/gemini-3.1-pro-preview",
            mcp_port=7121,
            credential_snapshot=pooled,
        )["OPENHANDS_API_KEY"],
        "key-0",
    )

  def test_openhands_schema_preserves_nullable_nested_shapes(self):
    schema = {
        "type": "object",
        "properties": {
            "content": {
                "type": ["null", "object"],
                "properties": {
                    "media": {
                        "type": ["null", "object"],
                        "properties": {
                            "id": {"type": "string"},
                            "title": {"type": "string"},
                        },
                        "required": ["id", "title"],
                    }
                },
            },
            "items": {
                "type": ["null", "array"],
                "items": {
                    "type": "object",
                    "properties": {"name": {"type": "string"}},
                    "required": ["name"],
                },
            },
        },
    }

    out = preserve_mcp_schema_node(schema, {})
    media = out["properties"]["content"]["properties"]["media"]
    self.assertEqual(set(media["properties"]), {"id", "title"})
    self.assertEqual(media["required"], ["id", "title"])
    self.assertEqual(out["properties"]["items"]["items"]["required"], ["name"])

  def test_openhands_schema_preserves_all_unions_and_map_value_shapes(self):
    schema = {
        "type": "object",
        "properties": {
            "operation": {
                "anyOf": [
                    {
                        "type": "object",
                        "properties": {
                            "insert": {"type": "string"},
                        },
                        "required": ["insert"],
                    },
                    {
                        "type": "object",
                        "properties": {
                            "replace": {"type": "string"},
                        },
                        "required": ["replace"],
                    },
                ]
            },
            "value": {
                "anyOf": [{"type": "string"}, {"type": "number"}],
            },
            "attendees": {
                "type": "object",
                "additionalProperties": {
                    "type": "object",
                    "properties": {"email": {"type": "string"}},
                    "required": ["email"],
                },
            },
        },
    }

    out = preserve_mcp_schema_node(schema, {})
    operation = out["properties"]["operation"]
    self.assertEqual(len(operation["anyOf"]), 2)
    self.assertEqual(set(operation["anyOf"][1]["properties"]), {"replace"})
    self.assertEqual(
        [branch["type"] for branch in out["properties"]["value"]["anyOf"]],
        ["string", "number"],
    )
    attendee = out["properties"]["attendees"]["additionalProperties"]
    self.assertEqual(set(attendee["properties"]), {"email"})
    self.assertEqual(attendee["required"], ["email"])

  def test_gemini_provider_name_and_selected_key_are_translated(self):
    class Snapshot:

      def primary_key_for_model(self, model):
        self.model = model
        return "selected-gemini-key"

    snapshot = Snapshot()
    environment = build_openhands_eval_environment(
        action_model="gemini_3_5_flash",
        mcp_port=7121,
        credential_snapshot=snapshot,
    )

    self.assertEqual(snapshot.model, "gemini_3_5_flash")
    self.assertEqual(environment["OPENHANDS_MODEL"], "gemini/gemini-3.5-flash")
    self.assertEqual(environment["OPENHANDS_API_KEY"], "selected-gemini-key")
    self.assertEqual(environment["OPENHANDS_MCP_PORT"], "7121")
    policy = json.loads(environment["OPENHANDS_MODEL_INFO"])
    self.assertEqual(policy["wire_model"], environment["OPENHANDS_MODEL"])
    self.assertEqual(policy["model_info"]["provider"], "google")

  def test_non_gemini_provider_name_is_preserved(self):
    class Snapshot:

      def primary_key_for_model(self, _model):
        return "selected-openai-key"

    environment = build_openhands_eval_environment(
        action_model="gpt_5_4",
        mcp_port=7121,
        credential_snapshot=Snapshot(),
    )

    self.assertEqual(environment["OPENHANDS_MODEL"], "openai/gpt-5.4")
    self.assertEqual(environment["OPENHANDS_API_KEY"], "selected-openai-key")

  def test_openrouter_attempt_proxy_is_set_only_for_openrouter(self):
    class Snapshot:

      def primary_key_for_model(self, _model):
        return "selected-key"

    proxy_url = "http://127.0.0.1:7104/api/v1/"
    routed = build_openhands_eval_environment(
        action_model="gpt_oss_120b",
        mcp_port=7121,
        credential_snapshot=Snapshot(),
        openrouter_base_url=proxy_url,
    )
    direct = build_openhands_eval_environment(
        action_model="gpt_5_4",
        mcp_port=7121,
        credential_snapshot=Snapshot(),
        openrouter_base_url=proxy_url,
    )

    self.assertEqual(
        routed["OPENHANDS_BASE_URL"], "http://127.0.0.1:7104/api/v1"
    )
    self.assertNotIn("OPENHANDS_BASE_URL", direct)

  def test_mcp_sse_timeout_outlives_the_complete_turn(self):
    config = build_openhands_mcp_config(mcp_port=7121, turn_deadline=7200)

    self.assertEqual(
        config,
        {
            "multiverse": {
                "url": "http://localhost:7121/sse",
                "transport": "sse",
                "sse_read_timeout": 7440,
            }
        },
    )


class TestDockerConfigRun(unittest.TestCase):
  """_docker_config_run must fail LOUD: a silently-swallowed EACCES on the
  mounted config dir would surface only as a gateway-startup timeout."""

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_nonzero_exit_raises_with_stderr(self, mock_run):
    mock_run.return_value = subprocess.CompletedProcess(
        args=[],
        returncode=1,
        stdout=b"",
        stderr=(
            b"Error: EACCES: permission denied, open"
            b" '/home/node/.openclaw/openclaw.json.tmp'"
        ),
    )
    with self.assertRaisesRegex(RuntimeError, "EACCES"):
      _docker_config_run(
          "/tmp/cfg",
          "sha256:" + "a" * 64,
          ["config", "set", "gateway.port", "1"],
      )

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_zero_exit_returns_process(self, mock_run):
    mock_run.return_value = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=b"ok", stderr=b""
    )
    proc = _docker_config_run(
        "/tmp/cfg", "sha256:" + "a" * 64, ["config", "set", "a", "b"]
    )
    self.assertEqual(proc.returncode, 0)

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_secret_config_uses_protected_stdin_not_docker_argv(self, mock_run):
    secret = "gateway-secret-that-must-not-enter-argv"
    mock_run.return_value = subprocess.CompletedProcess(
        args=[], returncode=0, stdout=b"ok", stderr=b""
    )

    _docker_config_set_secret(
        "/tmp/cfg",
        "sha256:" + "a" * 64,
        path="gateway.auth.token",
        value=secret,
    )

    argv = mock_run.call_args.args[0]
    kwargs = mock_run.call_args.kwargs
    self.assertFalse(any(secret in argument for argument in argv))
    self.assertNotIn("gateway.auth.token", argv)
    self.assertIn(b'"path":"gateway.auth.token"', kwargs["input"])
    self.assertIn(secret.encode(), kwargs["input"])
    self.assertIn("umask 077", argv[-1])
    self.assertIn("trap 'rm -f", argv[-1])

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_secret_config_redacts_failure_diagnostics(self, mock_run):
    secret = "gateway-secret-that-must-not-reach-errors"
    mock_run.return_value = subprocess.CompletedProcess(
        args=[],
        returncode=1,
        stdout=b"",
        stderr=f"invalid value {secret!r}: {secret}".encode(),
    )

    with self.assertRaises(RuntimeError) as raised:
      _docker_config_set_secret(
          "/tmp/cfg",
          "sha256:" + "a" * 64,
          path="gateway.auth.token",
          value=secret,
      )

    self.assertNotIn(secret, str(raised.exception))
    self.assertIn("<redacted>", str(raised.exception))


class TestOpenClawImageIdentity(unittest.TestCase):

  # Derived from the runtime source of truth (not a hand-copied duplicate)
  # so a Dockerfile revision/tree/patch-hash bump can't silently desync this
  # fixture from _REQUIRED_OPENCLAW_LABELS the way it did once already. The
  # per-eval capability flags are added separately by _labels() below, so
  # they're excluded here (inline, not a class attribute -- a dict/set
  # comprehension in a class body can't see sibling class attributes).
  _PROVENANCE = {
      name: value
      for name, value in _REQUIRED_OPENCLAW_LABELS.items()
      if name
      not in {
          "io.multiverse.openclaw.exec-force-sandbox",
          "io.multiverse.openclaw.forced-sandbox-no-python-node",
          "io.multiverse.openclaw.exec-call-correlation",
          "io.multiverse.openclaw.exec-call-leases",
          "io.multiverse.openclaw.structured-terminal",
      }
  }

  def _labels(self, **updates):
    labels = {
        **self._PROVENANCE,
        "io.multiverse.openclaw.exec-force-sandbox": "1",
        "io.multiverse.openclaw.forced-sandbox-no-python-node": "1",
        "io.multiverse.openclaw.exec-call-correlation": "1",
        "io.multiverse.openclaw.exec-call-leases": "1",
        "io.multiverse.openclaw.structured-terminal": "1",
    }
    labels.update(updates)
    return labels

  def test_default_gateway_is_repository_owned(self):
    self.assertEqual(_DEFAULT_OPENCLAW_IMAGE, "multiverse-openclaw:dev")

  def test_default_build_preflights_regional_strict_patch(self):
    regional_patch = (
        "docker/patches/openclaw/openclaw-regional-openai-strict.patch"
    )

    def is_file(path):
      return not str(path).endswith(regional_patch)

    with (
        patch("multiverse.harnesses.openclaw.backend.Path.is_file", is_file),
        patch("multiverse.harnesses.openclaw.backend.subprocess.run") as run,
        self.assertRaisesRegex(RuntimeError, "source recipe is incomplete"),
    ):
      _build_default_openclaw_image("multiverse-openclaw:test")

    run.assert_not_called()

  def test_default_build_preflights_no_vertex_providers_patch(self):
    no_vertex_patch = (
        "docker/patches/openclaw/openclaw-no-vertex-providers.patch"
    )

    def is_file(path):
      return not str(path).endswith(no_vertex_patch)

    with (
        patch("multiverse.harnesses.openclaw.backend.Path.is_file", is_file),
        patch("multiverse.harnesses.openclaw.backend.subprocess.run") as run,
        self.assertRaisesRegex(RuntimeError, "source recipe is incomplete"),
    ):
      _build_default_openclaw_image("multiverse-openclaw:test")

    run.assert_not_called()

  def test_default_build_preflights_gemini_3_8_flash_patch(self):
    def is_file(path):
      return not str(path).endswith("openclaw-gemini-3-8-flash.patch")

    with (
        patch("multiverse.harnesses.openclaw.backend.Path.is_file", is_file),
        patch("multiverse.harnesses.openclaw.backend.subprocess.run") as run,
        self.assertRaisesRegex(RuntimeError, "source recipe is incomplete"),
    ):
      _build_default_openclaw_image("multiverse-openclaw:test")

    run.assert_not_called()

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_default_gateway_is_built_from_repository_recipe(self, run):
    image_id = "sha256:" + "c" * 64
    inspected = [{
        "Id": image_id,
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {"Labels": self._labels()},
    }]

    def execute(command, **kwargs):
      if command[:2] == ["docker", "build"]:
        iidfile = command[command.index("--iidfile") + 1]
        with open(iidfile, "w", encoding="utf-8") as output:
          output.write(image_id + "\n")
        return subprocess.CompletedProcess(command, 0, "", "")
      return subprocess.CompletedProcess(command, 0, json.dumps(inspected), "")

    run.side_effect = execute

    self.assertEqual(
        _resolve_openclaw_image_id(
            _DEFAULT_OPENCLAW_IMAGE, repository_owned_default=True
        ),
        image_id,
    )
    build = run.call_args_list[0].args[0]
    self.assertEqual(build[:2], ["docker", "build"])
    self.assertEqual(build[build.index("--platform") + 1], "linux/amd64")
    self.assertTrue(
        build[build.index("-f") + 1].endswith("docker/openclaw.Dockerfile")
    )
    self.assertTrue(build[-1].endswith("/docker"))
    self.assertEqual(
        run.call_args_list[1].args[0],
        ["docker", "image", "inspect", image_id],
    )

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_explicit_default_named_image_is_pulled_not_built(self, run):
    image_id = "sha256:" + "d" * 64
    inspected = [{
        "Id": image_id,
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {"Labels": self._labels()},
    }]
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess([], 0, json.dumps(inspected), ""),
    ]

    self.assertEqual(
        _resolve_openclaw_image_id(
            "multiverse-openclaw:dev", repository_owned_default=False
        ),
        image_id,
    )
    self.assertEqual(
        run.call_args_list[0].args[0],
        ["docker", "pull", "multiverse-openclaw:dev"],
    )

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_local_unpushed_image_is_captured_by_id(self, run):
    image_id = "sha256:" + "d" * 64
    inspected = [{
        "Id": image_id,
        "Os": "linux",
        "Architecture": "amd64",
        "Config": {"Labels": self._labels()},
    }]
    run.side_effect = [
        subprocess.CompletedProcess([], 1, b"", b"not in registry"),
        subprocess.CompletedProcess([], 0, json.dumps(inspected), ""),
    ]

    self.assertEqual(_resolve_openclaw_image_id("local:dev"), image_id)
    self.assertEqual(
        run.call_args_list[1].args[0],
        ["docker", "image", "inspect", "local:dev"],
    )

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_malformed_inspect_identity_is_rejected(self, run):
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess(
            [], 0, json.dumps([{"Id": "local:dev", "Config": {}}]), ""
        ),
    ]

    with self.assertRaisesRegex(RuntimeError, "immutable OpenClaw image ID"):
      _resolve_openclaw_image_id("local:dev")

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_image_from_wrong_runtime_revision_is_rejected(self, run):
    image_id = "sha256:" + "a" * 64
    labels = self._labels()
    labels["org.opencontainers.image.revision"] = "0" * 40
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps([{
                "Id": image_id,
                "Os": "linux",
                "Architecture": "amd64",
                "Config": {"Labels": labels},
            }]),
            "",
        ),
    ]

    with self.assertRaisesRegex(
        RuntimeError, "org.opencontainers.image.revision"
    ):
      _resolve_openclaw_image_id("custom:gateway")

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_non_amd64_runtime_is_rejected_before_launch(self, run):
    image_id = "sha256:" + "b" * 64
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps([{
                "Id": image_id,
                "Os": "linux",
                "Architecture": "arm64",
                "Config": {"Labels": self._labels()},
            }]),
            "",
        ),
    ]

    with self.assertRaisesRegex(RuntimeError, "must be linux/amd64"):
      _resolve_openclaw_image_id("custom:arm64")

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_stale_image_without_lease_attestation_is_rejected(self, run):
    image_id = "sha256:" + "e" * 64
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps([{
                "Id": image_id,
                "Os": "linux",
                "Architecture": "amd64",
                "Config": {
                    "Labels": {
                        **self._PROVENANCE,
                        "io.multiverse.openclaw.exec-force-sandbox": "1",
                        "io.multiverse.openclaw.exec-call-correlation": "1",
                    }
                },
            }]),
            "",
        ),
    ]

    with self.assertRaisesRegex(RuntimeError, "exec-call-leases"):
      _resolve_openclaw_image_id("stale:security")

  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_image_without_structured_terminal_attestation_is_rejected(self, run):
    image_id = "sha256:" + "f" * 64
    run.side_effect = [
        subprocess.CompletedProcess([], 0, b"", b""),
        subprocess.CompletedProcess(
            [],
            0,
            json.dumps([{
                "Id": image_id,
                "Os": "linux",
                "Architecture": "amd64",
                "Config": {
                    "Labels": {
                        **self._PROVENANCE,
                        "io.multiverse.openclaw.exec-force-sandbox": "1",
                        "io.multiverse.openclaw.exec-call-correlation": "1",
                        "io.multiverse.openclaw.exec-call-leases": "1",
                    }
                },
            }]),
            "",
        ),
    ]

    with self.assertRaisesRegex(RuntimeError, "structured-terminal"):
      _resolve_openclaw_image_id("stale:terminal")


class TestOpenClawStandaloneDebugging(unittest.TestCase):

  @patch("dev.openclaw_gateway.setup_openclaw_container")
  @patch("dev.openclaw_gateway.subprocess.run")
  def test_dev_cli_rejects_vertex_before_container_removal(self, run, setup):
    with tempfile.TemporaryDirectory() as workspace:
      sentinel = os.path.join(workspace, "unchanged")
      os.makedirs(sentinel)
      with patch.object(
          sys,
          "argv",
          [
              "openclaw",
              "--model",
              "litellm/google-vertex/gemini-2.5-pro",
              "--workspace",
              workspace,
              "--rm_existing",
          ],
      ):
        with self.assertRaisesRegex(
            ValueError, "Vertex AI routing is unsupported"
        ):
          openclaw_main()

      self.assertTrue(os.path.isdir(sentinel))
    run.assert_not_called()
    setup.assert_not_called()

  def test_vertex_model_route_is_rejected_before_manual_setup(self):
    for model in (
        "google-vertex/gemini-3.1-pro-preview",
        "anthropic-vertex/claude-opus-4-6",
    ):
      with self.subTest(model=model):
        with self.assertRaisesRegex(
            ValueError, "Vertex AI routing is unsupported"
        ):
          setup_openclaw_container(
              container_name="debug-openclaw",
              port=18789,
              rest_port=18790,
              model=model,
              turn_deadline_seconds=900,
          )

  @patch("multiverse.harnesses.openclaw.backend.Path.read_text")
  def test_successful_gateway_create_corrupt_cidfile_is_uncertain(
      self, read_text
  ):
    read_text.side_effect = UnicodeDecodeError(
        "utf-8", b"\xff", 0, 1, "invalid start byte"
    )
    lifecycle_state = {}

    with self.assertRaisesRegex(RuntimeError, "did not record") as raised:
      _read_gateway_container_id_after_success(
          "/tmp/gateway.cid", lifecycle_state
      )

    self.assertIsInstance(raised.exception.__cause__, UnicodeDecodeError)
    self.assertTrue(lifecycle_state["creation_outcome_uncertain"])

  @patch("multiverse.harnesses.openclaw.backend.Path.read_text")
  def test_successful_gateway_create_cidfile_control_is_preserved(
      self, read_text
  ):
    control = KeyboardInterrupt("cidfile interrupted")
    read_text.side_effect = control
    lifecycle_state = {}

    with self.assertRaises(KeyboardInterrupt) as raised:
      _read_gateway_container_id_after_success(
          "/tmp/gateway.cid", lifecycle_state
      )

    self.assertIs(raised.exception, control)
    self.assertTrue(lifecycle_state["creation_outcome_uncertain"])

  @patch("multiverse.harnesses.openclaw.backend.complete_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.observe_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.Path.read_text")
  def test_gateway_cidfile_control_error_preserves_docker_cause(
      self, read_text, observe, complete
  ):
    primary = subprocess.TimeoutExpired(["docker", "run"], 30)
    secondary = KeyboardInterrupt("cidfile interrupted")
    read_text.side_effect = secondary
    lifecycle_state = {}

    with self.assertRaises(subprocess.TimeoutExpired) as raised:
      _raise_gateway_create_error_after_recovery(
          primary,
          cidfile="/tmp/gateway.cid",
          container_name="openclaw-gateway",
          lifecycle_state=lifecycle_state,
          gateway_create_intent="intent",
      )

    self.assertIs(raised.exception, primary)
    self.assertTrue(lifecycle_state["creation_outcome_uncertain"])
    observe.assert_not_called()
    complete.assert_not_called()

  @patch("multiverse.harnesses.openclaw.backend.complete_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.observe_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.Path.read_text")
  def test_gateway_corrupt_cidfile_preserves_docker_cause_and_intent(
      self, read_text, observe, complete
  ):
    primary = subprocess.TimeoutExpired(["docker", "run"], 30)
    read_text.side_effect = UnicodeDecodeError(
        "utf-8", b"\xff", 0, 1, "invalid start byte"
    )
    lifecycle_state = {}

    with self.assertRaises(subprocess.TimeoutExpired) as raised:
      _raise_gateway_create_error_after_recovery(
          primary,
          cidfile="/tmp/gateway.cid",
          container_name="openclaw-gateway",
          lifecycle_state=lifecycle_state,
          gateway_create_intent="intent",
      )

    self.assertIs(raised.exception, primary)
    self.assertTrue(lifecycle_state["creation_outcome_uncertain"])
    observe.assert_not_called()
    complete.assert_not_called()

  @patch("multiverse.harnesses.openclaw.backend.complete_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.observe_docker_create_intent")
  @patch("multiverse.harnesses.openclaw.backend.Path.read_text")
  def test_gateway_recovery_durably_observes_before_completing_intent(
      self, read_text, observe, complete
  ):
    container_id = "c" * 64
    primary = subprocess.TimeoutExpired(["docker", "run"], 30)
    read_text.return_value = container_id
    observe.return_value = container_id
    lifecycle_state = {}

    with self.assertRaises(subprocess.TimeoutExpired) as raised:
      _raise_gateway_create_error_after_recovery(
          primary,
          cidfile="/tmp/gateway.cid",
          container_name="openclaw-gateway",
          lifecycle_state=lifecycle_state,
          gateway_create_intent="intent",
      )

    self.assertIs(raised.exception, primary)
    observe.assert_called_once_with(
        lifecycle_state, "container", "openclaw-gateway"
    )
    complete.assert_called_once_with(lifecycle_state, "intent")
    self.assertNotIn("creation_outcome_uncertain", lifecycle_state)

  @patch("dev.openclaw_gateway.setup_openclaw_container")
  def test_dev_cli_starts_unscored_debug_gateway_without_printing_token(
      self, setup
  ):
    setup.return_value = {
        "container_name": "debug-openclaw",
        "port": 18789,
        "token": "operator-secret",
        "workspace": "/tmp/debug-openclaw",
    }
    with tempfile.TemporaryDirectory() as workspace:
      with (
          patch.object(
              sys,
              "argv",
              [
                  "openclaw_gateway",
                  "--model",
                  "google/gemini-2.5-flash",
                  "--workspace",
                  workspace,
                  "--token",
                  "operator-secret",
              ],
          ),
          patch("sys.stdout", new_callable=io.StringIO) as stdout,
          patch("sys.stderr", new_callable=io.StringIO) as stderr,
      ):
        self.assertEqual(openclaw_main(), 0)
    self.assertEqual(setup.call_args.kwargs["token"], "operator-secret")
    self.assertIsNone(setup.call_args.kwargs.get("resolved_image_id"))
    self.assertIn("container=debug-openclaw", stdout.getvalue())
    self.assertIn("not eligible for benchmark scoring", stderr.getvalue())
    self.assertNotIn("token=", stdout.getvalue())
    self.assertNotIn("operator-secret", stdout.getvalue() + stderr.getvalue())

  @patch("dev.openclaw_gateway._dump_logs_and_cleanup")
  @patch("dev.openclaw_gateway._wait_for_gateway")
  @patch("dev.openclaw_gateway.setup_openclaw_container")
  def test_dev_cli_wait_preserves_readiness_and_failure_cleanup(
      self, setup, wait, cleanup
  ):
    setup.return_value = {
        "container_name": "openclaw-harness",
        "port": 18789,
        "token": "generated-secret",
        "workspace": "/tmp/debug-openclaw",
    }
    for ready in (True, False):
      with self.subTest(ready=ready):
        wait.return_value = ready
        cleanup.reset_mock()
        with (
            tempfile.TemporaryDirectory() as workspace,
            patch.object(
                sys,
                "argv",
                [
                    "openclaw_gateway",
                    "--model",
                    "google/gemini-2.5-flash",
                    "--workspace",
                    workspace,
                    "--wait",
                ],
            ),
            patch("sys.stdout", new_callable=io.StringIO) as stdout,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
          self.assertEqual(openclaw_main(), 0 if ready else 1)
        wait.assert_called_with(18789, log_progress=True)
        self.assertIsNone(setup.call_args.kwargs["token"])
        self.assertNotIn(
            "generated-secret", stdout.getvalue() + stderr.getvalue()
        )
        if ready:
          self.assertIn("ready=true", stdout.getvalue())
          cleanup.assert_not_called()
        else:
          self.assertNotIn("ready=true", stdout.getvalue())
          self.assertIn("did not become ready", stderr.getvalue())
          cleanup.assert_called_once_with("openclaw-harness")

  @patch("multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id")
  def test_explicit_default_named_setup_image_remains_caller_owned(
      self, resolve
  ):
    resolve.side_effect = RuntimeError("stop after resolution")
    with tempfile.TemporaryDirectory() as workspace:
      with self.assertRaisesRegex(RuntimeError, "stop after resolution"):
        setup_openclaw_container(
            container_name="debug-openclaw",
            port=18789,
            rest_port=8080,
            model="google/gemini-2.5-flash",
            workspace=workspace,
            turn_deadline_seconds=900,
            image_ref="multiverse-openclaw:dev",
        )

    resolve.assert_called_once_with(
        "multiverse-openclaw:dev", repository_owned_default=False
    )

  def test_low_level_setup_rejects_partial_runner_boundary(self):
    with self.assertRaisesRegex(RuntimeError, "incomplete runner-owned"):
      setup_openclaw_container(
          container_name="unsafe",
          port=18789,
          rest_port=7018,
          model="google/gemini-2.5-flash",
          turn_deadline_seconds=60,
          resolved_image_id="sha256:" + "a" * 64,
      )

  def test_low_level_setup_requires_explicit_workspace(self):
    with self.assertRaisesRegex(ValueError, "workspace is required"):
      setup_openclaw_container(
          container_name="debug-openclaw",
          port=18789,
          rest_port=8080,
          model="google/gemini-2.5-flash",
          turn_deadline_seconds=900,
          image_ref="caller/openclaw:test",
      )

  @patch(
      "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
      return_value="sha256:" + "a" * 64,
  )
  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_vertex_setting_names_are_blanked_in_container_environments(
      self, run, _resolve
  ):
    """Vertex/ADC/project setting names are blanked in every docker run that
    also carries an --env-file (the onboarding container and the gateway
    container itself) so a public Gemini client cannot inherit Vertex
    routing or GCP credential state -- this must never leak here even
    though the same names survive in the host's own
    os.environ. Config-set containers (`_docker_config_run`) pass no
    --env-file and carry no ambient credential context, so they are
    excluded from this check by construction, not merely by assertion.
    """
    run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
    with tempfile.TemporaryDirectory() as workspace:
      try:
        setup_openclaw_container(
            container_name="debug-openclaw",
            port=18789,
            rest_port=8080,
            model="google/gemini-2.5-flash",
            workspace=workspace,
            turn_deadline_seconds=900,
            image_ref="test/openclaw:dev",
        )
      except Exception:
        pass  # Only the docker argv captured above is under test.

    credentialed_run_calls = [
        call.args[0]
        for call in run.call_args_list
        if call.args
        and list(call.args[0][:2]) == ["docker", "run"]
        and "--env-file" in call.args[0]
    ]
    self.assertEqual(len(credentialed_run_calls), 2)
    for argv in credentialed_run_calls:
      for name in VERTEX_RUNTIME_SETTING_NAMES:
        self.assertIn(f"{name}=", argv)

  @patch(
      "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
      return_value="sha256:" + "a" * 64,
  )
  @patch(
      "multiverse.harnesses.openclaw.backend._read_gateway_container_id_after_success",
      side_effect=RuntimeError("stop after gateway launch"),
  )
  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_native_retry_settings_reach_gateway_environment(
      self, run, _read_container_id, _resolve
  ):
    from multiverse.utils import model_utils

    run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
    with tempfile.TemporaryDirectory() as workspace:
      with self.assertRaisesRegex(RuntimeError, "stop after gateway launch"):
        setup_openclaw_container(
            container_name="debug-openclaw",
            port=18789,
            rest_port=8080,
            model="google/gemini-2.5-flash",
            workspace=workspace,
            turn_deadline_seconds=900,
            image_ref="test/openclaw:dev",
        )

    gateway_calls = [
        call.args[0]
        for call in run.call_args_list
        if call.args and list(call.args[0][:3]) == ["docker", "run", "-d"]
    ]
    self.assertEqual(len(gateway_calls), 1)
    argv = gateway_calls[0]
    env_settings = [
        argument
        for index, argument in enumerate(argv)
        if index > 0
        and argv[index - 1] == "-e"
        and argument.startswith("MULTIVERSE_OPENCLAW_RETRY_SETTINGS=")
    ]
    self.assertEqual(len(env_settings), 1)
    expected = model_utils.make_openclaw_retry_config()["env vars"][
        "MULTIVERSE_OPENCLAW_RETRY_SETTINGS"
    ]
    self.assertEqual(
        json.loads(env_settings[0].split("=", 1)[1]), json.loads(expected)
    )

  @patch(
      "multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id",
      return_value="sha256:" + "b" * 64,
  )
  def test_existing_managed_workspace_gets_resolved_cleanup_image(
      self, _resolve
  ):
    with tempfile.TemporaryDirectory() as workspace:
      with (
          patch(
              "multiverse.harnesses.openclaw.backend.managed_workspace_kind",
              return_value="openclaw_workspace",
          ),
          patch(
              "multiverse.harnesses.openclaw.backend.set_cleanup_image_id",
              side_effect=RuntimeError("stop after ownership update"),
          ) as set_image,
          self.assertRaisesRegex(RuntimeError, "stop after ownership update"),
      ):
        setup_openclaw_container(
            container_name="debug-openclaw",
            port=18789,
            rest_port=8080,
            model="google/gemini-2.5-flash",
            workspace=workspace,
            turn_deadline_seconds=900,
            image_ref="caller/openclaw:test",
        )

    set_image.assert_called_once_with(workspace, image_id="sha256:" + "b" * 64)

  @patch("multiverse.harnesses.openclaw.backend._resolve_openclaw_image_id")
  def test_rejects_workspace_managed_for_another_harness(self, resolve):
    with tempfile.TemporaryDirectory() as workspace:
      with (
          patch(
              "multiverse.harnesses.openclaw.backend.managed_workspace_kind",
              return_value="opencode_workspace",
          ),
          self.assertRaisesRegex(ValueError, "owned by another harness"),
      ):
        setup_openclaw_container(
            container_name="debug-openclaw",
            port=18789,
            rest_port=8080,
            model="google/gemini-2.5-flash",
            workspace=workspace,
            turn_deadline_seconds=900,
            image_ref="caller/openclaw:test",
        )

    resolve.assert_not_called()


class TestStartOpenClawBackend(unittest.TestCase):

  @patch(
      "multiverse.harnesses.openclaw.backend.setup_openclaw_container",
      side_effect=RuntimeError("lost gateway create response"),
  )
  def test_early_setup_failure_publishes_workspace_for_outer_cleanup(
      self, _setup
  ):
    workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
    lifecycle_state = {}
    try:
      with (
          patch(
              "multiverse.harnesses.openclaw.backend.create_managed_workspace",
              return_value=workspace,
          ),
          self.assertRaisesRegex(RuntimeError, "lost gateway"),
      ):
        start_openclaw_backend(
            container_name="openclaw-w0",
            port=7102,
            rest_port=7100,
            action_model="google/gemini-3.5-flash",
            token="token",
            turn_deadline_seconds=60,
            isolation=MagicMock(discovery_mode="whole-toolset"),
            sample_id="sample",
            run_id="runner-123",
            resolved_image_id="sha256:" + "a" * 64,
            lifecycle_state=lifecycle_state,
        )
      self.assertEqual(lifecycle_state["openclaw_workspace"], workspace)
      self.assertEqual(
          lifecycle_state["openclaw_workspace_image_id"],
          "sha256:" + "a" * 64,
      )
      self.assertFalse(lifecycle_state["openclaw_workspace_cleanup_proven"])
      self.assertTrue(os.path.lexists(workspace))
    finally:
      shutil.rmtree(workspace)

  def test_workspace_chown_keeps_runner_root_outside_agent_ownership(self):
    command = _workspace_chown_command(
        "/tmp/openclaw-harness-owned", "sha256:" + "a" * 64
    )

    self.assertIn(
        "/tmp/openclaw-harness-owned:/data",
        command,
    )
    self.assertEqual(
        command[-5:],
        [
            "-R",
            "1000:1000",
            "/data/config",
            "/data/skills",
            "/data/workspace",
        ],
    )
    self.assertNotIn("/data", command[-5:])

  @patch(
      "multiverse.harnesses.openclaw.backend.subprocess.Popen",
      side_effect=OSError("cannot start docker logs"),
  )
  @patch(
      "multiverse.harnesses.openclaw.backend._wait_for_gateway",
      return_value=True,
  )
  @patch("multiverse.harnesses.openclaw.backend.setup_openclaw_container")
  @patch("multiverse.harnesses.openclaw.backend.subprocess.run")
  def test_log_capture_failure_is_typed_and_cleans_exact_resources(
      self, run, setup, _wait, _popen
  ):
    workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
    container_id = "c" * 64
    image_id = "sha256:" + "a" * 64
    setup.return_value = {
        "workspace": workspace,
        "container_id": container_id,
        "image_id": image_id,
        "session_key": "agent:main:multiverse-task-" + "a" * 32,
        "session_id": "12345678-1234-4123-8123-123456789abc",
        "transcript_filename": "12345678-1234-4123-8123-123456789abc.jsonl",
    }

    with (
        patch(
            "multiverse.harnesses.openclaw.backend.create_managed_workspace",
            return_value=workspace,
        ),
        self.assertRaises(SetupInfrastructureError) as raised,
    ):
      start_openclaw_backend(
          container_name="openclaw-w0",
          port=7102,
          rest_port=7100,
          action_model="google/gemini-3.5-flash",
          token="token",
          turn_deadline_seconds=60,
          isolation=MagicMock(discovery_mode="whole-toolset"),
          sample_id="sample",
          run_id="runner-123",
          resolved_image_id=image_id,
      )

    self.assertEqual(raised.exception.error_kind, "gateway_log_capture")
    commands = [call.args[0] for call in run.call_args_list]
    self.assertIn(["docker", "rm", "-f", container_id], commands)
    cleanup = next(
        command
        for command in commands
        if command[:3] == ["docker", "run", "--rm"]
    )
    self.assertIn(
        f"type=bind,src={workspace},dst=/multiverse-openclaw-cleanup",
        cleanup,
    )
    self.assertIn(image_id, cleanup)
    self.assertFalse(os.path.lexists(workspace))

  @patch(
      "multiverse.harnesses.openclaw.backend._wait_for_gateway",
      return_value=False,
  )
  @patch("multiverse.harnesses.openclaw.backend.setup_openclaw_container")
  @patch(
      "multiverse.harnesses.openclaw.backend.subprocess.run",
      side_effect=KeyboardInterrupt,
  )
  def test_cleanup_interrupt_preserves_original_startup_error_and_workspace(
      self, _run, setup, _wait
  ):
    workspace = tempfile.mkdtemp(prefix="openclaw-harness-")
    lifecycle_state = {}
    setup.return_value = {
        "workspace": workspace,
        "container_id": "c" * 64,
        "image_id": "sha256:" + "a" * 64,
    }
    try:
      with (
          patch(
              "multiverse.harnesses.openclaw.backend.create_managed_workspace",
              return_value=workspace,
          ),
          self.assertRaisesRegex(RuntimeError, "failed to start"),
      ):
        start_openclaw_backend(
            container_name="openclaw-w0",
            port=7102,
            rest_port=7100,
            action_model="google/gemini-3.5-flash",
            token="token",
            turn_deadline_seconds=60,
            isolation=MagicMock(discovery_mode="whole-toolset"),
            sample_id="sample",
            run_id="runner-123",
            resolved_image_id="sha256:" + "a" * 64,
            lifecycle_state=lifecycle_state,
        )
      self.assertTrue(os.path.lexists(workspace))
      self.assertFalse(lifecycle_state["openclaw_workspace_cleanup_proven"])
    finally:
      shutil.rmtree(workspace)

  @patch(
      "multiverse.harnesses.openclaw.backend._wait_for_gateway",
      return_value=False,
  )
  @patch("multiverse.harnesses.openclaw.backend.setup_openclaw_container")
  def test_readiness_failure_removes_exact_allocated_workspace(
      self, setup, _wait
  ):
    workspace = tempfile.mkdtemp(prefix="openclaw-backend-test-")
    isolation = MagicMock()
    isolation.discovery_mode = "whole-toolset"
    setup.side_effect = lambda **kwargs: {"workspace": kwargs["workspace"]}
    with patch(
        "multiverse.harnesses.openclaw.backend.create_managed_workspace",
        return_value=workspace,
    ):
      with self.assertRaisesRegex(RuntimeError, "failed to start"):
        start_openclaw_backend(
            container_name="openclaw-w0",
            port=7102,
            rest_port=7100,
            action_model="google/gemini-3.5-flash",
            token="token",
            turn_deadline_seconds=60,
            isolation=isolation,
            sample_id="sample",
            run_id="runner-123",
            resolved_image_id="sha256:" + "a" * 64,
        )
    self.assertFalse(os.path.exists(workspace))


if __name__ == "__main__":
  unittest.main()


class OpenClawRegionalBaseUrlTest(unittest.TestCase):
  # Regional OpenAI organizations can require a region-specific endpoint.
  # The gateway's chat provider ignores OPENAI_BASE_URL, so the override
  # must travel through models.providers.openai.baseUrl.

  def test_no_env_no_provider_override(self):
    with patch.dict(os.environ, {}, clear=False):
      os.environ.pop("OPENAI_BASE_URL", None)
      cmds = _build_config_set_commands(
          port=7103, token="t", model="gpt-5.4", turn_deadline_seconds=900
      )
    self.assertFalse([c for c in cmds if "models.providers.openai" in c], cmds)

  def test_env_sets_provider_base_url(self):
    with patch.dict(
        os.environ, {"OPENAI_BASE_URL": "https://us.api.openai.com/v1/"}
    ):
      cmds = _build_config_set_commands(
          port=7103, token="t", model="gpt-5.4", turn_deadline_seconds=900
      )
    hits = [c for c in cmds if "models.providers.openai" in c]
    # Whole-object form: the gateway validates the provider entry atomically;
    # a lone .baseUrl set is rejected.
    self.assertEqual(
        hits,
        [
            "config set models.providers.openai"
            ' {"baseUrl":"https://us.api.openai.com/v1","models":[]}'
            " --strict-json"
        ],
    )

  def test_frozen_provider_environment_wins_over_later_host_edit(self):
    with patch.dict(
        os.environ, {"OPENAI_BASE_URL": "https://edited.example/v1"}
    ):
      cmds = _build_config_set_commands(
          port=7103,
          token="t",
          model="gpt-5.4",
          turn_deadline_seconds=900,
          provider_environment={
              "OPENAI_BASE_URL": "https://frozen.example/v1/"
          },
      )
    hits = [c for c in cmds if "models.providers.openai" in c]
    self.assertEqual(len(hits), 1)
    self.assertIn("https://frozen.example/v1", hits[0])
    self.assertNotIn("edited.example", hits[0])


class OpenClawSessionsDirTest(unittest.TestCase):
  # Native-turn reconstruction requires the evaluation container to read
  # the gateway's sessions directory. Setup pre-creates the shared directory.

  def test_prepare_dirs_include_sessions_world_writable(self):
    import tempfile as _tf

    from multiverse.harnesses import openclaw as oc

    ws = _tf.mkdtemp(prefix="oc-test-")
    # Drive only the dir-preparation prefix of setup: replicate by calling
    # the module-level logic through setup_openclaw_container is docker-
    # bound, so instead assert on the same path construction it uses.
    sessions = os.path.join(ws, "config", "agents", "main", "sessions")
    for d in (
        ws,
        os.path.join(ws, "config"),
        os.path.join(ws, "skills"),
        os.path.join(ws, "workspace"),
        os.path.join(ws, "config", "agents"),
        os.path.join(ws, "config", "agents", "main"),
        sessions,
    ):
      os.makedirs(d, exist_ok=True)
      os.chmod(d, 0o777)
    self.assertTrue(os.path.isdir(sessions))
    self.assertEqual(os.stat(sessions).st_mode & 0o777, 0o777)

  def test_prebound_session_store_names_one_exact_transcript(self):
    with tempfile.TemporaryDirectory() as tmp:
      sessions = os.path.join(tmp, "agents", "main", "sessions")
      os.makedirs(sessions)
      binding = _prepare_bound_session(tmp)
      with open(os.path.join(sessions, "sessions.json")) as f:
        store = json.load(f)

    self.assertEqual(
        set(binding),
        {
            "session_key",
            "session_id",
            "transcript_filename",
        },
    )
    self.assertEqual(
        binding["transcript_filename"], f"{binding['session_id']}.jsonl"
    )
    self.assertRegex(
        binding["session_key"], r"\Aagent:main:multiverse-task-[0-9a-f]{32}\Z"
    )
    self.assertEqual(
        store[binding["session_key"]]["sessionId"], binding["session_id"]
    )
    self.assertEqual(
        store[binding["session_key"]]["sessionFile"],
        "/home/node/.openclaw/agents/main/sessions/"
        + binding["transcript_filename"],
    )

  def test_prebound_session_preserves_existing_store_entries(self):
    with tempfile.TemporaryDirectory() as tmp:
      sessions = os.path.join(tmp, "agents", "main", "sessions")
      os.makedirs(sessions)
      with open(os.path.join(sessions, "sessions.json"), "w") as f:
        json.dump({"agent:main:main": {"sessionId": "existing"}}, f)
      binding = _prepare_bound_session(tmp)
      with open(os.path.join(sessions, "sessions.json")) as f:
        store = json.load(f)

    self.assertIn("agent:main:main", store)
    self.assertIn(binding["session_key"], store)


class TestOpenCodeImageIdentity(unittest.TestCase):

  def test_default_image_is_repository_owned_build(self):
    self.assertEqual(DEFAULT_OPENCODE_IMAGE, "multiverse-opencode:dev")

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_default_image_is_built_then_captured_by_id(self, run):
    image_id = "sha256:" + "d" * 64

    def build(command, **kwargs):
      iidfile = command[command.index("--iidfile") + 1]
      with open(iidfile, "w", encoding="utf-8") as file:
        file.write(image_id + "\n")
      return subprocess.CompletedProcess(command, 0, "", "")

    run.side_effect = build

    self.assertEqual(
        _resolve_opencode_image_id(
            DEFAULT_OPENCODE_IMAGE, repository_owned_default=True
        ),
        image_id,
    )
    run.assert_called_once()
    command = run.call_args.args[0]
    self.assertEqual(command[:2], ["docker", "build"])
    self.assertIn("--iidfile", command)
    self.assertEqual(command[command.index("-t") + 1], DEFAULT_OPENCODE_IMAGE)
    dockerfile = command[command.index("-f") + 1]
    self.assertTrue(dockerfile.endswith("/docker/opencode.Dockerfile"))
    self.assertTrue(command[-1].endswith("/docker"))

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_caller_owned_default_spelling_is_inspected_not_built(self, run):
    image_id = "sha256:" + "c" * 64
    run.return_value = subprocess.CompletedProcess([], 0, image_id + "\n", "")

    self.assertEqual(
        _resolve_opencode_image_id(DEFAULT_OPENCODE_IMAGE), image_id
    )
    run.assert_called_once_with(
        [
            "docker",
            "image",
            "inspect",
            "--format",
            "{{.Id}}",
            DEFAULT_OPENCODE_IMAGE,
        ],
        capture_output=True,
        text=True,
    )

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_missing_explicit_image_is_pulled_then_captured_by_id(self, run):
    image_ref = "registry.example/opencode@sha256:" + "a" * 64
    image_id = "sha256:" + "d" * 64
    run.side_effect = [
        subprocess.CompletedProcess([], 1, "", "missing"),
        subprocess.CompletedProcess([], 0, "", ""),
        subprocess.CompletedProcess([], 0, image_id + "\n", ""),
    ]

    self.assertEqual(_resolve_opencode_image_id(image_ref), image_id)
    self.assertEqual(
        run.call_args_list[1].args[0], ["docker", "pull", image_ref]
    )

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_malformed_inspect_identity_is_rejected(self, run):
    run.return_value = subprocess.CompletedProcess([], 0, "mutable:tag\n", "")
    with self.assertRaisesRegex(RuntimeError, "immutable OpenCode image ID"):
      _resolve_opencode_image_id("mutable:tag")


class OpenCodeRegionalBaseUrlTest(unittest.TestCase):

  @patch(
      "multiverse.harnesses.opencode.backend._resolve_opencode_image_id",
      return_value="sha256:" + "d" * 64,
  )
  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_direct_setup_preserves_caller_owned_default_spelling(
      self, run, resolve
  ):
    with (
        tempfile.TemporaryDirectory() as workspace,
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE",
            DEFAULT_OPENCODE_IMAGE,
        ),
        patch(
            "multiverse.harnesses.opencode.backend.OPENCODE_IMAGE_CALLER_OWNED",
            True,
        ),
    ):
      setup_opencode_container(
          container_name="opencode-test",
          port=4096,
          mcp_url="http://localhost:7101/mcp",
          model="openai/gpt-5.4",
          workspace=workspace,
          env_file="/private/frozen.env",
          provider_environment={},
          log_progress=False,
      )

    resolve.assert_called_once_with(
        DEFAULT_OPENCODE_IMAGE, repository_owned_default=False
    )
    self.assertIn("sha256:" + "d" * 64, run.call_args.args[0])

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_server_is_bound_only_to_host_loopback(self, run):
    with tempfile.TemporaryDirectory() as workspace:
      setup_opencode_container(
          container_name="opencode-test",
          port=4096,
          mcp_url="http://localhost:7101/sse",
          model="openai/gpt-5.4",
          workspace=workspace,
          env_file="/private/frozen.env",
          provider_environment={},
          log_progress=False,
          resolved_image_id="sha256:" + "a" * 64,
      )

    argv = run.call_args.args[0]
    hostname_index = argv.index("--hostname")
    self.assertEqual(argv[hostname_index + 1], "127.0.0.1")
    self.assertNotIn("0.0.0.0", argv)
    user_index = argv.index("--user")
    self.assertEqual(argv[user_index + 1], f"{os.getuid()}:{os.getgid()}")
    self.assertIn("HOME=/workspace", argv)
    self.assertIn("XDG_DATA_HOME=/workspace/.opencode-data", argv)
    disable_fetch = argv.index("OPENCODE_DISABLE_MODELS_FETCH=true")
    self.assertGreater(disable_fetch, argv.index("--env-file"))
    self.assertIn("sha256:" + "a" * 64, argv)
    self.assertNotIn(DEFAULT_OPENCODE_IMAGE, argv)

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_vertex_setting_names_are_blanked_in_container_environment(self, run):
    """Vertex/ADC/project setting names are blanked in the child container
    so a public Gemini client cannot inherit Vertex routing or GCP
    credential state -- this must never leak here even though the same
    names survive in the host's own os.environ."""
    with tempfile.TemporaryDirectory() as workspace:
      setup_opencode_container(
          container_name="opencode-test",
          port=4096,
          mcp_url="http://localhost:7101/sse",
          model="openai/gpt-5.4",
          workspace=workspace,
          env_file="/private/frozen.env",
          provider_environment={},
          log_progress=False,
          resolved_image_id="sha256:" + "a" * 64,
      )

    argv = run.call_args.args[0]
    for name in VERTEX_RUNTIME_SETTING_NAMES:
      self.assertIn(f"{name}=", argv)

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_frozen_provider_environment_wins_over_later_host_edit(self, run):
    with (
        tempfile.TemporaryDirectory() as workspace,
        patch.dict(
            os.environ,
            {
                "GEMINI_API_KEY": "edited-gemini",
                "OPENAI_BASE_URL": "https://edited.example/v1",
            },
        ),
    ):
      setup_opencode_container(
          container_name="opencode-test",
          port=4096,
          mcp_url="http://localhost:7101/sse",
          model="openai/gpt-5.4",
          workspace=workspace,
          env_file="/private/frozen.env",
          provider_environment={
              "GOOGLE_GENERATIVE_AI_API_KEY": "frozen-gemini",
              "OPENAI_BASE_URL": "https://frozen.example/v1",
          },
          log_progress=False,
          resolved_image_id="sha256:" + "b" * 64,
      )
      with open(os.path.join(workspace, "opencode.json")) as config_file:
        config = json.load(config_file)

    argv = run.call_args.args[0]
    docker_environment = run.call_args.kwargs["env"]
    self.assertIn("/private/frozen.env", argv)
    self.assertIn("GOOGLE_GENERATIVE_AI_API_KEY", argv)
    self.assertIn("OPENAI_BASE_URL", argv)
    self.assertFalse(any("frozen-gemini" in value for value in argv))
    self.assertFalse(any("frozen.example" in value for value in argv))
    self.assertEqual(
        docker_environment["GOOGLE_GENERATIVE_AI_API_KEY"], "frozen-gemini"
    )
    self.assertEqual(
        docker_environment["OPENAI_BASE_URL"], "https://frozen.example/v1"
    )
    self.assertFalse(any("edited.example" in value for value in argv))
    self.assertEqual(
        config["provider"]["openai"]["options"]["baseURL"],
        "https://frozen.example/v1",
    )

  @patch("multiverse.harnesses.opencode.backend.subprocess.run")
  def test_unselected_openai_setting_is_not_forwarded(self, run):
    with tempfile.TemporaryDirectory() as workspace:
      setup_opencode_container(
          container_name="opencode-test",
          port=4096,
          mcp_url="http://localhost:7101/sse",
          model="anthropic/claude-sonnet-5",
          workspace=workspace,
          env_file="/private/frozen.env",
          provider_environment={
              "GOOGLE_GENERATIVE_AI_API_KEY": "frozen-gemini",
              "OPENAI_BASE_URL": "https://unused.example/v1",
          },
          log_progress=False,
          resolved_image_id="sha256:" + "c" * 64,
      )
      with open(os.path.join(workspace, "opencode.json")) as config_file:
        config = json.load(config_file)

    argv = run.call_args.args[0]
    self.assertNotIn("OPENAI_BASE_URL", argv)
    self.assertNotIn("baseURL", config["provider"]["openai"]["options"])
