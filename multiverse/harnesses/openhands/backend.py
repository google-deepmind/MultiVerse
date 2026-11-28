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

"""OpenHands workspace, environment, and native-trace backend.

OpenHands has two operating modes in this repo:
  - the batch lifecycle runs the agent-server container per sample (the
    container start happens in the eval image); this module owns the exact
    per-sample workspace and eval-environment preparation.
  - dev/run_openhands.sh runs an interactive `openhands --headless -t '<task>'`
    container, which uses the same mcp.json but invokes the agent itself.

`prepare_openhands_workspace(...)` is the shared prep; the CLI exposes it for
the shell wrapper. The shell wrapper still runs the openhands container
itself because that step is interactive (task prompt, stdout streaming).
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import logging
import os
import shutil
import sys
import threading
from typing import Optional
from typing import TYPE_CHECKING

from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.rotation import mark_google_quota_403_retry_exhausted
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import provider_infra_disposition_from_exception
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.response_normalization import OPENHANDS_NO_OUTPUT_SENTINEL
from multiverse.harnesses.common.execution import ModelCallWatchdog
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.openhands.diagnostics import build_observed_openhands_llm_class
from multiverse.harnesses.openhands.diagnostics import in_openhands_condensation
from multiverse.harnesses.openhands.diagnostics import install_openhands_condensation_capture
from multiverse.harnesses.openhands.diagnostics import install_openhands_gemini_finish_capture
from multiverse.harnesses.openhands.diagnostics import OpenHandsModelFailureLatch
from multiverse.harnesses.openhands.diagnostics import summarize_openhands_llm_response
from multiverse.harnesses.openhands.recovery import install_openhands_executor_failure_capture
from multiverse.harnesses.openhands.trace import read_openhands_native_turns
from multiverse.harnesses.openhands.transport import install_openhands_mcp_transport_capture
from multiverse.harnesses.openhands.transport import OpenHandsMCPTransportFailureLatch
from multiverse.model_registry.harness_options import merge_options
from multiverse.model_registry.harness_options import options_for
from multiverse.model_registry.model_config import get_model_api_key
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model

if TYPE_CHECKING:
  from multiverse.credentials.views import CredentialSnapshot


logger = logging.getLogger(__name__)


def build_openhands_llm_options(
    model: str, model_info: ModelInfo | None
) -> dict:
  """Shared request settings plus opaque SDK-owned constructor options."""
  from multiverse.utils.model_utils import make_openhands_reasoning_config
  from multiverse.utils.model_utils import make_openhands_retry_config

  settings = merge_options(
      {
          "timeout": LLM_CALL_TIMEOUT_SECONDS,
          **make_openhands_retry_config(),
          **make_openhands_reasoning_config(model, model_info=model_info),
      },
      options_for(model_info, "openhands"),
  )
  if model_info is not None and model_info.provider == "vllm":
    settings.update({
        "api_mode": "chat",
        "max_input_tokens": model_info.effective_max_input_tokens(),
        "max_output_tokens": model_info.max_tokens,
        "temperature": (
            model_info.default_temperature
            if model_info.supports_sampling
            else None
        ),
        "reasoning_effort": (
            None
            if not model_info.supports_thinking
            else settings.get("reasoning_effort")
        ),
        "extended_thinking_budget": 0,
    })
  return settings


def _build_openhands_agent_with_shared_llm(
    *, agent_class, condenser_class, llm, mcp_config, agent_context=None
):
  """Build the agent and condenser around one observed LLM instance.

  Both ordinary steps and context condensation are provider calls. Sharing
  the instrumented instance makes the mandatory entry counter and cumulative
  token metrics cover both paths.

  `agent_context` carries the benchmark instructions, context, and any
  system-placed developer instructions as an
  `AgentContext.system_message_suffix`, which the SDK renders as an extra
  section of the system message. Deliberately not `system_prompt_filename` /
  `system_prompt_kwargs`: those REPLACE the SDK's own prompt, while the suffix
  appends to it.
  """
  install_openhands_condensation_capture(condenser_class)
  condenser = condenser_class(llm=llm)
  # Match upstream's opt-in ThinkTool policy without changing SDK globals.
  # Provider reasoning and benchmark MCP tools remain configured separately.
  return agent_class(
      llm=llm,
      tools=[],
      include_default_tools=["FinishTool"],
      mcp_config=mcp_config,
      condenser=condenser,
      **({"agent_context": agent_context} if agent_context is not None else {}),
  )


# A stable fragment of OpenHands' own static system prompt, so a replaced
# vendor prompt fails the guard instead of passing unnoticed.
OPENHANDS_SYSTEM_PROMPT_ANCHOR = "<ROLE>"

DEVELOPER_INSTRUCTION_HEADER = "ADDITIONAL MANDATORY INSTRUCTIONS:"


def build_openhands_agent_context(system_prompt_suffix: str):
  """Carry benchmark system context through the SDK's additive suffix."""
  if not system_prompt_suffix:
    return None
  from openhands.sdk import AgentContext

  # Explicit defaults: a suffix must not also switch on skill or memory
  # loading, which would change the prompt beyond the requested suffix.
  return AgentContext(
      system_message_suffix=system_prompt_suffix,
      skills=[],
      load_user_skills=False,
      load_public_skills=False,
  )


