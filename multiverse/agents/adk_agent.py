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

"""Agent that runs a model through the Agent Development Kit."""

import asyncio
from contextlib import aclosing
import contextvars
import json
import logging
import os
import threading
import time
from typing import Any
from typing import Callable
from typing import Dict
from typing import List
from typing import Tuple

# Native Gemini is AI Studio-only. Scrub the google-genai SDK's ambient Vertex
# switch before importing ADK, and again when constructing a native Gemini
# agent in case a caller mutates the environment after module import.
os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)

# LiteLLM's default DEV import mode autoloads a cwd-relative .env. Bootstrap
# MultiVerse's deterministic policy before any google.adk import can load its
# LiteLLM adapter. Keep this block ahead of third-party imports.
# isort: off
from multiverse.llm.litellm_runtime import enforce_litellm_request_policy
from multiverse.llm.litellm_gemini_contract import install_litellm_gemini_contract
from multiverse.llm.responses_bridge import ResponsesBridge
from multiverse.llm.responses_bridge import TURN_TOKEN_PREFIX
# isort: on

from google.adk.agents import LlmAgent as AdkLlmAgent
from google.adk.apps import App
from google.adk.apps.app import EventsCompactionConfig
from google.adk.models.lite_llm import LiteLlm
from google.adk.models.lite_llm import LiteLLMClient as AdkLiteLLMClient
from google.adk.planners import built_in_planner
from google.adk.plugins import ReflectAndRetryToolPlugin
from google.adk.runners import InMemoryRunner
from google.adk.tools import base_tool
from google.genai import types as genai_types

from multiverse.agents.base import BaseAgent
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import resolve_turn_deadline
from multiverse.credentials.rotation import resolve_api_keys
from multiverse.credentials.views import validate_vllm_base
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.execution.schema_processing import SchemaProcessor
from multiverse.llm.messages import AIMessage
from multiverse.llm.messages import HumanMessage
from multiverse.llm.messages import ToolMessage
from multiverse.llm.terminal_outcome import enforce_terminal_outcome
from multiverse.llm.terminal_outcome import terminal_outcome
from multiverse.llm.terminal_outcome import terminal_token
from multiverse.models.model_config import get_model_configuration
from multiverse.models.model_config import ModelConfig
from multiverse.models.model_config import selected_thinking_effort
from multiverse.models.model_factory import _resolve_litellm_anthropic_base
from multiverse.models.model_factory import _resolve_native_openai_base
from multiverse.models.provider_contracts import api_provider
from multiverse.utils.model_utils import execute_func
from multiverse.utils.model_utils import make_litellm_reasoning_kwargs
from multiverse.utils.timing import timing

logger = logging.getLogger(__name__)

_DEFAULT_LITELLM_ANTHROPIC_MAX_TOKENS = 4096


class _DeterministicAdkLiteLLMClient(AdkLiteLLMClient):
  """Reset MultiVerse's fail-closed LiteLLM globals for every ADK request."""

  async def acompletion(self, *args, **kwargs):
    enforce_litellm_request_policy()
    return await super().acompletion(*args, **kwargs)

  def completion(self, *args, **kwargs):
    enforce_litellm_request_policy()
    return super().completion(*args, **kwargs)


# Turn tokens of the model turns in the ADK request being converted, in order.
_RESPONSES_TURN_TOKENS = contextvars.ContextVar(
    "multiverse_responses_turn_tokens", default=None
)
_RESPONSES_OUTPUT_TOKEN = contextvars.ContextVar(
    "multiverse_responses_output_token", default=None
)


class _ResponsesAdkLiteLLMClient(_DeterministicAdkLiteLLMClient):
  """Serve ADK's chat-completion calls for OpenAI through the Responses API.

  ADK reads one choice per response; the bridge returns exactly one, holding
  every text part and tool call. Non-streaming only (ADK runs non-streaming).
  """

  def __init__(self):
    super().__init__()
    self.bridge = ResponsesBridge()

  async def acompletion(self, model, messages, tools, **kwargs):
    enforce_litellm_request_policy()
    response = await self.bridge.acompletion(
        turn_tokens=_RESPONSES_TURN_TOKENS.get(),
        model=model,
        messages=messages,
        tools=tools,
        **kwargs,
    )
    _RESPONSES_OUTPUT_TOKEN.set(
        response._hidden_params["multiverse_responses_turn_token"]
    )
    return response

  def completion(self, model, messages, tools, **kwargs):
    enforce_litellm_request_policy()
    response = self.bridge.completion(
        turn_tokens=_RESPONSES_TURN_TOKENS.get(),
        model=model,
        messages=messages,
        tools=tools,
        **kwargs,
    )
    _RESPONSES_OUTPUT_TOKEN.set(
        response._hidden_params["multiverse_responses_turn_token"]
    )
    return response


