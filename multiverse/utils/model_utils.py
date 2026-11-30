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

"""Helpers for tool execution, retries and model request settings."""

from contextlib import contextmanager
import contextvars
import copy
import json
import os
import random
import time
from typing import Optional

from tenacity import retry_if_exception
from tenacity import RetryCallState
from tenacity import Retrying
from tenacity.stop import stop_base
from tenacity.wait import wait_base

from multiverse.config import CONTENT_DIR
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import TOOL_CALL_TIMEOUT_SECONDS
from multiverse.credentials.rotation import is_google_quota_403
from multiverse.credentials.rotation import is_invalid_key_error
from multiverse.credentials.rotation import is_rotatable_error
from multiverse.credentials.rotation import KEY_REPLACEMENT_AVAILABLE_ATTR
from multiverse.credentials.rotation import KEY_ROTATION_HANDLED_ATTR
from multiverse.credentials.rotation import mark_google_quota_403_retry_exhausted
from multiverse.credentials.rotation import mark_key_rotation_result
from multiverse.exceptions import connector_failure_outcome_from_exception
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.connector_registry import loaded_connector_modules
from multiverse.model_registry.model_config import CLAUDE_MANUAL_THINKING_BUDGET_TOKENS
from multiverse.model_registry.model_config import CLAUDE_MANUAL_THINKING_PREFIXES
from multiverse.model_registry.model_config import get_wire_model_info
from multiverse.model_registry.model_config import ModelConfig
from multiverse.model_registry.model_config import registered_models_where
from multiverse.model_registry.model_config import require_supported_thinking_effort
from multiverse.model_registry.model_config import selected_thinking_effort
from multiverse.model_registry.provider_contracts import explicitly_non_reasoning
from multiverse.model_registry.provider_contracts import litellm_capability_metadata
from multiverse.model_registry.provider_contracts import matches_provider
from multiverse.providers.litellm_gemini_contract import uses_gemini_thinking_contract
from multiverse.providers.terminal_outcome import enforce_message_terminal_outcome
from multiverse.tool_server.filesystem import cleanup_brokered_files
from multiverse.tool_server.filesystem import DEFAULT_AGENT_FILE_ROOT
from multiverse.tool_server.filesystem import materialize_route_filesystem_result
from multiverse.tool_server.filesystem import prepare_route_filesystem_arguments
from multiverse.tool_server.filesystem import restore_persisted_filesystem_arguments
from multiverse.utils.deadline import monotonic_now
from multiverse.utils.deadline import remaining_seconds
from multiverse.utils.deadline import scoped_deadline
from multiverse.utils.exception_log import log_exception
from multiverse.utils.notebook_utils import run_within_wall_clock_budget
from multiverse.utils.timing import timing

# The harness (serve_harness) coerces every tool call's args through the tool
# schema before invoking the function. Reuse those helpers in the in-process
# LLM path so both paths accept the same argument shapes, including
# integral floats for integer parameters. If the serving helper cannot import
# in a reduced environment, fall back to no coercion.
try:
  from multiverse.tool_server.serving import json_schema_to_pydantic
  from multiverse.tool_server.serving import params_to_kwargs

  _HAS_TOOL_SERVING = True
except ImportError:  # pragma: no cover - serving helper present in eval image
  _HAS_TOOL_SERVING = False

# Set global variable
ROOT_FOLDER = str(CONTENT_DIR)

_TOOL_PARAM_CACHE: dict = {}


def _tool_params(module_name, function_name):
  """The committed Schemas/<module>.json parameters for a tool, or None."""
  key = (module_name, function_name)
  if key not in _TOOL_PARAM_CACHE:
    params = None
    try:
      with open(
          os.path.join(ROOT_FOLDER, "Schemas", f"{module_name}.json")
      ) as f:
        for item in json.load(f):
          if item.get("name") == function_name:
            params = item.get("parameters")
            break
    except (OSError, ValueError):
      params = None
    _TOOL_PARAM_CACHE[key] = params
  return _TOOL_PARAM_CACHE[key]


def coerce_tool_args(module_name, function_name, args):
  """Coerce model-produced args against the tool schema EXACTLY the way
  serve_harness does (json_schema_to_pydantic + params_to_kwargs), so the
  in-process path and the harness path hand the function identical kwargs —
  most importantly float-valued integer args (50.0 -> 50). Falls back to the
  raw args when the schema is missing or an ordinary declared value can't be
  coerced (the function then raises its own error, caught by execute_func as
  before). An explicit ``additionalProperties: false`` rejection is preserved
  instead of falling through: that constraint belongs to the published schema,
  and otherwise the in-process path could accept an argument REST/MCP rejects.
  """
  if not _HAS_TOOL_SERVING or not isinstance(args, dict):
    return args
  params = _tool_params(module_name, function_name)
  if not params:
    return args
  try:
    model = json_schema_to_pydantic(
        f"{module_name}_{function_name}_Input", params
    )
    if isinstance(model, type) and hasattr(model, "model_fields"):
      return params_to_kwargs(model(**args))
  except Exception as error:  # noqa: BLE001 - inspect then fall through
    errors = getattr(error, "errors", None)
    if callable(errors):
      try:
        if any(item.get("type") == "extra_forbidden" for item in errors()):
          raise
      except (AttributeError, TypeError):
        pass
    return args
  return args


def execute_func(module_name, function_name, args):
  brokered_paths = []
  semantic_args = None
  func = None
  route = f"/{module_name}/{function_name}"
  stage = "lookup"
  try:
    func = getattr(loaded_connector_modules.get(module_name), function_name)
    stage = "preparation"
    args = copy.deepcopy(coerce_tool_args(module_name, function_name, args))
    # The direct LLM/replay paths execute connector functions in-process,
    # so they do not pass through MultiVerse's REST/MCP dispatcher. Apply the
    # same exact route-qualified filesystem policy here: only the eight audited
    # file-taking arguments may consume a file, and that file must be admitted
    # from the per-sample scratch root through an immutable broker copy.
    # Ordinary path-looking strings on every other route remain ordinary data.
    semantic_args, brokered_paths = prepare_route_filesystem_arguments(
        route,
        args,
        os.environ.get("MULTIVERSE_AGENT_FILE_ROOT", DEFAULT_AGENT_FILE_ROOT),
    )
    stage = "connector_call"
    try:
      result = func(**args)
    except (EvaluationDispositionError, UnscoredExecutionError):
      raise
    except Exception as error:
      outcome = connector_failure_outcome_from_exception(
          error, tool_name=f"{module_name}_{function_name}", connector=func
      )
      if outcome is not None:
        raise outcome from error
      raise
    stage = "postprocessing"
    result = materialize_route_filesystem_result(
        route,
        result,
        os.environ.get("MULTIVERSE_AGENT_FILE_ROOT", DEFAULT_AGENT_FILE_ROOT),
    )
    print(
        f"\n*** Function {function_name} executed. Here are the results ***\n"
    )
    print(result)
    return result
  except (EvaluationDispositionError, UnscoredExecutionError):
    # A connector may itself be a provider-backed boundary or may detect a
    # trusted protocol failure. Preserve that typed outcome by identity;
    # neither case is ordinary tool output for the model to repair.
    raise
  except Exception as e:
    expected_model_error = stage == "connector_call" or (
        stage in {"lookup", "preparation"}
        and isinstance(e, (AttributeError, KeyError, TypeError, ValueError))
    )
    if not expected_model_error:
      raise UnscoredExecutionError(
          error_kind=f"tool_{stage}_failed",
          phase="tool_call",
          detail=f"local {stage} failed for {module_name}_{function_name}",
      ) from e
    log_exception(
        e, "tool_call", {"module": module_name, "function": function_name}
    )
    print(f"An error occurred while executing the function: {e}")
    return (
        "An error occurred while executing the function:"
        f" {str({type(e).__name__: str(e)})}."
    )
  finally:
    try:
      if func is not None and semantic_args is not None:
        restore_persisted_filesystem_arguments(route, func, args, semantic_args)
      cleanup_brokered_files(brokered_paths)
    except Exception as cleanup_error:
      raise UnscoredExecutionError(
          error_kind="tool_cleanup_failed",
          phase="tool_call",
          detail=f"local cleanup failed for {module_name}_{function_name}",
      ) from cleanup_error