def _read_openhands_system_message(conversation, agent):
  """Return `(static_text, dynamic_text, source)` for the assembled prompt.

  The SDK only emits a `SystemPromptEvent` once the agent first steps, so at
  construction time the authoritative copy is the agent's own two-tier system
  message -- the same strings the event is later built from. Prefer the event
  when one exists.
  """
  from openhands.sdk.event import SystemPromptEvent

  events = [
      event
      for event in getattr(getattr(conversation, "state", None), "events", [])
      if isinstance(event, SystemPromptEvent)
  ]
  if len(events) > 1:
    # More than one system prompt means something re-seeded the conversation;
    # we can no longer say which one the model will be sent.
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "system_prompt_event_count",
            "expected_count": 1,
            "observed_count": len(events),
        },
    )
  if events:
    event = events[0]
    return (
        getattr(event.system_prompt, "text", "") or "",
        (
            getattr(event.dynamic_context, "text", "")
            if event.dynamic_context
            else ""
        )
        or "",
        "system_prompt_event",
    )
  if agent is None:
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "no_system_message_available",
            "expected_count": 1,
            "observed_count": 0,
        },
    )
  return (
      getattr(agent, "static_system_message", "") or "",
      getattr(agent, "dynamic_context", "") or "",
      "agent_system_message",
  )


def verify_openhands_developer_instruction(
    conversation, system_prompt_suffix: str, *, agent=None
) -> dict:
  """Prove the full system suffix arrived and the vendor prompt survived.

  Reads the real assembled system message before any model call. Requires the
  expected suffix exactly once in dynamic context, no copy in the
  static prompt, and the vendor's own static anchor. DI presence is recorded
  separately because user placement still delivers a benchmark system suffix.

  The SDK strips each prompt section before joining them, so the suffix is
  matched without its surrounding whitespace. A DI text ending in a newline
  otherwise never matches, even though it was delivered intact.
  """
  static_text, dynamic_text, source = _read_openhands_system_message(
      conversation, agent
  )

  if OPENHANDS_SYSTEM_PROMPT_ANCHOR not in static_text:
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "vendor_anchor_missing",
        },
    )
  expected_suffix = system_prompt_suffix.strip()
  if not expected_suffix:
    return {
        "channel": "agent_context",
        "needle_present": False,
        "vendor_anchor_present": True,
        "verified_from": source,
    }

  if expected_suffix in static_text:
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "replaced_static_prompt",
        },
    )
  occurrences = dynamic_text.count(expected_suffix)
  if occurrences != 1:
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "system_prompt_suffix_occurrences",
            "expected_count": 1,
            "observed_count": occurrences,
        },
    )
  expected_di_count = system_prompt_suffix.count(DEVELOPER_INSTRUCTION_HEADER)
  observed_di_count = (static_text + dynamic_text).count(
      DEVELOPER_INSTRUCTION_HEADER
  )
  if observed_di_count != expected_di_count:
    raise HarnessSecurityError(
        "openhands_developer_instruction_not_in_system_prompt",
        diagnostic={
            "harness": "openhands",
            "status": "developer_instruction_occurrences",
            "expected_count": expected_di_count,
            "observed_count": observed_di_count,
        },
    )
  return {
      "channel": "agent_context",
      "needle_present": bool(expected_di_count),
      "vendor_anchor_present": True,
      "verified_from": source,
  }


def _step(msg: str):
  """Progress log to stderr so stdout stays clean for machine-readable output."""
  print(f"[openhands] {msg}", file=sys.stderr, flush=True)


def prepare_openhands_workspace(
    *,
    mcp_port: int,
    workspace: Optional[str] = None,
    world_writable: bool = True,
    log_progress: bool = True,
) -> str:
  """Create the mcp.json that wires the multiverse MCP server into OpenHands.

  Returns the workspace path. If `world_writable`, chmod 0o777 so the
  agent-server container (running as root) can create subdirs inside.
  """
  if workspace is None:
    raise ValueError(
        "workspace is required; use start_openhands_workspace for a durable "
        "runner-owned workspace"
    )
  os.makedirs(workspace, exist_ok=True)

  log = _step if log_progress else (lambda _msg: None)
  log(f"writing mcp.json (multiverse SSE → :{mcp_port})")
  with open(os.path.join(workspace, "mcp.json"), "w") as f:
    json.dump(
        {
            "mcpServers": {
                "multiverse": {
                    "url": f"http://localhost:{mcp_port}/sse",
                    "transport": "sse",
                }
            }
        },
        f,
    )

  if world_writable:
    os.chmod(workspace, 0o777)

  return workspace


def start_openhands_workspace(*, mcp_port: int) -> str:
  """Create one runner-owned per-sample workspace or clean it on failure."""
  _step("preparing runner-owned workspace")
  workspace = create_managed_workspace("openhands_workspace")
  try:
    prepare_openhands_workspace(mcp_port=mcp_port, workspace=workspace)
  except BaseException:
    try:
      if not remove_managed_workspace(
          workspace, expected_kind="openhands_workspace"
      ):
        shutil.rmtree(workspace)
    except BaseException:
      # Keep the durable claim for startup reconciliation without replacing
      # the causal workspace-preparation failure.
      pass
    raise
  _step(f"workspace ready at {workspace}")
  return workspace


def _resolve_openhands_model(action_model: str) -> str:
  validate_vertex_disabled_for_model(action_model)
  try:
    model = get_model_configuration(action_model)
    wire_provider = "openai" if model.transport == "vllm" else model.provider
    resolved = f"{wire_provider}/{model.name}"
  except VertexRoutingUnsupportedError:
    raise
  except Exception:  # Unknown provider/name references pass through unchanged.
    resolved = action_model
  if resolved.startswith("google/gemini"):
    return resolved.replace("google/", "gemini/", 1)
  return resolved