def _responses_turn_token(content) -> str | None:
  prefix = TURN_TOKEN_PREFIX.encode()
  for part in content.parts or []:
    signature = part.thought_signature
    if isinstance(signature, bytes) and signature.startswith(prefix):
      return signature.decode()
  return None


class _ResponsesLiteLlm(LiteLlm):
  """LiteLlm whose OpenAI turns keep their Responses identity in ADK history.

  ADK rebuilds assistant messages from stored Content, which keeps a part's
  thought_signature. Each produced turn is stamped with the bridge's token,
  and the tokens of the request's model turns are handed to the bridge, which
  replays only the raw output it issued for that exact turn.
  """

  async def generate_content_async(self, llm_request, stream=False):
    tokens = [
        _responses_turn_token(content)
        for content in llm_request.contents or []
        if content.role == "model"
    ]
    # Never suspend a generator with task-context tokens installed. ADK may
    # abandon it and finalize it in a different task, where reset is invalid.
    output_token = None
    async with aclosing(
        super().generate_content_async(llm_request, stream=stream)
    ) as responses:
      while True:
        reset = _RESPONSES_TURN_TOKENS.set(tokens)
        output_reset = _RESPONSES_OUTPUT_TOKEN.set(output_token)
        try:
          response = await anext(responses)
          output_token = _RESPONSES_OUTPUT_TOKEN.get()
          if output_token and response.content and response.content.parts:
            response.content.parts[0].thought_signature = output_token.encode()
        except StopAsyncIteration:
          return
        finally:
          _RESPONSES_OUTPUT_TOKEN.reset(output_reset)
          _RESPONSES_TURN_TOKENS.reset(reset)
        yield response


class AdkToolExecutionContext:
  """A context to track tool calls and results within a single agent step."""

  def __init__(self):
    self.tool_calls = []
    self.tool_results = []

  def add_call(self, name: str, args: dict[str, Any], tool_id: str):
    """Adds a tool call to the context.

    Args:
      name: The name of the tool function to call.
      args: The arguments to the tool function.
      tool_id: A unique ID for the tool call.
    """
    self.tool_calls.append({"name": name, "args": args, "id": tool_id})

  def add_result(self, name: str, result: Any, tool_id: str):
    """Adds a tool result to the context.

    Args:
      name: The name of the tool function that returned the result.
      result: The result of the tool function.
      tool_id: A unique ID for the tool call.
    """

    self.tool_results.append({
        "function_name": name,
        "response": result,
        "id": tool_id,
        "status": "success",
    })

  def clear(self):
    """Clears the tool calls and results."""
    self.tool_calls.clear()
    self.tool_results.clear()


