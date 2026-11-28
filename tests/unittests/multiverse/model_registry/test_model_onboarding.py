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

"""Onboard unknown IDs through ordinary shared JSON and inspect real adapters."""

import importlib.util
import json
import subprocess
import sys
from types import ModuleType
from unittest.mock import patch

import pytest

from multiverse.credentials.views import LOCAL_VLLM_BASE_SETTING
from multiverse.model_registry.harness_artifacts import build_hermes_policy
from multiverse.model_registry.harness_artifacts import build_model_policy
from multiverse.model_registry.harness_artifacts import selected_opencode_catalog_row
from multiverse.model_registry.model_config import _bind_vllm_route
from multiverse.model_registry.model_config import _load_model_registrations
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import Model
from multiverse.model_registry.model_config import MODEL_CONFIG_DIR
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import ModelRegistration
from multiverse.model_registry.shared_settings import ModelCapabilities
from multiverse.model_registry.shared_settings import ModelGeneration
from multiverse.providers.model_factory import ModelFactory
from multiverse.utils.model_utils import make_opencode_reasoning_options
from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides

ROOT = MODEL_CONFIG_DIR.parents[2]
EXAMPLES = MODEL_CONFIG_DIR / "examples"
CHECKER = ROOT / "tools/validate_model_config.py"


def load(path):
  return _load_model_registrations(path.parent, paths=[path])


def test_installed_variants_do_not_break_unrelated_launches(
    tmp_path, monkeypatch
):
  from multiverse.model_registry.harness_artifacts import build_opencode_catalog

  document = json.loads((EXAMPLES / "openai-standard.json").read_text())
  document["variants"] = {
      "example_smaller": {"capabilities": {"max_output_tokens": 8000}}
  }
  path = tmp_path / "candidate.json"
  path.write_text(json.dumps(document))
  primary, variant = [r.to_model_info() for _, r in load(path)]
  registry = dict(ModelConfig.MODEL_CONFIGS)
  registry.update(primary=primary, variant=variant)
  monkeypatch.setattr(ModelConfig, "MODEL_CONFIGS", registry)
  for selected, expected in (
      (get_model_configuration("gpt_5_4"), primary.max_tokens),
      (primary, primary.max_tokens),
      (variant, 8000),
  ):
    policy = build_model_policy(selected_model=selected)
    assert policy["models"][primary.name]["maxTokens"] == expected
    catalog = build_opencode_catalog(selected_model=selected)
    assert (
        catalog["openai"]["models"][primary.name]["limit"]["output"] == expected
    )


@pytest.mark.parametrize("prefix", ["", "litellm/"])
@pytest.mark.parametrize(
    "wire, alias",
    [
        ("google/gemini-3.1-pro-preview", "gemini_3_1_pro_high"),
        ("anthropic/claude-opus-4-6", "claude_opus_4_6"),
    ],
)
def test_qualified_multi_alias_models_keep_primary_contract(
    prefix, wire, alias
):
  primary = get_model_configuration(alias)
  selected = get_model_configuration(prefix + wire)
  assert selected_opencode_catalog_row(
      selected
  ) == selected_opencode_catalog_row(primary)
  assert selected.thinking_level == primary.thinking_level
  assert selected.betas == primary.betas


@pytest.mark.parametrize("prefix", ["", "litellm/"])
def test_qualified_reference_does_not_take_the_betas_of_a_variant(
    prefix, tmp_path, monkeypatch
):
  # No built-in configuration has a variant that adds a beta header, so the
  # test registers one: Sonnet 4.5 with a variant for the 1M-token context.
  document = {
      "alias": "manual_budget_primary",
      "name": "claude-sonnet-4-5-20250929",
      "provider": "anthropic",
      "capabilities": {
          "context_window": 200000,
          "max_output_tokens": 64000,
          "thinking_contract": "manual_budget",
      },
      "generation": {"thinking_budget_tokens": 48000},
      "variants": {
          "manual_budget_1m": {
              "generation": {"betas": ["context-1m-2025-08-07"]}
          }
      },
  }
  path = tmp_path / "candidate.json"
  path.write_text(json.dumps(document))
  primary, variant = [r.to_model_info() for _, r in load(path)]
  assert primary.betas is None
  assert list(variant.betas) == ["context-1m-2025-08-07"]
  registry = dict(ModelConfig.MODEL_CONFIGS)
  registry.update(primary=primary, variant=variant)
  monkeypatch.setattr(ModelConfig, "MODEL_CONFIGS", registry)
  get_model_configuration.cache_clear()
  try:
    selected = get_model_configuration(
        prefix + "anthropic/claude-sonnet-4-5-20250929"
    )
    assert selected_opencode_catalog_row(
        selected
    ) == selected_opencode_catalog_row(primary)
    assert selected.thinking_contract == "manual_budget"
    assert selected.thinking_level == primary.thinking_level
    assert selected.betas == primary.betas
  finally:
    get_model_configuration.cache_clear()


@pytest.mark.parametrize("alias", ["gpt_5_nano", "gpt_6_astra", "gpt_5_6_sol"])
def test_openclaw_policy_separates_context_and_input_limits(alias):
  info = get_model_configuration(alias)
  policy = build_model_policy(selected_model=info)["models"][info.name]
  assert policy["contextWindow"] == info.context_window
  assert policy["contextTokens"] == info.effective_max_input_tokens()