_OPENHANDS_MODEL_POLICY_FIELDS = (
    "name",
    "provider",
    "default_temperature",
    "supports_thinking",
    "thinking_level",
    "supports_sampling",
    "context_window",
    "max_input_tokens",
    "max_tokens",
    "thinking_contract",
    "thinking_budget_tokens",
    "thinking_effort_with_manual_budget",
    "replay_reasoning",
    "litellm_reasoning_registration",
    "litellm_model_registration",
    "provider_contract_version",
    "opencode_catalog",  # Carries declared capability limits/modalities.
    "openrouter_provider_pin",
    "openrouter_quantization_pin",
    "harness_options",
)


def build_openhands_eval_environment(
    *,
    action_model: str,
    mcp_port: int,
    credential_snapshot: "CredentialSnapshot | None" = None,
    openrouter_base_url: str | None = None,
    key_index: int | None = None,
) -> dict[str, str]:
  """Return the exact action-model settings consumed by the eval container.

  The OpenHands SDK drives the action model inside the eval container with one
  fixed credential, so the host's in-process key rotator never sees its
  429/403s. When ``key_index`` (the runner's worker id) is given and the frozen
  snapshot holds more than one key for the model, concurrent workers are
  spread across the pool instead of all landing on the primary key.
  """
  validate_vertex_disabled_for_model(action_model)
  if credential_snapshot is not None:
    api_key = credential_snapshot.primary_key_for_model(action_model)
    if key_index is not None:
      key_pool = tuple(credential_snapshot.key_pool_for_model(action_model))
      if len(key_pool) > 1:
        api_key = key_pool[key_index % len(key_pool)]
  else:
    api_key = get_model_api_key(action_model) or ""
  resolved_model = _resolve_openhands_model(action_model)
  selected_info = get_model_configuration(action_model)
  vllm_route = resolve_vllm_harness_route(
      action_model,
      model_info=selected_info,
      credential_snapshot=credential_snapshot,
  )
  if vllm_route is not None:
    api_key = api_key or vllm_route.api_key
  # The eval container sees the wire id, while models.json and alias-specific
  # settings are resolved on the host. Carry only the non-secret fields its
  # OpenHands request adapter needs into that process.
  selected_policy = {
      field: getattr(selected_info, field)
      for field in _OPENHANDS_MODEL_POLICY_FIELDS
  }
  selected_policy["api_key_env"] = "not_needed"
  environment = {
      "OPENHANDS_MODEL": resolved_model,
      "OPENHANDS_MODEL_INFO": json.dumps(
          {
              "version": 5,
              "wire_model": resolved_model,
              "model_info": selected_policy,
          },
          separators=(",", ":"),
      ),
      "OPENHANDS_API_KEY": api_key,
      "OPENHANDS_MCP_PORT": str(mcp_port),
  }
  if openrouter_base_url and resolved_model.startswith("openrouter/"):
    environment["OPENHANDS_BASE_URL"] = openrouter_base_url.rstrip("/")
  if vllm_route is not None:
    environment["OPENHANDS_BASE_URL"] = vllm_route.api_base
  return environment


def _open_hands_selected_info(model: str) -> ModelInfo | None:
  raw = os.environ.get("OPENHANDS_MODEL_INFO")
  if raw is None:
    return None
  try:
    payload = json.loads(raw)
    if not isinstance(payload, dict) or not isinstance(
        payload.get("model_info"), dict
    ):
      raise ValueError("selected model policy must contain a model_info object")
    # Host and container code ship from one checkout; only version 5 exists.
    if payload.get("version") != 5 or payload.get("wire_model") != model:
      raise ValueError("selected model identity or policy version differs")
    expected = {*_OPENHANDS_MODEL_POLICY_FIELDS, "api_key_env"}
    if set(payload["model_info"]) != expected:
      raise ValueError(
          "selected model policy has missing or unknown fields for its contract"
          " provenance, capabilities, generation, or routing"
      )
    return ModelInfo(**payload["model_info"])
  except (KeyError, TypeError, ValueError) as error:
    raise SetupInfrastructureError(
        error_kind="openhands_model_policy_invalid",
        phase="openhands_setup",
        detail=f"invalid selected OpenHands model policy: {error}",
    ) from error


def build_openhands_mcp_config(
    *, mcp_port: int, turn_deadline: int
) -> dict[str, dict[str, object]]:
  """Keep the local MCP stream alive for the complete harness turn.

  The MCP client's default SSE read timeout is 300 seconds. A valid long model
  call can exceed that without producing MCP traffic, leaving OpenHands with a
  stale connection when the model eventually requests another tool. The turn
  watchdog remains the liveness authority; one request-timeout window of
  headroom prevents the transport from expiring first at the boundary.
  """
  return {
      "multiverse": {
          "url": f"http://localhost:{mcp_port}/sse",
          "transport": "sse",
          "sse_read_timeout": turn_deadline + LLM_CALL_TIMEOUT_SECONDS,
      }
  }


