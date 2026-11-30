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

"""Send the registry-declared Gemini thinkingLevel, whatever the model name.

Hermes 0.15.1 builds Gemini's ``thinkingConfig`` in
``agent/transports/chat_completions.py:_build_gemini_thinking_config`` and
picks ``thinkingLevel`` from the model name. Only ``gemini-3*`` names that
also contain ``flash`` or ``pro`` get a level. Every other Gemini name, for
example ``gemini-4-argon``, gets ``{"includeThoughts": True}`` with no level,
so its declared thinking level is silently dropped and the provider runs at
its server-side default.

This patch takes the level from our model registry instead of the name. For the
selected registered Google model that declares thinking, the launcher writes
``google_thinking_levels = {<model>: <level>}`` into the runtime model policy
(``multiverse/harnesses/hermes/backend.py``). That level is the selected
effort mapped to a Gemini level. Whenever Hermes requests thoughts for that
model, this patch sets ``thinkingLevel`` to the declared level, replacing any
level Hermes chose from the name. The selected model the registry does not
declare thinking-capable (``non_thinking_models``) gets no thinkingConfig at
all, not upstream's ``{"includeThoughts": False}``. Everything else is left as
Hermes emits it:
  - other models the registry does not declare as Google thinking models;
  - non-Gemini names on the same provider (Gemma), which get no
    thinkingConfig at all;
  - ``enabled: False`` and ``effort: none``, which give
    ``{"includeThoughts": False}``.

Both callers of the builder (the ``gemini`` provider, including its
OpenAI-compatible endpoint, and ``google-gemini-cli``) look it up as a module
global. Replacing that global therefore covers both. Compression uses
Hermes' auxiliary client instead, so backend.py sends it the same level
through ``auxiliary.compression.extra_body``.

Fails closed. If the pinned function's parameters or source anchors drift, the
patch raises SystemExit during Python startup. site.py only warns about an
ordinary exception on a .pth line and then keeps going, which would leave
Hermes running unpatched. backend.py's per-run image attestation checks the
installed flag, and docker/hermes.Dockerfile checks the wire request.

Idempotent. Installed at Python startup via ``multiverse_hermes_patches.pth``.
"""

from __future__ import annotations

import functools
import inspect
import sys

from . import model_policy

_EXPECTED_PARAMETERS = ("model", "reasoning_config")

# Lines of the pinned upstream builder that this wrapper relies on: Gemma
# omission, the disabled forms, and the includeThoughts=True result that marks
# a request for thoughts.
_SOURCE_MARKERS = (
    'if not normalized_model.startswith("gemini"):',
    "return None",
    'if reasoning_config.get("enabled") is False:',
    'if effort == "none":',
    'return {"includeThoughts": False}',
    'thinking_config: Dict[str, Any] = {"includeThoughts": True}',
    'thinking_config["thinkingLevel"]',
    "return thinking_config",
)


def _require_pinned_builder(function: object) -> None:
  if function is None:
    raise RuntimeError(
        "pinned Hermes chat_completions lost _build_gemini_thinking_config"
    )
  parameters = tuple(inspect.signature(function).parameters)
  if parameters != _EXPECTED_PARAMETERS:
    raise RuntimeError(
        "pinned Hermes _build_gemini_thinking_config changed parameters:"
        f" {parameters}"
    )
  try:
    source = inspect.getsource(function)
  except (OSError, TypeError) as error:
    raise RuntimeError(
        "cannot verify pinned Hermes _build_gemini_thinking_config source"
    ) from error
  missing = [marker for marker in _SOURCE_MARKERS if marker not in source]
  if missing:
    raise RuntimeError(
        "pinned Hermes _build_gemini_thinking_config drifted; missing"
        f" {missing}"
    )


def _with_declared_level(original):

  @functools.wraps(original)
  def _build_gemini_thinking_config(model, reasoning_config):
    if model_policy.declares_no_thinking(model):
      # Not declared thinking-capable: no thinkingConfig at all, not even
      # includeThoughts=False (upstream's form for disabled reasoning).
      return None
    config = original(model, reasoning_config)
    # Upstream returns includeThoughts=True only when thoughts are requested
    # for a Gemini name: not disabled, not effort=none, not Gemma.
    if (
        not isinstance(config, dict)
        or config.get("includeThoughts") is not True
    ):
      return config
    level = model_policy.google_thinking_level(model)
    if level is None:
      return config
    return {**config, "thinkingLevel": level}

  _build_gemini_thinking_config.__wrapped__ = original
  return _build_gemini_thinking_config