def process_model_response(model_response, modules):
  if model_response.tool_calls:
    function_responses = []
    for function_call in model_response.tool_calls:
      id = function_call["id"]
      full_function_name = function_call["name"]
      args = function_call["args"]
      print(f"\nFunction to call: {full_function_name}")
      print(f"Arguments: {args}\n")
      module_name = ""
      function_name = ""
      for module in sorted(modules, key=len, reverse=True):
        if full_function_name.startswith(f"{module}_"):
          module_name = module
          function_name = full_function_name.split(f"{module}_", 1)[1]
          break
      if not module_name or not function_name:
        print(f"Invalid function name format: {full_function_name}")
        function_responses.append({
            "function_name": full_function_name,
            "id": id,
            "response": f"Invalid function name format: {full_function_name}",
            "status": "error",
        })
        continue
      try:
        with timing.time_call(f"tool:{full_function_name}"):
          tool_result = run_within_wall_clock_budget(
              lambda: execute_func(module_name, function_name, args),
              TOOL_CALL_TIMEOUT_SECONDS,
              error_kind="tool_call_timeout",
              phase="tool_call",
              subject=full_function_name,
          )
        function_responses.append({
            "function_name": full_function_name,
            "id": id,
            "response": tool_result,
            "status": "success",
        })
      except (EvaluationDispositionError, UnscoredExecutionError):
        # These exceptions are trusted evaluation outcomes, not tool output.
        # Turning one into a model-visible error string would let a provider,
        # transport, or harness failure continue to an ordinary scored turn.
        raise
      except Exception as e:
        # ``execute_func`` converts ordinary connector validation/business
        # errors into its return value. Anything still escaping this boundary
        # is a local execution failure, not model-authored tool feedback.
        raise UnscoredExecutionError(
            error_kind="tool_execution_boundary_failed",
            phase="tool_call",
            detail=f"direct execution failed for {full_function_name}",
        ) from e
    return {"function_call": True, "function_responses": function_responses}
  else:
    print("\nNo function call found in the response.\n")
    return {"function_call": False}


def is_rate_limit_error(exception):
  """Check if an exception is a rate limit (429) error."""
  # Check for status_code attribute
  if hasattr(exception, "status_code") and exception.status_code == 429:
    return True
  # Check for code attribute (Google API errors)
  if hasattr(exception, "code") and exception.code == 429:
    return True
  # Check string representation for various rate limit indicators
  error_str = str(exception).upper()
  return (
      "429" in error_str
      or "RESOURCE_EXHAUSTED" in error_str
      or "RATE_LIMIT" in error_str
  )


def is_billing_error(exception):
  """Check if an exception is a billing/payment required (402) error."""
  # Check for status_code attribute
  if hasattr(exception, "status_code") and exception.status_code == 402:
    return True
  # Check for code attribute (Google API errors)
  if hasattr(exception, "code") and exception.code == 402:
    return True
  # Check string representation for billing error indicators
  error_str = str(exception).upper()
  return "ERROR CODE: 402" in error_str or "PAYMENT_REQUIRED" in error_str


def is_retryable_transient(exception):
  """Check if an exception is transient (5xx/529, 408, or network)."""
  if isinstance(exception, (TimeoutError, ConnectionError)):
    return True
  for attr in ("status_code", "http_status", "code"):
    val = getattr(exception, attr, None)
    # 499 CANCELLED: Gemini can cancel in-flight calls under load.
    if val in (408, 429, 499, 500, 502, 503, 504, 529):
      return True
  # Include the exception class name in the haystack: timeout/connection
  # errors often carry the signal only in the type — str(e) is e.g.
  # "Request timed out." or "Gemini API call timed out after 240s", which
  # contains none of the class-name tokens below.
  error_str = f"{type(exception).__name__}: {exception}".upper()
  return any(
      tok in error_str
      for tok in (
          " 408",
          " 499",
          " 500",
          " 502",
          " 503",
          " 504",
          " 529",
          "UNAVAILABLE",
          "OVERLOADED",
          "INTERNAL ERROR",
          "DEADLINE_EXCEEDED",
          "TIMEOUT",
          "TIMED OUT",
          "CONNECTIONERROR",
          "REMOTEDISCONNECTED",
          "READTIMEOUT",
          # RemoteProtocolError and ConnectError can describe these network
          # failures without including any of the exception-name tokens above.
          "SERVER DISCONNECTED",
          "CONNECTION RESET",
      )
  )


# --- Unified retry policy: single source of truth ---
# Constants live in `retry_policy.py` so they can be COPYed into the
# hermes Docker image (which doesn't import the rest of this module) and
# stay byte-equal with the orchestrator-side helpers.
from multiverse.utils.retry_policy import RETRY_POLICY_ATTEMPTS
from multiverse.utils.retry_policy import RETRY_POLICY_BASE
from multiverse.utils.retry_policy import RETRY_POLICY_CAP
from multiverse.utils.retry_policy import RETRY_POLICY_INITIAL
from multiverse.utils.retry_policy import RETRY_POLICY_JITTER


def make_openhands_retry_config():
  """Return kwargs for openhands.sdk.LLM ctor populated from the unified policy.

  OpenHands SDK has no native jitter knob — minor expressivity gap accepted.
  """
  return {
      "num_retries": RETRY_POLICY_ATTEMPTS,
      "retry_min_wait": RETRY_POLICY_INITIAL,
      "retry_max_wait": RETRY_POLICY_CAP,
      "retry_multiplier": RETRY_POLICY_BASE,
  }


# Registered Claude models declare their thinking contract. The 4.5 manual
# fallback shares CLAUDE_MANUAL_THINKING_PREFIXES with anthropic_client.py.
_CLAUDE_OPUS_4_5_PREFIX = "claude-opus-4-5"
_CLAUDE_4_5_MAX_TOKENS = 64000

# Derived from `supports_sampling=False` on the registrations: the reviewed
# Flash releases that use thinking levels without sampling controls. Declaring
# the capability on the model is what keeps this gate exact -- an older or
# unknown Gemini model is simply not registered with it.
_OPENHANDS_GEMINI_NO_SAMPLING_MODELS = tuple(
    ref.split("/", 1)[1]
    for ref in registered_models_where(
        lambda info: info.provider == "google" and not info.supports_sampling
    )
)


def _effective_adapter_info(model: str, model_info=None):
  """Prefer the selected record, including models.json, over a wire-id guess."""
  if model_info is not None:
    return model_info
  registered = get_wire_model_info(model)
  if registered is not None:
    return registered
  try:
    from multiverse.model_registry.model_config import get_model_configuration

    return get_model_configuration(model)
  except ValueError:
    return None