def _typed_run_error_cause(
    run_error: Exception | None,
) -> BaseException | None:
  """Recover our exact typed objects from the SDK's flattened cause chain.

  Pinned OpenHands 1.40.1 catches every exception escaping ``Agent.step``
  and raises ``ConversationRunError`` from it. Only exact typed objects are
  recovered; names and message prose carry no classification authority.
  ``ScoreableModelError`` is included: a content-filter turn typed by our own
  diagnostics enforcement travels this chain, and losing its typing cost a
  full re-inference per sample (§3.8).
  """
  current: BaseException | None = run_error
  seen: set[int] = set()
  for _ in range(8):
    if current is None or id(current) in seen:
      return None
    seen.add(id(current))
    if isinstance(
        current,
        (
            EvaluationDispositionError,
            ScoreableModelError,
            UnscoredExecutionError,
        ),
    ):
      return current
    current = current.__cause__
  return None


def _raise_openhands_run_error(
    run_error: Exception | None, *, provider: str | None = None
) -> None:
  """Classify the outer Conversation.run failure after exact latches."""
  if run_error is not None:
    typed = _typed_run_error_cause(run_error)
    if typed is not None:
      raise typed
    mark_google_quota_403_retry_exhausted(run_error)
    disposition = provider_infra_disposition_from_exception(
        run_error, provider=provider, allow_generic_transport=False
    )
    if disposition is not None:
      raise EvaluationDispositionError(
          "OpenHands terminated on a structured provider failure",
          **disposition,
      ) from run_error
    raise run_error


def _enforce_openhands_watchdog_outcome(
    *,
    model_watchdog: ModelCallWatchdog,
    timed_out: bool,
    turn_deadline: int,
    run_error: Exception | None,
    provider: str | None = None,
    defer_run_error: bool = False,
) -> None:
  """Give budget/deadline evidence precedence over the SDK's pause tail."""
  model_watchdog.raise_if_tripped(cause=run_error)
  if timed_out:
    model_watchdog.raise_for_turn_deadline(
        seconds=turn_deadline, cause=run_error
    )
  if not defer_run_error:
    _raise_openhands_run_error(run_error, provider=provider)


def _raise_openhands_turn_outcome(
    *,
    model_watchdog: ModelCallWatchdog,
    timed_out: bool,
    turn_deadline: int,
    run_error: Exception | None,
    provider: str | None,
    mcp_failures: OpenHandsMCPTransportFailureLatch,
    model_failures: OpenHandsModelFailureLatch,
    event_capture_error: Exception | None,
) -> None:
  """Apply one explicit precedence order to all terminal evidence.

  Budget/deadline evidence is independently observed by MultiVerse and wins.
  The exact MCP and model-call latches then recover failures that OpenHands may
  flatten into ``ConversationRunError``. Only after those sources are clear do
  we classify the outer run exception; failure to copy diagnostic events is a
  final, local fallback and must not mask the actual turn outcome.
  A tool-call timeout ends the attempt before any of these, even if the model
  went on to exhaust its budget because the turn could not be stopped in time.
  """
  mcp_failures.raise_if_timed_out()
  _enforce_openhands_watchdog_outcome(
      model_watchdog=model_watchdog,
      timed_out=timed_out,
      turn_deadline=turn_deadline,
      run_error=run_error,
      provider=provider,
      defer_run_error=True,
  )
  mcp_failures.raise_if_failed()
  typed_run_error = _typed_run_error_cause(run_error)
  if typed_run_error is not None:
    # A typed outcome recovered from the SDK's flattened cause chain is
    # authoritative over the model-call latch's unresolved fallback: the
    # latch can hold the same failure before wrapping, without its type.
    raise typed_run_error
  model_failures.raise_if_failed()
  _raise_openhands_run_error(run_error, provider=provider)
  if event_capture_error is not None:
    raise HarnessInternalError(
        harness="openhands",
        error_kind="turn_event_capture_failed",
    ) from event_capture_error


@dataclasses.dataclass(frozen=True)
class OpenHandsTurnCapture:
  """Immutable record of one turn's SDK event window.

  ``events`` is a tuple snapshot taken exactly once when the SDK run settles,
  and ``response_text`` is stored on the same immutable record after answer
  extraction. Native-trace decoding and diagnostics therefore refer to the
  exact response/event pair even if the live SDK state changes afterwards.
  ``events`` is ``None`` when reading the SDK state itself failed; the failure
  type is kept in ``capture_error`` for the turn's diagnostics.
  """

  events: tuple | None
  response_text: str | None = None
  capture_error: str | None = None

  @property
  def state(self) -> str:
    if self.events is None:
      return "failed"
    if not self.events:
      return "empty"
    return "captured"


