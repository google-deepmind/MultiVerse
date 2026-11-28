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

"""Gemini thinkingLevel comes from the model registry, never the model name.

Hermes 0.15.1 picks thinkingLevel from the model name (``gemini-3*`` flash/pro
only), so ``gemini-4-argon`` (declared thinking_level HIGH) would run at the
provider default. The launcher writes the selected Google thinking model's
declared level into the runtime policy, and gemini_thinking_level.py sends it.
The patch tests use a verbatim copy of the pinned upstream builder;
test_hermes_gemini_thinking_level_wire.py drives the real Hermes transport.
"""

import dataclasses
import json
from pathlib import Path
import sys
import tempfile
import types
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse_hermes_patches import gemini_thinking_level
from multiverse_hermes_patches import model_policy
import pytest
import yaml

from multiverse.harnesses.hermes.backend import build_hermes_config
from multiverse.harnesses.hermes.backend import declared_gemini_thinking_level
from multiverse.harnesses.hermes.backend import setup_hermes_container
from multiverse.model_registry.model_config import get_model_configuration

# No built-in Google registration is non-thinking any more (gemini-3-flash-
# preview always thinks), so a non-thinking Google record is synthesized, as a
# models.json override would produce it.
_NON_THINKING_GOOGLE = "non_thinking_google"


def _info(alias):
  if alias != _NON_THINKING_GOOGLE:
    return get_model_configuration(alias)
  return dataclasses.replace(
      get_model_configuration("gemini_3_flash"),
      supports_thinking=False,
      thinking_level=None,
      thinking_efforts=None,
      replay_reasoning=False,
  )


# Verbatim from agent/transports/chat_completions.py, hermes-agent 0.15.1
# (multiverse-hermes image), lines 22-99.
_UPSTREAM_BUILDER = '''from typing import Any, Dict


def _build_gemini_thinking_config(model: str, reasoning_config: dict | None) -> dict | None:
    """Translate Hermes/OpenRouter-style reasoning config to Gemini thinkingConfig."""
    if reasoning_config is None or not isinstance(reasoning_config, dict):
        return None

    normalized_model = (model or "").strip().lower()
    if normalized_model.startswith("google/"):
        normalized_model = normalized_model.split("/", 1)[1]

    # ``thinking_config`` is a Gemini-only request parameter. The same
    # ``gemini`` provider also serves Gemma (and historically PaLM/Bard);
    # those reject the field with HTTP 400 "Unknown name 'thinking_config':
    # Cannot find field" — including the polite ``{"includeThoughts": False}``
    # form. Omit the field entirely on non-Gemini models. (#17426)
    if not normalized_model.startswith("gemini"):
        return None

    if reasoning_config.get("enabled") is False:
        # Gemini can hide thought parts even when internal thinking still
        # happens; omit thinkingLevel to avoid model-specific validation quirks.
        return {"includeThoughts": False}

    effort = str(reasoning_config.get("effort", "medium") or "medium").strip().lower()
    if effort == "none":
        return {"includeThoughts": False}

    thinking_config: Dict[str, Any] = {"includeThoughts": True}

    # Gemini 2.5 accepts thinkingBudget; don't guess a budget from Hermes'
    # coarse effort levels. ``includeThoughts`` alone is enough to surface
    # thought parts without risking request validation errors.
    if normalized_model.startswith("gemini-2.5-"):
        return thinking_config

    if effort not in {"minimal", "low", "medium", "high", "xhigh"}:
        effort = "medium"

    # Gemini 3 Flash documents low/medium/high thinking levels; Gemini 3 Pro
    # is stricter (low/high). Clamp Hermes' wider effort set to what each
    # family accepts so we never forward an undocumented level verbatim.
    if normalized_model.startswith(("gemini-3", "gemini-3.1")):
        if "flash" in normalized_model:
            if effort in {"minimal", "low"}:
                thinking_config["thinkingLevel"] = "low"
            elif effort in {"high", "xhigh"}:
                thinking_config["thinkingLevel"] = "high"
            else:
                thinking_config["thinkingLevel"] = "medium"
        elif "pro" in normalized_model:
            thinking_config["thinkingLevel"] = (
                "high" if effort in {"high", "xhigh"} else "low"
            )

    return thinking_config




def _snake_case_gemini_thinking_config(config: dict | None) -> dict | None:
    """Convert Gemini thinking config keys to the OpenAI-compat field names."""
    if not isinstance(config, dict) or not config:
        return None

    translated: Dict[str, Any] = {}
    if isinstance(config.get("includeThoughts"), bool):
        translated["include_thoughts"] = config["includeThoughts"]
    if isinstance(config.get("thinkingLevel"), str) and config["thinkingLevel"].strip():
        translated["thinking_level"] = config["thinkingLevel"].strip().lower()
    if isinstance(config.get("thinkingBudget"), (int, float)):
        translated["thinking_budget"] = int(config["thinkingBudget"])
    return translated or None


def _is_gemini_openai_compat_base_url(base_url: Any) -> bool:
    normalized = str(base_url or "").strip().rstrip("/").lower()
    if not normalized:
        return False
    if "generativelanguage.googleapis.com" not in normalized:
        return False
    return normalized.endswith("/openai")
'''