class _AdkModelTiming:
  """Bridge ADK model callbacks into MultiVerse's timing/watchdog stream."""

  def __init__(self, label: str, *, logical_provider: str | None = None):
    self._label = label
    # This is the configured owner of the model route (for example ``vllm``),
    # not the compatibility protocol used on the wire (often ``openai``).
    self._logical_provider = logical_provider
    self._pending = []
    self._lock = threading.Lock()
    self._started_calls = 0
    self._terminal_errors = []
    self._missing_terminal_callbacks = 0
    self._terminal_callbacks = 0

  def before_model(self, callback_context, llm_request):
    del callback_context, llm_request
    # ADK constructs native clients lazily. Reassert the AI Studio-only route
    # at every model boundary so a later ambient mutation cannot select Vertex.
    os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
    timer = timing.time_call(self._label)
    timer.__enter__()
    with self._lock:
      # Count at logical SDK model-call entry. usage_metadata is optional and
      # may never arrive when provider-response parsing fails.
      self._started_calls += 1
      self._pending.append(timer)
    return None

  @property
  def started_calls(self) -> int:
    with self._lock:
      return self._started_calls

  @property
  def terminal_callbacks(self) -> int:
    with self._lock:
      return self._terminal_callbacks

  @property
  def logical_provider(self) -> str | None:
    return self._logical_provider

  def _finish(self, error: BaseException | None = None):
    with self._lock:
      timer = self._pending.pop() if self._pending else None
    if timer is not None:
      timer.__exit__(
          type(error) if error is not None else None,
          error,
          error.__traceback__ if error is not None else None,
      )

  def after_model(self, callback_context, llm_response):
    del callback_context
    # Streaming ADK models invoke this callback for partial chunks. The
    # interval belongs to the logical model invocation, not to each chunk.
    if getattr(llm_response, "partial", False):
      return None
    self.observe_terminal(llm_response, require_status=True)
    with self._lock:
      self._terminal_callbacks += 1
    self._finish()
    return None

  def on_model_error(self, callback_context, llm_request, error):
    del callback_context, llm_request
    with self._lock:
      self._terminal_callbacks += 1
    self._finish(error)
    return None

  def close_pending(self):
    """Close a callback interval if ADK exits without an after/error hook."""
    while True:
      with self._lock:
        if not self._pending:
          return
        self._missing_terminal_callbacks += 1
      self._finish()

  def reset_terminal_errors(self):
    with self._lock:
      self._terminal_errors.clear()
      self._missing_terminal_callbacks = 0

  def observe_terminal(self, response, *, require_status: bool = False) -> None:
    """Capture only structured ADK response fields, never response prose."""
    error_code = terminal_token(getattr(response, "error_code", None))
    error_message_present = bool(
        str(getattr(response, "error_message", None) or "").strip()
    )
    interrupted = getattr(response, "interrupted", None) is True
    finish_reason = getattr(response, "finish_reason", None)
    records = []
    if interrupted:
      records.append(
          terminal_outcome(
              source="adk",
              status="interrupted",
              provider=self._logical_provider,
          )
      )
    elif finish_reason is not None:
      records.append(
          terminal_outcome(
              source="gemini",
              status=finish_reason,
              detail_code=(
                  error_code
                  or (
                      "error_message_present" if error_message_present else None
                  )
              ),
              provider=self._logical_provider,
          )
      )
    elif error_code or error_message_present:
      records.append(
          terminal_outcome(
              source="adk",
              status="error",
              detail_code=error_code or "error_message_present",
              provider=self._logical_provider,
          )
      )
    elif require_status:
      records.append(
          terminal_outcome(
              source="adk", status=None, provider=self._logical_provider
          )
      )
    if records:
      with self._lock:
        self._terminal_errors.extend(records)

  def raise_for_terminal_errors(self) -> None:
    with self._lock:
      records = list(self._terminal_errors)
      missing_terminal_callbacks = self._missing_terminal_callbacks
    for record in records:
      enforce_terminal_outcome(record)
    if missing_terminal_callbacks:
      raise UnscoredExecutionError(
          error_kind="adk_terminal_callback_missing",
          phase="adk_model_call",
          detail="ADK ended without a terminal callback for every model call",
      )


def tool_executor(
    full_function_name: str, args: dict[str, Any], modules: List[str]
) -> Any:
  """Finds the correct module and executes the tool function.

  Args:
    full_function_name: The full name of the function to execute.
    args: The arguments to the function.
    modules: The list of modules to search for the function.

  Returns:
    The result of the function execution.
  """
  logger.debug("Function to call: %s; arguments: %s", full_function_name, args)
  logger.debug("Locating module and function in: %s", modules)
  module_name, function_name = "", ""
  for module in sorted(modules, key=len, reverse=True):
    if full_function_name.startswith(f"{module}_"):
      module_name = module
      function_name = full_function_name.split(f"{module}_", 1)[1]
      break

  if not module_name or not function_name:
    return f"Invalid function name format: {full_function_name}"

  return execute_func(module_name, function_name, args)


# Process-wide lock serializing multiverse tool execution. ADK dispatches a
# turn's tool calls concurrently (each `AdkTool.run_async` offloads to a
# thread via `asyncio.to_thread`), but the multiverse simulated DB and its
# pydantic guardrail validation are NOT thread-safe — concurrent access
# raced and crashed with `pyo3_runtime.PanicException: dictionary changed
# size during iteration`. Serializing here matches the LLM Agent path,
# which already runs a turn's tool calls sequentially.
_TOOL_EXEC_LOCK = threading.Lock()