@pytest.mark.parametrize(
    "path", sorted(EXAMPLES.glob("*.json")), ids=lambda p: p.stem
)
def test_json_only_templates_reach_adapters_without_advanced(path, monkeypatch):
  assert "advanced" not in json.loads(path.read_text())
  for _, registration in load(path):
    info = registration.to_model_info()
    if info.transport == "vllm":
      info = _bind_vllm_route(info, "local")
      # The address of the run, as a worker finds it in its environment.
      assert info.api_base_env == LOCAL_VLLM_BASE_SETTING
      monkeypatch.setenv(LOCAL_VLLM_BASE_SETTING, "http://127.0.0.1:18789/v1")
    wire = f"{info.provider}/{info.name}"
    catalog = selected_opencode_catalog_row(info)
    assert catalog["limit"]["context"] == info.capabilities.context_window
    assert catalog["limit"]["output"] == info.capabilities.max_output_tokens
    with (
        patch("multiverse.providers.model_factory.OpenAIClient"),
        patch("multiverse.providers.model_factory.AnthropicClient"),
        patch("multiverse.providers.model_factory.GeminiClient"),
        patch("multiverse.providers.model_factory.OpenRouterClient"),
        patch("multiverse.providers.model_factory.LiteLLMClient"),
    ):
      ModelFactory._create_llm(info, ["offline-test"])
    policy = build_model_policy(selected_model=info)["models"].get(
        info.name.rsplit("/", 1)[-1], {}
    )
    if info.provider in {"anthropic", "google"}:
      assert policy["contextWindow"] == 200000
      assert policy["maxTokens"] == 32000
    if info.provider == "anthropic":
      contract = build_hermes_policy(selected_model=info)["model_contracts"][
          info.name
      ]
      assert contract["enabled"] == info.supports_thinking
      if info.supports_thinking:
        # IDs intentionally have no 'claude' prefix: provider/contract wins.
        options = make_opencode_reasoning_options(wire, model_info=info)
        overrides = make_openhands_chat_reasoning_overrides(
            wire, model_info=info
        )
        assert options["thinking"]["type"] == overrides["thinking"]["type"]
    if not info.supports_thinking:
      assert make_opencode_reasoning_options(wire, model_info=info) == {}
    if info.responses_reasoning_replay:
      options = make_opencode_reasoning_options(wire, model_info=info)
      assert options["include"] == ["reasoning.encrypted_content"]
      assert options["store"] is False
    if info.provider == "openrouter":
      assert info.litellm_reasoning_registration is True


def run_check(*args):
  result = subprocess.run(
      [sys.executable, str(CHECKER), *map(str, args), "--json"],
      cwd=ROOT,
      capture_output=True,
      text=True,
      timeout=40,
  )
  return result, json.loads(result.stdout)


def _write_google_with_low_variant(path):
  """The Google example with a ladder of its own and a second alias at the
  lower effort."""
  document = json.loads((EXAMPLES / "google.json").read_text())
  document["capabilities"]["thinking_efforts"] = ["low", "high"]
  document["variants"] = {
      "example_google_low": {"generation": {"thinking_level": "low"}}
  }
  path.write_text(json.dumps(document), encoding="utf-8")
  return path


def test_checker_candidate_variants_no_network_credentials_or_writes(tmp_path):
  path = _write_google_with_low_variant(tmp_path / "unrelated-filename.json")
  before = path.read_bytes()
  result, report = run_check("--file", path, "--harness", "opencode")
  assert result.returncode == 0, result.stderr
  assert {r["alias"] for r in report["models"]} == {
      "example_google",
      "example_google_low",
  }
  assert [
      r["harnesses"][0]["provider_options"]["thinkingConfig"]["thinkingLevel"]
      for r in report["models"]
  ] == ["high", "low"]
  assert path.read_bytes() == before
  assert list(tmp_path.iterdir()) == [path]
  _, repeat = run_check("--file", path, "--harness", "opencode")
  assert report == repeat


@pytest.mark.parametrize(
    "content, expected",
    [
        ('{"alias":', "JSON"),
        ('{"alias":"x","alias":"y"}', "duplicate"),
        (
            json.dumps({
                "alias": "x",
                "name": "x",
                "provider": "openai",
                "capabilities": {
                    "context_window": "bad",
                    "supports_thinking": False,
                    "supports_sampling": True,
                },
                "generation": {},
            }),
            "capabilities.context_window",
        ),
        (
            json.dumps({
                "alias": "gpt_5_4",
                "name": "different",
                "provider": "openai",
                "capabilities": {
                    "supports_thinking": False,
                    "supports_sampling": True,
                },
                "generation": {},
            }),
            "duplicate alias",
        ),
        (
            json.dumps({
                "alias": "other",
                "name": "gpt-5.4",
                "provider": "openai",
                "capabilities": {
                    "supports_thinking": False,
                    "supports_sampling": True,
                },
                "generation": {},
            }),
            "duplicate provider/model",
        ),
        (
            json.dumps({
                "alias": "x",
                "name": "x",
                "provider": "openai",
                "generation": {"api_mode": "unknown"},
            }),
            "generation.api_mode",
        ),
    ],
)
def test_checker_errors_are_structured(tmp_path, content, expected):
  path = tmp_path / "candidate.json"
  path.write_text(content)
  result, report = run_check("--file", path)
  assert result.returncode == 1
  assert report["errors"]
  if expected != "JSON":
    assert expected in report["errors"][0]
  assert str(path) in report["errors"][0]
  assert "Traceback" not in result.stderr


