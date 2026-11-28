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

"""A model without a configuration file and the check request for it."""

import dataclasses
import io
import json
from unittest.mock import patch

import pytest

from multiverse.model_registry import model_config
from multiverse.model_registry import model_documents
from multiverse.model_registry.exceptions import APIKeyMissingError
from multiverse.model_registry.exceptions import ModelNotSupportedError
from multiverse.model_registry.model_config import default_native_model_info
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import RESOLVED_DEFAULT_SETTINGS_ENV
from multiverse.model_registry.model_config import uses_default_settings
from multiverse.providers import default_settings_check as check
from multiverse.providers.model_factory import ModelFactory

_UNCONFIGURED = (
    ("openai/a-model-without-a-file", "openai"),
    ("anthropic/a-model-without-a-file", "anthropic"),
    ("google/a-model-without-a-file", "google"),
    ("gemini/a-model-without-a-file", "google"),
    ("openrouter/vendor/a-model-without-a-file", "openrouter"),
)


@pytest.fixture(autouse=True)
def _fresh_resolution(monkeypatch):
  monkeypatch.delenv(RESOLVED_DEFAULT_SETTINGS_ENV, raising=False)
  get_model_configuration.cache_clear()
  yield
  get_model_configuration.cache_clear()


@pytest.mark.parametrize("reference,provider", _UNCONFIGURED)
def test_a_model_without_a_file_runs_with_the_defaults(reference, provider):
  """The name alone runs a model the way the configured models run."""
  info = get_model_configuration(reference)

  assert uses_default_settings(reference)
  assert info == default_native_model_info(provider, info.name)
  assert info.provider == provider
  assert info.transport == "native"
  assert info.supports_thinking is True
  assert info.thinking_level == "HIGH"
  assert info.thinking_efforts == ("low", "medium", "high")
  assert info.default_temperature == 1.0
  # Anthropic takes no temperature while it reasons.
  assert info.request_temperature() == (
      None if provider == "anthropic" else 1.0
  )
  assert info.request_output_cap() is None
  assert info.responses_reasoning_replay is (provider == "openai")


@pytest.mark.parametrize(
    "provider", ("openai", "anthropic", "google", "openrouter")
)
def test_a_model_without_a_file_is_a_configuration_with_only_its_name(
    tmp_path, provider
):
  """There is one source for the defaults: the record of a model that
  nothing describes is the record of a file with alias, name and provider."""
  (tmp_path / "probe.json").write_text(
      json.dumps(
          {"alias": "probe", "name": "probe-model", "provider": provider}
      )
  )
  ((_, registration),) = model_config._load_model_registrations(tmp_path)

  assert default_native_model_info(provider, "probe-model") == (
      registration.to_model_info()
  )


def test_the_defaults_are_the_ones_of_the_default_settings_file(monkeypatch):
  """configs/_default.json is read, not mirrored in code: another file gives
  another record."""
  from multiverse.model_registry import shared_settings

  stated = json.loads(model_documents.DEFAULT_SETTINGS_PATH.read_text())
  assert stated["generation"]["thinking_level"] == "high"
  assert stated["capabilities"]["supports_thinking"] is True
  assert stated["providers"]["openai"]["generation"] == {
      "responses_reasoning_replay": True
  }

  changed = json.loads(json.dumps(stated))
  changed["generation"]["thinking_level"] = "low"
  changed["generation"]["default_temperature"] = 0.5
  monkeypatch.setattr(shared_settings, "default_settings", lambda: changed)
  info = default_native_model_info("google", "probe-model")

  assert info.thinking_level == "LOW"
  assert info.default_temperature == 0.5


def test_harness_adapters_read_the_same_record(monkeypatch):
  """A harness asks for the reasoning that the built-in agent asks for."""
  from multiverse.utils import model_utils

  name = "anthropic/a-model-without-a-file"
  monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
  with patch("multiverse.providers.model_factory.AnthropicClient") as client:
    ModelFactory.get_llm(name)

  assert client.call_args.kwargs["supports_thinking"] is True
  assert client.call_args.kwargs["thinking_level"] == "HIGH"
  assert client.call_args.kwargs["thinking_contract"] == "adaptive"
  adaptive = {"type": "adaptive", "display": "summarized"}
  assert model_utils.make_litellm_reasoning_kwargs(name) == {
      "thinking": adaptive,
      "output_config": {"effort": "high"},
      "allowed_openai_params": ["output_config"],
  }
  assert model_utils.make_opencode_reasoning_options(name) == {
      "thinking": adaptive,
      "effort": "high",
  }
  assert (
      model_utils.make_openhands_reasoning_config(
          "openai/a-model-without-a-file"
      )["reasoning_effort"]
      == "high"
  )


