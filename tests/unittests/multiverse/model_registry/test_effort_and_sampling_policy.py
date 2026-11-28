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

"""One registry-owned effort and sampling policy, the same on every harness.

Efforts outside a model's ladder are refused when it is selected, never
remapped. Sampling is the registry temperature, or none for a no-sampling
model and for any Anthropic request with thinking enabled. A registered model
that does not declare thinking gets no thinking configuration anywhere.
"""

import dataclasses
import json
from unittest.mock import patch

from multiverse_hermes_patches import model_policy
from multiverse_hermes_patches import sampling_policy
import pytest

from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort
from multiverse.harnesses.opencode.backend import build_opencode_config
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import selected_thinking_effort
from multiverse.utils.model_utils import make_litellm_reasoning_kwargs
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
from multiverse.utils.model_utils import make_openhands_reasoning_config

_THINKING = sorted(
    (alias.value, info)
    for alias, info in ModelConfig.MODEL_CONFIGS.items()
    if info.supports_thinking and info.transport != "vllm"
)


def _ref(info):
  return f"{info.provider}/{info.name}"


def _registration(tmp_path, data):
  path = tmp_path / f"{data['alias']}.json"
  path.write_text(json.dumps(data))
  return _load_model_registrations(tmp_path, paths=[path])


def _example_info(filename):
  """The record of one file in configs/examples/."""
  path = MODEL_CONFIG_DIR / "examples" / filename
  ((_, registration),) = _load_model_registrations(path.parent, paths=[path])
  return registration.to_model_info()


def _manual_budget_document(alias, *, effort=False):
  """The Haiku 4.5 file under another alias: a token budget and no effort.

  With ``effort`` the document describes Opus 4.5, the manual-budget model
  that accepts an effort alongside its budget.
  """
  data = json.loads(
      (MODEL_CONFIG_DIR / "claude-haiku-4-5-20251001.json").read_text()
  )
  data.pop("variants", None)
  data["alias"] = alias
  if effort:
    data["name"] = "claude-opus-4-5-20251101"
    data["capabilities"]["thinking_effort_with_manual_budget"] = True
  return data


def _half_temperature_info(tmp_path):
  """A non-thinking OpenAI model that declares temperature 0.5."""
  data = json.loads(
      (MODEL_CONFIG_DIR / "examples" / "openai-standard.json").read_text()
  )
  data["alias"] = "half_temperature"
  data["generation"] = {"default_temperature": 0.5}
  ((_, registration),) = _registration(tmp_path, data)
  return registration.to_model_info()


@pytest.mark.parametrize(
    "alias,info", _THINKING, ids=[alias for alias, _ in _THINKING]
)
def test_every_registered_level_is_accepted_by_every_harness(alias, info):
  """A config-declared effort must never be refused, on any harness."""
  # Manual-budget Claude without effort support declares no level; Hermes
  # then only enables thinking and the request carries the budget.
  selected = (
      selected_thinking_effort(info.thinking_level)
      if info.thinking_level is not None
      else "high"
  )
  make_openhands_reasoning_config(_ref(info), model_info=info)
  make_openhands_chat_reasoning_overrides(_ref(info), model_info=info)
  make_opencode_reasoning_options(_ref(info), model_info=info)
  make_litellm_reasoning_kwargs(_ref(info), model_info=info)
  assert normalize_hermes_reasoning_effort(None, info) == selected


@pytest.mark.parametrize(
    "alias,effort",
    [
        ("gemini_4_argon", "MINIMAL"),
        ("gemini_4_argon", "XHIGH"),
        ("gpt_6_1_sol", "MINIMAL"),
        # No declared ladder: the default is low/medium/high, so XHIGH is
        # refused instead of being sent to Gemini or remapped by Hermes.
        ("gemini_3_1_pro_high", "XHIGH"),
        ("claude_opus_4_6", "MINIMAL"),
    ],
)
def test_out_of_ladder_selection_is_refused_before_any_harness(alias, effort):
  info = get_model_configuration(alias)
  with pytest.raises(ValueError, match="outside the .*ladder"):
    dataclasses.replace(info, thinking_level=effort)


