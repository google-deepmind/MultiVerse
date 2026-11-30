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

"""Inject a default `reasoning_config` into Hermes agent initialization.

MultiVerse drives Hermes through one persistent ACP session per benchmark
task. Hermes 0.15.1 does not populate that session's `reasoning_config`, so
providers run at their server-side defaults: OpenAI gpt-5.x at effort=medium,
Gemini at dynamic thinking, Anthropic manual-thinking models (Opus 4.6) with extended
thinking OFF. Only adaptive-thinking Claude models (Fable 5 / Sonnet 5 /
Opus 4.7+) enable thinking by default.

The engine already has complete per-provider mappings — they are just
gated on `reasoning_config` being set:
  - agent/anthropic_adapter.py:2248 — adaptive + output_config.effort for
    4.6+ models, `thinking: {enabled, budget_tokens}` (+ temperature=1,
    max_tokens bump) for older manual-thinking models, skip for haiku.
  - agent/transports/chat_completions.py:22 — Gemini thinkingConfig with
    thinkingLevel clamped per family (3.x flash: low/medium/high,
    3.x pro: low/high). That level is chosen from the model name;
    gemini_thinking_level.py replaces it with the registry-declared level.
  - codex/responses transport — OpenAI `reasoning.effort`.

This patch wraps `agent.agent_init.init_agent` so a `reasoning_config`
of None becomes `{"effort": $MULTIVERSE_REASONING_EFFORT, "enabled": True}`
(default "high"). Explicit caller-supplied configs are left untouched, as
are internal auxiliary clients (they do not go through init_agent).
Set MULTIVERSE_REASONING_EFFORT=passthrough to leave upstream defaults intact.
For a model without reasoning support, MultiVerse sets the internal disabled
mode, which passes {"enabled": False} so Hermes also suppresses its native
Responses API default of effort=medium.

It ALSO wraps `agent.anthropic_adapter.build_anthropic_kwargs` to strip
the reasoning_config for adaptive-only Claude models (Fable 5 / Sonnet 5
/ Opus 4.7+): hermes 0.15.1's `_supports_adaptive_thinking` predates
these models, so with a reasoning_config set it emits manual
`thinking.type.enabled`, which the API rejects with HTTP 400 ('use
"thinking.type.adaptive"'). Stripping the config restores the None path
(no thinking param -> server-side adaptive). The current guard reads the
generated Hermes model policy and registered models' declared contracts.
Opus 4.6 is recognized by Hermes as adaptive-capable and keeps the injected
effort.

It also patches the OpenRouter chat-completions reasoning path:
  - `run_agent.AIAgent._supports_reasoning_extra_body` first requires an
    OpenRouter hostname, then checks a hardcoded vendor-prefix allowlist.
    MultiVerse's trusted per-attempt proxy intentionally replaces that
    hostname, so even allowlisted DeepSeek/Qwen/OpenAI models silently got no
    reasoning parameter. We restore the gate only when the trusted routing
    environment is present and the bare model id is in MultiVerse's exact,
    reviewed reasoning-model set.
  - `agent/transports/chat_completions.py` `build_kwargs` hardcodes
    `extra_body["reasoning"] = {"enabled": True, "effort": "medium"}`
    on the generic supports_reasoning path, ignoring reasoning_config
    entirely — so even allowlisted models (openai/, deepseek/,
    qwen/qwen3*) ran at medium. We rewrite exactly that literal to the
    effort from reasoning_config (falling back to $MULTIVERSE_REASONING_EFFORT,
    default "high"). The GitHub-models branch emits its own mapping and
    is left untouched.

OpenRouter provider routing, proxy selection, and retry guards live in the
independent, always-installed ``openrouter_transport`` patch. Therefore
``MULTIVERSE_REASONING_EFFORT=passthrough`` skips every policy in this module without
weakening transport enforcement.

Idempotent. Installed at Python startup via `multiverse_hermes_patches.pth` (same
mechanism as the other patches). Reverse-engineered from
agent/agent_init.py + adapters at git@023149f6 (hermes-agent 0.15.1).
"""

from __future__ import annotations

import functools
import os
import sys

from . import model_policy

_EFFORT_LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max")