def _declared_reasoning_effort(model_info=None) -> Optional[str]:
  """The declared effort a harness sends, or None when it sends none.

  There is no default level: a thinking model that sends an effort declares
  ``thinking_level`` (validated at load) and a missing one raises. None means
  no effort is sent: an unresolved model (no registry facts), a model that
  does not think, or a manual-budget Claude that thinks by token budget.
  """
  if model_info is None or getattr(model_info, "provider", None) == "unknown":
    return None
  if getattr(model_info, "supports_thinking", False) is not True:
    return None
  if (
      getattr(model_info, "thinking_contract", None) == "manual_budget"
      and getattr(model_info, "thinking_effort_with_manual_budget", False)
      is not True
  ):
    return None
  level = getattr(model_info, "thinking_level", None)
  ladder = getattr(model_info, "thinking_efforts", None)
  return require_supported_thinking_effort(
      str(getattr(model_info, "name", "model")),
      str(getattr(model_info, "provider", "unknown")),
      tuple(ladder) if isinstance(ladder, (tuple, list)) else None,
      selected_thinking_effort(level if isinstance(level, str) else None),
  )


def _required_effort(effort: Optional[str], model: str) -> str:
  """Adaptive Claude thinking needs an effort; there is no default one."""
  if effort is None:
    raise ValueError(
        f"{model!r}: adaptive thinking needs a declared thinking_level;"
        " register the model with one (there is no default effort)"
    )
  return effort


def registry_request_temperature(model: str, model_info=None, fallback=None):
  """The registry temperature for ``model`` (None: send no sampling).

  The selected record wins, then the registered wire record; only an
  unregistered model keeps the caller's ``fallback``.
  """
  info = model_info if model_info is not None else get_wire_model_info(model)
  if info is None or not callable(getattr(info, "request_temperature", None)):
    return fallback
  return info.request_temperature()


def _claude_thinking_contract(
    model: str, model_info=None
) -> tuple[str, Optional[int], bool]:
  """Anthropic request shape for `model`, as (contract, budget, effort).

  The registration is authoritative. The prefix fallback below still covers
  Claude ids with no registration -- `anthropic/<any-name>` references and
  models.json aliases both reach these helpers -- so an unknown 4.5-generation
  id keeps its manual budget instead of 400ing on adaptive thinking.
  """
  info = _effective_adapter_info(model, model_info)
  if info is not None and info.thinking_contract is not None:
    return (
        info.thinking_contract,
        info.thinking_budget_tokens,
        info.thinking_effort_with_manual_budget,
    )
  if _is_manual_thinking_claude_4_5(model):
    return (
        "manual_budget",
        CLAUDE_MANUAL_THINKING_BUDGET_TOKENS,
        _is_claude_opus_4_5(model),
    )
  return ("adaptive", None, False)


def _is_manual_thinking_claude_4_5(model: str) -> bool:
  bare = model.split("/", 1)[-1].lower()
  return any(
      bare == prefix or bare.startswith(prefix + "-")
      for prefix in CLAUDE_MANUAL_THINKING_PREFIXES
  )


def _reject_ambiguous_claude_4_5_like_model(model: str, info=None) -> None:
  """Fail closed when an unknown id would trigger SDK substring heuristics."""
  if not matches_provider(info, "anthropic", True):
    return
  bare = model.split("/", 1)[-1].lower()
  if any(
      bare.startswith(prefix)
      and bare != prefix
      and not bare.startswith(prefix + "-")
      for prefix in CLAUDE_MANUAL_THINKING_PREFIXES
  ):
    raise ValueError(
        f"ambiguous Claude 4.5-like model id is unsupported: {model!r}"
    )


def _is_claude_opus_4_5(model: str) -> bool:
  bare = model.split("/", 1)[-1].lower()
  return bare == _CLAUDE_OPUS_4_5_PREFIX or bare.startswith(
      _CLAUDE_OPUS_4_5_PREFIX + "-"
  )


def make_openhands_reasoning_config(model: str, *, model_info=None) -> dict:
  """Extra openhands.sdk.LLM kwargs for `model` ('provider/name' or bare name).

  Use the selected model's declared thinking level, defaulting to HIGH,
  rather than relying on SDK defaults.

  OpenHands SDK/LiteLLM feature tables can differ from the provider's
  generation boundary. Claude therefore disables constructor
  reasoning inference here; `make_openhands_chat_reasoning_overrides` supplies
  the exact manual/adaptive request at the completion boundary.  Other
  reasoning models continue to use the SDK's explicit selected effort.

  OpenRouter models additionally get quantization-pinned provider routing
  via the SDK's `litellm_extra_body` field (see
  OPENROUTER_QUANTIZATION_PINS).
  """
  bare = model.split("/", 1)[-1].lower()
  info = _effective_adapter_info(model, model_info)
  _reject_ambiguous_claude_4_5_like_model(model, info)
  reasoning_effort = _declared_reasoning_effort(info)
  contract, budget, _ = _claude_thinking_contract(model, info)
  if info is not None and info.provider == "openai":
    # OpenAI models use the Responses API in every harness. Pin capabilities
    # locally so an older or unavailable remote catalog cannot select Chat or
    # omit effort.
    kwargs = {
        "api_mode": "responses",
        "reasoning_effort": (
            reasoning_effort if info.supports_thinking else None
        ),
        "max_input_tokens": info.effective_max_input_tokens(),
        "max_output_tokens": info.max_tokens,
        **(
            {}
            if info.supports_sampling
            else {"temperature": None, "top_p": None, "top_k": None}
        ),
        "capability_overrides": {
            "supports_responses_api": True,
            "supports_reasoning_effort": info.supports_thinking,
            "supports_sampling_params": info.supports_sampling,
            "supports_prompt_cache_retention": False,
            "supports_vision": (
                info.provider_contract_version < 2
                or "image" in (
                    info.capabilities.input_modalities or ("text", "image")
                )
            ),
        },
    }
  elif explicitly_non_reasoning(info) and info.supports_sampling:
    kwargs = {"reasoning_effort": None, "extended_thinking_budget": 0}
  elif (
      info is not None
      and not info.supports_sampling
      and not matches_provider(info, "anthropic", bare.startswith("claude"))
  ):
    kwargs = {
        "reasoning_effort": (
            None if explicitly_non_reasoning(info) else reasoning_effort
        ),
        "max_input_tokens": info.effective_max_input_tokens(),
        "max_output_tokens": info.request_output_cap(),
        "temperature": None,
        "top_p": None,
        "top_k": None,
    }
  elif (
      matches_provider(info, "anthropic", bare.startswith("claude"))
      and contract == "manual_budget"
  ):
    # OpenHands 1.40.1/LiteLLM otherwise derives a 4096-token manual budget
    # from reasoning_effort.  Disable that translation and give the SDK the
    # same output ceiling used by MultiVerse's native Anthropic client.
    kwargs = {
        "reasoning_effort": None,
        "extended_thinking_budget": budget,
        "max_output_tokens": (
            info.max_tokens
            if info is not None and info.max_tokens is not None
            else _CLAUDE_4_5_MAX_TOKENS
        ),
    }
  elif matches_provider(info, "anthropic", bare.startswith("claude")):
    # The completion-boundary override below is authoritative.  Leaving effort
    # enabled makes pinned LiteLLM synthesize manual thinking for Sonnet 4.6;
    # leaving OpenHands' default budget enabled makes select_chat_options do the
    # same even with effort disabled.  Zero disables that constructor policy
    # without supplying a provider token budget.
    kwargs = {"reasoning_effort": None, "extended_thinking_budget": 0}
    if info is not None and info.request_output_cap() is not None:
      # The SDK otherwise derives the cap from model-name rules (64000 for
      # any "claude-sonnet-4*") or LiteLLM's 4096 default for unknown IDs.
      kwargs["max_output_tokens"] = info.request_output_cap()
  else:
    # An unresolved model gets no effort from us (None), never a default.
    kwargs = {"reasoning_effort": reasoning_effort}
  if (
      info is not None
      and info.request_temperature() is not None
      and (
          not matches_provider(info, "anthropic", bare.startswith("claude"))
          or explicitly_non_reasoning(info)
      )
  ):
    # The registry temperature. An Anthropic request with thinking carries no
    # sampling (ModelInfo.request_temperature for registered models; the
    # prefix-family thinking fallback for unregistered Claude ids).
    kwargs["temperature"] = info.request_temperature()
    # The SDK otherwise strips sampling for cataloged reasoning models,
    # including OpenRouter GPT-OSS and Kimi, despite their declared support.
    kwargs.setdefault("capability_overrides", {})[
        "supports_sampling_params"
    ] = True
  if info is not None and not info.supports_sampling:
    # Sampling restrictions also apply to Anthropic, without bypassing its
    # explicit manual/adaptive contract in favor of SDK effort inference.
    kwargs.update({
        "max_input_tokens": info.effective_max_input_tokens(),
        "max_output_tokens": info.request_output_cap(),
        "temperature": None,
        "top_p": None,
        "top_k": None,
    })
  routing = make_openrouter_provider_routing(model, model_info=info)
  if routing and model.startswith("openrouter/"):
    kwargs["litellm_extra_body"] = {"provider": routing}
  return kwargs


