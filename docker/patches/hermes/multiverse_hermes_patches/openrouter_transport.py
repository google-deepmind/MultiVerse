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

"""Install Hermes OpenRouter routing, proxy, and retry safeguards.

These patches enforce transport policy selected by the trusted MultiVerse
orchestrator. They are intentionally independent of ``reasoning_effort``:
``MULTIVERSE_REASONING_EFFORT=passthrough`` disables MultiVerse's reasoning policy,
but must never bypass the selected OpenRouter provider route, the local
attempt proxy used by auxiliary calls, or the bounded retry behavior.

Idempotent. Installed at Python startup via ``multiverse_hermes_patches.pth`` before
the optional reasoning-policy patch.
"""

from __future__ import annotations

import functools
import json
import os
import sys
from urllib.parse import urlsplit


def _merge_trusted_openrouter_routing(
    request_kwargs: object, routing_json: str
) -> None:
  """Merge the orchestrator-owned OpenRouter route into one request."""
  try:
    routing = json.loads(routing_json)
  except (TypeError, ValueError) as error:
    raise RuntimeError(
        "invalid trusted OpenRouter provider routing JSON"
    ) from error
  if not isinstance(routing, dict) or not routing:
    raise RuntimeError("trusted OpenRouter provider routing must be an object")
  if not isinstance(request_kwargs, dict):
    raise RuntimeError("Hermes request kwargs are not a mapping")

  extra_body = request_kwargs.setdefault("extra_body", {})
  if not isinstance(extra_body, dict):
    raise RuntimeError("Hermes extra_body is not a mapping")
  provider = extra_body.setdefault("provider", {})
  if not isinstance(provider, dict):
    raise RuntimeError(
        "Hermes OpenRouter provider preferences are not a mapping"
    )

  # The evaluator's route is policy, not a default. It must win for keys such
  # as the hard quantization filter. For ``ignore``, retain Hermes-owned
  # exclusions as well as the evaluator's mandatory exclusions.
  for key, value in routing.items():
    if key == "ignore" and isinstance(value, list):
      existing = provider.get(key)
      if isinstance(existing, list):
        value = list(dict.fromkeys([*existing, *value]))
    provider[key] = value


def _install_openrouter_provider_routing() -> None:
  """Attach trusted provider preferences to chat-completions requests."""
  try:
    from agent.transports import chat_completions as _cc
  except ImportError:
    return
  if getattr(_cc, "_multiverse_openrouter_provider_routing_installed", False):
    return

  original = _cc.ChatCompletionsTransport.build_kwargs

  @functools.wraps(original)
  def _routed(self, *args, **params):
    request_kwargs = original(self, *args, **params)
    routing_json = os.environ.get("MULTIVERSE_OPENROUTER_PROVIDER_ROUTING")
    if routing_json:
      _merge_trusted_openrouter_routing(request_kwargs, routing_json)
    return request_kwargs

  _routed.__wrapped__ = original
  _cc.ChatCompletionsTransport.build_kwargs = _routed
  _cc._multiverse_openrouter_provider_routing_installed = True
  print(
      "[hermes-patch] ChatCompletionsTransport.build_kwargs wrapped:"
      " trusted OpenRouter provider routing enforced",
      file=sys.stderr,
      flush=True,
  )


def _install_openrouter_direct_call_routing() -> None:
  """Attach the trusted route to Hermes' direct chat-completions calls.

  The iteration-limit summary (agent/chat_completion_helpers.py
  ``handle_max_iterations``) calls ``chat.completions.create`` itself instead
  of going through ``ChatCompletionsTransport.build_kwargs``, so it never got
  the route above. Every one of those direct calls goes through
  ``terminal_outcome.invoke_captured_agent_provider_call`` (wired in by
  docker/hermes.Dockerfile); its chat-completions form passes the request as
  keyword arguments with ``messages``.
  """
  try:
    from multiverse_hermes_patches import terminal_outcome as _to
  except ImportError:
    return
  if getattr(_to, "_multiverse_openrouter_direct_routing_installed", False):
    return
  original = getattr(_to, "invoke_captured_agent_provider_call", None)
  if not callable(original):
    raise SystemExit(
        "Refusing Hermes startup: terminal_outcome lost"
        " invoke_captured_agent_provider_call; review openrouter_transport.py"
    )

  @functools.wraps(original)
  def _routed(agent, provider_call, /, *args, **kwargs):
    routing_json = os.environ.get("MULTIVERSE_OPENROUTER_PROVIDER_ROUTING")
    if routing_json and "messages" in kwargs:
      _merge_trusted_openrouter_routing(kwargs, routing_json)
    return original(agent, provider_call, *args, **kwargs)

  _routed.__wrapped__ = original
  _to.invoke_captured_agent_provider_call = _routed
  _to._multiverse_openrouter_direct_routing_installed = True


def _install_openrouter_auxiliary_base_url() -> None:
  """Route Hermes compression/curator OpenRouter calls through the proxy."""
  try:
    from agent import auxiliary_client as _aux
  except ImportError:
    return
  if getattr(_aux, "_multiverse_openrouter_base_url_installed", False):
    return

  configured = os.environ.get("OPENROUTER_BASE_URL", "").strip()
  if configured:
    parsed = urlsplit(configured)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
      raise RuntimeError("invalid trusted OpenRouter base URL")
    _aux.OPENROUTER_BASE_URL = configured.rstrip("/")
  _aux._multiverse_openrouter_base_url_installed = True


def _install_openrouter_transport_recovery_guard() -> None:
  """Keep Hermes proxy retries within the normal OpenRouter retry budget."""
  try:
    from agent import agent_runtime_helpers as _runtime_helpers
  except ImportError:
    return
  if getattr(
      _runtime_helpers, "_multiverse_openrouter_recovery_guard_installed", False
  ):
    return

  original = _runtime_helpers.try_recover_primary_transport

  @functools.wraps(original)
  def _guarded(agent, api_error, *, retry_count, max_retries):
    provider = str(getattr(agent, "provider", "") or "").strip().lower()
    if provider == "openrouter":
      return False
    return original(
        agent,
        api_error,
        retry_count=retry_count,
        max_retries=max_retries,
    )

  _guarded.__wrapped__ = original
  _runtime_helpers.try_recover_primary_transport = _guarded
  _runtime_helpers._multiverse_openrouter_recovery_guard_installed = True


def _install_openrouter_glm_stop_guard() -> None:
  """Do not apply Hermes' Ollama-only stop heuristic to OpenRouter."""
  try:
    import run_agent
  except ImportError:
    return

  agent_class = run_agent.AIAgent
  if getattr(agent_class, "_multiverse_openrouter_glm_stop_guard", False):
    return

  original = agent_class._is_ollama_glm_backend

  @functools.wraps(original)
  def _guarded(self):
    provider = str(getattr(self, "provider", "") or "").strip().lower()
    if provider == "openrouter":
      return False
    return original(self)

  _guarded.__wrapped__ = original
  agent_class._is_ollama_glm_backend = _guarded
  agent_class._multiverse_openrouter_glm_stop_guard = True


def install() -> None:
  """Install every always-on OpenRouter transport safeguard."""
  _install_openrouter_provider_routing()
  _install_openrouter_direct_call_routing()
  _install_openrouter_auxiliary_base_url()
  _install_openrouter_transport_recovery_guard()
  _install_openrouter_glm_stop_guard()


install()