# Read request-shaping policy injected by the repository launcher. This patch
# runs in the Hermes venv without importing the orchestrator package.
_ADAPTIVE_ONLY_CLAUDE_PREFIXES = model_policy.policy_entries(
    "adaptive_only_claude_prefixes"
)
_TRUSTED_OPENROUTER_REASONING_MODELS = model_policy.policy_entries(
    "trusted_openrouter_reasoning_models"
)


def _install_adaptive_only_guard() -> None:
  """Strip reasoning_config for adaptive-only Claude models in the
  anthropic adapter (see module docstring). Idempotent."""
  try:
    import agent.anthropic_adapter as _aa
  except ImportError:
    return
  if getattr(_aa, "_multiverse_adaptive_guard_installed", False):
    return

  original = _aa.build_anthropic_kwargs

  @functools.wraps(original)
  def _guarded(model, *args, **kwargs):
    bare = str(model).split("/", 1)[-1]
    declaration = model_policy.model_contract(str(model))
    if declaration is None and not bare.startswith(
        _ADAPTIVE_ONLY_CLAUDE_PREFIXES
    ):
      return original(model, *args, **kwargs)
    # Hermes 0.15.1's _supports_adaptive_thinking predates these models, so
    # with a reasoning_config set it would emit manual thinking.type.enabled
    # -> HTTP 400. Call the original with the config stripped, then inject
    # the declared adaptive form. Adaptive models accept output_config.effort.
    # display=summarized is required for thinking text to be returned; without
    # it sonnet-5/fable-5 record zero visible thoughts.
    if len(args) >= 4:
      # reasoning_config is the 5th positional param (index 3 after model).
      args = args[:3] + (None,) + args[4:]
    else:
      kwargs["reasoning_config"] = None
    out = original(model, *args, **kwargs)
    if isinstance(out, dict):
      if declaration is not None and not declaration["enabled"]:
        out.pop("thinking", None)
        out.pop("output_config", None)
        return out
      if declaration is not None and declaration["contract"] == "manual_budget":
        out["thinking"] = {
            "type": "enabled",
            "budget_tokens": declaration["budget_tokens"],
        }
        out["max_tokens"] = declaration["max_tokens"]
        out.pop("output_config", None)
        if declaration["effort_with_budget"]:
          out["output_config"] = {
              "effort": os.environ.get("MULTIVERSE_REASONING_EFFORT", "high")
          }
        return out
      out["thinking"] = {"type": "adaptive", "display": "summarized"}
      out["output_config"] = {
          "effort": os.environ.get("MULTIVERSE_REASONING_EFFORT", "high")
      }
      if declaration is not None and declaration.get("max_tokens") is not None:
        # The registered output limit replaces Hermes's own default cap.
        out["max_tokens"] = declaration["max_tokens"]
    return out

  _guarded.__wrapped__ = original
  _aa.build_anthropic_kwargs = _guarded
  _aa._multiverse_adaptive_guard_installed = True
  print(
      "[hermes-patch] anthropic_adapter.build_anthropic_kwargs guarded:"
      " reasoning_config stripped for adaptive-only Claude"
      f" (prefixes={_ADAPTIVE_ONLY_CLAUDE_PREFIXES})",
      file=sys.stderr,
      flush=True,
  )


# The exact literal chat_completions.py emits on its generic
# supports_reasoning path; only this shape is rewritten.
_HARDCODED_MEDIUM = {"enabled": True, "effort": "medium"}


def _install_openrouter_reasoning_gate() -> None:
  """Restore the reviewed OpenRouter gate behind MultiVerse's proxy.

  The nonempty routing environment is emitted only at the trusted launch
  boundary for an OpenRouter model.  Requiring it plus an exact reviewed id
  keeps direct providers and unknown OpenRouter models fail-closed.
  Idempotent.
  """
  try:
    import run_agent as _ra
  except ImportError:
    return
  if getattr(_ra, "_multiverse_openrouter_gate_installed", False):
    return

  original = _ra.AIAgent._supports_reasoning_extra_body

  @functools.wraps(original)
  def _widened(self) -> bool:
    if original(self):
      return True
    # The trusted attempt proxy intentionally replaces openrouter.ai in the
    # transport URL. Provider identity therefore cannot be inferred from the
    # hostname. The orchestrator emits this route only for selected OpenRouter
    # models, making the nonempty policy the stable provider signal.
    if not os.environ.get("MULTIVERSE_OPENROUTER_PROVIDER_ROUTING"):
      return False
    model = (getattr(self, "model", "") or "").strip().lower()
    return model in _TRUSTED_OPENROUTER_REASONING_MODELS

  _widened.__wrapped__ = original
  _ra.AIAgent._supports_reasoning_extra_body = _widened
  _ra._multiverse_openrouter_gate_installed = True
  print(
      "[hermes-patch] AIAgent._supports_reasoning_extra_body widened for"
      " trusted routed OpenRouter reasoning models"
      f" {_TRUSTED_OPENROUTER_REASONING_MODELS}",
      file=sys.stderr,
      flush=True,
  )