def test_manual_budget_claude_refuses_an_effort_it_would_ignore(tmp_path):
  # Haiku 4.5 takes a thinking budget only, so an effort is refused instead
  # of being silently dropped.
  import types

  from multiverse.benchmark import runner

  info = get_model_configuration("claude_haiku_4_5")
  with pytest.raises(ValueError, match="manual_budget"):
    dataclasses.replace(info, thinking_level="LOW")
  plan = types.SimpleNamespace(
      harness="hermes", action_models=("claude_haiku_4_5",)
  )
  with pytest.raises(ValueError, match="manual_budget"):
    runner._validate_reasoning_effort_override(
        plan, {"MULTIVERSE_REASONING_EFFORT": "low"}
    )
  # Opus 4.5 accepts effort alongside its budget.
  ((_, registration),) = _registration(
      tmp_path, _manual_budget_document("manual_effort", effort=True)
  )
  opus = registration.to_model_info()
  assert opus.thinking_contract == "manual_budget"
  assert normalize_hermes_reasoning_effort("low", opus) == "low"


@pytest.mark.parametrize("alias", [alias for alias, _ in _THINKING])
def test_hermes_effort_normalization_is_idempotent(alias):
  # The launcher normalizes, then passes the result to build_hermes_config,
  # which normalizes again. The second pass must accept the first result for
  # every thinking model, including the manual-budget Haiku 4.5.
  info = get_model_configuration(alias)
  once = normalize_hermes_reasoning_effort(None, info)
  assert normalize_hermes_reasoning_effort(once, info) == once


def test_request_temperature_is_the_single_sampling_decision(tmp_path):
  assert get_model_configuration("kimi_k3").request_temperature() == 1.0
  assert _half_temperature_info(tmp_path).request_temperature() == 0.5
  assert get_model_configuration("gpt_6_1_sol").request_temperature() is None
  # Sampling-capable Claude, but thinking is enabled on every harness.
  opus = get_model_configuration("claude_opus_4_6")
  assert opus.supports_sampling and opus.request_temperature() is None
  non_thinking_claude = ModelInfo(
      name="claude-x", provider="anthropic", api_key_env="x"
  )
  assert non_thinking_claude.request_temperature() == 1.0


def test_sampling_model_must_declare_a_temperature(tmp_path):
  data = json.loads((MODEL_CONFIG_DIR / "kimi-k3.json").read_text())
  data.pop("variants", None)
  data["alias"] = "null_temperature"
  data.setdefault("generation", {})["default_temperature"] = None
  with pytest.raises(ValueError, match="sends default_temperature"):
    _registration(tmp_path, data)


def test_current_claude_4x_configs_keep_declared_sampling():
  for alias in (
      "claude_opus_4_6",
      "claude_haiku_4_5",
  ):
    assert get_model_configuration(alias).supports_sampling is True


@pytest.mark.parametrize(
    "alias", ["example_openai_standard", "openrouter_claude_haiku_4_5"]
)
def test_registered_non_thinking_models_get_no_thinking_anywhere(alias):
  # OpenHands sends no reasoning_effort to non-thinking registrations. There
  # is no non-thinking Google registration to cover here. The OpenAI record
  # is the one of configs/examples/openai-standard.json.
  info = (
      _example_info("openai-standard.json")
      if alias == "example_openai_standard"
      else get_model_configuration(alias)
  )
  assert not info.supports_thinking
  oh = make_openhands_reasoning_config(_ref(info), model_info=info)
  assert oh.get("reasoning_effort") is None
  assert oh.get("extended_thinking_budget", 0) == 0
  assert "thinking" not in make_openhands_chat_reasoning_overrides(
      _ref(info), model_info=info
  )
  assert make_opencode_reasoning_options(_ref(info), model_info=info) == {}
  assert make_litellm_reasoning_kwargs(_ref(info), model_info=info) == {}
  assert selected_opencode_catalog_row(info)["reasoning"] is False
  assert normalize_hermes_reasoning_effort(None, info) == "disabled"


def test_opencode_non_thinking_selected_row_and_sampling():
  info = _example_info("openai-standard.json")
  assert info.provider == "openai"
  assert not info.supports_thinking
  config = build_opencode_config(
      model=_ref(info), mcp_url="http://127.0.0.1:1/mcp", model_info=info
  )
  row = config["provider"]["openai"]["models"][info.name]
  assert row["reasoning"] is False
  assert "options" not in row or "thinkingConfig" not in row["options"]
  [[_, plugin]] = config["plugin"]
  assert plugin["sampling"] == {"temperature": 1.0}


