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

"""Check request for models that run with the default settings.

A `provider/model` reference that no configuration file describes is run with
the default settings (`model_config.default_native_model_info`): reasoning at
high effort, temperature 1.0, no output cap. A provider that does not accept
one of them answers every request of an evaluation with the same error. One
small request with exactly those settings, sent before the image build and
before any task, shows that at once:

- The reasoning setting is what the evaluation is meant to run with, so a
  provider that rejects it stops the command, with the provider's answer.
- A temperature is a parameter that several reasoning models do not take. A
  provider that rejects only the temperature does not stop the command; the
  run sends none.
- Anthropic requires an output cap in every request. The model's maximum is
  read from Anthropic's model list.

What the check finds is written as JSON (`--resolved_out`), and the launcher
hands it to the run in `RESOLVED_DEFAULT_SETTINGS_ENV`, so that every request
of the run uses the settings that were checked. The bare harness and the
end-user harness adapters read the same record, so the check holds for both.

The context window and the output limit of a model are facts about the model
and have no default. OpenCode cannot run a model without them, so a model
without a configuration that is selected for OpenCode (`--opencode_models`)
stops the command before any request is sent.

Run as a module by `multiverse eval`:

  python -m multiverse.providers.default_settings_check MODEL [MODEL ...]

The exit status is 1 when a provider rejects the settings, the model name or
the credential, or when OpenCode lacks the limits of a model, and 0 otherwise.
A check that cannot be made (rate limit, server error, no connection) does not
stop the evaluation.
"""

import argparse
import dataclasses
import json
import os
from pathlib import Path
import re
import sys
from typing import Optional
from typing import Sequence

# Limit on one check request, in seconds. A reasoning model answers the
# request below within a few seconds; the limit only bounds a hanging one.
CHECK_TIMEOUT_SECONDS = 120

ACCEPTED = "accepted"
REJECTED = "rejected"
UNKNOWN_MODEL = "unknown_model"
CREDENTIAL = "credential"
NOT_CHECKED = "not_checked"
# OpenRouter routes a request to one of several hosts of a model and leaves
# out a parameter that the model does not take, without an error. Its model
# list states what a model takes, and a request that no host can serve is
# answered with 404.
NO_TOOL_USE = "no_tool_use"
NO_REASONING = "no_reasoning"
NO_ENDPOINT = "no_endpoint"
# Outcomes that would fail every request of the evaluation as well, or run
# it without the reasoning that the default settings ask for.
_STOPPING_OUTCOMES = frozenset({
    REJECTED,
    UNKNOWN_MODEL,
    CREDENTIAL,
    NO_TOOL_USE,
    NO_REASONING,
    NO_ENDPOINT,
})

OPENROUTER_MODEL_LIST_URL = "https://openrouter.ai/api/v1/models"

_CHECK_TOOL = {
    "name": "report",
    "description": "Reports the status of the model.",
    "parameters": {
        "type": "object",
        "properties": {
            "status": {
                "type": "string",
                "description": "The status to report.",
            }
        },
        "required": ["status"],
    },
}
_CHECK_INSTRUCTION = "Call the tool check_report with the status ready."

_EXAMPLE_BY_PROVIDER = {
    "openai": (
        "openai-responses.json (a reasoning model) or openai-standard.json"
    ),
    "anthropic": "anthropic-adaptive.json or anthropic-manual.json",
    "google": "google.json",
    "openrouter": "openrouter.json",
}


@dataclasses.dataclass(frozen=True)
class CheckOutcome:
  """What the provider answered to the check request of one model.

  `resolved` holds what the run has to send differently from the plain
  defaults (see `model_config.resolved_default_model_info`); `info` is the
  record that the last request was built from.
  """

  model: str
  outcome: str
  http_status: Optional[int] = None
  detail: str = ""
  resolved: dict = dataclasses.field(default_factory=dict)
  info: object = None


def describe_settings(info) -> str:
  """The settings of a model record, as they are sent to its provider."""
  parts = []
  if info.supports_thinking:
    parts.append(f"reasoning effort {str(info.thinking_level).lower()}")
  temperature = info.request_temperature()
  parts.append(
      "no temperature" if temperature is None else f"temperature {temperature}"
  )
  cap = info.request_output_cap()
  if cap is not None:
    parts.append(f"output cap {cap}")
  elif info.provider == "anthropic":
    parts.append("the Anthropic client's fixed output cap")
  else:
    parts.append("no output cap")
  return ", ".join(parts)