def make_openhands_chat_reasoning_overrides(
    model: str, *, model_info=None
) -> dict:
  """Provider generation settings applied at OpenHands' completion boundary.

  The pinned OpenHands feature table omits Opus 4.5 from its extended-thinking
  set, so constructor fields alone do not reach that provider request.  These
  kwargs are applied at the observed ``LLM.completion`` boundary.  Sonnet and
  Haiku receive the same values even though OpenHands currently reconstructs
  them, which makes the provider contract independent of that mutable table.

  The same table classifies Sonnet 4.6 as manual thinking.  Override all
  later Claude generations explicitly so they use Anthropic's adaptive shape
  with the declared effort instead of a synthesized token budget.
  """
  bare = model.split("/", 1)[-1].lower()
  info = _effective_adapter_info(model, model_info)
  _reject_ambiguous_claude_4_5_like_model(model, info)
  if explicitly_non_reasoning(info):
    return (
        {"temperature": None, "top_p": None, "top_k": None}
        if not info.supports_sampling
        else {}
    )
  reasoning_effort = _declared_reasoning_effort(info)
  if info is not None and info.provider == "openai":
    # The native condenser calls completion(), not responses(). LiteLLM's
    # pinned completion parameter table otherwise drops effort before adapting
    # this request to Responses, despite the registered capabilities.
    return {
        "reasoning_effort": reasoning_effort,
        "allowed_openai_params": ["reasoning_effort"],
        **(
            {}
            if info.supports_sampling
            else {"temperature": None, "top_p": None, "top_k": None}
        ),
    }
  if (
      info is not None
      and not info.supports_sampling
      and not matches_provider(info, "anthropic", bare.startswith("claude"))
  ):
    # Override per-call sampling values too. OpenHands leaves explicit None
    # values intact and LiteLLM omits them from the native Google request.
    return {
        "reasoning_effort": reasoning_effort,
        "temperature": None,
        "top_p": None,
        "top_k": None,
    }
  if not matches_provider(info, "anthropic", bare.startswith("claude")):
    return {}
  sampling = (
      {"temperature": None, "top_p": None, "top_k": None}
      if info is not None and not info.supports_sampling
      else {}
  )
  contract, budget, effort_with_budget = _claude_thinking_contract(model, info)
  if contract == "manual_budget":
    kwargs = {
        **sampling,
        "thinking": {"type": "enabled", "budget_tokens": budget},
        "max_tokens": (
            info.max_tokens
            if info is not None and info.max_tokens is not None
            else _CLAUDE_4_5_MAX_TOKENS
        ),
    }
    if effort_with_budget:
      # Opus 4.5 alone supports effort alongside manual extended thinking.
      kwargs.update({
          "output_config": {"effort": reasoning_effort},
          "allowed_openai_params": ["output_config"],
      })
    return kwargs
  return {
      **sampling,
      "thinking": {"type": "adaptive"},
      "output_config": {"effort": _required_effort(reasoning_effort, model)},
      "allowed_openai_params": ["output_config"],
  }


def make_litellm_reasoning_kwargs(model: str, *, model_info=None) -> dict:
  """Extra `litellm.completion` kwargs for the selected model's effort.

  There is no default effort: a thinking model that sends an effort declares
  its thinking level. Used by the in-process LiteLLMClient.

  That client runs on the repo venv's LiteLLM, and the OpenHands evaluator
  image overlays its own version. LiteLLM's translation of
  `reasoning_effort` for Claude differs between releases (1.80 produces
  `thinking.enabled + budget_tokens` with a 4096 cap, which adaptive-only
  models reject with a 400), so Claude gets the native
  Anthropic params instead: `thinking` passes through verbatim and
  `allowed_openai_params` whitelists `output_config`. Everything else takes
  the selected effort — OpenAI maps it natively; OpenRouter maps it once
  the registry's declared capabilities mark the id supports_reasoning
  (register_declared_litellm_capabilities). Public native Gemini selections
  use the native client's ``ThinkingConfig`` directly; explicit LiteLLM Gemini
  selections use the same declared level through this helper.
  """
  bare = model.split("/", 1)[-1]
  info = _effective_adapter_info(model, model_info)
  _reject_ambiguous_claude_4_5_like_model(model, info)
  register_declared_litellm_capabilities(model, model_info=info)
  if explicitly_non_reasoning(info):
    return {}
  reasoning_effort = _declared_reasoning_effort(info)
  if matches_provider(info, "anthropic", bare.startswith("claude")):
    contract, budget, effort_with_budget = _claude_thinking_contract(
        model, info
    )
    if contract == "manual_budget":
      kwargs = {
          "thinking": {"type": "enabled", "budget_tokens": budget},
          "max_tokens": (
              info.max_tokens
              if info is not None and info.max_tokens is not None
              else _CLAUDE_4_5_MAX_TOKENS
          ),
      }
      if effort_with_budget:
        kwargs.update({
            "output_config": {"effort": reasoning_effort},
            "allowed_openai_params": ["output_config"],
        })
      return kwargs
    return {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "output_config": {"effort": _required_effort(reasoning_effort, model)},
        "allowed_openai_params": ["output_config"],
    }
  kwargs = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
  if model.startswith("openrouter/"):
    register_openrouter_reasoning_models()
    routing = make_openrouter_provider_routing(model, model_info=info)
    if routing:
      # litellm.completion forwards extra_body to the request body.
      kwargs["extra_body"] = {"provider": routing}
  return kwargs