class OpenHandsTurnRuntime:
  """Persistent in-process OpenHands SDK session for one benchmark task."""

  def __init__(
      self,
      *,
      turn_deadline: int,
      max_model_calls: int | None,
      system_prompt_suffix: str = "",
  ):
    self.turn_deadline = turn_deadline
    self.max_model_calls = max_model_calls
    self.system_prompt_suffix = system_prompt_suffix
    self.developer_instruction_evidence = None
    # The SDK Conversation and its metrics/events are task-cumulative. Keep
    # one session, then expose only the latest turn's event and usage deltas.
    self._turn_capture: OpenHandsTurnCapture | None = None
    self.llm = None
    self.agent = None
    self.conversation = None
    self.finish_messages = []
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Exact until the mandatory model-entry callback observes a call.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}
    self._last_llm_response_diagnostics = {}
    # The observed LLM wrapper increments this at the entry of every logical
    # OpenHands model invocation. Unlike response/event IDs, entry counting
    # survives provider-response parsing failures and ID-less SDK events.
    self._model_call_lock = threading.Lock()
    self._model_calls_started = 0
    self._turn_model_call_base = 0
    self._mcp_transport_failures = OpenHandsMCPTransportFailureLatch()
    self._model_failures = OpenHandsModelFailureLatch()
    self._action_provider: str | None = None

  def _record_llm_response_diagnostics(self, response) -> None:
    """Validate and retain the latest content-free SDK response evidence."""
    diagnostics = summarize_openhands_llm_response(response)
    if not in_openhands_condensation():
      # Summary failures use condenser recovery, not main-agent terminal
      # policy. The condenser hook rejects empty text; nonempty truncated
      # summaries retain native acceptance.
      _enforce_openhands_llm_response_diagnostics(
          diagnostics,
          require_terminal_output=False,
          provider=self._action_provider,
      )
    self._last_llm_response_diagnostics = diagnostics

  def _record_model_call_start(self) -> None:
    with self._model_call_lock:
      self._model_calls_started += 1
      self.last_usage["model_calls"] = max(
          0, self._model_calls_started - self._turn_model_call_base
      )
      # Entry proves this lower bound, but the enclosing synchronous turn has
      # not closed yet and another call may still start.
      self.last_usage["model_calls_complete"] = False

  def _model_call_count(self) -> int:
    with self._model_call_lock:
      return self._model_calls_started

  @property
  def last_events(self) -> list | None:
    """The current turn's captured SDK events, or ``None`` before capture."""
    capture = self._turn_capture
    if capture is None or capture.events is None:
      return None
    return list(capture.events)

  @last_events.setter
  def last_events(self, events) -> None:
    # Callers and tests may seed a window directly; the stored form is an
    # immutable snapshot.
    self._turn_capture = (
        None if events is None else OpenHandsTurnCapture(events=tuple(events))
    )

  @property
  def turn_capture(self) -> OpenHandsTurnCapture | None:
    return self._turn_capture

  def _capture_turn_events(
      self, conversation, turn_start_event_idx: int
  ) -> Exception | None:
    """Freeze this turn's SDK event window exactly once.

    Returns the capture failure instead of raising so ``execute`` can attach
    it to the turn's diagnostics after the watchdogs are stopped.
    """
    try:
      events = tuple(conversation.state.events[turn_start_event_idx:])
    except Exception as error:  # noqa: BLE001
      self._turn_capture = OpenHandsTurnCapture(
          events=None, capture_error=type(error).__name__
      )
      return error
    self._turn_capture = OpenHandsTurnCapture(events=events)
    return None

  def execute(self, prompt: str) -> str:
    """Run one turn through the persistent OpenHands SDK conversation."""
    logger.debug("Sending to OpenHands (SDK): %s...", prompt[:200])
    # A failure before conversation.run() must not make the recovery path
    # replay the previous turn's events as if they belonged to this turn.
    self._turn_capture = None
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}
    self._last_llm_response_diagnostics = {}
    self._turn_model_call_base = self._model_call_count()

    model = os.environ.get("OPENHANDS_MODEL", "")
    selected_model_info = _open_hands_selected_info(model)
    provider = model.split("/", 1)[0].strip().lower() or None
    self._action_provider = provider
    api_key = os.environ.get("OPENHANDS_API_KEY", "")
    base_url = os.environ.get("OPENHANDS_BASE_URL") or None
    mcp_port = os.environ.get("OPENHANDS_MCP_PORT", "7019")
    if not model or not api_key:
      raise SetupInfrastructureError(
          error_kind="openhands_not_configured",
          phase="openhands_setup",
          detail="required OpenHands model/provider configuration is absent",
      )

    try:
      from openhands.sdk import Agent as OHAgent
      from openhands.sdk import Conversation as OHConversation
      from openhands.sdk import ConversationExecutionStatus
      from openhands.sdk import Event
      from openhands.sdk import LLM as OHLLM
      from openhands.sdk import LLMConvertibleEvent
      from openhands.sdk.event.conversation_error import ConversationErrorEvent
      from openhands.sdk.event.llm_convertible.action import ActionEvent
      from openhands.sdk.tool.builtins.finish import FinishAction
      from pydantic import SecretStr

      from multiverse.harnesses.openhands.gemini_reasoning import install_gemini_reasoning_part_replay
      from multiverse.harnesses.openhands.schema import install_openhands_mcp_schema_compatibility
      from multiverse.utils.model_utils import make_openhands_chat_reasoning_overrides
      from multiverse.utils.model_utils import register_openhands_reasoning_replay_models
      from multiverse.utils.model_utils import register_openrouter_reasoning_models

      # LiteLLM drops reasoning_effort for open-weight models missing from its
      # cost map, and the SDK replays reasoning for only a small model subset.
      # Register MultiVerse's tested models before constructing the LLM.
      register_openrouter_reasoning_models()
      register_openhands_reasoning_replay_models(
          model, model_info=selected_model_info
      )
      install_gemini_reasoning_part_replay(
          model, model_info=selected_model_info
      )
      install_openhands_gemini_finish_capture()
      install_openhands_mcp_schema_compatibility()
      install_openhands_mcp_transport_capture()
      install_openhands_executor_failure_capture()

      if self.conversation is None:
        ObservedOHLLM = build_observed_openhands_llm_class(
            OHLLM,
            self._record_llm_response_diagnostics,
            before_call=self._record_model_call_start,
            on_error=self._model_failures.record,
            chat_request_overrides=make_openhands_chat_reasoning_overrides(
                model, model_info=selected_model_info
            ),
            reasoning_replay_model=model,
        )
        llm = ObservedOHLLM(
            model=model,
            api_key=SecretStr(api_key),
            base_url=base_url,
            **build_openhands_llm_options(model, selected_model_info),
        )
        mcp_config = build_openhands_mcp_config(
            mcp_port=int(mcp_port), turn_deadline=self.turn_deadline
        )

        # OpenHands compacts by event count. Reuse the same LLM so compaction,
        # token metrics, and conversation memory all span the complete task.
        from openhands.sdk.context.condenser import LLMSummarizingCondenser

        agent = _build_openhands_agent_with_shared_llm(
            agent_class=OHAgent,
            condenser_class=LLMSummarizingCondenser,
            llm=llm,
            mcp_config=mcp_config,
            agent_context=build_openhands_agent_context(
                self.system_prompt_suffix
            ),
        )

        def on_event(event: Event):
          if isinstance(event, ActionEvent) and isinstance(
              event.action, FinishAction
          ):
            self.finish_messages.append(event.action.message)

        self.llm = llm
        self.agent = agent
        self.conversation = OHConversation(agent=agent, callbacks=[on_event])
        # Prove the suffix landed in the assembled system message before the
        # first model call, so a broken channel costs zero tokens.
        self.developer_instruction_evidence = (
            verify_openhands_developer_instruction(
                self.conversation,
                self.system_prompt_suffix,
                agent=agent,
            )
        )

      llm = self.llm
      conversation = self.conversation
      turn_start_event_idx = len(conversation.state.events)
      turn_finish_base = len(self.finish_messages)
      calls_base = self._turn_model_call_base
      try:
        with self._mcp_transport_failures.capture_turn():
          conversation.send_message(prompt)
      except Exception:
        self._mcp_transport_failures.raise_if_failed()
        raise
      self._mcp_transport_failures.raise_if_failed()

      # pause() is the SDK's thread-safe stop surface. It takes effect between
      # agent steps, so one provider retry chain can overshoot the deadline.
      import time

      stop_event = threading.Event()
      timed_out = {"value": False}

      def _tokens_used() -> int:
        metrics = getattr(llm, "metrics", None)
        usage = (
            getattr(metrics, "accumulated_token_usage", None)
            if metrics
            else None
        )
        if usage is None:
          return 0
        return int(getattr(usage, "prompt_tokens", 0) or 0) + int(
            getattr(usage, "completion_tokens", 0) or 0
        )

      metrics_at_start = getattr(llm, "metrics", None)
      usage_at_start = (
          getattr(metrics_at_start, "accumulated_token_usage", None)
          if metrics_at_start
          else None
      )
      tokens_in_base = (
          int(getattr(usage_at_start, "prompt_tokens", 0) or 0)
          if usage_at_start
          else 0
      )
      tokens_out_base = (
          int(getattr(usage_at_start, "completion_tokens", 0) or 0)
          if usage_at_start
          else 0
      )
      tokens_total_base = tokens_in_base + tokens_out_base

      def _poll_model_usage():
        return _tokens_used(), self._model_call_count()

      model_watchdog = ModelCallWatchdog(
          label="OpenHands",
          poll_usage=_poll_model_usage,
          abort=conversation.pause,
          max_model_calls=self.max_model_calls,
          track_progress=True,
      )
      model_watchdog.__enter__()

      def _watchdog():
        deadline = time.monotonic() + self.turn_deadline
        while not stop_event.is_set():
          if time.monotonic() >= deadline:
            timed_out["value"] = True
            break
          if stop_event.wait(1.0):
            return
        try:
          conversation.pause()
        except Exception as error:  # noqa: BLE001
          print(f"OpenHands watchdog pause failed: {error}")

      watchdog = threading.Thread(target=_watchdog, daemon=True)
      watchdog.start()
      run_error = None
      event_capture_error = None
      try:
        with self._model_failures.capture_turn(provider=provider):
          with self._mcp_transport_failures.capture_turn(
              on_timeout=conversation.interrupt
          ):
            conversation.run()
      except Exception as error:  # preserve source failure after watchdogs win
        run_error = error
      finally:
        stop_event.set()
        watchdog.join(timeout=1)
        model_watchdog.stop()
        event_capture_error = self._capture_turn_events(
            conversation, turn_start_event_idx
        )

      used_tokens = _tokens_used()
      current_metrics = getattr(llm, "metrics", None)
      current_usage = (
          getattr(current_metrics, "accumulated_token_usage", None)
          if current_metrics
          else None
      )
      cumulative_input = (
          int(getattr(current_usage, "prompt_tokens", 0) or 0)
          if current_usage
          else 0
      )
      cumulative_output = (
          int(getattr(current_usage, "completion_tokens", 0) or 0)
          if current_usage
          else 0
      )
      current_calls = self._model_call_count()
      turn_model_calls = max(0, current_calls - calls_base)
      self.last_usage = {
          "input_tokens": max(0, cumulative_input - tokens_in_base),
          "output_tokens": max(0, cumulative_output - tokens_out_base),
          "total_tokens": max(0, used_tokens - tokens_total_base),
          "model_calls": turn_model_calls,
          # Both pinned synchronous LLM entry points are instrumented with a
          # mandatory callback, so a closed turn's delta is exact, including
          # zero when a local failure happened before provider invocation.
          "model_calls_complete": True,
      }

      if timed_out["value"]:
        print(f"OpenHands timed out after {self.turn_deadline}s")
      _raise_openhands_turn_outcome(
          model_watchdog=model_watchdog,
          timed_out=timed_out["value"],
          turn_deadline=self.turn_deadline,
          run_error=run_error,
          provider=provider,
          mcp_failures=self._mcp_transport_failures,
          model_failures=self._model_failures,
          event_capture_error=event_capture_error,
      )

      # conversation.run() raises for unexpected exceptions, but OpenHands
      # 1.40.1 deliberately returns normally for several terminal states.
      # STUCK and run-limit ERROR states are not successful answers. Inspect the
      # SDK-owned state and event code before extracting any assistant text.
      terminal_status = conversation.state.execution_status
      terminal_error_events = [
          event
          for event in self.last_events or []
          if isinstance(event, ConversationErrorEvent)
      ]
      terminal_error_code = (
          str(terminal_error_events[-1].code) if terminal_error_events else None
      )
      self.last_response_diagnostics = {
          **self._last_llm_response_diagnostics,
          "execution_status": str(
              getattr(terminal_status, "value", terminal_status)
          ),
          "conversation_error_code": terminal_error_code,
          "turn_events": len(self.last_events or []),
          "turn_event_capture": self._turn_capture.state,
          "model_calls": self.last_usage["model_calls"],
      }
      _enforce_openhands_terminal_state(
          status=terminal_status,
          error_code=terminal_error_code,
          finished_status=ConversationExecutionStatus.FINISHED,
      )
      _enforce_openhands_llm_response_diagnostics(
          self._last_llm_response_diagnostics,
          require_terminal_output=True,
          provider=provider,
      )

      turn_finish_messages = self.finish_messages[turn_finish_base:]
      if turn_finish_messages:
        response_text = turn_finish_messages[-1]
      else:
        response_text = ""
        # Read the frozen window, not the live SDK list, so the answer and
        # the native trace come from the same events.
        for event in reversed(self._turn_capture.events or ()):
          if not isinstance(event, LLMConvertibleEvent):
            continue
          message = event.to_llm_message()
          if message.role != "assistant":
            continue
          texts = [item.text for item in message.content if item.text]
          if texts:
            response_text = "\n".join(texts)
            break
        if not response_text:
          response_text = OPENHANDS_NO_OUTPUT_SENTINEL

      self.last_response_diagnostics.update({
          "finish_action_observed": bool(turn_finish_messages),
          "no_output": response_text == OPENHANDS_NO_OUTPUT_SENTINEL,
      })
      self._turn_capture = dataclasses.replace(
          self._turn_capture, response_text=response_text
      )
      logger.debug("OpenHands response: %s...", response_text[:300])
      return response_text
    except RuntimeError:
      raise
    except Exception as error:
      print(f"OpenHands SDK error: {error}")
      import traceback

      traceback.print_exc()
      raise

  def read_native_turns(
      self, *, trusted_calls: list[dict], request_args_by_id: dict
  ):
    """Decode the current turn's captured SDK events."""
    capture = self._turn_capture
    self.last_response_diagnostics["turn_event_capture"] = (
        "not_attempted" if capture is None else capture.state
    )
    if capture is not None and capture.capture_error is not None:
      self.last_response_diagnostics["turn_event_capture_error"] = (
          capture.capture_error
      )
    turns = read_openhands_native_turns(
        self.last_events,
        trusted_calls=trusted_calls,
        request_args_by_id=request_args_by_id,
        diagnostics=self.last_response_diagnostics,
    )
    if self.last_events is not None:
      try:
        event_model_calls_lower_bound = len({
            response_id
            for event in self.last_events
            if (response_id := getattr(event, "llm_response_id", None))
        })
        # Event IDs are useful diagnostics but not an accounting authority:
        # parser failures and ID-less SDK events can occur after LLM entry and
        # before a response ID is persisted.
        self.last_response_diagnostics[
            "native_event_model_calls_lower_bound"
        ] = event_model_calls_lower_bound
        if event_model_calls_lower_bound > int(
            self.last_usage.get("model_calls") or 0
        ):
          # The mandatory wrapper should observe at least as many logical
          # entries as events can prove. Preserve the stronger lower bound and
          # refuse to certify completeness if that invariant is violated.
          self.last_usage["model_calls"] = event_model_calls_lower_bound
          self.last_usage["model_calls_complete"] = False
      except Exception:
        pass
    return turns