def _install_chat_completions_effort_override() -> None:
  """Rewrite chat_completions.py's hardcoded reasoning effort=medium to the
  reasoning_config effort (fallback $MULTIVERSE_REASONING_EFFORT). Idempotent.
  """
  try:
    from agent.transports import chat_completions as _cc
  except ImportError:
    return
  if getattr(_cc, "_multiverse_effort_override_installed", False):
    return

  original = _cc.ChatCompletionsTransport.build_kwargs

  @functools.wraps(original)
  def _overridden(self, *args, **params):
    out = original(self, *args, **params)
    try:
      extra_body = out.get("extra_body") if isinstance(out, dict) else None
      reasoning = (
          extra_body.get("reasoning") if isinstance(extra_body, dict) else None
      )
      if reasoning == _HARDCODED_MEDIUM:
        rc = params.get("reasoning_config")
        effort = (rc or {}).get("effort") if isinstance(rc, dict) else None
        if not effort:
          effort = (
              os.environ.get("MULTIVERSE_REASONING_EFFORT", "high")
              .strip()
              .lower()
          )
        if effort in _EFFORT_LEVELS:
          reasoning["effort"] = effort
    except Exception:  # never break the request path over the override
      pass
    return out

  _overridden.__wrapped__ = original
  _cc.ChatCompletionsTransport.build_kwargs = _overridden
  _cc._multiverse_effort_override_installed = True
  print(
      "[hermes-patch] ChatCompletionsTransport.build_kwargs wrapped:"
      " hardcoded reasoning effort=medium overridden by reasoning_config /"
      " MULTIVERSE_REASONING_EFFORT",
      file=sys.stderr,
      flush=True,
  )


def install() -> None:
  """Wrap `agent.agent_init.init_agent` to default reasoning_config. Idempotent."""
  try:
    import agent.agent_init as _ai
  except ImportError:
    return
  if getattr(_ai, "_multiverse_reasoning_effort_installed", False):
    return

  effort = os.environ.get("MULTIVERSE_REASONING_EFFORT", "high").strip().lower()
  if effort == "passthrough":
    _ai._multiverse_reasoning_effort_installed = True
    _ai._multiverse_reasoning_effort_mode = "passthrough"
    print(
        "[hermes-patch] reasoning_effort injection disabled"
        " (MULTIVERSE_REASONING_EFFORT=passthrough)",
        file=sys.stderr,
        flush=True,
    )
    return
  if effort not in (*_EFFORT_LEVELS, "disabled"):
    print(
        f"[hermes-patch] unknown MULTIVERSE_REASONING_EFFORT={effort!r},"
        " falling back to 'high'",
        file=sys.stderr,
        flush=True,
    )
    effort = "high"

  original = _ai.init_agent
  default_config = (
      {"enabled": False}
      if effort == "disabled"
      else {"effort": effort, "enabled": True}
  )

  @functools.wraps(original)
  def _patched(*args, **kwargs):
    if effort == "disabled" or kwargs.get("reasoning_config") is None:
      kwargs["reasoning_config"] = dict(default_config)
    return original(*args, **kwargs)

  _patched.__wrapped__ = original
  _ai.init_agent = _patched
  _ai._multiverse_reasoning_effort_installed = True
  _ai._multiverse_reasoning_effort_mode = effort
  print(
      "[hermes-patch] agent_init.init_agent wrapped: default"
      f" reasoning_config={default_config!r}",
      file=sys.stderr,
      flush=True,
  )
  if effort == "disabled":
    return
  _install_adaptive_only_guard()
  _install_openrouter_reasoning_gate()
  _install_chat_completions_effort_override()


install()