def add_direct_call_thinking_config(agent, request_kwargs: dict, cc) -> None:
  """Give a direct Gemini chat-completions call the action-path thinkingConfig.

  Mirrors the Gemini branch of ``ChatCompletionsTransport.build_kwargs``,
  which the iteration-limit summary call bypasses.
  """
  provider = str(getattr(agent, "provider", "") or "").strip().lower()
  if provider not in ("gemini", "google-gemini-cli"):
    return
  config = cc._build_gemini_thinking_config(
      request_kwargs.get("model") or getattr(agent, "model", ""),
      getattr(agent, "reasoning_config", None),
  )
  if not config:
    return
  extra_body = dict(request_kwargs.get("extra_body") or {})
  if provider == "gemini" and cc._is_gemini_openai_compat_base_url(
      getattr(agent, "base_url", "")
  ):
    snake = cc._snake_case_gemini_thinking_config(config)
    if not snake:
      return
    compat = dict(extra_body.get("extra_body") or {})
    google = dict(compat.get("google") or {})
    google["thinking_config"] = snake
    compat["google"] = google
    extra_body["extra_body"] = compat
  else:
    extra_body["thinking_config"] = config
  request_kwargs["extra_body"] = extra_body


def _install_direct_call_thinking(cc) -> None:
  """Cover the iteration-limit summary, which calls the client directly.

  Every direct call goes through
  ``terminal_outcome.invoke_captured_agent_provider_call`` (wired in by
  docker/hermes.Dockerfile); its chat-completions form passes the request as
  keyword arguments with ``messages``.
  """
  try:
    from multiverse_hermes_patches import terminal_outcome as _to
  except ImportError:
    return
  if getattr(_to, "_multiverse_gemini_direct_thinking_installed", False):
    return
  original = getattr(_to, "invoke_captured_agent_provider_call", None)
  missing = [
      name
      for name in (
          "_snake_case_gemini_thinking_config",
          "_is_gemini_openai_compat_base_url",
      )
      if not callable(getattr(cc, name, None))
  ]
  if not callable(original) or missing:
    raise SystemExit(
        "Refusing Hermes startup: direct-call Gemini thinking anchors drifted"
        f" (missing {missing or ['invoke_captured_agent_provider_call']});"
        " review multiverse_hermes_patches/gemini_thinking_level.py"
    )

  @functools.wraps(original)
  def _with_thinking(agent, provider_call, /, *args, **kwargs):
    if "messages" in kwargs:
      add_direct_call_thinking_config(agent, kwargs, cc)
    return original(agent, provider_call, *args, **kwargs)

  _with_thinking.__wrapped__ = original
  _to.invoke_captured_agent_provider_call = _with_thinking
  _to._multiverse_gemini_direct_thinking_installed = True


def install() -> None:
  """Wrap the Gemini thinkingConfig builder. Idempotent; fails closed."""
  try:
    from agent.transports import chat_completions as _cc
  except ImportError:
    return
  if getattr(_cc, "_multiverse_gemini_thinking_level_installed", False):
    return
  original = getattr(_cc, "_build_gemini_thinking_config", None)
  try:
    _require_pinned_builder(original)
  except RuntimeError as error:
    raise SystemExit(
        f"Refusing Hermes startup: {error}; review"
        " multiverse_hermes_patches/gemini_thinking_level.py"
    ) from error
  _cc._build_gemini_thinking_config = _with_declared_level(original)
  _install_direct_call_thinking(_cc)
  _cc._multiverse_gemini_thinking_level_installed = True
  print(
      "[hermes-patch] chat_completions._build_gemini_thinking_config wrapped:"
      " registry-declared thinkingLevel sent for Google thinking models",
      file=sys.stderr,
      flush=True,
  )


install()