def _install(tmp_path, monkeypatch, levels=None, source=_UPSTREAM_BUILDER):
  """Install the patch on a fresh upstream builder under a given policy."""
  from importlib.util import module_from_spec
  from importlib.util import spec_from_file_location

  policy = dict(model_policy._POLICY)
  policy.pop("google_thinking_levels", None)
  if levels is not None:
    policy["google_thinking_levels"] = levels
  monkeypatch.setattr(model_policy, "_POLICY", model_policy._validate(policy))
  upstream_file = tmp_path / "chat_completions.py"
  upstream_file.write_text(source, encoding="utf-8")
  spec = spec_from_file_location(
      "agent.transports.chat_completions", upstream_file
  )
  chat_completions = module_from_spec(spec)
  spec.loader.exec_module(chat_completions)
  transports = types.ModuleType("agent.transports")
  transports.chat_completions = chat_completions
  agent = types.ModuleType("agent")
  agent.__path__ = []
  agent.transports = transports
  monkeypatch.setitem(sys.modules, "agent", agent)
  monkeypatch.setitem(sys.modules, "agent.transports", transports)
  monkeypatch.setitem(
      sys.modules, "agent.transports.chat_completions", chat_completions
  )
  # A hermetic stand-in for the direct-call helper the patch also wraps.
  terminal_outcome = types.ModuleType(
      "multiverse_hermes_patches.terminal_outcome"
  )
  terminal_outcome.invoke_captured_agent_provider_call = lambda *a, **k: None
  package = types.ModuleType("multiverse_hermes_patches")
  package.__path__ = []
  package.terminal_outcome = terminal_outcome
  monkeypatch.setitem(sys.modules, "multiverse_hermes_patches", package)
  monkeypatch.setitem(
      sys.modules,
      "multiverse_hermes_patches.terminal_outcome",
      terminal_outcome,
  )
  original = getattr(chat_completions, "_build_gemini_thinking_config", None)
  gemini_thinking_level.install()
  return chat_completions, original


def _config(effort):
  return {"effort": effort, "enabled": True}


@pytest.mark.parametrize(
    "model", ["gemini-4-argon", "google/gemini-4-argon", "gemini-9-test"]
)
@pytest.mark.parametrize("level", ["low", "medium", "high"])
@pytest.mark.parametrize("effort", ["high", "medium", "minimal", None])
def test_declared_model_gets_declared_level(
    tmp_path, monkeypatch, model, level, effort
):
  levels = {model.removeprefix("google/"): level}
  cc, _ = _install(tmp_path, monkeypatch, levels)
  assert cc._build_gemini_thinking_config(model, _config(effort)) == {
      "includeThoughts": True,
      "thinkingLevel": level,
  }


def test_declared_level_replaces_name_based_level(tmp_path, monkeypatch):
  cc, original = _install(
      tmp_path,
      monkeypatch,
      {"gemini-3.8-flash": "low", "gemini-3.1-pro-preview": "medium"},
  )
  assert original("gemini-3.8-flash", _config("high"))["thinkingLevel"] == (
      "high"
  )
  assert cc._build_gemini_thinking_config(
      "gemini-3.8-flash", _config("high")
  ) == {"includeThoughts": True, "thinkingLevel": "low"}
  assert (
      original("gemini-3.1-pro-preview", _config("medium"))["thinkingLevel"]
      == "low"
  )
  assert cc._build_gemini_thinking_config(
      "gemini-3.1-pro-preview", _config("medium")
  ) == {"includeThoughts": True, "thinkingLevel": "medium"}