def test_a_configured_model_keeps_its_file():
  for reference in ("openai/gpt-6.1-sol", "gemini_3_1_pro_high"):
    assert not uses_default_settings(reference)
  assert get_model_configuration("openai/gpt-6.1-sol").max_tokens == 128000


def test_other_transports_keep_their_own_defaults():
  """A vLLM server may have no reasoning parser, and LiteLLM is an explicit
  choice of another client."""
  litellm = "litellm/openai/a-model-without-a-file"
  assert not uses_default_settings(litellm)
  assert get_model_configuration(litellm).supports_thinking is False
  vllm = get_model_configuration(
      "vllm/a-model-without-a-file", vllm_profile="local"
  )
  assert vllm.supports_thinking is False


def test_a_models_json_record_is_a_configuration(tmp_path, monkeypatch):
  """A record that states `supports_thinking: false` is a description of the
  model, also when it equals the record of a model that nothing describes."""
  catalog = tmp_path / "models.json"
  catalog.write_text(
      json.dumps(
          {"openai/a-model-without-a-file": {"supports_thinking": False}}
      )
  )
  monkeypatch.setattr(model_config, "MODELS_JSON_PATH", catalog)
  get_model_configuration.cache_clear()

  assert not uses_default_settings("openai/a-model-without-a-file")
  info = get_model_configuration("openai/a-model-without-a-file")
  assert info.supports_thinking is False


def test_the_factory_builds_the_client_from_the_defaults(monkeypatch):
  monkeypatch.setenv("OPENAI_API_KEY", "test-key")
  with patch("multiverse.providers.model_factory.OpenAIClient") as client:
    ModelFactory.get_llm("openai/a-model-without-a-file")

  kwargs = client.call_args.kwargs
  assert kwargs["model_name"] == "a-model-without-a-file"
  assert kwargs["supports_thinking"] is True
  assert kwargs["thinking_level"] == "HIGH"
  assert kwargs["temperature"] == 1.0
  assert kwargs["supports_sampling"] is True
  assert kwargs["responses_reasoning_replay"] is True
  assert "max_tokens" not in kwargs


def test_a_run_uses_what_its_check_request_found(monkeypatch):
  monkeypatch.setenv(
      RESOLVED_DEFAULT_SETTINGS_ENV,
      json.dumps({
          "openai/a-model-without-a-file": {"send_temperature": False},
          "anthropic/a-model-without-a-file": {"max_tokens": 128000},
      }),
  )

  openai = get_model_configuration("openai/a-model-without-a-file")
  anthropic = get_model_configuration("anthropic/a-model-without-a-file")
  google = get_model_configuration("gemini/a-model-without-a-file")

  assert openai.request_temperature() is None
  assert openai.supports_thinking is True
  assert anthropic.request_output_cap() == 128000
  assert google == default_native_model_info("google", google.name)


@pytest.mark.parametrize(
    "value",
    (
        "not json",
        "[]",
        '{"openai/x": {"supports_thinking": false}}',
        '{"openai/x": {"send_temperature": true}}',
        '{"openai/x": {"max_tokens": "many"}}',
        '{"openai/x": {"max_tokens": 0}}',
    ),
)
def test_the_resolved_settings_cannot_configure_anything_else(
    monkeypatch, value
):
  monkeypatch.setenv(RESOLVED_DEFAULT_SETTINGS_ENV, value)

  with pytest.raises(ValueError, match=RESOLVED_DEFAULT_SETTINGS_ENV):
    get_model_configuration("openai/x")


class _ProviderError(Exception):

  def __init__(self, status_code, message="the provider's answer"):
    super().__init__(message)
    self.status_code = status_code


@pytest.mark.parametrize(
    "error,outcome",
    (
        (_ProviderError(400), check.REJECTED),
        (_ProviderError(422), check.REJECTED),
        (_ProviderError(401), check.CREDENTIAL),
        (_ProviderError(403), check.CREDENTIAL),
        (_ProviderError(404), check.UNKNOWN_MODEL),
        (_ProviderError(408), check.NOT_CHECKED),
        (_ProviderError(429), check.NOT_CHECKED),
        (_ProviderError(503), check.NOT_CHECKED),
        (TimeoutError("no answer"), check.NOT_CHECKED),
        (APIKeyMissingError("openai"), check.CREDENTIAL),
        (ModelNotSupportedError("no client"), check.REJECTED),
    ),
)
def test_the_http_status_decides_the_outcome(error, outcome):
  assert check.classify_failure(error)[0] == outcome