def classify_failure(
    error: BaseException, provider: Optional[str] = None
) -> tuple[str, Optional[int]]:
  """Sort a failed check request by what an evaluation would meet.

  The HTTP status decides. 401 and 403 are a credential the provider does
  not accept, 404 a model name it does not serve, 408, 429 and 5xx a
  provider that could not answer now. Every other status is the provider's
  answer to the request itself, which the settings caused. OpenRouter also
  answers 404 when it knows the model and none of its hosts can serve the
  request, so its 404 is not read as an unknown name.
  """
  from multiverse.model_registry.exceptions import APIKeyMissingError
  from multiverse.model_registry.exceptions import ModelNotSupportedError
  from multiverse.tool_server.infra import http_status_from_exception

  if isinstance(error, APIKeyMissingError):
    return CREDENTIAL, None
  if isinstance(error, ModelNotSupportedError):
    return REJECTED, None
  status = http_status_from_exception(error)
  if status is None:
    return NOT_CHECKED, None
  if status in (401, 403):
    return CREDENTIAL, status
  if status == 404:
    return (NO_ENDPOINT if provider == "openrouter" else UNKNOWN_MODEL), status
  if status in (408, 429) or status >= 500:
    return NOT_CHECKED, status
  if 400 <= status <= 499:
    return REJECTED, status
  return NOT_CHECKED, status


def openrouter_supported_parameters(
    model_name: str,
) -> tuple[bool, Optional[frozenset]]:
  """Whether OpenRouter's model list has this model, and what it takes.

  Returns (listed, parameters). `listed` is False only when the list was
  read and has no entry of exactly this name. `parameters` is None when the
  list could not be read or states none for the model; the check request
  alone then decides.
  """
  import urllib.request

  try:
    with urllib.request.urlopen(OPENROUTER_MODEL_LIST_URL, timeout=30) as reply:
      models = json.load(reply)["data"]
    for model in models:
      if model.get("id") == model_name:
        parameters = model.get("supported_parameters")
        if isinstance(parameters, list):
          return True, frozenset(str(name) for name in parameters)
        return True, None
  except Exception:  # noqa: BLE001 - the list is an optional source
    return True, None
  return False, None


def anthropic_output_limit(info) -> Optional[int]:
  """The model's maximum output, as Anthropic's model list reports it.

  None when the list cannot be read or does not state a limit; the client
  then sends its fixed cap.
  """
  try:
    import anthropic

    from multiverse.providers.model_factory import ModelFactory

    keys = ModelFactory._resolve_api_keys(info)
    if not keys:
      return None
    model = anthropic.Anthropic(api_key=keys[0]).models.retrieve(
        info.name, timeout=30
    )
    limit = model.model_dump().get("max_tokens")
  except Exception:  # noqa: BLE001 - the limit is optional
    return None
  return limit if type(limit) is int and limit > 0 else None


def send_check_request(model_name: str, info) -> None:
  """One request built from `info`, with one tool. Raises what the client raises."""
  from multiverse.execution.schema_processing import SchemaProcessor
  from multiverse.model_registry.exceptions import APIKeyMissingError
  from multiverse.providers.messages import HumanMessage
  from multiverse.providers.model_factory import ModelFactory

  tools = SchemaProcessor().transform_schema(
      [dict(_CHECK_TOOL)], "check", model_name
  )
  api_keys = ModelFactory._resolve_api_keys(info)
  if not api_keys:
    raise APIKeyMissingError(info.provider)
  client = ModelFactory._create_llm(info, api_keys).bind_tools(tools)
  client.invoke([HumanMessage(content=_CHECK_INSTRUCTION)])


def _attempt(model_name: str, info, resolved: dict) -> CheckOutcome:
  try:
    send_check_request(model_name, info)
  except Exception as error:  # noqa: BLE001 - the provider's answer is the result
    outcome, status = classify_failure(error, info.provider)
    return CheckOutcome(
        model_name, outcome, status, _error_text(error), dict(resolved), info
    )
  return CheckOutcome(model_name, ACCEPTED, resolved=dict(resolved), info=info)


def check_model(model_name: str) -> CheckOutcome:
  """Check the default settings of one model without a configuration."""
  from multiverse.model_registry.model_config import get_model_configuration

  info = get_model_configuration(model_name)
  resolved = {}
  if info.provider == "anthropic" and info.max_tokens is None:
    limit = anthropic_output_limit(info)
    if limit is not None:
      resolved["max_tokens"] = limit
      info = dataclasses.replace(info, max_tokens=limit)
  listed = True
  if info.provider == "openrouter":
    listed, parameters = openrouter_supported_parameters(info.name)
    if parameters is not None:
      if "tools" not in parameters:
        return CheckOutcome(model_name, NO_TOOL_USE, info=info)
      if not parameters & {"reasoning", "reasoning_effort"}:
        return CheckOutcome(model_name, NO_REASONING, info=info)
      if "temperature" not in parameters:
        resolved["send_temperature"] = False
        info = dataclasses.replace(
            info, supports_sampling=False, default_temperature=None
        )

  outcome = _attempt(model_name, info, resolved)
  if not listed and outcome.outcome in (REJECTED, NO_ENDPOINT):
    # OpenRouter's list has no model of this name, and the request failed:
    # the name is the cause, not a setting.
    return dataclasses.replace(outcome, outcome=UNKNOWN_MODEL)
  if outcome.outcome != REJECTED or info.request_temperature() is None:
    return outcome
  # The request carried a temperature. Whether that is what the provider
  # rejected shows in the same request without one.
  without_temperature = dataclasses.replace(
      info, supports_sampling=False, default_temperature=None
  )
  return _attempt(
      model_name, without_temperature, {**resolved, "send_temperature": False}
  )