def make_opencode_reasoning_options(model: str, *, model_info=None) -> dict:
  """Merge derived request policy with harness-owned provider options."""
  from multiverse.model_registry.harness_options import merge_options

  info = _effective_adapter_info(model, model_info)
  defaults = _make_opencode_reasoning_defaults(model, model_info=info)
  return merge_options(defaults, getattr(info, "opencode_options", None) or {})


def _make_opencode_reasoning_defaults(model: str, *, model_info=None) -> dict:
  """Per-model `options` block enforcing its declared thinking level.

  OpenCode 1.14.48 passes these options VERBATIM to the AI SDK as
  providerOptions[<sdk key>] (provider/transform.ts providerOptions()) —
  there is NO translation layer, so each provider needs its SDK's native
  option shape:
    - @ai-sdk/openai: `reasoningEffort` maps to `reasoning.effort` in
      POST /v1/responses.
    - @ai-sdk/google 3.0.63: has NO `reasoningEffort` key at all (zod
      strips unknown keys silently) — the correct shape is
      `thinkingConfig: {thinkingLevel, includeThoughts}`.
    - @ai-sdk/anthropic: Claude 4.5 needs manual `thinking.enabled` with the
      SDK's camelCase `budgetTokens`; 4.6+/5 uses adaptive thinking with a
      summarized display. Only Opus 4.5 accepts `effort` alongside a manual
      budget. These shapes are exercised in docker/opencode.Dockerfile.
  """
  bare = model.split("/", 1)[-1]
  # Loading projects shared replay settings and exceptional provider options
  # into this block. Otherwise derive the SDK's standard provider shape.
  info = _effective_adapter_info(model, model_info)
  _reject_ambiguous_claude_4_5_like_model(model, info)
  if explicitly_non_reasoning(info):
    return {}
  reasoning_effort = _declared_reasoning_effort(info)
  if reasoning_effort is None and not matches_provider(
      info, "anthropic", bare.startswith("claude")
  ):
    # No declared effort to pin (an unresolved model): send none.
    return {}
  if model.startswith("openrouter/"):
    # @openrouter/ai-sdk-provider takes OpenRouter's unified shape, NOT the
    # OpenAI-style reasoningEffort key (opencode transform.ts variants()
    # openrouter case maps to `reasoning: {effort}`).
    return {"reasoning": {"effort": reasoning_effort}}
  if matches_provider(info, "anthropic", bare.startswith("claude")):
    contract, budget, effort_with_budget = _claude_thinking_contract(
        model, info
    )
    if contract == "manual_budget":
      options = {
          "thinking": {
              "type": "enabled",
              # @ai-sdk/anthropic uses camelCase provider options.  This is
              # deliberately different from LiteLLM's Anthropic wire shape.
              "budgetTokens": budget,
          }
      }
      if effort_with_budget:
        options["effort"] = reasoning_effort
      return options
    # @ai-sdk/anthropic only returns the human-readable thinking summary
    # when display is requested.  The provider-owned signature is replayed
    # either way, but omitting this made OpenCode's Claude traces needlessly
    # opaque and prevented request/response diagnostics from seeing whether
    # adaptive thinking actually ran.
    return {
        "thinking": {"type": "adaptive", "display": "summarized"},
        "effort": _required_effort(reasoning_effort, model),
    }
  if matches_provider(info, "google", bare.startswith("gemini")):
    return {
        "thinkingConfig": {
            "thinkingLevel": reasoning_effort,
            "includeThoughts": True,
        }
    }
  return {"reasoningEffort": reasoning_effort}


def make_openclaw_retry_config():
  """Return OpenClaw `config set` commands and env vars for retry.

  The repository-owned image applies these settings to native Pi retries
  of the pending generation. Pi continues the existing agent state without
  resubmitting the user prompt or replaying completed tool calls. Its retry
  count excludes the initial attempt; its exponential backoff uses base 2
  without jitter. The image adds a separate backoff cap, leaving Pi's native
  provider retry-delay ceiling unchanged.

  Do not layer same-profile cooldown rotations or whole-request retries on
  top of this per-generation budget. The benchmark uses a single auth profile.
  Retry/idle-timeout settings only. OpenClaw's separate turn deadline is a
  liveness backstop and is not a benchmark scoring rule.
  """
  cmds = [
      (
          "config set agents.defaults.llm.idleTimeoutSeconds"
          f" {LLM_CALL_TIMEOUT_SECONDS}"
      ),
  ]
  retry_settings = {
      "enabled": True,
      "maxRetries": RETRY_POLICY_ATTEMPTS - 1,
      "baseDelayMs": int(RETRY_POLICY_INITIAL * 1000),
      "maxBackoffMs": int(RETRY_POLICY_CAP * 1000),
  }
  return {
      "config set commands": cmds,
      "env vars": {
          "MULTIVERSE_OPENCLAW_RETRY_SETTINGS": json.dumps(
              retry_settings, separators=(",", ":")
          ),
      },
  }


_HERMES_PROVIDER_IDS = (
    "google",
    "anthropic",
    # Hermes' direct-OpenAI provider id (hermes_cli/providers.py) — there is
    # no plain "openai" provider; _provider_from_model maps openai/... here.
    "openai-api",
    "openrouter",
)


def make_hermes_retry_config():
  """Return Hermes `providers` block populated from the unified policy.

  Hermes' config schema exposes `providers.<id>.request_timeout_seconds`
  (per-request wall-clock); this fixes the per-call timeout to
  LLM_CALL_TIMEOUT_SECONDS so a single Hermes model call matches the per-call
  budget every other harness path uses. The retry *count* is applied
  separately via `make_hermes_agent_config` (config key `agent.api_max_retries`).
  """
  return {
      pid: {"request_timeout_seconds": LLM_CALL_TIMEOUT_SECONDS}
      for pid in _HERMES_PROVIDER_IDS
  }


def make_hermes_agent_config():
  """Return Hermes `agent` block — unified retry + prompt-shaping for MCP-only.

  Three keys, each independently load-bearing:

  - `api_max_retries`: Hermes' app-level retry count (`run_agent.py`,
    default 3, clamped to >=1). We set only the attempt COUNT here, from
    RETRY_POLICY_ATTEMPTS so every agent path matches. 10 attempts ramps
    the wait well past Gemini's per-minute quota window — a TPM 429 is
    ridden out rather than aborting. The inter-retry backoff SHAPE is
    also unified, but in the image rather than via config: hermes funnels
    every delay through `agent.retry_utils.jittered_backoff`, whose call
    sites pass assorted base_delay/max_delay (5/120, 2/60, ...). The
    image's `multiverse_hermes_patches.retry_unify` monkey-patches that helper to
    force initial=RETRY_POLICY_INITIAL (1s), cap=RETRY_POLICY_CAP (30s),
    jitter ratio 1.0 — the same `min(1·2^(n-1), 30) + uniform[0, delay]`
    schedule as `custom_wait`. 429 `Retry-After` header path is left
    intact (a server instruction OpenCode honours too) and is not part
    of that shape.

  - `tool_use_enforcement: false`: turns OFF Hermes' Gemini-specific
    boilerplate (the `# Google model operational directives` block from
    agent/prompt_builder.py). That block assumes a FILESYSTEM agent —
    `read_file`, `search_files`, `package.json`, absolute paths — none
    of which our MCP-only setup provides. With the block present, Gemini
    reads it as "no real capability" and refuses on most samples with
    "I do not have access to your connected apps." Setting this to false
    skips the entire `if _inject` branch in agent/system_prompt.py,
    removing both the tool-use guidance and the Google directives. Our
    SOUL.md carries the positive "use the listed tools" instruction, which
    keeps the helpful half locally.

  - `platform: ""`: blanks out the `agent.platform` lookup so Hermes
    skips the PLATFORM_HINTS injection. The default "cli" key tells the
    model "You are a CLI AI Agent. Try not to use markdown" — that
    framing reinforces the same wrong "I'm in a terminal sandbox" frame
    the Google directives encode. Empty string falls through both `if`
    branches in agent/system_prompt.py (~line 243), no hint added.
  """
  return {
      "api_max_retries": RETRY_POLICY_ATTEMPTS,
      "tool_use_enforcement": False,
      "platform": "",
  }