class AdkTool(base_tool.BaseTool):
  """Custom ADK Tool that executes a synchronous function and logs the interaction."""

  def __init__(
      self,
      function_declaration: genai_types.FunctionDeclaration,
      executor: Callable[[str, dict[str, Any], List[str]], Any],
      modules: List[str],
      context: AdkToolExecutionContext,
  ):
    """Initializes the ADK tool.

    Args:
      function_declaration: The function declaration for the tool.
      executor: The function that executes the tool.
      modules: The list of modules to search for the tool.
      context: The context to log the tool calls and results.
    """

    super().__init__(
        name=function_declaration.name,
        description=function_declaration.description,
    )
    self._function_declaration = function_declaration
    self._executor = executor
    self._modules = modules
    self._context = context

  def _get_declaration(self):
    return self._function_declaration

  async def run_async(self, *, args, tool_context) -> Any:
    """Executes the tool, logs the call/result, and returns the result.

    The executor runs in a worker thread (`asyncio.to_thread`) under
    `_TOOL_EXEC_LOCK` so concurrently-dispatched tool calls serialize on
    the non-thread-safe multiverse DB. The lock is acquired INSIDE the
    thread, so the event loop is never blocked.
    """
    # The ADK runner provides a unique ID for each call.
    tool_call_id = tool_context.function_call_id
    self._context.add_call(self.name, args, tool_call_id)

    def _run_locked():
      with _TOOL_EXEC_LOCK:
        with timing.time_call(f"tool:{self.name}"):
          return self._executor(
              full_function_name=self.name,
              args=args,
              modules=self._modules,
          )

    result = await asyncio.to_thread(_run_locked)

    self._context.add_result(self.name, result, tool_call_id)
    return result


class _MultiVerseReflectAndRetryToolPlugin(ReflectAndRetryToolPlugin):
  """Reflect ordinary tool mistakes without swallowing evaluation outcomes."""

  async def on_tool_error_callback(
      self,
      *,
      tool: base_tool.BaseTool,
      tool_args: dict[str, Any],
      tool_context: Any,
      error: Exception,
  ) -> dict[str, Any] | None:
    if isinstance(error, (EvaluationDispositionError, UnscoredExecutionError)):
      # ADK re-raises the original tool exception when every error callback
      # returns None. Raising here would instead make ADK's plugin manager wrap
      # it in a generic RuntimeError, losing the trusted outcome type.
      return None
    return await super().on_tool_error_callback(
        tool=tool,
        tool_args=tool_args,
        tool_context=tool_context,
        error=error,
    )