def test_hermes_policy_carries_registry_sampling_for_the_selected_model(
    tmp_path,
):
  for info, expected in (
      (get_model_configuration("kimi_k3"), 1.0),
      (_half_temperature_info(tmp_path), 0.5),
      (get_model_configuration("gemini_3_8_flash"), None),
      (get_model_configuration("claude_opus_4_6"), None),
  ):
    policy = build_hermes_policy(selected_model=info)
    assert policy["model_sampling"] == {info.name: expected}
    model_policy._validate(policy)
  assert "model_sampling" not in build_hermes_policy()


def _with_sampling(monkeypatch, sampling):
  monkeypatch.setattr(
      model_policy,
      "_POLICY",
      {**model_policy._POLICY, "model_sampling": sampling},
  )


def test_hermes_sampling_patch_sets_or_strips_sampling(monkeypatch):
  _with_sampling(monkeypatch, {"moonshotai/kimi-k3": 1.0, "gpt-6.1-sol": None})
  kimi = sampling_policy.apply_declared_sampling(
      "moonshotai/kimi-k3", {"model": "m", "extra_body": {"top_k": 5}}
  )
  assert kimi == {"model": "m", "extra_body": {}, "temperature": 1.0}
  gpt = sampling_policy.apply_declared_sampling(
      "gpt-6.1-sol", {"temperature": 1, "top_p": 0.9}
  )
  assert gpt == {}
  # Undeclared models keep Hermes' own request.
  other = sampling_policy.apply_declared_sampling("other", {"temperature": 0.3})
  assert other == {"temperature": 0.3}


def test_hermes_sampling_patch_installs_on_both_request_paths(monkeypatch):
  import sys
  import types

  omit = object()
  aux = types.ModuleType("agent.auxiliary_client")
  aux.OMIT_TEMPERATURE = omit
  aux._fixed_temperature_for_model = lambda model, base_url=None: omit
  helpers = types.ModuleType("agent.chat_completion_helpers")
  helpers.build_api_kwargs = lambda agent, messages: {"temperature": 0.7}
  package = types.ModuleType("agent")
  package.auxiliary_client = aux
  package.chat_completion_helpers = helpers
  monkeypatch.setitem(sys.modules, "agent", package)
  monkeypatch.setitem(sys.modules, "agent.auxiliary_client", aux)
  monkeypatch.setitem(sys.modules, "agent.chat_completion_helpers", helpers)
  _with_sampling(monkeypatch, {"moonshotai/kimi-k3": 1.0, "gpt-6.1-sol": None})

  sampling_policy.install()

  kimi_agent = types.SimpleNamespace(model="moonshotai/kimi-k3")
  assert helpers.build_api_kwargs(kimi_agent, []) == {"temperature": 1.0}
  # Unpatched Hermes omits temperature for any Kimi name; with the patch
  # installed the registry decides.
  assert aux._fixed_temperature_for_model("moonshotai/kimi-k3") == 1.0
  assert aux._fixed_temperature_for_model("gpt-6.1-sol") is omit
  assert aux._multiverse_sampling_policy_installed is True


def test_openrouter_native_client_omits_null_temperature():
  # A no-sampling OpenRouter model sends no "temperature" key, not a null.
  from multiverse.providers.openrouter_client import OpenRouterClient

  info = get_model_configuration("deepseek_v4_1_flash")
  assert info.request_temperature() is None
  client = OpenRouterClient(
      model_name=info.name,
      temperature=info.request_temperature(),
      api_keys=["k"],
      supports_thinking=True,
      thinking_level=info.thinking_level,
      model_info=info,
  )
  captured = {}

  class _Stop(Exception):
    pass

  def _create(**kwargs):
    captured.update(kwargs)
    raise _Stop

  sdk = types_namespace(create=_create)
  from multiverse.providers.messages import HumanMessage

  with (
      patch.object(client, "_snapshot_client_and_key", return_value=(sdk, "k")),
      patch.object(client, "_handle_key_failure"),
  ):
    with pytest.raises(_Stop):
      client.invoke([HumanMessage(content="hi")])
  assert "temperature" not in captured
  assert captured["model"] == info.name


def types_namespace(*, create):
  import types

  return types.SimpleNamespace(
      chat=types.SimpleNamespace(
          completions=types.SimpleNamespace(create=create)
      )
  )


def test_configuration_without_a_level_reasons_at_the_default_effort(tmp_path):
  # A configuration file that states no level takes the default, high. The
  # level is then a declared fact of the record, the same on every path: it
  # is never left to a harness or to the provider.
  data = json.loads((MODEL_CONFIG_DIR / "kimi-k3.json").read_text())
  data.pop("variants", None)
  data["alias"] = "no_level"
  assert "thinking_level" not in data.get("generation", {})
  ((_, registration),) = _registration(tmp_path, data)
  assert registration.to_model_info().thinking_level == "HIGH"