@pytest.mark.parametrize(
    "model,config",
    [
        # Not declared by the registry: upstream behaviour, name rules and all.
        ("gemini-4-argon", _config("high")),
        ("gemini-9-test", _config("low")),
        ("gemini-3.8-flash", _config("medium")),
        ("gemini-3.1-pro-preview", _config("medium")),
        ("gemini-2.5-pro", _config("high")),
        # Declared, but Hermes does not request thoughts.
        ("gemini-declared", {"effort": "high", "enabled": False}),
        ("gemini-declared", _config("none")),
        ("gemini-declared", None),
        ("gemini-declared", "high"),
        # Gemma never gets a thinkingConfig, even if declared.
        ("gemma-declared", _config("high")),
    ],
)
def test_other_paths_match_upstream(tmp_path, monkeypatch, model, config):
  cc, original = _install(
      tmp_path,
      monkeypatch,
      {"gemini-declared": "high", "gemma-declared": "high"},
  )
  assert cc._build_gemini_thinking_config(model, config) == original(
      model, config
  )


def test_install_is_idempotent(tmp_path, monkeypatch):
  cc, original = _install(tmp_path, monkeypatch, {})
  installed = cc._build_gemini_thinking_config
  assert installed is not original
  assert installed.__wrapped__ is original
  assert cc._multiverse_gemini_thinking_level_installed is True
  gemini_thinking_level.install()
  assert cc._build_gemini_thinking_config is installed


@pytest.mark.parametrize(
    "drift",
    [
        lambda s: s.replace(
            "reasoning_config: dict | None)", "reasoning_config, *, extra=None)"
        ),
        lambda s: s.replace(
            'if not normalized_model.startswith("gemini"):',
            'if "gemma" in normalized_model:',
        ),
        lambda s: s.replace(
            'if reasoning_config.get("enabled") is False:',
            "if not reasoning_config.get('enabled', True):",
        ),
        lambda s: s.replace("_build_gemini_thinking_config", "_renamed"),
    ],
)
def test_upstream_drift_refuses_startup(tmp_path, monkeypatch, drift):
  drifted = drift(_UPSTREAM_BUILDER)
  assert drifted != _UPSTREAM_BUILDER
  with pytest.raises(SystemExit, match="gemini_thinking_level.py"):
    _install(tmp_path, monkeypatch, {}, drifted)


@pytest.mark.parametrize(
    "levels",
    [
        {"gemini-4-argon": "xhigh"},
        {"gemini-4-argon": "HIGH"},
        {"": "high"},
        ["gemini-4-argon"],
    ],
)
def test_policy_rejects_invalid_levels(levels):
  policy = {**model_policy._POLICY, "google_thinking_levels": levels}
  with pytest.raises(ValueError, match="google_thinking_levels"):
    model_policy._validate(policy)


@pytest.mark.parametrize(
    "alias,effort,expected",
    [
        ("gemini_4_argon", None, "high"),
        ("gemini_4_argon", "medium", "medium"),
        ("gemini_4_argon", "passthrough", None),
        ("gemini_4_argon", "disabled", None),
        # Thinking Google models that allow sampling get a level too.
        ("gemini_3_1_pro_high", None, "high"),
        ("gemini_3_1_pro_low", None, "low"),
        # Levels on the declared ladder pass unchanged.
        ("gemini_3_6_flash", "low", "low"),
        ("gemini_3_5_flash", None, "high"),
        # Not declared thinking-capable.
        (_NON_THINKING_GOOGLE, None, None),
    ],
)
def test_backend_declares_level_from_registry(alias, effort, expected):
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort

  info = _info(alias)
  selected = normalize_hermes_reasoning_effort(effort, info)
  assert declared_gemini_thinking_level(info, selected) == expected
  config = build_hermes_config(
      model=f"google/{info.name}",
      mcp_url="http://localhost/sse",
      model_info=info,
      reasoning_effort=effort,
  )
  compression = config["auxiliary"]["compression"]
  if expected is None:
    assert "extra_body" not in compression
  else:
    assert compression["extra_body"] == {
        "thinking_config": {"includeThoughts": True, "thinkingLevel": expected}
    }