def test_checker_existing_file_is_not_a_duplicate():
  result, report = run_check(
      "--file", MODEL_CONFIG_DIR / "gpt-6-astra.json", "--harness", "opencode"
  )
  assert result.returncode == 0
  assert len(report["models"]) == 1


def test_checker_incomplete_limits_and_missing_prices(tmp_path):
  path = tmp_path / "unknown.json"
  path.write_text(
      json.dumps({
          "alias": "unknown_test_model",
          "name": "not-in-catalog",
          "provider": "openai",
          "capabilities": {
              "supports_thinking": False,
              "supports_sampling": True,
          },
          "generation": {},
      })
  )
  # The file is right for the built-in agent. What OpenCode needs in
  # addition is said, and is no error of a file that was not checked for it.
  result, report = run_check("--file", path)
  assert result.returncode == 0
  rows = {r["harness"]: r for r in report["models"][0]["harnesses"]}
  assert rows["opencode"]["status"] == "not_configured"
  assert "capabilities.context_window" in rows["opencode"]["error"]
  assert rows["openclaw"]["status"] == "external_verification_required"
  assert rows["llm_agent"]["status"] == "valid_local_configuration"
  assert "Pricing" in report["models"][0]["information"][0]

  # Checked for OpenCode, the same file is wrong.
  result, report = run_check("--file", path, "--harness", "opencode")
  assert result.returncode == 1
  (row,) = report["models"][0]["harnesses"]
  assert row["status"] == "configuration_error"
  assert "capabilities.context_window" in row["error"]


def test_checker_accepts_the_file_of_a_self_hosted_model_with_four_facts(
    tmp_path,
):
  path = tmp_path / "self-hosted.json"
  path.write_text(
      json.dumps({
          "alias": "self_hosted_test_model",
          "name": "self-hosted-test-model",
          "provider": "vllm",
          "deployment": {
              "repository": "thinkingmachines/Inkling-2-Mini",
              "max_model_len": 262144,
              "tool_call_parser": "inkling",
              "reasoning_parser": "inkling",
          },
      })
  )

  result, report = run_check("--file", path)

  assert result.returncode == 0
  rows = {r["harness"]: r for r in report["models"][0]["harnesses"]}
  assert rows["llm_agent"]["status"] != "configuration_error"
  assert rows["opencode"]["status"] == "not_configured"
  assert "capabilities.max_output_tokens" in rows["opencode"]["error"]


def test_checker_alias_and_native_cap_sources():
  result, report = run_check(
      "--model", "gemini_3_1_pro_high", "--harness", "opencode"
  )
  assert result.returncode == 0
  assert report["models"][0]["alias"] == "gemini_3_1_pro_high"
  assert report["models"][0]["generation"]["thinking_level"] == "high"
  _, report = run_check("--model", "gpt_5_6_sol", "--harness", "llm_agent")
  assert report["models"][0]["advertised_limits"]["max_output_tokens"] == 128000
  assert (
      report["models"][0]["harnesses"][0]["request_limits"]["output"] == 128000
  )


def test_checker_does_not_access_network_or_load_credentials(monkeypatch):
  spec = importlib.util.spec_from_file_location("check_model", CHECKER)
  checker = importlib.util.module_from_spec(spec)
  spec.loader.exec_module(checker)
  with (
      patch("socket.socket", side_effect=AssertionError("no network")),
      patch(
          "multiverse.model_registry.model_config.EnvConfig.load",
          side_effect=AssertionError("no credentials"),
      ),
  ):
    for path in EXAMPLES.glob("*.json"):
      for _, registration in load(path):
        result = checker.check_registration(
            path, registration, checker.HARNESSES
        )
        assert all(
            r["status"] != "configuration_error" for r in result["harnesses"]
        )


def test_checker_reports_both_deployment_forms_and_the_default_profile():
  result, report = run_check(
      "--file", EXAMPLES / "vllm-self-hosted.json", "--harness", "llm_agent"
  )
  assert result.returncode == 0, result.stderr
  row = report["models"][0]["harnesses"][0]
  # The local profile is the default, so the alias alone selects the model.
  assert row["selection"] == "example_self_hosted_model"
  assert row["deployment"] is None
  assert any("self-hosted recipe" in note for note in row["notes"])

  result, report = run_check(
      "--file",
      EXAMPLES / "vllm.json",
      "--harness",
      "llm_agent",
      "--vllm_profile",
      "hosted",
  )
  assert result.returncode == 0, result.stderr
  row = report["models"][0]["harnesses"][0]
  assert row["selection"] == "example_local_model --vllm_profile hosted"
  assert row["deployment"] == "example-local-model"
  assert not any("self-hosted recipe" in note for note in row["notes"])


def test_checker_routes_openai_through_responses_on_every_harness():
  for harness in ("llm_agent", "hermes", "openhands"):
    result, report = run_check(
        "--file", EXAMPLES / "openai-responses.json", "--harness", harness
    )
    assert result.returncode == 0, harness
    row = report["models"][0]["harnesses"][0]
    assert row["api_contract"] == "openai-responses", harness