class AdkActionAgent(BaseAgent):
  """An agent that uses the ADK (Agent Development Kit) to respond to queries."""

  def __init__(self, config: Dict[str, Any], tools: List[str]):
    """Initializes the ADK Action Agent.

    Args:
      config: The configuration for the agent.
      tools: The list of tools to use.
    """

    super().__init__(config, tools)
    model_name = self.config.get("model")
    model_obj = self.config.get("model_obj")
    model_info = (
        get_model_configuration(
            model_name, vllm_profile=self.config.get("vllm_profile")
        )
        if not model_obj
        else None
    )
    provider = (
        str(model_info.provider).lower() if model_info is not None else ""
    )
    transport = (
        str(model_info.transport).lower() if model_info is not None else ""
    )
    is_vllm = model_info is not None and transport == "vllm"
    vllm_profile = model_info.vllm_profile if is_vllm else None
    if (
        model_info is not None
        and transport == "native"
        and provider not in {"google", "gemini"}
        and not ModelConfig.validate_model_name(model_name)
    ):
      explicit_litellm_ref = f"litellm/{provider}/{model_info.name}"
      raise ValueError(
          f"ADK has no native {provider} client for {model_name!r}; use"
          " llm_agent for the native transport or explicitly select"
          f" {explicit_litellm_ref}"
      )

    self._execution_context = AdkToolExecutionContext()
    # Per-task model-call budget. ADK collapses its whole
    # multi-step loop into one step(), so _run_turn_async counts model
    # invocations (one per usage_metadata event)
    # and raises mid-loop when the cumulative count exceeds the limit, for
    # genuine early termination rather than only post-hoc detection.
    self._max_model_calls_allowed = self.config.get("max_model_calls_allowed")
    # Liveness backstop for one blocking ADK turn (not a scoring budget).
    self._turn_deadline = resolve_turn_deadline(self.config)
    self._last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        "model_calls_complete": True,
    }
    schema_processor = SchemaProcessor()
    # Native Gemini needs ADK's Gemini schema sanitizer. Managed and
    # user-managed vLLM routes instead speak OpenAI-compatible JSON Schema;
    # routing either through the Gemini sanitizer would remove valid unions
    # and object constraints before the request reaches the server.
    native_gemini = transport == "native" and provider in {"google", "gemini"}
    schema_model_name = "gemini_3_1_pro_high" if native_gemini else model_name
    tool_schemas = schema_processor.transform_schemas(
        tools, model_name=schema_model_name
    )

    adk_tools = []
    for schema in tool_schemas:
      params_kwarg = {"parameters_json_schema": schema.get("parameters")}
      if native_gemini and "_gemini_parameters" in schema:
        params_kwarg = {"parameters": schema["_gemini_parameters"]}
      adk_tools.append(
          AdkTool(
              genai_types.FunctionDeclaration(
                  name=schema["name"],
                  description=schema.get("description", ""),
                  **params_kwarg,
              ),
              executor=tool_executor,
              modules=tools,
              context=self._execution_context,
          )
      )

    # Schema sizes help diagnose provider schema-validation errors.
    if logger.isEnabledFor(logging.DEBUG):
      total_schema_bytes = 0
      logger.debug("ADK Tool Schema Summary (%s tools)", len(tool_schemas))
      for schema in tool_schemas:
        schema_json = json.dumps(schema, default=str)
        schema_size = len(schema_json.encode("utf-8"))
        total_schema_bytes += schema_size
        logger.debug("  %s: %s bytes", schema["name"], schema_size)
      logger.debug("  Total schema size: %s bytes", total_schema_bytes)

    is_multiturn_sample = self.config.get("is_multiturn_sample", False)

    logger.debug("Is Multi-Turn: %s", is_multiturn_sample)

    system_prompt = build_action_system_prompt(
        is_multiturn=is_multiturn_sample,
        is_cursor=self.config.get("is_cursor_sample", False),
        model_name=model_name,
        developer_instruction_text=self.config.get(
            "developer_instruction_text"
        ),
        global_context_variables=self.config.get("global_context_variables"),
        # Under "user" placement the engine/MT policy prepends the DI block to
        # the first user turn instead; omitting it here keeps it from being
        # delivered twice.
        include_developer_instruction=developer_instruction_in_system(),
    )

    logger.debug("ADK Agent System Prompt: %s", system_prompt)

    # None = "leave provider default". Distinct from an explicit 0 from the
    # model config, which must be applied (truthiness would drop it).
    temperature = None
    enable_thinking = False
    max_tokens = None
    thinking_level = None
    if not model_obj:
      final_model = None
      generation = model_info
      # The registry temperature, or None for a no-sampling model.
      temperature = generation.request_temperature()
      enable_thinking = generation.supports_thinking
      max_tokens = generation.request_output_cap()
      thinking_level = generation.thinking_level
      if transport == "native" and provider in [
          "google",
          "gemini",
      ]:
        os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
        final_model = model_info.name
      else:
        # litellm path — needs provider-prefixed name (e.g. "anthropic/claude-sonnet-4-5-20250929")
        if is_vllm:
          litellm_model_name = f"openai/{model_info.name}"
        elif transport == "litellm":
          litellm_model_name = model_info.litellm_model_name
        else:
          litellm_model_name = f"{model_info.provider}/{model_info.name}"
        routed_provider = api_provider(model_info)
        # `timeout` is forwarded as a kwarg to `litellm.completion(...)`.
        # The google.genai HttpOptions.timeout below only applies to the
        # native google/gemini path; LiteLLM-routed calls need their own
        # per-completion cap.
        # LiteLLM-routed models get their
        # reasoning params here — ADK's LiteLlm ignores the BuiltInPlanner
        # thinking_config entirely (source-verified: no thinking_config /
        # reasoning_effort handling in google.adk.models.lite_llm), so the
        # planner below covers only the native Gemini path. MultiVerse keeps
        # LiteLLM's mutation/drop globals disabled, so the shapes below must
        # remain wire-valid as sent.
        reasoning_kwargs = (
            make_litellm_reasoning_kwargs(
                litellm_model_name, model_info=model_info
            )
            if enable_thinking
            else {}
        )
        if enable_thinking:
          install_litellm_gemini_contract(litellm_model_name, model_info)
        litellm_kwargs = {
            "model": litellm_model_name,
            "timeout": LLM_CALL_TIMEOUT_SECONDS,
            **reasoning_kwargs,
        }
        if routed_provider == "anthropic" and max_tokens is None:
          # LiteLLM otherwise uses an environment-derived constant captured at
          # import. Pin the same fixed default as ModelFactory and feed it
          # into both the adapter kwargs and ADK generation config.
          max_tokens = _DEFAULT_LITELLM_ANTHROPIC_MAX_TOKENS
          litellm_kwargs["max_tokens"] = max_tokens
        api_base_env = getattr(model_info, "api_base_env", None)
        if is_vllm:
          phase = f"vllm_{vllm_profile}_client"
          if not isinstance(api_base_env, str) or not api_base_env.strip():
            raise SetupInfrastructureError(
                error_kind="missing_endpoint_configuration",
                phase=phase,
                detail=(
                    f"{model_info.name} has no scoped endpoint environment"
                    " setting"
                ),
            )
          api_base_env = api_base_env.strip()
          api_base = os.getenv(api_base_env)
          if not api_base:
            raise SetupInfrastructureError(
                error_kind="missing_endpoint",
                phase=phase,
                detail=f"missing runtime setting: {api_base_env}",
            )
          try:
            validate_vllm_base(api_base, vllm_profile)
          except ValueError as error:
            raise SetupInfrastructureError(
                error_kind="invalid_endpoint",
                phase=phase,
                detail=str(error),
            ) from None
          litellm_kwargs["api_base"] = api_base
        elif routed_provider == "openai":
          litellm_kwargs["api_base"] = _resolve_native_openai_base(api_base_env)
        elif routed_provider == "anthropic":
          # Bind the same active-snapshot route used by scoring identity and
          # ModelFactory; never let LiteLLM re-read mutable environment state
          # when ADK eventually dispatches the request.
          litellm_kwargs["api_base"] = _resolve_litellm_anthropic_base(
              api_base_env
          )
        elif isinstance(api_base_env, str) and api_base_env:
          api_base = os.getenv(api_base_env)
          if api_base:
            litellm_kwargs["api_base"] = api_base
        if is_vllm:
          api_keys = resolve_api_keys(model_info.api_key_env)
          if vllm_profile == "hosted" and not api_keys:
            raise SetupInfrastructureError(
                error_kind="missing_credential",
                phase="vllm_hosted_client",
                detail=f"missing credential: {model_info.api_key_env}",
            )
          litellm_kwargs.update({
              "api_key": api_keys[0] if api_keys else "not-needed",
              "allowed_openai_params": ["reasoning_effort"],
          })
        elif model_info.api_key_env not in (None, "", "not_needed"):
          # LiteLLM alone reads only the standard provider variable; pass the
          # selected model's key so a custom api_key_env is honored, and never
          # let the SDK fall back to a different credential.
          api_keys = resolve_api_keys(model_info.api_key_env)
          if not api_keys:
            raise SetupInfrastructureError(
                error_kind="missing_credential",
                phase="adk_litellm_client",
                detail=f"missing credential: {model_info.api_key_env}",
            )
          litellm_kwargs["api_key"] = api_keys[0]
        enforce_litellm_request_policy()
        # OpenAI models use the Responses API in every harness.
        if routed_provider == "openai" and not is_vllm:
          final_model = _ResponsesLiteLlm(**litellm_kwargs)
          final_model.llm_client = _ResponsesAdkLiteLLMClient()
        else:
          final_model = LiteLlm(**litellm_kwargs)
          final_model.llm_client = _DeterministicAdkLiteLLMClient()
    else:
      # this is for testability purposes - allows passing in a mock model object
      final_model = model_obj

    from multiverse.utils.model_utils import make_adk_retry_config

    generation_config = genai_types.GenerateContentConfig(
        http_options=genai_types.HttpOptions(
            timeout=LLM_CALL_TIMEOUT_SECONDS * 1000,
            retry_options=make_adk_retry_config(),
        ),
    )
    if temperature is not None:
      generation_config.temperature = temperature

    if max_tokens:
      generation_config.max_output_tokens = max_tokens

    timing_model_name = (
        final_model
        if isinstance(final_model, str)
        else getattr(final_model, "model", model_name)
    )
    logger.debug("ADK Agent using model: %s", timing_model_name)
    self._model_timing = _AdkModelTiming(
        f"llm:{timing_model_name}", logical_provider=provider or None
    )
    self._adk_agent = AdkLlmAgent(
        name="tool_agent",
        model=final_model,
        instruction=system_prompt,
        tools=adk_tools,
        generate_content_config=generation_config,
        before_model_callback=self._model_timing.before_model,
        after_model_callback=self._model_timing.after_model,
        on_model_error_callback=self._model_timing.on_model_error,
    )
    if enable_thinking and isinstance(final_model, str):
      # Native Gemini path only — LiteLlm ignores planner thinking_config
      # (reasoning for that path is set on the LiteLlm kwargs above).
      # thinking_level (e.g. "HIGH") is the Gemini 3.x control and mirrors
      # the llm agent's GeminiClient.
      # There is no default level: a Gemini thinking model declares one.
      thinking_kwargs = {
          "include_thoughts": True,
          "thinking_level": selected_thinking_effort(thinking_level).upper(),
      }
      self._adk_agent.planner = built_in_planner.BuiltInPlanner(
          thinking_config=genai_types.ThinkingConfig(**thinking_kwargs)
      )

    error_handling_plugin = _MultiVerseReflectAndRetryToolPlugin(
        max_retries=3, throw_exception_if_retry_exceeded=False
    )
    # Sliding-window event compaction is enabled by default and uses the
    # agent's own model (ADK falls back to root_agent.canonical_model when
    # no summarizer is set). Interval/overlap sized like the openhands
    # condenser (max_size=240 events, keep-half semantics).
    self._runner = InMemoryRunner(
        app=App(
            name="ga_eval_adk_app",
            root_agent=self._adk_agent,
            plugins=[error_handling_plugin],
            events_compaction_config=EventsCompactionConfig(
                compaction_interval=240,
                overlap_size=20,
            ),
        ),
    )
    self._app_name = "ga_eval_adk_app"
    self._user_id = "eval_user"
    self.session = None
    try:
      self.session = asyncio.run(
          self._runner.session_service.create_session(
              app_name=self._app_name, user_id=self._user_id
          )
      )
    except RuntimeError:
      self.session = None

  async def _ensure_session_async(self):
    """Ensures that the session is created."""

    if self.session is None:
      self.session = await self._runner.session_service.create_session(
          app_name=self._app_name, user_id=self._user_id
      )

  def step(
      self, conversation_history: List[Any], call_type: str = "default"
  ) -> Tuple[AIMessage, Dict[str, Any]]:
    """Step function for the agent.

    Args:
      conversation_history: A list of messages in the conversation.
      call_type: The type of call to make.

    Returns:
      A tuple of the model response and a dictionary of execution context
      information.
    """

    del call_type
    # No provider call has started yet, so zero is exact. The async loop's
    # finally block replaces this with its completed-event count even when the
    # turn aborts.
    self._last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        "model_calls_complete": True,
    }
    self._model_timing.reset_terminal_errors()
    last_message = conversation_history[-1]

    if not isinstance(last_message, HumanMessage):
      raise HarnessInternalError(
          harness="adk",
          error_kind="invalid_conversation_history",
      )
    content = genai_types.Content(
        role="user",
        parts=[genai_types.Part.from_text(text=last_message.content)],
    )

    try:
      return asyncio.run(self._run_turn_async(content, conversation_history))
    except RuntimeError as e:
      # asyncio.run() raises RuntimeError("asyncio.run() cannot be called
      # from a running event loop") when step() is invoked from inside an
      # existing loop — fall back to that loop. Any OTHER RuntimeError
      # (notably the wall-clock timeout raised inside _run_turn_async) must
      # propagate to execute_model_call, NOT trigger a full turn re-run.
      if "running event loop" not in str(e):
        raise
      loop = asyncio.get_running_loop()
      return loop.run_until_complete(
          self._run_turn_async(content, conversation_history)
      )

  async def _run_turn_async(
      self,
      content: genai_types.Content,
      conversation_history: List[Any],
  ) -> Tuple[AIMessage, Dict[str, Any]]:
    await self._ensure_session_async()
    self._execution_context.clear()

    text_content = ""
    # Liveness deadline for the ADK agent. ADK collapses its whole multi-step
    # loop into one step() call; without a deadline, a wedged SDK loop runs
    # until the outer eval-container backstop.
    # Checked cooperatively after each event; an in-flight model call can
    # overshoot by up to LLM_CALL_TIMEOUT_SECONDS — same envelope as the
    # OpenHands path.
    _start = time.monotonic()
    input_tokens = 0
    output_tokens = 0
    calls_base = self._model_timing.started_calls
    terminal_callbacks_base = self._model_timing.terminal_callbacks
    model_calls = 0
    turn_completed = False
    try:
      async for event in self._runner.run_async(
          user_id=self._user_id, session_id=self.session.id, new_message=content
      ):
        self._model_timing.observe_terminal(event)
        # Accumulate per-event token usage for result/cost reporting.
        um = getattr(event, "usage_metadata", None)
        if um is not None:
          input_tokens += int(getattr(um, "prompt_token_count", 0) or 0)
          output_tokens += int(getattr(um, "candidates_token_count", 0) or 0)

        # before_model is the model-invocation boundary; usage metadata is
        # optional. Refresh from its cumulative counter for every event so
        # no-usage responses still enforce the same logical-call budget.
        started_calls = self._model_timing.started_calls
        model_calls = max(0, started_calls - calls_base)
        if (
            self._max_model_calls_allowed
            and started_calls > self._max_model_calls_allowed
        ):
          # "model-call budget exceeded" is matched by evaluate.py and is not
          # a transient-infra phrase.
          raise RuntimeError(
              "ADK model-call budget exceeded (budget:"
              f" {self._max_model_calls_allowed}, used: {started_calls})"
          )

        # The event above has already completed at the provider boundary.
        # Account its usage before applying the cooperative wall deadline so
        # a response that arrives just after the deadline is not lost from the
        # abort-path stash.
        if time.monotonic() - _start > self._turn_deadline:
          raise TransientInfrastructureError(
              error_kind="turn_deadline",
              phase="adk_agent",
              detail=f"ADK turn exceeded {self._turn_deadline}s",
          )

        if event and event.content:
          for part in event.content.parts:
            if part.text and not part.thought:
              text_content += "\n" if text_content else ""
              text_content += part.text
      turn_completed = True
    finally:
      self._model_timing.close_pending()
      model_calls = max(0, self._model_timing.started_calls - calls_base)
      self._last_usage = {
          "input_tokens": input_tokens,
          "output_tokens": output_tokens,
          "total_tokens": input_tokens + output_tokens,
          # Counts logical SDK model-call entries, including calls whose
          # response parsing failed before usage metadata/event emission. If
          # the turn raised after a positive count, the boundary count is
          # retained as a lower bound. A failure before the mandatory
          # before_model callback proves exact zero.
          "model_calls": model_calls,
          "model_calls_complete": turn_completed or model_calls == 0,
      }
      # Flush the tool calls completed so far into the trajectory — on normal
      # completion AND on a mid-loop abort (wall-clock / token / model-call
      # budget). Without the `finally`, an aborted ADK turn raises before this
      # flush and saves only system+human, dropping every call the agent already
      # made (the calls the viewer / number_of_api_calls read from the saved
      # trajectory). Pair by id (not list index): look up each call's result by
      # id, in the calls' original start order.
      results_by_id = {r["id"]: r for r in self._execution_context.tool_results}
      for tool_call in self._execution_context.tool_calls:
        tool_result = results_by_id.get(tool_call["id"])
        if tool_result is None:
          # Call still in flight when the turn was aborted (no result yet) —
          # record the call so the trajectory shows it; skip the ToolMessage.
          conversation_history.append(
              AIMessage(content="", tool_calls=[tool_call])
          )
          continue
        conversation_history.append(
            AIMessage(content="", tool_calls=[tool_call])
        )
        conversation_history.append(
            ToolMessage(
                content=str(tool_result["response"]),
                tool_call_id=tool_result["id"],
                name=tool_result["function_name"],
            )
        )

    terminal_callbacks = (
        self._model_timing.terminal_callbacks - terminal_callbacks_base
    )
    self._model_timing.raise_for_terminal_errors()
    if model_calls < 1 or terminal_callbacks != model_calls:
      raise UnscoredExecutionError(
          error_kind="adk_terminal_callback_count_mismatch",
          phase="adk_model_call",
          detail="ADK model-call entries and terminal callbacks disagree",
      )
    model_response = AIMessage(
        content=text_content,
        terminal_outcome=terminal_outcome(
            source="adk",
            status="completed",
            provider=self._model_timing.logical_provider,
        ),
    )

    response_dict = {
        "function_call": bool(self._execution_context.tool_calls),
        "function_responses": self._execution_context.tool_results,
        # Model invocations this step() ran — the model-call budget unit, read
        # by evaluate.py's ModelCallBudget. ADK runs its whole multi-step loop
        # in one step(), so this is usually > 1.
        "usage": dict(self._last_usage),
    }

    return model_response, response_dict