@pytest.mark.parametrize("effort", ["minimal", "xhigh", "max"])
def test_effort_outside_the_default_ladder_is_refused_not_remapped(effort):
  # minimal is never sent as "low", nor xhigh/max as "high".
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort

  # Built-in files always declare a ladder; a record without one (a
  # models.json override) keeps the default low/medium/high ladder.
  info = dataclasses.replace(
      get_model_configuration("gemini_3_5_flash"),
      thinking_efforts=None,
  )
  with pytest.raises(ValueError, match="outside the default effort ladder"):
    normalize_hermes_reasoning_effort(effort, info)


def test_declared_minimal_level_is_accepted_and_sent_verbatim():
  # A ladder that declares minimal must reach Gemini unchanged.
  import dataclasses

  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort

  info = dataclasses.replace(
      get_model_configuration("gemini_3_8_flash"),
      thinking_efforts=("minimal", "low", "medium", "high"),
      thinking_level="MINIMAL",
  )
  selected = normalize_hermes_reasoning_effort(None, info)
  assert declared_gemini_thinking_level(info, selected) == "minimal"
  model_policy._validate(
      {**model_policy._POLICY, "google_thinking_levels": {info.name: selected}}
  )


def test_non_thinking_model_gets_no_thinking_config(monkeypatch):
  # Upstream sends {"includeThoughts": False} for disabled reasoning.
  monkeypatch.setattr(
      model_policy,
      "_POLICY",
      {
          **model_policy._POLICY,
          "non_thinking_models": ["gemini-3-flash-preview"],
      },
  )
  wrapped = gemini_thinking_level._with_declared_level(
      lambda model, reasoning_config: {"includeThoughts": False}
  )
  assert wrapped("gemini-3-flash-preview", {"enabled": False}) is None
  assert wrapped("gemini-3.8-flash", {"enabled": False}) == {
      "includeThoughts": False
  }


def test_hermes_policy_marks_only_a_selected_non_thinking_model():
  from multiverse.model_registry.harness_artifacts import build_hermes_policy

  standard = build_hermes_policy(selected_model=_info(_NON_THINKING_GOOGLE))
  thinking = build_hermes_policy(
      selected_model=get_model_configuration("gemini_3_flash")
  )
  assert standard["non_thinking_models"] == ["gemini-3-flash-preview"]
  assert "non_thinking_models" not in thinking
  model_policy._validate(standard)


def test_non_google_thinking_model_declares_no_gemini_level():
  info = get_model_configuration("claude_opus_5_5")
  assert declared_gemini_thinking_level(info, "high") is None


@pytest.mark.parametrize(
    "alias,expected",
    [
        ("gemini_4_argon", {"gemini-4-argon": "high"}),
        ("gemini_3_1_pro_low", {"gemini-3.1-pro-preview": "low"}),
        (_NON_THINKING_GOOGLE, None),
    ],
)
@patch("multiverse.harnesses.hermes.backend.subprocess.run")
def test_container_policy_carries_selected_level(mock_run, alias, expected):
  mock_run.return_value = MagicMock(returncode=0, stdout=b"", stderr=b"")
  info = _info(alias)
  with tempfile.TemporaryDirectory() as profile_dir:
    setup_hermes_container(
        container_name="hermes-gemini-level",
        profile_dir=profile_dir,
        mcp_url="http://localhost:7019/sse",
        model=f"google/{info.name}",
        model_info=info,
    )
    config = yaml.safe_load(
        Path(profile_dir, "config.yaml").read_text(encoding="utf-8")
    )
  argv = mock_run.call_args.args[0]
  policy = json.loads(
      next(
          value.split("=", 1)[1]
          for value in argv
          if value.startswith("MULTIVERSE_HERMES_MODEL_POLICY=")
      )
  )
  assert policy.get("google_thinking_levels") == expected
  assert model_policy._validate(policy) is policy
  if expected is not None:
    # Hermes sees the same bare name the policy is keyed by.
    assert config["model"]["default"] in expected