def _enforce_openhands_terminal_state(
    *, status, error_code: str | None, finished_status="finished"
) -> None:
  """Require a terminal SDK state before accepting assistant text.

  The state and error code come from OpenHands objects, not model narration.
  Exact agent run limits are deterministic malformed model outcomes. Ambiguous
  or interactive non-finished states remain unscored. Provider exceptions have
  already escaped through the watchdog path, where their more specific typed
  dispositions remain authoritative.
  """
  status_value = str(getattr(status, "value", status)).lower()
  finished_value = str(
      getattr(finished_status, "value", finished_status)
  ).lower()
  if status_value == finished_value:
    return

  normalized_code = str(error_code or "").strip()
  if status_value == "error" and normalized_code in {
      "MaxBudgetReached",
      "MaxIterationsReached",
  }:
    raise ScoreableModelError(
        error_kind="malformed",
        detail=f"OpenHands ended on its agent run limit ({normalized_code})",
    )
  if status_value == "stuck":
    # The pinned SDK's StuckDetector emits this for repeated model actions,
    # observations, errors, or monologue patterns. That is a model-owned
    # terminal outcome, not an infrastructure escape hatch.
    raise ScoreableModelError(
        error_kind="malformed",
        detail="OpenHands stopped after detecting a stuck model trajectory",
    )
  if status_value in {"paused", "waiting_for_confirmation"}:
    raise UnscoredExecutionError(
        error_kind="openhands_incomplete_terminal",
        phase="openhands_run",
        detail=f"OpenHands ended without a final answer ({status_value})",
    )

  raise HarnessInternalError(
      harness="openhands",
      error_kind="openhands_terminal_protocol",
  )