def _error_text(error: BaseException) -> str:
  text = " ".join(str(error).split())
  # OpenRouter's answers carry the identifier of the account.
  text = re.sub(r"(['\"]user_id['\"]:\s*['\"])[^'\"]*", r"\1[REDACTED]", text)
  name = type(error).__name__
  if not text:
    return name
  if len(text) > 600:
    text = text[:600] + " ..."
  return f"{name}: {text}"


def report(outcome: CheckOutcome, credential_values=()) -> str:
  """The message for one outcome: what was sent, the answer, what to do."""
  from multiverse.utils.secure_output import redact_credential_text

  model = outcome.model
  info = outcome.info
  settings = describe_settings(info)
  status = (
      f" (HTTP {outcome.http_status})"
      if outcome.http_status is not None
      else ""
  )
  detail = redact_credential_text(outcome.detail, tuple(credential_values))
  if outcome.outcome == ACCEPTED:
    lines = [
        f"{model}: the provider accepts the default settings ({settings})."
    ]
    if outcome.resolved.get("send_temperature") is False:
      lines.append(
          "  The provider takes no temperature for this model, so the run"
          " sends none and the provider's own applies."
      )
    if "max_tokens" in outcome.resolved:
      lines.append(
          "  The output cap is the model's maximum in the provider's model"
          " list."
      )
    return "\n".join(lines)
  if outcome.outcome == NOT_CHECKED:
    return (
        f"{model}: the default settings could not be checked, because the"
        f" provider did not answer the check request{status}: {detail}\n"
        "  The evaluation continues."
    )
  if outcome.outcome == CREDENTIAL:
    cause = (
        f"the provider does not accept the credential in {info.api_key_env}"
        if outcome.http_status is not None
        else f"{info.api_key_env} is not set"
    )
    return (
        f"Error: {model}: {cause}{status}: {detail}\n"
        f"  Set {info.api_key_env} in .env or in the shell to a key that can"
        " use this model."
    )
  if outcome.outcome == UNKNOWN_MODEL:
    return (
        f"Error: {model}: the provider does not serve a model of this name,"
        f" or the key has no access to it{status}: {detail}\n"
        "  Check the name after the slash against the provider's model list."
    )
  if outcome.outcome == NO_TOOL_USE:
    return (
        f"Error: {model}: OpenRouter's model list states no tool use for"
        " this model, and every MultiVerse task is solved with tool calls.\n"
        "  Evaluate a model that supports tool use."
    )
  if outcome.outcome == NO_REASONING:
    return (
        f"Error: {model} has no configuration file, and OpenRouter's model"
        " list states no reasoning parameter for it. OpenRouter would leave"
        " the default reasoning setting out without an error, and the model"
        " would run without reasoning.\n"
        "  Add a configuration file for this model with"
        ' "supports_thinking": false: copy multiverse/model_registry/configs/'
        "examples/openrouter.json, and see multiverse/model_registry/configs/"
        "README.md."
    )
  if outcome.outcome == NO_ENDPOINT:
    return (
        f"Error: {model}: OpenRouter found no host that serves this"
        f" request{status}.\n"
        f"  Sent: {settings}, with one tool.\n"
        f"  Answer: {detail}\n"
        "  The answer names what no host supports. If it is a setting, add a"
        " configuration file that sets it differently: copy"
        " multiverse/model_registry/configs/examples/openrouter.json."
    )
  example = _EXAMPLE_BY_PROVIDER.get(info.provider, "an example")
  return (
      f"Error: {model} has no configuration file, and its provider does not"
      f" accept the default settings{status}.\n"
      f"  Sent: {settings}, with one tool.\n"
      f"  Answer: {detail}\n"
      "  Add a configuration file for this model that sets what the answer"
      " asks for: copy multiverse/model_registry/configs/examples/"
      f"{example}, and see multiverse/model_registry/configs/README.md."
  )