def test_responses_replay_rejects_conflicting_advanced(tmp_path):
  record = json.loads((EXAMPLES / "openai-responses.json").read_text())
  record["advanced"] = {"opencode": {"options": {"store": True}}}
  path = tmp_path / "replay.json"
  path.write_text(json.dumps(record))
  with pytest.raises(ValueError, match="responses_reasoning_replay"):
    load(path)


@pytest.mark.parametrize("explicit_template", [False, True])
@pytest.mark.parametrize("api", ["openai-completions", "openai-responses"])
def test_openai_json_requires_responses_in_openclaw(
    tmp_path, explicit_template, api
):
  record = json.loads((EXAMPLES / "openai-responses.json").read_text())
  gateway = {"api": api}
  if explicit_template:
    gateway["gateway_template"] = "gpt-5.2"
  record["advanced"] = {"openclaw": gateway}
  path = tmp_path / "openclaw-api.json"
  path.write_text(json.dumps(record))

  if api == "openai-completions":
    with pytest.raises(
        ValueError, match="api 'openai-completions' is not supported"
    ):
      load(path)
  else:
    for _, registration in load(path):
      info = registration.to_model_info()
      policy = build_model_policy(selected_model=info)
      assert policy["models"][info.name]["api"] == "openai-responses"


def test_derived_records_are_isolated_and_do_not_change_native_policy():
  sol = (
      Model.GPT_5_6_SOL.registration
      if hasattr(Model, "GPT_5_6_SOL")
      else Model("gpt_5_6_sol").registration
  )
  first, second = sol.to_model_info(), sol.to_model_info()
  first.openclaw_gateway_contract["maxTokens"] = 1
  assert second.openclaw_gateway_contract["maxTokens"] == 128000
  assert second.max_tokens == 128000


