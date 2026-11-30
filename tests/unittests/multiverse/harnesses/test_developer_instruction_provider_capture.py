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

"""Provider-capture proof of where the developer instructions actually land.

Every other check in this repo is one step short of the real thing: unit tests
see the payload we build, and the needle test (does the model obey the
instruction?) passes just as well when the instruction rides a user message.
Only the request that actually leaves the harness for the provider can show
*where* the instruction ended up, and whether the harness's own prompt survived
next to it.

So each test here boots the pinned harness image against a local fake
OpenAI-compatible upstream, drives one turn, and asserts on the captured
request body:

* the developer instruction appears exactly once in the whole request;
* it is in the role the configured placement calls for, and in no other;
* the vendor's own default prompt is still there (anchored on a string from
  that vendor's prompt, not ours).

Both placements are covered: `system` per harness, and `user` selected in
`.env.eval` on OpenCode. The shared harness first-turn ordering is
also covered by the engine and EndUserHarnessAgent unit tests.

Docker-gated, like `test_discovery_parity.py`: skipped when the images are not
present, and a hard error when `MULTIVERSE_REQUIRE_DI_CAPTURE=1` demands them:

    MULTIVERSE_REQUIRE_DI_CAPTURE=1 uv run --no_sync pytest \
      tests/unittests/multiverse/harnesses/test_developer_instruction_provider_capture.py -q
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import time

import pytest

from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_HEADER

NEEDLE_TEXT = "Always output [NEEDLE TEST] at the end of your response."
GLOBAL_CONTEXT = "CURRENT DATETIME: 2026-01-01 12:00:00"


def _system_suffix(*, include_di=True):
  return build_action_system_prompt(
      is_multiturn=False,
      is_cursor=False,
      model_name="gpt-4o",
      developer_instruction_text=NEEDLE_TEXT,
      global_context_variables=GLOBAL_CONTEXT,
      include_developer_instruction=include_di,
  )


OPENCODE_IMAGE = "multiverse-opencode:dev"
HERMES_IMAGE = "multiverse-hermes:latest"
OPENCLAW_IMAGE = "multiverse-openclaw:dev"

# An OpenRouter-routed open-weight model: its base URL is overridable on every
# harness, which is what lets the capture run without touching a real provider.
OPENROUTER_MODEL_REF = "openrouter/openai/gpt-oss-120b"
OPENROUTER_CATALOG_REF = "gpt_oss_120b"

# OpenCode sends the system prompt of an OpenAI model in the system role only
# when the model takes no reasoning setting, and the assertions below read
# that role. No built-in configuration describes such a model, so the two
# OpenCode tests select this one.
_NON_REASONING_OPENAI_MODEL = {
    "alias": "di_capture_gpt_4o",
    "name": "gpt-4o",
    "provider": "openai",
    "capabilities": {
        "context_window": 128000,
        "max_output_tokens": 16384,
        "supports_thinking": False,
        "input_modalities": ["text", "image", "pdf"],
        "attachment": True,
    },
    "generation": {"default_temperature": 0.5},
    "pricing": {
        "input": 2.5,
        "output": 10,
        "cache_read": 1.25,
        "cache_write": 0,
    },
    "metadata": {
        "display_name": "GPT-4o",
        "family": "gpt",
        "release_date": "2024-05-13",
    },
}


def _non_reasoning_openai_info():
  """The record of `_NON_REASONING_OPENAI_MODEL`, loaded as a file is."""
  from pathlib import Path

  from multiverse.model_registry.model_config import _load_model_registrations

  with tempfile.TemporaryDirectory() as directory:
    path = Path(directory) / "gpt-4o.json"
    path.write_text(json.dumps(_NON_REASONING_OPENAI_MODEL), encoding="utf-8")
    ((_, registration),) = _load_model_registrations(Path(directory))
  return registration.to_model_info()


def _required() -> bool:
  raw = os.environ.get("MULTIVERSE_REQUIRE_DI_CAPTURE")
  if raw in (None, "", "0"):
    return False
  if raw == "1":
    return True
  raise RuntimeError("MULTIVERSE_REQUIRE_DI_CAPTURE must be exactly '0' or '1'")


def _docker_images() -> set:
  try:
    listed = subprocess.run(
        ["docker", "images", "--format", "{{.Repository}}:{{.Tag}}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
  except (OSError, subprocess.SubprocessError):
    return set()
  if listed.returncode != 0:
    return set()
  return set(listed.stdout.split())


_AVAILABLE_IMAGES = _docker_images()


def _require_image(image: str) -> None:
  if image in _AVAILABLE_IMAGES:
    return
  message = f"pinned harness image is not built locally: {image}"
  if _required():
    raise RuntimeError(message)
  pytest.skip(message)


def _free_port() -> int:
  with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    return probe.getsockname()[1]


class _CapturingUpstream:
  """Fake OpenAI-compatible provider that records every request body."""

  def __init__(self):
    self.requests = []
    self.port = _free_port()
    captured = self.requests

    class Handler(BaseHTTPRequestHandler):

      def log_message(self, *_args):
        pass

      def do_GET(self):
        self._json(
            200,
            {"object": "list", "data": [{"id": "openai/gpt-oss-120b"}]},
        )

      def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length).decode("utf-8", "replace")
        try:
          body = json.loads(raw)
        except ValueError:
          body = {"_raw": raw}
        captured.append({"path": self.path, "body": body})
        if self.path.rstrip("/").endswith("responses"):
          return self._json(200, _RESPONSES_REPLY)
        if body.get("stream"):
          self.send_response(200)
          self.send_header("Content-Type", "text/event-stream")
          self.end_headers()
          for chunk in _STREAM_CHUNKS:
            self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
          self.wfile.write(b"data: [DONE]\n\n")
          self.wfile.flush()
          return
        return self._json(200, _CHAT_REPLY)

      def _json(self, code, payload):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    self._server = ThreadingHTTPServer(("0.0.0.0", self.port), Handler)
    self._thread = threading.Thread(target=self._server.serve_forever)
    self._thread.daemon = True

  def __enter__(self):
    self._thread.start()
    return self

  def __exit__(self, *_exc_info):
    self._server.shutdown()
    self._server.server_close()

  @property
  def base_url(self) -> str:
    return f"http://127.0.0.1:{self.port}"

  def model_requests(self) -> list:
    """Only the completion calls -- catalog/metadata GETs are not prompts."""
    return [
        record
        for record in self.requests
        if "chat/completions" in record["path"]
        or record["path"].rstrip("/").endswith("responses")
    ]


_CHAT_REPLY = {
    "id": "c1",
    "object": "chat.completion",
    "created": 1,
    "model": "openai/gpt-oss-120b",
    "choices": [{
        "index": 0,
        "message": {"role": "assistant", "content": "[NEEDLE TEST]"},
        "finish_reason": "stop",
    }],
    "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
}
_STREAM_CHUNKS = [
    {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "openai/gpt-oss-120b",
        "choices": [{
            "index": 0,
            "delta": {"role": "assistant", "content": "[NEEDLE TEST]"},
            "finish_reason": None,
        }],
    },
    {
        "id": "c1",
        "object": "chat.completion.chunk",
        "created": 1,
        "model": "openai/gpt-oss-120b",
        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        "usage": {
            "prompt_tokens": 5,
            "completion_tokens": 3,
            "total_tokens": 8,
        },
    },
]
_RESPONSES_REPLY = {
    "id": "resp_1",
    "object": "response",
    "status": "completed",
    "model": "openai/gpt-oss-120b",
    "output": [{
        "type": "message",
        "id": "msg_1",
        "role": "assistant",
        "status": "completed",
        "content": [
            {"type": "output_text", "text": "[NEEDLE TEST]", "annotations": []}
        ],
    }],
    "usage": {"input_tokens": 5, "output_tokens": 3, "total_tokens": 8},
}


def _message_text(message) -> str:
  content = message.get("content")
  return content if isinstance(content, str) else json.dumps(content)


def _system_text(body) -> str:
  messages = body.get("messages") or body.get("input") or []
  return "\n".join(
      _message_text(message)
      for message in messages
      if message.get("role") == "system"
  )


def _non_system_text(body) -> str:
  messages = body.get("messages") or body.get("input") or []
  return "\n".join(
      _message_text(message)
      for message in messages
      if message.get("role") != "system"
  )


def assert_developer_instruction_is_in_the_user_prompt(
    body, *, vendor_anchor: str
):
  """The mirror-image properties for "user" placement.

  User placement has to be a real, working alternative rather than a code path
  nobody exercises: the instruction must still reach the provider exactly once,
  in a user message, with the vendor prompt untouched beside it.
  """
  whole_request = json.dumps(body)
  system_text = _system_text(body)

  assert (
      whole_request.count(DEVELOPER_INSTRUCTION_HEADER) == 1
  ), "developer instruction must appear exactly once in the provider request"
  assert DEVELOPER_INSTRUCTION_HEADER in _non_system_text(
      body
  ), "developer instruction did not reach a user message"
  assert (
      DEVELOPER_INSTRUCTION_HEADER not in system_text
  ), "developer instruction leaked into the system role under user placement"
  assert (
      vendor_anchor in system_text
  ), f"the harness's own system prompt is missing (anchor {vendor_anchor!r})"
  assert NEEDLE_TEXT in _non_system_text(body)
  assert _system_suffix(include_di=False) in system_text
  assert GLOBAL_CONTEXT not in _non_system_text(body)
  user_text = _non_system_text(body)
  assert user_text.index(NEEDLE_TEXT) < user_text.index("Say hello.")


def assert_developer_instruction_is_in_the_system_prompt(
    body, *, vendor_anchor: str
):
  """The four properties of "system" placement, for any harness."""
  whole_request = json.dumps(body)
  system_text = _system_text(body)

  assert (
      whole_request.count(DEVELOPER_INSTRUCTION_HEADER) == 1
  ), "developer instruction must appear exactly once in the provider request"
  assert (
      DEVELOPER_INSTRUCTION_HEADER in system_text
  ), "developer instruction did not reach the system role"
  assert DEVELOPER_INSTRUCTION_HEADER not in _non_system_text(
      body
  ), "developer instruction leaked into a non-system message"
  assert (
      vendor_anchor in system_text
  ), f"the harness's own system prompt is missing (anchor {vendor_anchor!r})"
  assert NEEDLE_TEXT in system_text
  # OpenClaw trims trailing blank lines when appending extraSystemPrompt.
  # Require the entire instruction content while allowing that normalization.
  assert _system_suffix().rstrip() in system_text
  assert GLOBAL_CONTEXT not in _non_system_text(body)
  assert system_text.index(GLOBAL_CONTEXT) < system_text.index(NEEDLE_TEXT)


def _wait_for(predicate, *, timeout_s, interval_s=1.0):
  deadline = time.monotonic() + timeout_s
  while time.monotonic() < deadline:
    if predicate():
      return True
    time.sleep(interval_s)
  return False


def _docker(*arguments, timeout=120):
  return subprocess.run(
      ["docker", *arguments], capture_output=True, text=True, timeout=timeout
  )


def _fake_env_file(directory: str) -> str:
  """A provider key that cannot spend: the upstream is the fake server, and a
  misrouted call fails auth instead of billing a real account."""
  path = os.path.join(directory, "capture.env")
  with open(path, "w") as env_file:
    env_file.write("OPENROUTER_API_KEY=sk-or-capture-test-key\n")
    env_file.write("GEMINI_USE_VERTEX=false\n")
  return path


def test_opencode_agents_md_is_appended_to_its_own_system_prompt():
  """OpenCode: project AGENTS.md, auto-discovered from the worktree."""
  _require_image(OPENCODE_IMAGE)
  from multiverse.harnesses.opencode.backend import build_opencode_config
  from multiverse.harnesses.opencode.backend import OPENCODE_SYSTEM_PROMPT_ANCHOR
  from multiverse.harnesses.opencode.backend import write_opencode_agents_md
  from multiverse.model_registry.harness_artifacts import model_policy_env

  container = "mv-di-capture-opencode"
  port = _free_port()
  workspace = tempfile.mkdtemp(prefix="mv-di-capture-opencode-")
  try:
    with _CapturingUpstream() as upstream:
      write_opencode_agents_md(workspace, _system_suffix())
      model_info = _non_reasoning_openai_info()
      config = build_opencode_config(
          model="openai/gpt-4o",
          mcp_url="http://127.0.0.1:1/mcp",
          openai_base_url=f"{upstream.base_url}/v1",
          model_info=model_info,
      )
      config.pop("mcp", None)  # No tools needed to observe the prompt.
      with open(os.path.join(workspace, "opencode.json"), "w") as config_file:
        json.dump(config, config_file)

      _docker("rm", "-f", container)
      started = _docker(
          "run",
          "-d",
          "--name",
          container,
          "--network",
          "host",
          "-e",
          "OPENAI_API_KEY=capture-test-key",
          "-e",
          f"MULTIVERSE_MODEL_POLICY={model_policy_env(model_info)}",
          "-e",
          "HOME=/root",
          "-v",
          f"{workspace}:/workspace",
          "-w",
          "/workspace",
          "--entrypoint",
          "sh",
          OPENCODE_IMAGE,
          "-c",
          f"opencode serve --port {port} --hostname 127.0.0.1",
      )
      assert started.returncode == 0, started.stderr

      import requests

      def ready():
        try:
          return requests.get(f"http://127.0.0.1:{port}/doc", timeout=5).ok
        except requests.RequestException:
          return False

      assert _wait_for(ready, timeout_s=180), "opencode server never came up"

      session = requests.post(
          f"http://127.0.0.1:{port}/session",
          json={"title": "di-capture"},
          timeout=60,
      ).json()["id"]
      requests.post(
          f"http://127.0.0.1:{port}/session/{session}/message",
          json={
              "providerID": "openai",
              "modelID": "gpt-4o",
              "parts": [{"type": "text", "text": "Say hello."}],
          },
          timeout=180,
      )

      captured = upstream.model_requests()
      assert captured, "opencode made no provider call"
      assert_developer_instruction_is_in_the_system_prompt(
          captured[0]["body"], vendor_anchor=OPENCODE_SYSTEM_PROMPT_ANCHOR
      )
  finally:
    _docker("rm", "-f", container)
    shutil.rmtree(workspace, ignore_errors=True)


def test_user_placement_reaches_the_provider_in_a_user_message(
    tmp_path, monkeypatch
):
  """A user placement selected in .env.eval on a container harness.

  AGENTS.md carries benchmark instructions and context. Only DI moves to the
  user message, before the task query.
  """
  _require_image(OPENCODE_IMAGE)
  from multiverse_cli.eval_settings import eval_environment
  from multiverse_cli.eval_settings import write_eval_settings

  from multiverse.config import container_eval_env_args
  from multiverse.execution.prompt_composition import build_user_prompt_with_developer_instruction
  from multiverse.execution.prompt_composition import developer_instruction_in_system
  from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_PLACEMENT_ENV
  from multiverse.harnesses.opencode.backend import build_opencode_config
  from multiverse.harnesses.opencode.backend import OPENCODE_INSTRUCTIONS_FILENAME
  from multiverse.harnesses.opencode.backend import OPENCODE_SYSTEM_PROMPT_ANCHOR
  from multiverse.harnesses.opencode.backend import write_opencode_agents_md
  from multiverse.model_registry.harness_artifacts import model_policy_env

  settings_path = tmp_path / ".env.eval"
  settings_path.write_text(
      f"{DEVELOPER_INSTRUCTION_PLACEMENT_ENV}=user\n"
      "MULTIVERSE_DB_STATE_TIMEOUT_SECONDS=83\n"
  )
  monkeypatch.setenv(DEVELOPER_INSTRUCTION_PLACEMENT_ENV, "system")
  container = "mv-di-capture-opencode-user"
  port = _free_port()
  workspace = tempfile.mkdtemp(prefix="mv-di-capture-opencode-user-")
  try:
    with eval_environment(settings_path), _CapturingUpstream() as upstream:
      snapshot_dir = tmp_path / "run"
      snapshot_dir.mkdir()
      snapshot = write_eval_settings(snapshot_dir)
      monkeypatch.setattr("multiverse.config.EVAL_SETTINGS_FILE", str(snapshot))
      write_opencode_agents_md(
          workspace,
          _system_suffix(include_di=developer_instruction_in_system()),
      )
      assert os.path.exists(
          os.path.join(workspace, OPENCODE_INSTRUCTIONS_FILENAME)
      )
      model_info = _non_reasoning_openai_info()
      config = build_opencode_config(
          model="openai/gpt-4o",
          mcp_url="http://127.0.0.1:1/mcp",
          openai_base_url=f"{upstream.base_url}/v1",
          model_info=model_info,
      )
      config.pop("mcp", None)  # No tools needed to observe the prompt.
      with open(os.path.join(workspace, "opencode.json"), "w") as config_file:
        json.dump(config, config_file)

      _docker("rm", "-f", container)
      started = _docker(
          "run",
          "-d",
          "--name",
          container,
          "--network",
          "host",
          *container_eval_env_args(),
          "-e",
          "OPENAI_API_KEY=capture-test-key",
          "-e",
          f"MULTIVERSE_MODEL_POLICY={model_policy_env(model_info)}",
          "-e",
          "HOME=/root",
          "-v",
          f"{workspace}:/workspace",
          "-w",
          "/workspace",
          "--entrypoint",
          "sh",
          OPENCODE_IMAGE,
          "-c",
          f"opencode serve --port {port} --hostname 127.0.0.1",
      )
      assert started.returncode == 0, started.stderr
      timeout = _docker(
          "exec", container, "printenv", "MULTIVERSE_DB_STATE_TIMEOUT_SECONDS"
      )
      assert timeout.returncode == 0, timeout.stderr
      assert timeout.stdout.strip() == "83"

      import requests

      def ready():
        try:
          return requests.get(f"http://127.0.0.1:{port}/doc", timeout=5).ok
        except requests.RequestException:
          return False

      assert _wait_for(ready, timeout_s=180), "opencode server never came up"

      session = requests.post(
          f"http://127.0.0.1:{port}/session",
          json={"title": "di-capture-user"},
          timeout=60,
      ).json()["id"]
      requests.post(
          f"http://127.0.0.1:{port}/session/{session}/message",
          json={
              "providerID": "openai",
              "modelID": "gpt-4o",
              "parts": [{
                  "type": "text",
                  "text": build_user_prompt_with_developer_instruction(
                      "Say hello.", NEEDLE_TEXT
                  ),
              }],
          },
          timeout=180,
      )

      captured = upstream.model_requests()
      assert captured, "opencode made no provider call"
      assert_developer_instruction_is_in_the_user_prompt(
          captured[0]["body"], vendor_anchor=OPENCODE_SYSTEM_PROMPT_ANCHOR
      )
  finally:
    _docker("rm", "-f", container)
    shutil.rmtree(workspace, ignore_errors=True)


def test_hermes_environment_hint_is_carried_into_its_own_system_prompt():
  """Hermes: native config environment hint, written by the worker."""
  _require_image(HERMES_IMAGE)
  from multiverse.harnesses.hermes.backend import HERMES_SYSTEM_PROMPT_ANCHOR
  from multiverse.harnesses.hermes.backend import run_hermes_one_shot
  from multiverse.harnesses.hermes.backend import setup_hermes_container
  from multiverse.model_registry.model_config import get_model_configuration

  container = "mv-di-capture-hermes"
  port = _free_port()
  temp_dir = tempfile.mkdtemp(prefix="mv-di-capture-hermes-")
  profile_dir = os.path.join(temp_dir, "profile")
  try:
    with _CapturingUpstream() as upstream:
      _docker("rm", "-f", container)
      setup_hermes_container(
          container_name=container,
          profile_dir=profile_dir,
          mcp_url="http://127.0.0.1:1/mcp",
          model=OPENROUTER_MODEL_REF,
          port=port,
          env_file=_fake_env_file(temp_dir),
          system_prompt_suffix=_system_suffix(),
          openrouter_base_url=f"{upstream.base_url}/api/v1",
          model_info=get_model_configuration(OPENROUTER_CATALOG_REF),
          log_progress=False,
      )

      def answered():
        try:
          run_hermes_one_shot(
              harness_url=f"http://127.0.0.1:{port}",
              prompt="Say hello.",
              timeout_s=90,
          )
          return True
        except Exception:  # bridge still starting, or one flaky turn
          return bool(upstream.model_requests())

      assert _wait_for(
          answered, timeout_s=300, interval_s=5
      ), "hermes never reached the provider"

      captured = upstream.model_requests()
      assert_developer_instruction_is_in_the_system_prompt(
          captured[0]["body"], vendor_anchor=HERMES_SYSTEM_PROMPT_ANCHOR
      )
  finally:
    _docker("rm", "-f", container)
    shutil.rmtree(temp_dir, ignore_errors=True)


# OpenClaw's mDNS advertiser builds one probe packet covering every local
# interface. With hundreds of container veths the packet passes the 1440-byte
# MTU and the assertion kills the gateway seconds after it logs "ready". The
# symptom looks exactly like a slow start, so detect it explicitly.
_OPENCLAW_MDNS_MTU_CRASH = "Probe query packet exceeds the mtu size"


def _fail_or_skip_unanswered_openclaw_gateway(container):
  """Skip only for the known host condition; fail loudly for anything else."""
  logs = _docker("logs", container)
  output = (logs.stdout or "") + (logs.stderr or "")
  if _OPENCLAW_MDNS_MTU_CRASH in output:
    interfaces = subprocess.run(
        ["ip", "-o", "link", "show"], capture_output=True, text=True
    ).stdout.count("\n")
    pytest.skip(
        "openclaw's gateway was killed by the ciao mDNS MTU assertion, which"
        f" this host provokes with {interfaces} network interfaces (one veth"
        " per running container). Host condition, not a developer-instruction"
        " failure -- re-run when the machine is not hosting a container wave."
    )
  raise AssertionError(
      "openclaw gateway never answered; last container logs:\n" + output[-2000:]
  )


def test_openclaw_system_message_becomes_an_appended_extra_system_prompt():
  """OpenClaw: a system-role message on the gateway's chat-completions route,
  which the gateway folds into `extraSystemPrompt` and appends to its own
  prompt.

  The second turn is deliberate: it sends no system message and proves the
  gateway does NOT persist the instruction for the session. That is why
  EndUserHarnessAgent re-sends it on every turn.
  """
  _require_image(OPENCLAW_IMAGE)
  from multiverse.harnesses.openclaw.backend import setup_openclaw_container
  from multiverse.model_registry.model_config import get_model_configuration

  container = "mv-di-capture-openclaw"
  gateway_port = _free_port()
  rest_port = _free_port()
  temp_dir = tempfile.mkdtemp(prefix="mv-di-capture-openclaw-")
  workspace = os.path.join(temp_dir, "workspace")
  try:
    with _CapturingUpstream() as upstream:
      _docker("rm", "-f", container)
      # Unscored manual boundary: no runner-owned isolation arguments, so the
      # gateway runs on host networking and can reach the capture server.
      info = setup_openclaw_container(
          container_name=container,
          port=gateway_port,
          rest_port=rest_port,
          model=OPENROUTER_MODEL_REF,
          workspace=workspace,
          env_file=_fake_env_file(temp_dir),
          turn_deadline_seconds=300,
          log_progress=False,
      )

      model_info = get_model_configuration(OPENROUTER_CATALOG_REF)
      provider_entry = {
          "baseUrl": f"{upstream.base_url}/api/v1",
          "api": "openai-completions",
          "models": [{
              "id": model_info.name,
              "name": model_info.name,
              "reasoning": True,
              "contextWindow": model_info.context_window,
              "maxTokens": 32000,
          }],
          "request": {"allowPrivateNetwork": True},
      }
      configured = _docker(
          "exec",
          container,
          "sh",
          "-lc",
          "openclaw config set models.providers.openrouter "
          + f"'{json.dumps(provider_entry, separators=(',', ':'))}'"
          + " --strict-json",
      )
      assert configured.returncode == 0, configured.stderr
      assert _docker("restart", container).returncode == 0

      import requests

      headers = {"Authorization": f"Bearer {info['token']}"}
      url = f"http://127.0.0.1:{gateway_port}/v1/chat/completions"

      def turn(messages):
        try:
          return requests.post(
              url,
              headers=headers,
              json={"model": "openclaw/default", "messages": messages},
              timeout=300,
          ).ok
        except requests.RequestException:
          return False

      if not _wait_for(
          lambda: turn([
              {"role": "system", "content": _system_suffix()},
              {"role": "user", "content": "Say hello."},
          ]),
          timeout_s=300,
          interval_s=10,
      ):
        _fail_or_skip_unanswered_openclaw_gateway(container)

      captured = upstream.model_requests()
      assert captured, "openclaw made no provider call"
      assert_developer_instruction_is_in_the_system_prompt(
          captured[0]["body"], vendor_anchor="running inside OpenClaw"
      )
      system_text = _system_text(captured[0]["body"])
      # OpenClaw's own prompt structure must survive on both sides of the
      # appended block, not just its opening line.
      assert "<!-- OPENCLAW_CACHE_BOUNDARY -->" in system_text
      assert "## Runtime" in system_text

      before = len(captured)
      assert turn([{"role": "user", "content": "Second turn."}])
      follow_up = upstream.model_requests()[before:]
      assert follow_up, "the follow-up turn made no provider call"
      assert DEVELOPER_INSTRUCTION_HEADER not in _system_text(
          follow_up[0]["body"]
      ), (
          "extraSystemPrompt turned out to be session-persisted; the"
          " re-send-every-turn requirement needs revisiting"
      )
  finally:
    _docker("rm", "-f", container)
    shutil.rmtree(temp_dir, ignore_errors=True)