# OpenCode's `provider` block in opencode.json is keyed by provider id. We
# fan the same retry/timeout options across every supported provider so the
# config applies regardless of which model the run picks. Source list:
# https://opencode.ai/docs/providers/.
_OPENCODE_PROVIDER_IDS = [
    "302ai",
    "amazon-bedrock",
    "anthropic",
    "atomic-chat",
    "azure",
    "azure-cognitive-services",
    "baseten",
    "cerebras",
    "cloudflare-ai-gateway",
    "cloudflare-workers-ai",
    "cortecs",
    "deepseek",
    "deep-infra",
    "digitalocean",
    "frogbot",
    "fireworks",
    "gitlab",
    "github",
    "google",
    "groq",
    "hugging-face",
    "helicone",
    "llama-cpp",
    "io-net",
    "lm-studio",
    "moonshot",
    "minimax",
    "nvidia",
    "nebius",
    "ollama",
    "ollama-cloud",
    "openai",
    "opencode-zen",
    "openrouter",
    "llm-gateway",
    "sap-ai-core",
    "stackit",
    "ovhcloud",
    "scaleway",
    "together",
    "venice",
    "vercel",
    "xai",
    "z-ai",
    "zenmux",
]


def make_opencode_retry_config():
  """Return opencode.json `provider` block.

  `timeout` and `chunkTimeout` are the only two retry/timeout-relevant
  keys OpenCode actually honors under `provider.<id>.options` (verified
  against the schema in opencode's `src/config/provider.ts`):
    - timeout: per-request wall-clock, ms. Set to LLM_CALL_TIMEOUT_SECONDS
      so one OpenCode model call matches the 240s per-call window used by
      the bare harness agent / OpenHands paths.
    - chunkTimeout: stream-idle watchdog between SSE chunks, ms.

  OpenCode's real retry is a separate session-level loop (`SessionRetry`
  in `src/session/processor.ts`). The repository-owned OpenCode image patches
  that loop to the unified 10-total-attempt budget and refuses to sleep longer
  than 30 seconds for one Retry-After instruction. With the 240-second request
  timeout below, its conservative worst case is 10 request windows plus nine
  30-second waits (44.5 minutes), below the two-hour harness turn deadline.
  These source-owned bounds are intentionally not represented by a fake
  `maxRetries` config key that OpenCode 1.14.48 would silently discard.

  We emit the same options block under every supported provider id so the
  config applies regardless of which model the run selects.
  """
  per_call_timeout_ms = int(LLM_CALL_TIMEOUT_SECONDS * 1000)
  options = {
      "timeout": per_call_timeout_ms,
      "chunkTimeout": per_call_timeout_ms,
  }
  return {pid: {"options": dict(options)} for pid in _OPENCODE_PROVIDER_IDS}


# --- Custom stop logic ---
class custom_stop(stop_base):

  def __init__(self, deadline: float | None = None):
    self.deadline = deadline

  def __call__(self, retry_state: RetryCallState) -> bool:
    if self.deadline is not None and monotonic_now() >= self.deadline:
      return True
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    # Billing errors are not transient — fail immediately, no retries
    if exc and is_billing_error(exc):
      return True
    if exc and (
        is_rate_limit_error(exc)
        # Google reports the same shared-key overload as 403/PERMISSION_DENIED
        # or 429; both get the backoff schedule so a quota 403 with no spare
        # key is not abandoned on its first attempt.
        or is_google_quota_403(exc)
        or is_retryable_transient(exc)
        or getattr(exc, KEY_REPLACEMENT_AVAILABLE_ATTR, False)
    ):
      attempts_exhausted = retry_state.attempt_number >= RETRY_POLICY_ATTEMPTS
      if attempts_exhausted and is_google_quota_403(exc):
        # Generic Google 403s are retryable while budget remains. Once the
        # common retry loop has spent that budget, mark the same exception so
        # disposition classification cannot requeue the sample forever.
        mark_google_quota_403_retry_exhausted(exc)
      return attempts_exhausted
    # Non-retryable error: stop after 1 attempt (no retry)
    return retry_state.attempt_number >= 1


# --- Custom wait logic ---
class custom_wait(wait_base):
  """Unified exponential backoff with jitter for any retryable transient.

  Schedule: 1, 2, 4, 8, 16, 30, 30, 30, 30 s (capped) + random[0, prev) jitter.
  Total wall ~3 min p50, ~5 min worst case across 9 retries.
  """

  def __init__(self, deadline: float | None = None):
    self.deadline = deadline

  def __call__(self, retry_state: RetryCallState) -> float:
    exc = retry_state.outcome.exception() if retry_state.outcome else None
    attempt = retry_state.attempt_number
    base_wait = min(
        RETRY_POLICY_INITIAL * (RETRY_POLICY_BASE ** (attempt - 1)),
        RETRY_POLICY_CAP,
    )
    # Jitter factor 1.0: random [0, base_wait) added → uniform spread
    jitter = random.uniform(0, base_wait)
    total_wait = base_wait + jitter
    err_kind = (
        "rate limit"
        if exc and (is_rate_limit_error(exc) or is_google_quota_403(exc))
        else "replacement key"
        if exc and getattr(exc, KEY_REPLACEMENT_AVAILABLE_ATTR, False)
        else "transient"
        if exc and is_retryable_transient(exc)
        else "error"
    )
    if err_kind == "error":
      # Tenacity asks the wait policy before the stop policy. Non-retryable
      # errors stop immediately, so do not claim that a retry will occur.
      return 0.0
    if self.deadline is not None:
      total_wait = min(total_wait, remaining_seconds(self.deadline) or 0.0)
    print(
        f"Retryable {err_kind} (attempt {attempt}/{RETRY_POLICY_ATTEMPTS})."
        f" Waiting {total_wait:.1f}s before retry..."
    )
    return total_wait