def test_a_wrapped_provider_error_keeps_its_status():
  try:
    try:
      raise _ProviderError(400)
    except _ProviderError as cause:
      raise RuntimeError("worker failed") from cause
  except RuntimeError as error:
    assert check.classify_failure(error) == (check.REJECTED, 400)


def _check(model, answers, output_limit=None, openrouter_list=(True, None)):
  """`check_model` with the request replaced; returns outcome and requests.

  `answers` is, for each request in order, None or the error it raises.
  `openrouter_list` is what OpenRouter's model list says about the model:
  (listed, parameters).
  """
  sent = []
  remaining = list(answers)

  def fake_send(model_name, info):
    sent.append(info)
    answer = remaining.pop(0)
    if answer is not None:
      raise answer

  with (
      patch.object(check, "send_check_request", side_effect=fake_send),
      patch.object(
          check, "anthropic_output_limit", return_value=output_limit
      ) as limit,
      patch.object(
          check, "openrouter_supported_parameters", return_value=openrouter_list
      ),
  ):
    outcome = check.check_model(model)
  return outcome, sent, limit


_OPENROUTER = "openrouter/vendor/a-model-without-a-file"


def test_openrouter_model_without_tool_use_is_stopped_before_a_request():
  outcome, sent, _ = _check(
      _OPENROUTER,
      [],
      openrouter_list=(True, frozenset({"reasoning", "temperature"})),
  )

  assert outcome.outcome == check.NO_TOOL_USE
  assert sent == []
  assert "states no tool use for this model" in check.report(outcome)


def test_openrouter_model_without_reasoning_is_stopped_before_a_request():
  """OpenRouter leaves an unsupported reasoning setting out without an
  error, so a request cannot show that the model would run without it."""
  outcome, sent, _ = _check(
      _OPENROUTER,
      [],
      openrouter_list=(True, frozenset({"tools", "temperature"})),
  )

  assert outcome.outcome == check.NO_REASONING
  assert sent == []
  message = check.report(outcome)
  assert "states no reasoning parameter for it" in message
  assert '"supports_thinking": false' in message
  assert "multiverse/model_registry/configs/examples/openrouter.json" in message


def test_openrouter_model_without_temperature_runs_without_one():
  outcome, sent, _ = _check(
      _OPENROUTER,
      [None],
      openrouter_list=(True, frozenset({"tools", "reasoning"})),
  )

  assert outcome.outcome == check.ACCEPTED
  assert outcome.resolved == {"send_temperature": False}
  assert [info.request_temperature() for info in sent] == [None]
  assert "takes no temperature for this model" in check.report(outcome)


def test_openrouter_model_with_everything_is_sent_the_plain_defaults():
  outcome, sent, _ = _check(
      _OPENROUTER,
      [None],
      openrouter_list=(
          True,
          frozenset({"tools", "reasoning_effort", "temperature"}),
      ),
  )

  assert outcome.outcome == check.ACCEPTED
  assert outcome.resolved == {}
  assert sent[0].request_temperature() == 1.0


def test_openrouter_name_that_its_list_does_not_have_is_an_unknown_model():
  answer = "vendor/a-model-without-a-file is not a valid model ID"
  outcome, _, _ = _check(
      _OPENROUTER, [_ProviderError(400, answer)], openrouter_list=(False, None)
  )

  assert outcome.outcome == check.UNKNOWN_MODEL
  message = check.report(outcome)
  assert "does not serve a model of this name" in message
  assert answer in message


def test_openrouter_request_decides_when_its_list_cannot_be_read():
  outcome, sent, _ = _check(_OPENROUTER, [None], openrouter_list=(True, None))

  assert outcome.outcome == check.ACCEPTED
  assert len(sent) == 1


def test_openrouter_404_is_a_request_that_no_host_serves():
  error = _ProviderError(404, "No endpoints found that support tool use.")

  assert check.classify_failure(error, "openrouter") == (check.NO_ENDPOINT, 404)
  assert check.classify_failure(error, "openai") == (check.UNKNOWN_MODEL, 404)
  outcome, _, _ = _check(_OPENROUTER, [error])
  message = check.report(outcome)
  assert "found no host that serves this request (HTTP 404)" in message
  assert "No endpoints found that support tool use." in message