@pytest.mark.parametrize(
    "template", ["anthropic-standard", "anthropic-manual", "anthropic-adaptive"]
)
def test_hermes_exact_contract_reaches_request_builder_without_model_name_heuristic(
    template,
):
  from multiverse_hermes_patches import model_policy
  from multiverse_hermes_patches import reasoning_effort

  info = load(EXAMPLES / f"{template}.json")[0][1].to_model_info()
  policy = build_hermes_policy(selected_model=info)
  # Simulate a stale SDK that would otherwise send the wrong manual budget.
  adapter = ModuleType("agent.anthropic_adapter")
  seen = []

  def original(model, *args, **kwargs):
    seen.append(kwargs)
    return {
        "model": model,
        "thinking": {"type": "enabled", "budget_tokens": 4096},
        "output_config": {"effort": "medium"},
    }

  adapter.build_anthropic_kwargs = original
  agent = ModuleType("agent")
  agent.anthropic_adapter = adapter
  with (
      patch.dict(
          sys.modules, {"agent": agent, "agent.anthropic_adapter": adapter}
      ),
      patch.object(model_policy, "_POLICY", model_policy._validate(policy)),
      patch.dict("os.environ", {"MULTIVERSE_REASONING_EFFORT": "high"}),
  ):
    reasoning_effort._install_adaptive_only_guard()
    payload = adapter.build_anthropic_kwargs(
        info.name, reasoning_config={"enabled": True}
    )
  assert seen[0]["reasoning_config"] is None
  if not info.supports_thinking:
    assert "thinking" not in payload
    assert "output_config" not in payload
  elif info.thinking_contract == "adaptive":
    assert payload["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert payload["output_config"] == {"effort": "high"}
    # The declared output limit replaces Hermes's own default cap.
    assert payload["max_tokens"] == info.max_tokens
  else:
    assert payload["thinking"] == {"type": "enabled", "budget_tokens": 16000}
    assert payload["max_tokens"] == 32000
    assert "output_config" not in payload


@pytest.mark.parametrize(
    "limits",
    [
        {},
        {"max_output_tokens": None},
        {"max_output_tokens": 16000},
        {"max_output_tokens": 15999},
    ],
    ids=["missing", "null", "equal-to-budget", "below-budget"],
)
def test_manual_thinking_requires_explicit_output_cap(tmp_path, limits):
  record = json.loads((EXAMPLES / "anthropic-manual.json").read_text())
  record["capabilities"].pop("max_output_tokens")
  record["capabilities"].update(limits)
  path = tmp_path / "manual.json"
  path.write_text(json.dumps(record))

  with pytest.raises(
      ValueError, match="capabilities.max_output_tokens"
  ) as error:
    load(path)
  assert path.name in str(error.value)
  assert record["alias"] in str(error.value)
  assert "greater than generation.thinking_budget_tokens" in str(error.value)


def test_manual_variant_cannot_clear_inherited_output_cap(tmp_path):
  record = json.loads((EXAMPLES / "anthropic-manual.json").read_text())
  record["variants"] = {
      "without_cap": {"capabilities": {"max_output_tokens": None}}
  }
  path = tmp_path / "manual-variant.json"
  path.write_text(json.dumps(record))
  with pytest.raises(
      ValueError, match="capabilities.max_output_tokens"
  ) as error:
    load(path)
  assert path.name in str(error.value)
  assert "variants.without_cap" in str(error.value)


@pytest.mark.parametrize("max_tokens", [None, 16000, 15999])
def test_manual_python_registration_requires_output_cap(max_tokens):
  with pytest.raises(ValueError, match="capabilities.max_output_tokens"):
    ModelRegistration(
        alias="future_manual",
        name="future-manual",
        provider="anthropic",
        capabilities=ModelCapabilities(
            max_output_tokens=max_tokens,
            supports_thinking=True,
            thinking_contract="manual_budget",
        ),
        generation=ModelGeneration(
            thinking_budget_tokens=16000,
        ),
    )


@pytest.mark.parametrize("max_tokens", [16001, 32000])
def test_new_manual_model_keeps_other_models_hermes_policy_valid(
    tmp_path, monkeypatch, max_tokens
):
  from multiverse_hermes_patches import model_policy

  record = json.loads((EXAMPLES / "anthropic-manual.json").read_text())
  record["capabilities"]["max_output_tokens"] = max_tokens
  path = tmp_path / "manual.json"
  path.write_text(json.dumps(record))
  info = load(path)[0][1].to_model_info()
  monkeypatch.setitem(ModelConfig.MODEL_CONFIGS, record["alias"], info)
  selected = ModelConfig.get_model_info(Model("claude_fable_5"))
  policy = build_hermes_policy(selected_model=selected)

  assert model_policy._validate(policy) == policy
  contract = policy["model_contracts"][info.name]
  assert contract["budget_tokens"] == 16000
  assert contract["max_tokens"] == max_tokens
  assert selected.name in policy["model_contracts"]
  contract["max_tokens"] = None
  with pytest.raises(ValueError, match="invalid budget"):
    model_policy._validate(policy)


def test_hermes_runtime_contract_overrides_stale_baked_policy(tmp_path):
  from multiverse_hermes_patches import model_policy

  info = load(EXAMPLES / "anthropic-manual.json")[0][1].to_model_info()
  policy = build_hermes_policy(selected_model=info)
  with (
      patch.dict(
          "os.environ", {model_policy.RUNTIME_POLICY_ENV: json.dumps(policy)}
      ),
  ):
    assert (
        model_policy._load()["model_contracts"][info.name]["budget_tokens"]
        == 16000
    )
  policy["model_contracts"][info.name]["budget_tokens"] = 64000
  with pytest.raises(ValueError, match="budget"):
    model_policy._validate(policy)


def test_checker_redacts_endpoint_credentials(tmp_path):
  path = tmp_path / "candidate.json"
  record = json.loads((EXAMPLES / "openai-standard.json").read_text())
  record["advanced"] = {
      "openclaw": {
          "base_url": (
              "https://user:do-not-display@example.test/v1?token=hidden-value"
          )
      }
  }
  path.write_text(json.dumps(record))
  result, report = run_check("--file", path, "--harness", "openclaw")
  assert result.returncode == 0
  assert "do-not-display" not in result.stdout
  assert "hidden-value" not in result.stdout
  assert (
      report["models"][0]["harnesses"][0]["provider_policy"]["baseUrl"]
      == "<configured endpoint>"
  )


def test_checker_explains_inherited_and_variant_settings(tmp_path):
  _, report = run_check(
      "--file",
      _write_google_with_low_variant(tmp_path / "google.json"),
      "--harness",
      "opencode",
  )
  low = next(
      model
      for model in report["models"]
      if model["alias"] == "example_google_low"
  )
  assert (
      low["setting_sources"]["generation.thinking_level"] == "variant override"
  )
  assert (
      low["setting_sources"]["capabilities.max_output_tokens"] == "declaration"
  )
  assert "default" in low["setting_sources"]["generation.default_temperature"]


def test_non_reasoning_openai_model_uses_the_responses_route(tmp_path):
  from multiverse.utils.model_utils import make_openhands_reasoning_config

  record = json.loads((EXAMPLES / "openai-standard.json").read_text())
  path = tmp_path / "no-reasoning-responses.json"
  path.write_text(json.dumps(record))
  info = load(path)[0][1].to_model_info()
  options = make_openhands_reasoning_config(
      f"openai/{info.name}", model_info=info
  )
  assert options["api_mode"] == "responses"
  assert options["reasoning_effort"] is None
  assert options["capability_overrides"]["supports_reasoning_effort"] is False


def test_non_reasoning_model_still_omits_unsupported_sampling(tmp_path):
  from multiverse.utils.model_utils import make_openhands_reasoning_config

  record = json.loads((EXAMPLES / "openai-standard.json").read_text())
  record.setdefault("capabilities", {})["supports_sampling"] = False
  path = tmp_path / "no-sampling.json"
  path.write_text(json.dumps(record))
  info = load(path)[0][1].to_model_info()
  wire = f"openai/{info.name}"
  constructor = make_openhands_reasoning_config(wire, model_info=info)
  completion = make_openhands_chat_reasoning_overrides(wire, model_info=info)
  assert constructor["reasoning_effort"] is None
  for field in ("temperature", "top_p", "top_k"):
    assert field in constructor and constructor[field] is None
    assert field in completion and completion[field] is None


def test_non_thinking_records_get_no_reasoning_whatever_their_version():
  from multiverse.model_registry.model_config import ModelInfo

  # A sparse contract-1 record that does not declare thinking gets no
  # OpenCode reasoning options, the same as a contract-2 record.
  info = ModelInfo(
      name="unknown-model",
      provider="anthropic",
      api_key_env="unused",
      max_tokens=8192,
      context_window=200000,
  )
  assert info.provider_contract_version == 1
  assert (
      make_opencode_reasoning_options(
          "anthropic/unknown-model", model_info=info
      )
      == {}
  )
  info = load(EXAMPLES / "anthropic-standard.json")[0][1].to_model_info()
  assert info.provider_contract_version == 2
  assert (
      make_opencode_reasoning_options(f"anthropic/{info.name}", model_info=info)
      == {}
  )


def test_openhands_policy_round_trip_rejects_incomplete_payloads(
    monkeypatch,
):
  from multiverse.exceptions import SetupInfrastructureError
  from multiverse.harnesses.openhands import backend

  info = load(EXAMPLES / "openai-standard.json")[0][1].to_model_info()
  with (
      patch.object(backend, "get_model_configuration", return_value=info),
      patch.object(backend, "get_model_api_key", return_value="offline-only"),
      patch.object(backend, "_resolve_openhands_model", return_value=info.name),
  ):
    env = backend.build_openhands_eval_environment(
        action_model=info.name, mcp_port=9000
    )
  monkeypatch.setenv("OPENHANDS_MODEL_INFO", env["OPENHANDS_MODEL_INFO"])
  recovered = backend._open_hands_selected_info(info.name)
  assert recovered.provider_contract_version == 2
  assert recovered.capabilities.context_window == 200000
  assert recovered.capabilities.max_output_tokens == 32000
  assert (
      make_opencode_reasoning_options(
          f"openai/{info.name}", model_info=recovered
      )
      == {}
  )
  payload = json.loads(env["OPENHANDS_MODEL_INFO"])
  incomplete = {**payload, "model_info": dict(payload["model_info"])}
  incomplete["model_info"].pop("openrouter_provider_pin")
  monkeypatch.setenv("OPENHANDS_MODEL_INFO", json.dumps(incomplete))
  with pytest.raises(SetupInfrastructureError, match="routing"):
    backend._open_hands_selected_info(info.name)
  payload["model_info"].pop("provider_contract_version")
  monkeypatch.setenv("OPENHANDS_MODEL_INFO", json.dumps(payload))
  with pytest.raises(SetupInfrastructureError, match="provenance"):
    backend._open_hands_selected_info(info.name)


def test_selected_openrouter_variant_pins_reach_native_and_harness_requests(
    tmp_path,
):
  from multiverse.harnesses.hermes.backend import _openrouter_routing_json
  from multiverse.harnesses.openclaw.backend import _build_config_set_commands
  from multiverse.harnesses.opencode.backend import build_opencode_config
  from multiverse.providers.messages import AIMessage
  from multiverse.providers.messages import HumanMessage
  from multiverse.utils.model_utils import make_openhands_reasoning_config

  record = json.loads((EXAMPLES / "openrouter.json").read_text())
  record["openrouter_provider_pin"] = ["parent-host"]
  record["variants"] = {
      "example_selected_route": {
          "openrouter_provider_pin": ["variant-host"],
          "openrouter_quantization_pin": ["fp8"],
          "capabilities": {
              "supports_thinking": False,
              "thinking_efforts": None,
          },
          "generation": {"thinking_level": None},
      }
  }
  path = tmp_path / "routes.json"
  path.write_text(json.dumps(record))
  info = next(
      r.to_model_info()
      for _, r in load(path)
      if r.alias == "example_selected_route"
  )
  wire = f"openrouter/{info.name}"
  expected = {
      "only": ["variant-host"],
      "quantizations": ["fp8"],
      "ignore": ["DekaLLM"],
  }
  assert (
      make_openhands_reasoning_config(wire, model_info=info)[
          "litellm_extra_body"
      ]["provider"]
      == expected
  )
  assert json.loads(_openrouter_routing_json(wire, model_info=info)) == expected
  config = build_opencode_config(
      model=wire, model_info=info, mcp_url="http://localhost:9000"
  )
  assert (
      config["provider"]["openrouter"]["options"]["extraBody"]["provider"]
      == expected
  )
  commands = _build_config_set_commands(
      port=18000,
      token="unused",
      model=wire,
      model_info=info,
      turn_deadline_seconds=60,
      provider_environment={},
  )
  assert any(
      json.dumps({"provider": expected}, separators=(",", ":")) in command
      for command in commands
  )
  with (
      patch("multiverse.providers.openrouter_client.OpenAI") as sdk,
      patch(
          "multiverse.providers.openrouter_client.parse_chat_response",
          return_value=AIMessage(content="ok"),
      ),
  ):
    client = ModelFactory._create_llm(info, ["offline-only"])
    client.invoke([HumanMessage(content="hi")])
  request = sdk.return_value.chat.completions.create.call_args.kwargs
  assert request["extra_body"]["provider"] == expected
  assert "reasoning" not in request["extra_body"]


def test_declared_sdk_metadata_overrides_map_entries_but_keeps_prices(
    monkeypatch,
):
  from multiverse.providers.litellm_runtime import litellm
  from multiverse.utils.model_utils import register_declared_litellm_capabilities

  info = load(EXAMPLES / "google.json")[0][1].to_model_info()
  wire = f"gemini/{info.name}"
  # Exercise LiteLLM's capability lookup with an ID absent from its map.
  monkeypatch.delitem(litellm.model_cost, wire, raising=False)
  monkeypatch.delitem(litellm.model_cost, info.name, raising=False)
  with patch.object(
      litellm, "register_model", wraps=litellm.register_model
  ) as register:
    register_declared_litellm_capabilities(wire, model_info=info)
  submitted = register.call_args.args[0][wire]
  metadata = litellm.model_cost[wire]
  assert metadata["supports_reasoning"] is True
  assert metadata["supports_system_messages"] is True
  assert metadata["max_input_tokens"] == info.effective_max_input_tokens()
  assert metadata["max_output_tokens"] == info.max_tokens
  assert not any("cost" in key for key in submitted)
  assert litellm.supports_reasoning(model=wire) is True
  # A stale or upstream entry (or an earlier registration) does not win over
  # the declaration; unrelated fields such as prices survive.
  monkeypatch.setitem(
      litellm.model_cost,
      wire,
      {
          **metadata,
          "input_cost_per_token": 0.123,
          "supports_reasoning": False,
          "max_output_tokens": 1,
      },
  )
  register_declared_litellm_capabilities(wire, model_info=info)
  assert litellm.model_cost[wire]["input_cost_per_token"] == 0.123
  assert litellm.model_cost[wire]["supports_reasoning"] is True
  assert litellm.model_cost[wire]["max_output_tokens"] == info.max_tokens
  assert litellm.supports_reasoning(model=wire) is True


def test_unknown_anthropic_model_declares_complete_sdk_capabilities(
    monkeypatch,
):
  from multiverse.providers.litellm_runtime import litellm
  from multiverse.utils.model_utils import register_declared_litellm_capabilities

  info = load(EXAMPLES / "anthropic-adaptive.json")[0][1].to_model_info()
  wire = f"anthropic/{info.name}"
  monkeypatch.delitem(litellm.model_cost, wire, raising=False)
  monkeypatch.delitem(litellm.model_cost, info.name, raising=False)
  register_declared_litellm_capabilities(wire, model_info=info)
  metadata = litellm.model_cost[info.name]
  assert metadata["supports_adaptive_thinking"] is True
  # The SDK otherwise falls back to its model-name cache list and LiteLLM to
  # a 4096-token default output cap.
  assert metadata["supports_prompt_caching"] is True
  assert metadata["max_output_tokens"] == info.max_tokens
  assert metadata["supports_vision"] is True
  assert not any(
      "cost" in key and metadata[key] for key in metadata
  ), "prices come from the registry, not LiteLLM"


def test_effort_levels_follow_the_declared_ladder():
  import dataclasses

  from multiverse.model_registry.provider_contracts import litellm_capability_metadata

  info = load(EXAMPLES / "anthropic-adaptive.json")[0][1].to_model_info()
  undeclared = dataclasses.replace(info, thinking_efforts=None)
  assert "supports_xhigh_reasoning_effort" not in litellm_capability_metadata(
      undeclared
  )
  full = dataclasses.replace(
      info, thinking_efforts=("low", "medium", "high", "xhigh", "max")
  )
  metadata = litellm_capability_metadata(full)
  assert metadata["supports_xhigh_reasoning_effort"] is True
  assert metadata["supports_max_reasoning_effort"] is True
  narrow = dataclasses.replace(info, thinking_efforts=("low", "medium", "high"))
  metadata = litellm_capability_metadata(narrow)
  assert metadata["supports_xhigh_reasoning_effort"] is False
  assert metadata["supports_max_reasoning_effort"] is False


def test_openrouter_declarations_register_without_an_output_cap(monkeypatch):
  from multiverse.providers.litellm_runtime import litellm
  from multiverse.utils.model_utils import register_declared_litellm_capabilities

  info = load(EXAMPLES / "openrouter.json")[0][1].to_model_info()
  key = f"openrouter/{info.name}"
  # A cataloged OpenRouter limit must not become a request cap through SDK
  # defaults: OpenRouter requests deliberately carry none.
  monkeypatch.setitem(
      litellm.model_cost,
      key,
      {
          "litellm_provider": "openrouter",
          "mode": "chat",
          "max_output_tokens": 32768,
          "max_tokens": 32768,
          "supports_vision": False,
          "input_cost_per_token": 0.5,
      },
  )
  register_declared_litellm_capabilities(key, model_info=info)
  model_info = litellm.get_model_info(key)
  assert model_info["max_output_tokens"] is None
  assert model_info["max_tokens"] is None
  assert model_info["max_input_tokens"] == info.effective_max_input_tokens()
  assert model_info["supports_vision"] is True
  assert model_info["supports_reasoning"] is True
  assert model_info["input_cost_per_token"] == 0.5


def test_registry_wide_openrouter_pass_keeps_the_selected_declaration(
    monkeypatch,
):
  import dataclasses

  from multiverse.providers.litellm_runtime import litellm
  from multiverse.utils import model_utils

  registered = model_utils._OPENROUTER_REASONING_MODELS[0]
  key = model_utils.litellm_capability_key(registered)
  selected = dataclasses.replace(registered, context_window=123456)
  monkeypatch.setitem(litellm.model_cost, key, {})
  monkeypatch.setattr(model_utils, "_openrouter_models_registered", False)
  monkeypatch.setattr(model_utils, "_selected_litellm_capability_keys", set())
  model_utils.register_declared_litellm_capabilities(key, model_info=selected)
  model_utils.register_openrouter_reasoning_models()
  assert litellm.model_cost[key]["max_input_tokens"] == 123456


def test_pinned_openhands_preserves_new_anthropic_contract_on_wire(tmp_path):
  from unittest.mock import patch

  import httpx

  pytest.importorskip("openhands.sdk")
  from openhands.sdk import LLM
  from openhands.sdk.llm import Message
  from openhands.sdk.llm import TextContent

  from multiverse.harnesses.openhands.backend import build_openhands_llm_options
  from multiverse.harnesses.openhands.diagnostics import build_observed_openhands_llm_class
  from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
  from multiverse.utils.model_utils import register_openhands_reasoning_replay_models

  record = json.loads((EXAMPLES / "anthropic-adaptive.json").read_text())
  record["capabilities"].update({
      "max_output_tokens": 64000,
      "supports_sampling": False,
  })
  record["generation"].update({
      "default_temperature": None,
      "thinking_level": "MEDIUM",
  })
  path = tmp_path / "model.json"
  path.write_text(json.dumps(record))
  info = load(path)[0][1].to_model_info()
  wire = "anthropic/" + info.name
  register_openhands_reasoning_replay_models(wire, model_info=info)
  captured = []

  def send(self, request, **kwargs):
    assert request.url.host == "anthropic.offline.invalid", str(request.url)
    body = json.loads(request.content)
    captured.append(body)
    response = {
        "id": "msg_offline_" + str(len(captured)),
        "type": "message",
        "role": "assistant",
        "model": info.name,
        "content": [{"type": "text", "text": "Recorded."}],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {"input_tokens": 100, "output_tokens": 10},
    }
    return httpx.Response(
        200,
        json=response,
        request=request,
        headers={"content-type": "application/json"},
    )

  Observed = build_observed_openhands_llm_class(
      LLM,
      lambda response: None,
      chat_request_overrides=make_openhands_chat_reasoning_overrides(
          wire, model_info=info
      ),
      reasoning_replay_model=wire,
  )
  llm = Observed(
      model=wire,
      api_key="offline-only",
      base_url="https://anthropic.offline.invalid",
      **build_openhands_llm_options(wire, info),
  )
  messages = [Message(role="user", content=[TextContent(text="Check item A.")])]
  with patch.object(httpx.Client, "send", send):
    for _ in range(2):
      result = llm.completion(messages=messages)
      messages.extend([
          result.message,
          Message(role="user", content=[TextContent(text="Continue.")]),
      ])
  assert len(captured) == 2, captured
  for body in captured:
    assert body["model"] == info.name
    assert body["thinking"]["type"] == "adaptive", body
    assert "budget_tokens" not in body["thinking"], body
    assert body["output_config"]["effort"] == "medium", body
    assert body["max_tokens"] == 64000, body
    assert all(k not in body for k in ("temperature", "top_k", "top_p")), body


@pytest.mark.parametrize(
    "field,value",
    [
        ("max_tokens", "many"),
        ("max_tokens", -1),
        ("default_temperature", "hot"),
        ("unknown_option", True),
    ],
)
def test_models_json_overrides_reject_invalid_types_and_unknown_fields(
    tmp_path, monkeypatch, field, value
):
  from multiverse.model_registry import model_config

  path = tmp_path / "models.json"
  path.write_text(
      json.dumps({"local_review": {"provider": "openai", field: value}})
  )
  monkeypatch.setattr(model_config, "MODELS_JSON_PATH", path)
  monkeypatch.delenv(model_config.MODEL_CATALOG_SNAPSHOT_ENV, raising=False)
  get_model_configuration.cache_clear()
  try:
    with pytest.raises(
        ValueError, match=rf"models.json.*local_review.*{field}"
    ) as error:
      get_model_configuration("local_review")
    assert "capabilities." not in str(error.value)
  finally:
    get_model_configuration.cache_clear()


@pytest.mark.parametrize(
    "effort,efforts", [("LOW", None), ("MAX", ("low", "high", "max"))]
)
def test_hermes_uses_declared_effort_unless_explicitly_overridden(
    effort, efforts
):
  # max is not on the undeclared default ladder; a model that accepts it
  # declares it.
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort
  from multiverse.model_registry.model_config import ModelInfo

  info = ModelInfo(
      name="review",
      provider="anthropic",
      api_key_env="not_needed",
      supports_thinking=True,
      thinking_level=effort,
      thinking_efforts=efforts,
  )
  assert normalize_hermes_reasoning_effort(None, info) == effort.lower()
  assert normalize_hermes_reasoning_effort("high", info) == "high"
  assert normalize_hermes_reasoning_effort("passthrough", info) == "passthrough"


@pytest.mark.parametrize(
    "provider,efforts",
    [
        ("google", None),
        ("openai", None),
        ("openrouter", None),
        ("anthropic", None),
        ("anthropic", ("low", "high")),
    ],
)
def test_hermes_rejects_max_when_the_route_cannot_honor_it(provider, efforts):
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort
  from multiverse.model_registry.model_config import ModelInfo

  info = ModelInfo(
      name="review",
      provider=provider,
      api_key_env="not_needed",
      supports_thinking=True,
      thinking_level="HIGH",
      thinking_efforts=efforts,
  )
  # Undeclared Anthropic models do not accept max either (Opus 4.5 rejects
  # it).
  with pytest.raises(ValueError, match="'max' is outside the .*ladder"):
    normalize_hermes_reasoning_effort("max", info)