def _maybe_swap_key(llm, exc: BaseException) -> None:
  """If `exc` looks like a per-key problem, ask `llm` to rotate keys.

  Two cases:
    - Invalid key (401, Google API_KEY_INVALID, etc.) -> permanent disable.
    - Rate-limit / overload (429 / 503 / 529) -> temporary cooldown.
  No-op when the client has no rotator, only one key, or doesn't expose
  `swap_key`. Rotation failures are swallowed -- never let key rotation
  mask the original error.
  """
  swap = getattr(llm, "swap_key", None)
  if not callable(swap):
    return
  # Provider wrappers attribute a failure to the exact credential snapshot
  # that made the request. Rotating again in this outer retry layer would cool
  # the newly selected key instead of the key that produced ``exc``.
  if getattr(exc, KEY_ROTATION_HANDLED_ATTR, False):
    return
  handled = False
  replacement_available = False
  try:
    if is_invalid_key_error(exc):
      replacement_available = bool(swap(reason="invalid"))
      handled = True
    elif is_rotatable_error(exc) or is_google_quota_403(exc):
      replacement_available = bool(swap())
      handled = True
  except Exception:
    return
  if not handled:
    return
  rotator = getattr(llm, "_rotator", None)
  mark_key_rotation_result(
      exc, rotator=rotator, replacement_available=replacement_available
  )


@contextmanager
def _admitted_provider_attempt(llm, *, deadline: float | None):
  """Time only provider-slot admission while preserving context semantics."""
  from multiverse.providers.provider_capacity import provider_capacity

  admission = provider_capacity(llm, deadline=deadline)
  with timing.time_phase("llm_provider_capacity_wait"):
    admission.__enter__()
  try:
    yield
  except BaseException as error:
    if not admission.__exit__(type(error), error, error.__traceback__):
      raise
  else:
    admission.__exit__(None, None, None)


# The list that `collect_usage` has opened in this thread, if any.
_collected_usage: contextvars.ContextVar[list | None] = contextvars.ContextVar(
    "collected_usage", default=None
)


@contextmanager
def collect_usage(usages: list):
  """Appends to `usages` the usage of every model call that returned in the block.

  Each call that returned a reply adds its `usage_metadata`, or None when its
  provider reported none, also when the reply is then rejected and asked again
  (blocked, cut off, or past its deadline): the provider charged for it. A call
  that failed without a reply adds nothing.
  """
  token = _collected_usage.set(usages)
  try:
    yield usages
  finally:
    _collected_usage.reset(token)


def _invoke_once(llm, input, *, deadline: float | None):
  if deadline is not None and monotonic_now() >= deadline:
    raise UnscoredExecutionError(
        error_kind="verifier_deadline",
        phase="model_call",
        detail="the owning model-call deadline expired before a new attempt",
    )
  try:
    model_name = getattr(llm, "model_name", type(llm).__name__)
    label = f"llm:{model_name}"
    with (
        scoped_deadline(deadline),
        _admitted_provider_attempt(llm, deadline=deadline),
        timing.time_call(label),
        timing.time_phase("llm_provider_request"),
    ):
      response = llm.invoke(input)
      collected = _collected_usage.get()
      if collected is not None:
        collected.append(getattr(response, "usage_metadata", None))
      enforce_message_terminal_outcome(
          response,
          required=bool(getattr(llm, "requires_terminal_outcome", False)),
      )
      if deadline is not None and monotonic_now() >= deadline:
        raise UnscoredExecutionError(
            error_kind="verifier_deadline",
            phase="model_call",
            detail="the model response arrived after its owning deadline",
        )
      return response
  except Exception as e:
    log_error_msg = {type(e).__name__: str(e)}
    print(f"Encountered error while invoking llm call: {log_error_msg}")
    _maybe_swap_key(llm, e)
    raise


def _timed_retry_sleep(seconds: float) -> None:
  with timing.time_phase("llm_retry_backoff"):
    time.sleep(seconds)


def invoke_with_retry(llm, input, *, deadline: float | None = None):
  """Invoke an LLM under the shared retry policy and an optional total budget.

  ``deadline`` is absolute monotonic time. Every attempt receives the same
  value, so capacity waits, SDK transport timeouts, and retry sleeps consume
  one budget rather than each starting a fresh window.
  """
  retryer = Retrying(
      stop=custom_stop(deadline),
      wait=custom_wait(deadline),
      retry=retry_if_exception(lambda error: isinstance(error, Exception)),
      sleep=_timed_retry_sleep,
  )
  return retryer(_invoke_once, llm, input, deadline=deadline)


def get_model_name(model):
  """Get the actual model name for a given model string value."""
  from multiverse.model_registry.model_config import Model
  from multiverse.model_registry.model_config import ModelConfig

  try:
    model_enum = Model(model)
    return ModelConfig.get_model_name(model_enum)
  except ValueError:
    raise ValueError(f"Model '{model}' is not supported.")


# Every registered OpenRouter record. Capabilities come from each record's
# declaration (litellm_capability_metadata), never from LiteLLM's own map,
# which flags only some of these ids and changes without our edits.
_OPENROUTER_REASONING_MODELS = tuple(
    info
    for info in ModelConfig.MODEL_CONFIGS.values()
    if info.provider == "openrouter"
)

_openrouter_models_registered = False


# Optional per-model quantization pins, DERIVED from the registrations'
# `openrouter_quantization_pin`. The shipped models use provider pins instead
# (below); this remains for a registration that needs a precision filter.
OPENROUTER_QUANTIZATION_PINS = {
    info.name: list(info.openrouter_quantization_pin)
    for info in ModelConfig.MODEL_CONFIGS.values()
    if info.provider == "openrouter" and info.openrouter_quantization_pin
}

# Request-level host pins (registrations' `openrouter_provider_pin`). Default
# routing can vary serving host and precision between requests. Pins keep the
# selected provider consistent across calls and harnesses. The registered
# choices prefer native providers where available, with explicit alternatives
# for other models.
OPENROUTER_PROVIDER_PINS = {
    info.name: list(info.openrouter_provider_pin)
    for info in ModelConfig.MODEL_CONFIGS.values()
    if info.provider == "openrouter" and info.openrouter_provider_pin
}

# Exclude serving hosts with incompatible response formatting, including
# absent choices or missing final-channel content.
OPENROUTER_IGNORED_PROVIDERS = ["DekaLLM"]


def make_openrouter_provider_routing(
    model: str, *, model_info=None
) -> dict | None:
  """OpenRouter `provider` routing preference for `model`, or None.

  Accepts either the bare OpenRouter id ("z-ai/glm-5.2") or the
  orchestrator-prefixed form ("openrouter/z-ai/glm-5.2"). The returned dict
  goes into the request's `provider` field (extra_body for OpenAI-style
  clients); `quantizations` is a HARD filter — requests only route to
  hosts serving at those precisions.
  """
  bare = model.split("openrouter/", 1)[-1]
  quants = OPENROUTER_QUANTIZATION_PINS.get(bare)
  providers = OPENROUTER_PROVIDER_PINS.get(bare)
  if (
      model_info is not None
      and model_info.provider == "openrouter"
      and model_info.provider_contract_version >= 2
  ):
    quants = model_info.openrouter_quantization_pin
    providers = model_info.openrouter_provider_pin
  routing: dict = {}
  if providers:
    routing["only"] = list(providers)
  if quants:
    routing["quantizations"] = list(quants)
  # Broken-host exclusion applies to every OpenRouter model, pinned or not
  # (`ignore` is OpenRouter's documented provider-preference key).
  if OPENROUTER_IGNORED_PROVIDERS:
    routing["ignore"] = list(OPENROUTER_IGNORED_PROVIDERS)
  return routing or None