def test_openrouter_list_is_read_by_exact_model_name():
  listing = {
      "data": [
          {
              "id": "vendor/model",
              "supported_parameters": ["tools", "reasoning"],
          },
          {"id": "vendor/bare"},
      ]
  }

  class _Reply(io.BytesIO):

    def __enter__(self):
      return self

    def __exit__(self, *exc):
      return False

  def lookup(name):
    with patch(
        "urllib.request.urlopen",
        return_value=_Reply(json.dumps(listing).encode()),
    ):
      return check.openrouter_supported_parameters(name)

  assert lookup("vendor/model") == (True, frozenset({"tools", "reasoning"}))
  assert lookup("vendor/bare") == (True, None)
  assert lookup("vendor/other") == (False, None)
  with patch("urllib.request.urlopen", side_effect=OSError("no network")):
    assert check.openrouter_supported_parameters("vendor/model") == (True, None)


def test_the_account_identifier_in_an_openrouter_answer_is_not_printed():
  error = _ProviderError(
      400, "{'error': {'message': 'bad'}, 'user_id': 'user_abc123'}"
  )

  text = check._error_text(error)

  assert "user_abc123" not in text
  assert "'user_id': '[REDACTED]'" in text


def test_accepted_defaults_change_nothing_for_the_run():
  outcome, sent, _ = _check("openai/a-model-without-a-file", [None])

  assert outcome.outcome == check.ACCEPTED
  assert outcome.resolved == {}
  assert len(sent) == 1
  assert sent[0].request_temperature() == 1.0
  assert sent[0].thinking_level == "HIGH"


def test_a_rejected_temperature_is_dropped_and_does_not_stop_the_run():
  outcome, sent, _ = _check(
      "openai/a-model-without-a-file",
      [_ProviderError(400, "Unsupported parameter: 'temperature'"), None],
  )

  assert outcome.outcome == check.ACCEPTED
  assert outcome.resolved == {"send_temperature": False}
  assert [info.request_temperature() for info in sent] == [1.0, None]
  # Only the temperature differs between the two requests.
  assert (
      dataclasses.replace(
          sent[1], supports_sampling=True, default_temperature=1.0
      )
      == sent[0]
  )
  message = check.report(outcome)
  assert "accepts the default settings" in message
  assert "takes no temperature for this model" in message


def test_a_rejected_reasoning_setting_stops_the_run():
  answer = "Unsupported parameter: 'reasoning.effort'"
  outcome, sent, _ = _check(
      "openai/a-model-without-a-file",
      [_ProviderError(400, answer), _ProviderError(400, answer)],
  )

  assert outcome.outcome == check.REJECTED
  assert outcome.http_status == 400
  assert len(sent) == 2
  message = check.report(outcome)
  assert "does not accept the default settings (HTTP 400)" in message
  assert "Sent: reasoning effort high, no temperature, no output cap" in message
  assert answer in message
  assert (
      "multiverse/model_registry/configs/examples/openai-responses.json"
      in message
  )


def test_an_anthropic_model_gets_the_output_maximum_of_its_provider():
  outcome, sent, limit = _check(
      "anthropic/a-model-without-a-file", [None], output_limit=128000
  )

  limit.assert_called_once()
  assert outcome.outcome == check.ACCEPTED
  assert outcome.resolved == {"max_tokens": 128000}
  assert sent[0].request_output_cap() == 128000
  # Anthropic sends no temperature while it reasons, so there is no second
  # request to find out whether one is accepted.
  assert sent[0].request_temperature() is None
  message = check.report(outcome)
  assert "output cap 128000" in message
  assert "the model's maximum in the provider's model list" in message


def test_without_a_reported_maximum_the_anthropic_client_keeps_its_cap():
  outcome, sent, _ = _check("anthropic/a-model-without-a-file", [None])

  assert outcome.resolved == {}
  assert sent[0].request_output_cap() is None
  assert "the Anthropic client's fixed output cap" in check.report(outcome)


def test_only_anthropic_models_are_looked_up_for_a_maximum():
  _, _, limit = _check("openai/a-model-without-a-file", [None])

  limit.assert_not_called()