def test_a_null_level_is_rejected(tmp_path):
  # Null is not an effort, and it does not select the default.
  data = json.loads((MODEL_CONFIG_DIR / "kimi-k3.json").read_text())
  data.pop("variants", None)
  data["alias"] = "null_level"
  data["generation"] = {"thinking_level": None}
  with pytest.raises(
      ValueError, match="must declare generation.thinking_level"
  ):
    _registration(tmp_path, data)


def test_manual_budget_claude_sends_no_level_but_its_effort_variant_does(
    tmp_path,
):
  haiku = _manual_budget_document("manual_no_level")
  assert "thinking_level" not in haiku["generation"]
  ((_, registration),) = _registration(tmp_path, haiku)
  assert registration.to_model_info().thinking_level is None
  # Opus 4.5 takes a budget and an effort; the effort defaults like any other.
  opus = _manual_budget_document("manual_effort_no_level", effort=True)
  assert "thinking_level" not in opus["generation"]
  ((_, registration),) = _registration(tmp_path, opus)
  assert registration.to_model_info().thinking_level == "HIGH"


def _local_records(tmp_path, monkeypatch, records):
  from multiverse.model_registry import model_config

  path = tmp_path / "models.json"
  path.write_text(json.dumps(records))
  monkeypatch.setattr(model_config, "MODELS_JSON_PATH", path)
  monkeypatch.delenv(model_config.MODEL_CATALOG_SNAPSHOT_ENV, raising=False)
  get_model_configuration.cache_clear()


def test_models_json_entry_of_an_api_provider_gets_the_default_settings(
    tmp_path, monkeypatch
):
  """A local record states what differs from the default settings file, as
  a configuration file does: one that only caps the output keeps the
  reasoning of the model."""
  _local_records(
      tmp_path,
      monkeypatch,
      {
          "local": {"provider": "openai", "supports_thinking": True},
          "openai/capped": {"max_tokens": 8000},
          "anthropic/capped": {"max_tokens": 8000},
          "openai/plain": {"supports_thinking": False},
          "google/cooler": {"default_temperature": 0.2},
      },
  )
  try:
    assert get_model_configuration("local").thinking_level == "HIGH"
    capped = get_model_configuration("openai/capped")
    assert capped.max_tokens == 8000
    assert capped.supports_thinking is True
    assert capped.thinking_level == "HIGH"
    assert capped.thinking_efforts == ("low", "medium", "high")
    assert capped.responses_reasoning_replay is True
    assert capped.request_temperature() == 1.0
    assert get_model_configuration("anthropic/capped").thinking_contract == (
        "adaptive"
    )
    plain = get_model_configuration("openai/plain")
    assert plain.supports_thinking is False
    assert plain.thinking_level is None
    assert plain.responses_reasoning_replay is False
    cooler = get_model_configuration("google/cooler")
    assert cooler.request_temperature() == 0.2
    assert cooler.thinking_level == "HIGH"
  finally:
    get_model_configuration.cache_clear()


def test_models_json_thinking_entry_of_another_transport_states_its_level(
    tmp_path, monkeypatch
):
  """The default settings file holds for the four API providers. A record
  that is sent through LiteLLM states its own level."""
  _local_records(
      tmp_path,
      monkeypatch,
      {"local": {"provider": "mistral", "supports_thinking": True}},
  )
  try:
    with pytest.raises(ValueError, match="must declare thinking_level"):
      get_model_configuration("local")
  finally:
    get_model_configuration.cache_clear()


def test_no_harness_invents_a_level_for_an_undeclared_thinking_record():
  # Bypassing validation (as a stale object would) must fail, not run high.
  info = get_model_configuration("kimi_k3")
  object.__setattr__(info := dataclasses.replace(info), "thinking_level", None)
  with pytest.raises(ValueError, match="no thinking_level is declared"):
    make_opencode_reasoning_options(_ref(info), model_info=info)
  with pytest.raises(ValueError, match="no thinking_level is declared"):
    make_litellm_reasoning_kwargs(_ref(info), model_info=info)
  with pytest.raises(ValueError, match="must declare thinking_level"):
    normalize_hermes_reasoning_effort(None, info)