def register_openrouter_reasoning_models() -> None:
  """Register declared LiteLLM capabilities for every OpenRouter model.

  LiteLLM's OpenRouter transformation drops reasoning_effort for ids its map
  does not flag, and the OpenHands SDK reads vision and limits from the same
  map, so each registered OpenRouter record contributes its complete
  declaration. A record registered for an explicit selection in this process
  keeps that selection's fields. Idempotent; no-op when litellm is
  unavailable (the native OpenRouterClient does not use it).
  """
  import importlib.util

  global _openrouter_models_registered
  if _openrouter_models_registered:
    return
  if importlib.util.find_spec("litellm") is None:
    return
  for info in _OPENROUTER_REASONING_MODELS:
    if litellm_capability_key(info) not in _selected_litellm_capability_keys:
      _apply_declared_litellm_capabilities("", info)
  _openrouter_models_registered = True


# Patterns for openhands-sdk's case-insensitive substring matcher
# (model_features.model_matches). Derived from `replay_reasoning=True` on the
# OpenRouter registrations; each model's reason for needing replay is recorded
# on its registration. The emitted value is the bare OpenRouter id, which is a
# substring of the "openrouter/<id>" form this process is bound to.
_OPENHANDS_SEND_REASONING_SUBSTRINGS = tuple(
    ref.split("/", 1)[1]
    for ref in registered_models_where(
        lambda info: info.provider == "openrouter" and info.replay_reasoning
    )
)


def litellm_registration_key(info) -> str:
  """The model id LiteLLM is routed with for ``info``.

  The bare id on OpenAI's Responses path; ``openrouter/<vendor>/<model>`` for
  OpenRouter, because register_model strips the first segment of an
  OpenRouter key into ``litellm.openrouter_models`` and a bare
  ``vendor/model`` key would lose its vendor there.
  """
  if info.provider == "openrouter":
    return f"openrouter/{info.name}"
  return info.name


def litellm_capability_key(info) -> str:
  """LiteLLM model-map key for ``info``'s declared capabilities."""
  metadata_provider = "gemini" if info.provider == "google" else info.provider
  if metadata_provider in {"gemini", "openrouter"}:
    return f"{metadata_provider}/{info.name}"
  return info.name


# Map keys whose capabilities this process registered for an explicitly
# selected record; the registry-wide OpenRouter pass must not replace them.
_selected_litellm_capability_keys: set[str] = set()


def _apply_declared_litellm_capabilities(model: str, info) -> str | None:
  metadata = litellm_capability_metadata(info)
  if not metadata:
    return None
  from multiverse.providers.litellm_runtime import litellm

  key = litellm_capability_key(info)
  targets = [key]
  if model and model != key and model in litellm.model_cost:
    # An entry under the routed id would otherwise shadow the declaration.
    targets.append(model)
  declared = {
      field: value for field, value in metadata.items() if value is not None
  }
  litellm.register_model({target: dict(declared) for target in targets})
  withdrawn = [field for field, value in metadata.items() if value is None]
  if withdrawn:
    # register_model ignores None, so remove undeclared limits in place and
    # clear LiteLLM's lookup caches as register_model itself does.
    for target in targets:
      entry = litellm.model_cost.get(target) or {}
      for field in withdrawn:
        entry.pop(field, None)
    litellm.utils._invalidate_model_cost_lowercase_map()
  return key


def register_declared_litellm_capabilities(
    model: str, *, model_info=None
) -> None:
  """Make the selected record's declared capabilities authoritative.

  Declared fields override LiteLLM's entry, whether it came from LiteLLM's
  bundled map or an earlier registration, so behaviour follows the registry
  instead of model-name defaults or a map that changes without our edits.
  Unrelated fields (such as prices) are preserved.
  """
  if model_info is None:
    return
  key = _apply_declared_litellm_capabilities(model, model_info)
  if key is not None:
    _selected_litellm_capability_keys.add(key)


def register_openhands_reasoning_replay_models(
    model: str | None = None,
    *,
    model_info=None,
) -> None:
  """Extend OpenHands' reasoning replay list with reviewed model ids.

  The SDK replays reasoning_content only for models on that pattern list;
  stock 1.40.1 covers kimi-k2*/deepseek-v4* but not kimi-k3 (which REQUIRES
  replay), glm-5.2, qwen-3.6, or gpt-oss. It also omits Gemini;
  add only the exact, reasoning-capable MultiVerse Gemini id selected for this
  process. Mutating the module-level list is safe: get_features() re-reads it
  per call (no caching on that path). Idempotent; no-op when the SDK is
  unavailable (every path except openhands).
  """
  try:
    from openhands.sdk.llm.utils import model_features
  except ImportError:
    return
  patterns = list(_OPENHANDS_SEND_REASONING_SUBSTRINGS)
  normalized_model = (model or "").strip().lower()
  selected = _effective_adapter_info(normalized_model, model_info)
  register_declared_litellm_capabilities(model or "", model_info=selected)
  if (
      selected is not None
      and selected.provider == "openrouter"
      and selected.litellm_reasoning_registration
  ):
    import litellm

    litellm.register_model({
        normalized_model: {
            "litellm_provider": "openrouter",
            "mode": "chat",
            "supports_reasoning": True,
            "supports_function_calling": True,
        }
    })
  if selected is not None and selected.litellm_model_registration:
    import litellm

    # The pinned offline cost map predates this model. Register the id LiteLLM
    # is routed with: the bare id on OpenAI's Responses path, and the
    # provider-qualified ``openrouter/<vendor>/<model>`` for OpenRouter.
    # register_model strips the first segment of an OpenRouter key into
    # litellm.openrouter_models, so a bare ``vendor/model`` key would lose the
    # vendor there.
    litellm.register_model({
        litellm_registration_key(selected): {
            "litellm_provider": selected.provider,
            "mode": "responses" if selected.provider == "openai" else "chat",
            "max_input_tokens": selected.effective_max_input_tokens(),
            "max_output_tokens": selected.max_tokens,
            "supports_reasoning": selected.supports_thinking,
            **selected.litellm_model_registration,
        }
    })
  if (
      selected is not None
      and selected.provider == "google"
      and not selected.supports_sampling
  ) or normalized_model in {
      f"gemini/{name}" for name in _OPENHANDS_GEMINI_NO_SAMPLING_MODELS
  }:
    import litellm

    # Pinned LiteLLM's bundled fallback predates this model. Without a local
    # capability entry it silently drops reasoning_effort whenever its remote
    # cost-map fetch fails, even though the request explicitly selects HIGH.
    # Missing system-message support also merges system text into user content.
    # Preserve existing prices and metadata while declaring both capabilities.
    metadata = dict(litellm.model_cost.get(normalized_model) or {})
    metadata.setdefault("litellm_provider", "gemini")
    metadata.setdefault("mode", "chat")
    metadata["supports_reasoning"] = True
    metadata["supports_system_messages"] = True
    litellm.register_model({normalized_model: metadata})
  if selected is not None and (
      selected.replay_reasoning or uses_gemini_thinking_contract(selected)
  ):
    # OpenHands 1.40.1 serializes reasoning_content only for models its
    # feature matcher lists. Every Google thinking model needs it to replay
    # thought signatures, whether or not its config is committed.
    # Register the complete provider/model id, not a broad family substring.
    # The OpenHands matcher is substring-based, while this process is bound to
    # one trusted action model for its lifetime.
    patterns.append(normalized_model)
  for pattern in patterns:
    if pattern not in model_features.SEND_REASONING_CONTENT_MODELS:
      model_features.SEND_REASONING_CONTENT_MODELS.append(pattern)