def test_messages_name_the_real_cause_of_each_outcome():
  name = "anthropic/a-model-without-a-file"
  info = get_model_configuration(name)

  def message(outcome, status=None, detail=""):
    return check.report(
        check.CheckOutcome(name, outcome, status, detail, info=info)
    )

  rejected_key = message(check.CREDENTIAL, 401, "invalid x-api-key")
  assert "does not accept the credential in ANTHROPIC_API_KEY" in rejected_key

  missing_key = message(check.CREDENTIAL, None, "APIKeyMissingError")
  assert "ANTHROPIC_API_KEY is not set" in missing_key

  unknown = message(check.UNKNOWN_MODEL, 404, "model: x")
  assert "does not serve a model of this name" in unknown

  busy = message(check.NOT_CHECKED, 429, "rate limit")
  assert "could not be checked" in busy
  assert "The evaluation continues." in busy
  assert not busy.startswith("Error")


def test_a_credential_in_the_provider_answer_is_not_printed():
  name = "openai/a-model-without-a-file"
  outcome = check.CheckOutcome(
      name,
      check.CREDENTIAL,
      401,
      "Incorrect API key provided: sk-secret-value-123456",
      info=get_model_configuration(name),
  )

  message = check.report(outcome, ("sk-secret-value-123456",))

  assert "sk-secret-value-123456" not in message


def _run_check(models, outcomes, tmp_path=None, opencode_models=()):
  """`check_models` with the request and the credentials replaced."""
  sent = []

  def fake_check(name):
    sent.append(name)
    outcome = outcomes[name]
    return dataclasses.replace(outcome, info=get_model_configuration(name))

  resolved_out = str(tmp_path / "resolved.json") if tmp_path else None
  with (
      patch.object(check, "check_model", side_effect=fake_check),
      patch(
          "multiverse.credentials.views.create_credential_snapshot"
      ) as create,
      patch("multiverse.credentials.views.install_credential_snapshot"),
  ):
    create.return_value.credential_values = ()
    status = check.check_models(
        models, resolved_out=resolved_out, opencode_models=opencode_models
    )
  return status, sent, create


def test_only_models_without_a_file_get_a_request(capsys):
  name = "openai/a-model-without-a-file"
  status, sent, _ = _run_check(
      ["gemini_3_5_flash", "openai/gpt-6.1-sol", name, name],
      {name: check.CheckOutcome(name, check.ACCEPTED)},
  )

  assert status == 0
  assert sent == [name]
  assert f"Checking the default settings of {name}" in capsys.readouterr().out


def test_opencode_stops_a_model_without_a_file_before_any_request(
    tmp_path, capsys
):
  """The limits of a model have no default, and OpenCode needs them."""
  name = "openai/a-model-without-a-file"
  status, sent, create = _run_check(
      [name, "anthropic/another-model-without-a-file", "gemini_3_5_flash"],
      {},
      tmp_path,
      opencode_models=[name],
  )

  assert status == 1
  assert sent == []
  create.assert_not_called()
  assert json.loads((tmp_path / "resolved.json").read_text()) == {}
  message = capsys.readouterr().err
  assert f"Error: {name} has no configuration file" in message
  assert "capabilities.context_window" in message
  assert "capabilities.max_output_tokens" in message
  assert "examples/openai-responses.json" in message
  assert "another-model" not in message


def test_opencode_takes_a_model_whose_file_states_the_limits():
  name = "openai/a-model-without-a-file"
  status, sent, _ = _run_check(
      [name, "openai/gpt-6.1-sol"],
      {name: check.CheckOutcome(name, check.ACCEPTED)},
      opencode_models=["openai/gpt-6.1-sol"],
  )

  assert status == 0
  assert sent == [name]
  assert check.opencode_limits_message("openai/gpt-6.1-sol") is None


def test_the_other_harnesses_do_not_need_the_limits_of_a_model():
  """Only the models named for OpenCode are examined for limits."""
  name = "openai/a-model-without-a-file"
  status, sent, _ = _run_check(
      [name], {name: check.CheckOutcome(name, check.ACCEPTED)}
  )

  assert status == 0
  assert sent == [name]


def test_nothing_is_sent_when_every_model_has_a_file(tmp_path):
  status, sent, create = _run_check(
      ["gemini_3_5_flash", "openai/gpt-6.1-sol"], {}, tmp_path
  )

  assert status == 0
  assert sent == []
  create.assert_not_called()
  assert json.loads((tmp_path / "resolved.json").read_text()) == {}