def opencode_limits_message(model_name: str) -> Optional[str]:
  """Why OpenCode cannot run a model without a configuration, or None.

  OpenCode takes the context window and the output limit of a model from its
  model catalog, and a run builds that catalog from the model records. The
  two limits have no default, so the record of a model without a
  configuration lacks them. The verdict is the one of the catalog builder
  that the run itself uses.
  """
  from multiverse.model_registry.harness_artifacts import build_opencode_catalog
  from multiverse.model_registry.harness_artifacts import ModelArtifactError
  from multiverse.model_registry.model_config import get_model_configuration

  info = get_model_configuration(model_name)
  try:
    build_opencode_catalog(selected_model=info)
  except ModelArtifactError as error:
    if info.context_window is not None and info.max_output_tokens is not None:
      return f"Error: {model_name}: OpenCode cannot run this model: {error}"
    example = _EXAMPLE_BY_PROVIDER.get(info.provider, "an example")
    return (
        f"Error: {model_name} has no configuration file, and OpenCode needs the"
        " context window and the output limit of a model. OpenCode reads both"
        " from its model catalog, which a run builds from the configuration"
        " files, and neither has a default.\n  Add a configuration file for"
        " this model that states capabilities.context_window and"
        " capabilities.max_output_tokens: copy"
        f" multiverse/model_registry/configs/examples/{example}, and see"
        " multiverse/model_registry/configs/README.md. The bare harness and"
        " the other harnesses do not need the two limits."
    )
  return None


def check_models(
    model_names: Sequence[str],
    *,
    resolved_out: Optional[str] = None,
    opencode_models: Sequence[str] = (),
) -> int:
  """Check every model that runs with the default settings; 0 or 1.

  `opencode_models` are the action models that run under OpenCode. One of
  them that has no configuration stops the check before any request, because
  no answer of a provider could make the run start.
  """
  from multiverse.credentials.views import create_credential_snapshot
  from multiverse.credentials.views import install_credential_snapshot
  from multiverse.model_registry.model_config import get_model_configuration
  from multiverse.model_registry.model_config import resolved_settings_key
  from multiverse.model_registry.model_config import uses_default_settings

  selected = [
      name for name in dict.fromkeys(model_names) if uses_default_settings(name)
  ]
  resolved = {}
  stopped = False
  missing_limits = [
      message
      for message in (
          opencode_limits_message(name)
          for name in dict.fromkeys(opencode_models)
          if name in selected
      )
      if message
  ]
  if missing_limits:
    print("\n".join(missing_limits), file=sys.stderr, flush=True)
    selected = []
    stopped = True
  if selected:
    env_path = Path.cwd() / ".env"
    snapshot = create_credential_snapshot(
        tuple(selected), env_path=env_path, vllm_profile=None
    )
    install_credential_snapshot(snapshot)
    credential_values = tuple(getattr(snapshot, "credential_values", ()) or ())
    for name in selected:
      print(
          f"### Checking the default settings of {name}, which has no"
          " configuration file ###",
          flush=True,
      )
      outcome = check_model(name)
      stops = outcome.outcome in _STOPPING_OUTCOMES
      print(
          report(outcome, credential_values),
          file=sys.stderr if stops else sys.stdout,
          flush=True,
      )
      stopped = stopped or stops
      if outcome.outcome == ACCEPTED and outcome.resolved:
        info = get_model_configuration(name)
        resolved[resolved_settings_key(info.provider, info.name)] = (
            outcome.resolved
        )
  if resolved_out:
    Path(resolved_out).write_text(
        json.dumps(resolved, sort_keys=True), encoding="utf-8"
    )
  return 1 if stopped else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
  parser = argparse.ArgumentParser(
      description=(
          "Send one check request for each model that runs with the default"
          " settings."
      )
  )
  parser.add_argument("models", nargs="+")
  parser.add_argument(
      "--resolved_out",
      default=None,
      help="File for the settings that the run has to use, as JSON.",
  )
  parser.add_argument(
      "--opencode_models",
      nargs="*",
      default=(),
      help="Agent models that run under OpenCode, which needs their limits.",
  )
  from multiverse.credentials.views import credential_snapshot_scope

  args = parser.parse_args(argv)
  with credential_snapshot_scope():
    return check_models(
        args.models,
        resolved_out=args.resolved_out,
        opencode_models=args.opencode_models,
    )


if __name__ == "__main__":
  import warnings

  # Only the outcome of the check belongs on the screen of `multiverse eval`.
  warnings.filterwarnings("ignore")
  # The limit must be in the environment before multiverse.config is imported.
  os.environ["MULTIVERSE_MODEL_CALL_TIMEOUT_SECONDS"] = str(
      CHECK_TIMEOUT_SECONDS
  )
  # The check establishes what a run resolves, so it starts from the plain
  # defaults and not from an earlier result.
  os.environ.pop("MULTIVERSE_RESOLVED_DEFAULT_SETTINGS", None)
  sys.exit(main())