# Providers that intermittently report finish_reason="stop" on a response
# that carries well-formed tool calls, including OpenRouter responses.
# The tool calls are usable; rejecting
# the structurally contradictory pair only voids an otherwise valid turn.
_STOP_FINISH_WITH_TOOL_CALLS_PROVIDERS = frozenset({"openrouter"})


def _enforce_openhands_llm_response_diagnostics(
    diagnostics: dict[str, object],
    *,
    require_terminal_output: bool,
    provider: str | None = None,
) -> None:
  """Fail closed on source-owned LLM terminal status/finish evidence.

  OpenHands 1.40.1 discards these fields when it persists conversation events.
  ``summarize_openhands_llm_response`` captures a bounded vocabulary directly
  from the SDK's raw response. This function deliberately never inspects model
  text or provider prose.
  """
  response_api = diagnostics.get("llm_response_api")
  response_shape = diagnostics.get("llm_response_shape")
  finish_reason = diagnostics.get("llm_finish_reason")
  response_status = diagnostics.get("llm_response_status")

  def fail(error_kind: str, detail: str) -> None:
    if error_kind in {"content_filter", "output_limit"}:
      raise ScoreableModelError(error_kind=error_kind, detail=detail)
    raise UnscoredExecutionError(
        error_kind=error_kind,
        phase="openhands_model_call",
        detail=detail,
    )

  if response_status in {"failed", "error"}:
    fail("openhands_model_failure", "provider response status was failed")
  if response_status == "cancelled":
    fail("openhands_model_cancelled", "provider response was cancelled")
  if response_status == "incomplete" and finish_reason in {
      "length",
      "max_output_tokens",
  }:
    fail("output_limit", "provider stopped at its output limit")
  if response_status == "incomplete" and finish_reason == "content_filter":
    fail("content_filter", "provider applied a content filter")
  if response_status == "incomplete":
    fail("openhands_model_incomplete", "provider response was incomplete")
  if response_status in {"in_progress", "queued"}:
    fail(
        "openhands_model_nonterminal",
        "provider returned a response that had not reached a terminal status",
    )
  if response_status == "other":
    fail(
        "openhands_terminal_evidence_unknown",
        "provider returned an unknown response status",
    )

  if finish_reason in {"length", "max_output_tokens"}:
    fail("output_limit", "provider stopped at its output limit")
  if finish_reason == "content_filter":
    fail("content_filter", "provider applied a content filter")
  if finish_reason == "error":
    fail("openhands_model_failure", "provider reported an error finish reason")
  if finish_reason == "cancelled":
    fail("openhands_model_cancelled", "provider reported cancellation")
  if finish_reason == "other":
    fail(
        "openhands_terminal_evidence_unknown",
        "provider returned an unknown finish reason",
    )

  if response_api == "chat_completion":
    if finish_reason not in {"stop", "tool_calls", "function_call"}:
      fail(
          "openhands_terminal_evidence_missing",
          "chat completion did not provide a recognized finish reason",
      )
    if response_status not in {None, "completed"}:
      fail(
          "openhands_terminal_evidence_contradictory",
          "chat completion carried an incompatible response status",
      )
    if finish_reason in {"tool_calls", "function_call"} and (
        response_shape != "tool_calls"
    ):
      fail(
          "openhands_terminal_evidence_contradictory",
          "tool-call finish reason had no normalized tool call",
      )
    if finish_reason == "stop" and response_shape == "tool_calls":
      if provider not in _STOP_FINISH_WITH_TOOL_CALLS_PROVIDERS:
        fail(
            "openhands_terminal_evidence_contradictory",
            "stop finish reason carried a normalized tool call",
        )
  elif response_api == "responses":
    if response_status is None:
      fail(
          "openhands_terminal_evidence_missing",
          "Responses API result did not provide a status",
      )
    if response_status != "completed":
      # All recognized non-completed statuses were classified above. Reaching
      # this branch means schema/library drift, not a successful response.
      fail(
          "openhands_terminal_evidence_contradictory",
          "Responses API result was not completed",
      )
    if finish_reason is not None:
      fail(
          "openhands_terminal_evidence_contradictory",
          "completed Responses API result carried incomplete-details reason",
      )
  else:
    fail(
        "openhands_terminal_evidence_unknown",
        "OpenHands returned an unrecognized raw response shape",
    )

  if require_terminal_output and response_shape not in {
      "content",
      "tool_calls",
  }:
    raise ScoreableModelError(
        error_kind="malformed",
        detail="finished OpenHands turn had no content or tool-call response",
    )


def _main() -> int:
  p = argparse.ArgumentParser(
      description="Prepare an OpenHands workspace with multiverse MCP wired in."
  )
  p.add_argument("--mcp-port", type=int, default=7019)
  p.add_argument("--workspace", default="/tmp/openhands-harness")
  p.add_argument(
      "--no-world-writable",
      action="store_true",
      help="Skip chmod 0o777 on the workspace dir",
  )
  args = p.parse_args()

  ws = prepare_openhands_workspace(
      mcp_port=args.mcp_port,
      workspace=args.workspace,
      world_writable=not args.no_world_writable,
  )
  print(f"workspace={ws}")
  return 0


if __name__ == "__main__":
  raise SystemExit(_main())