@pytest.mark.parametrize(
    "outcome,status",
    (
        (check.REJECTED, 1),
        (check.CREDENTIAL, 1),
        (check.UNKNOWN_MODEL, 1),
        (check.NOT_CHECKED, 0),
        (check.ACCEPTED, 0),
    ),
)
def test_a_provider_that_did_not_answer_does_not_stop_the_run(outcome, status):
  name = "openai/a-model-without-a-file"
  result, _, _ = _run_check(
      [name], {name: check.CheckOutcome(name, outcome, None, "detail")}
  )

  assert result == status


def test_the_run_receives_what_the_check_found(tmp_path):
  dropped = "gemini/a-model-without-a-file"
  capped = "anthropic/a-model-without-a-file"
  plain = "openai/a-model-without-a-file"
  status, _, _ = _run_check(
      [dropped, capped, plain],
      {
          dropped: check.CheckOutcome(
              dropped, check.ACCEPTED, resolved={"send_temperature": False}
          ),
          capped: check.CheckOutcome(
              capped, check.ACCEPTED, resolved={"max_tokens": 128000}
          ),
          plain: check.CheckOutcome(plain, check.ACCEPTED),
      },
      tmp_path,
  )

  assert status == 0
  # Keyed by provider and model, whatever prefix the command line used.
  assert json.loads((tmp_path / "resolved.json").read_text()) == {
      "google/a-model-without-a-file": {"send_temperature": False},
      "anthropic/a-model-without-a-file": {"max_tokens": 128000},
  }


def test_the_check_request_carries_one_tool_and_the_given_settings(monkeypatch):
  monkeypatch.setenv("OPENAI_API_KEY", "test-key")
  name = "openai/a-model-without-a-file"
  info = get_model_configuration(name)
  with patch.object(ModelFactory, "_create_llm") as create:
    check.send_check_request(name, info)

  assert create.call_args.args[0] == info
  (tools,), _ = create.return_value.bind_tools.call_args
  assert [tool["name"] for tool in tools] == ["check_report"]
  create.return_value.bind_tools.return_value.invoke.assert_called_once()


def test_a_missing_key_is_reported_as_a_missing_key(monkeypatch):
  monkeypatch.delenv("OPENAI_API_KEY", raising=False)
  monkeypatch.delenv("OPENAI_API_KEYS", raising=False)
  name = "openai/a-model-without-a-file"
  with patch.object(ModelFactory, "_resolve_api_keys", return_value=[]):
    outcome = check.check_model(name)

  assert outcome.outcome == check.CREDENTIAL
  assert "OPENAI_API_KEY is not set" in check.report(outcome)


def test_the_default_settings_file_is_not_a_model(tmp_path):
  """It lives beside the model files and is never listed as one."""
  listed = model_documents.model_document_paths(model_config.MODEL_CONFIG_DIR)

  assert model_documents.DEFAULT_SETTINGS_PATH.is_file()
  assert model_documents.DEFAULT_SETTINGS_PATH.parent == (
      model_config.MODEL_CONFIG_DIR
  )
  assert model_documents.DEFAULT_SETTINGS_PATH not in listed
  assert listed


@pytest.mark.parametrize(
    "content,message",
    (
        ('{"pricing": {}}', "pricing: unknown section"),
        (
            '{"capabilities": {"context_window": 1}}',
            "capabilities.context_window: not a setting with a default",
        ),
        ('{"providers": []}', "providers: expected an object"),
        (
            '{"providers": {"openai": {"generation": {"betas": []}}}}',
            "providers.openai.generation.betas: not a setting with a default",
        ),
        (
            (
                '{"generation": {"thinking_level": "high", "thinking_level":'
                ' "low"}}'
            ),
            "duplicate JSON field",
        ),
    ),
)
def test_the_default_settings_file_holds_only_settings_with_a_default(
    tmp_path, content, message
):
  path = tmp_path / "_default.json"
  path.write_text(content)

  with pytest.raises(ValueError, match=message.replace(".", r"\.")):
    model_documents.read_default_settings(path)


def test_a_provider_adds_its_own_defaults_to_the_shared_ones():
  defaults = {
      "capabilities": {"supports_thinking": True},
      "generation": {"thinking_level": "high"},
      "providers": {
          "openai": {"generation": {"responses_reasoning_replay": True}}
      },
  }

  assert model_documents.default_settings_for("openai", defaults) == {
      "capabilities": {"supports_thinking": True},
      "generation": {
          "thinking_level": "high",
          "responses_reasoning_replay": True,
      },
  }
  assert model_documents.default_settings_for("google", defaults) == {
      "capabilities": {"supports_thinking": True},
      "generation": {"thinking_level": "high"},
  }
