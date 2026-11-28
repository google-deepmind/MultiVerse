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

"""Harness agent that delegates execution to an external harness (OpenCode or OpenClaw).

The agent runs a whole turn inside one step():
- Owns conversation context internally (the external harness maintains it)
- Captures tool calls via harness server's call log
- Returns complete response with tool_calls populated
- Bypasses the iterative tool-calling loop in evaluate.py
"""

import copy
import hashlib
import os
import time
from typing import Any
from typing import Dict
from typing import List
from typing import Tuple
import uuid

import requests
from requests import ReadTimeout
from requests import RequestException

from multiverse.agents.base import BaseAgent
from multiverse.config import DB_STATE_TIMEOUT_SECONDS
from multiverse.config import FINAL_ASSERTION_BUDGET_SECONDS
from multiverse.config import resolve_turn_deadline
from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import is_expected_scored_agent_abort
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import NativeTraceMalformedError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import snapshot_failure_scope
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnresolvedFailure
from multiverse.exceptions import UnscoredExecutionError
from multiverse.execution.prompt_composition import action_system_prompt_digest
from multiverse.execution.prompt_composition import build_action_system_prompt
from multiverse.execution.prompt_composition import build_developer_instruction_block
from multiverse.execution.prompt_composition import developer_instruction_digest
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.harnesses.common.execution import HarnessToolExecutionContext
from multiverse.harnesses.common.protocol import HarnessTurn
from multiverse.harnesses.common.registry import get_harness_definition
from multiverse.harnesses.common.trace_reconcile import reconcile_native_turns_with_trusted_calls
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import HumanMessage
from multiverse.providers.messages import ToolMessage
from multiverse.providers.terminal_outcome import terminal_outcome
from multiverse.tool_server.infra import classify_infra_exception
from multiverse.tool_server.infra import http_status_from_exception
from multiverse.utils import watchdog
from multiverse.utils.timing import real_clock

_ASSERTION_SCORING_ATTEMPTS = 3
_ASSERTION_SCORING_BACKOFF_SECONDS = 5
_DB_STATE_FETCH_ATTEMPTS = 2
_DB_STATE_FETCH_BACKOFF_SECONDS = 1


def _trusted_call_log_is_complete(execution_context) -> bool:
  """Whether every trusted MultiVerse call in this turn has its paired result.

  The trusted log is the execution authority; the native trace only adds
  harness-owned grouping and narration. A complete trusted log is what makes
  scoring from the flat fallback sound when strict reconciliation refuses.
  """
  calls = execution_context.tool_calls
  results = execution_context.tool_results
  if not calls:
    # A completed text-only turn has an empty -- and therefore complete --
    # trusted log. Rejecting it voided zero-tool-call hermes turns whose
    # /turn_log fetch failed, for no evidentiary reason.
    return not results
  result_ids = {
      result.get("id")
      for result in execution_context.tool_results
      if isinstance(result, dict)
  }
  return all(
      isinstance(call, dict) and call.get("id") in result_ids for call in calls
  )


def _send_failure_owns_terminal_outcome(error: BaseException | None) -> bool:
  """Whether trace recovery must preserve this already-typed root cause.

  The benchmark's own scoreable aborts qualify too: a model-call budget
  abort kills the harness process, so the follow-up native-trace read fails
  by construction — that secondary failure must never relabel a deliberate
  scored termination as retryable infrastructure.
  """
  if error is not None and is_expected_scored_agent_abort(error):
    return True
  return isinstance(
      error,
      (EvaluationDispositionError, UnscoredExecutionError),
  )


# One poll's read window. The control server executes assertions
# synchronously and caches the verdict by execution ID, so a read timeout means
# "still running": the client re-polls with the same ID until
# FINAL_ASSERTION_BUDGET_SECONDS elapses.
_ASSERTION_POLL_TIMEOUT_SECONDS = 300


def _raise_trace_control_status(status: object, *, operation: str) -> None:
  """Classify a trusted harness-control HTTP response without reading prose."""
  if status == 200:
    return
  if status in {401, 403}:
    raise SetupInfrastructureError(
        error_kind="control_authentication",
        phase="native_trace",
        detail=f"{operation} rejected the configured control token",
        http_status=status,
    )
  if status in {408, 429} or (isinstance(status, int) and 500 <= status <= 599):
    raise NativeTraceInfraError(f"{operation}_unavailable")
  raise NativeTraceMalformedError(f"{operation}_http_status")


def _raise_trace_control_request_error(
    error: BaseException, *, operation: str
) -> None:
  """Classify failure to obtain a harness-control response by typed evidence."""
  status = http_status_from_exception(error)
  if status is not None:
    _raise_trace_control_status(status, operation=operation)
  if classify_infra_exception(error) is not None:
    raise NativeTraceInfraError(f"{operation}_unavailable") from error
  raise NativeTraceMalformedError(
      f"{operation}_request_unclassified"
  ) from error


class HarnessAgent(BaseAgent):
  """Agent that delegates execution to an external harness (OpenCode or OpenClaw).

  The harness runs in a separate Docker container connected to a harness
  server (``multiverse.tool_server.harness_server``). This agent sends prompts,
  reads the tool calls from the harness server's call log, and returns the
  final response together with those calls and their results.

  Config keys:
      harness_type: "opencode" or "openclaw" (default: "opencode")
      harness_url: Harness API URL
          - opencode: http://localhost:4096 (OpenCode server API)
          - openclaw: http://localhost:18789 (OpenClaw chat completions)
      harness_control_url: Harness server REST URL (default: http://localhost:7018)
      harness_rest_url: MultiVerse REST URL used by OpenClaw curl commands
      harness_token: Auth token for OpenClaw (not needed for OpenCode)
      developer_instruction_text: System instruction for the agent
      global_context_variables: Additional context
      is_multiturn_sample: Whether this is a multi-turn sample
      is_cursor_sample: Whether this is a cursor sample
  """

  def __init__(self, config: Dict[str, Any], tools: List[str]):
    super().__init__(config, tools)

    self._execution_context = HarnessToolExecutionContext()
    self._harness_definition = get_harness_definition(
        config.get("harness_type", "opencode")
    )
    self._harness_type = self._harness_definition.name
    self._control_url = config.get(
        "harness_control_url", "http://localhost:7018"
    )
    self._multiverse_url = config.get("harness_rest_url", "")
    # Control-plane auth: the runner passes the per-sample token via env to
    # this (eval) container and to the harness server, but not to the agent.
    _token = os.environ.get("CONTROL_TOKEN", "")
    self._control_headers = {"X-Control-Token": _token} if _token else {}
    # Liveness backstop for one blocking harness turn (not a scoring budget).
    self._turn_deadline = resolve_turn_deadline(config)
    self._is_first_turn = True

    # Computed before initialize_harness so the per-harness backends can
    # carry it into the session they construct.
    self._developer_instruction_placement = developer_instruction_placement()
    self._developer_instruction_in_system = developer_instruction_in_system()
    self._developer_instruction_text = (
        config.get("developer_instruction_text") or ""
    )
    self._developer_instruction_block = (
        build_developer_instruction_block(self._developer_instruction_text)
        if self._developer_instruction_in_system
        else ""
    )
    self._developer_instruction_channel = (
        self._harness_definition.developer_instruction_channel
    )
    self._system_prompt = self._build_system_prompt(config)
    self._verify_developer_instruction_channel(config)

    initialize_harness = {
        "opencode": self._initialize_opencode,
        "openclaw": self._initialize_openclaw,
        "openhands": self._initialize_openhands,
        "hermes": self._initialize_hermes,
    }[self._harness_type]
    initialize_harness(config)

    # Per-step usage stashed by each backend so step() can surface it.
    # `model_calls` is the model-call budget unit (model invocations this step ran).
    self._last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        "model_calls_complete": False,
    }
    self._trusted_tool_failure = None
    self._trusted_tool_unresolved_failure = None

    print(
        f"HarnessAgent initialized: type={self._harness_type},"
        f" url={self._harness_url}, control={self._control_url}"
    )
    print(f"System prompt length: {len(self._system_prompt)}")

  def _initialize_openclaw(self, config: Dict[str, Any]) -> None:
    self._harness_url = config.get("harness_url", "http://localhost:18789")
    from multiverse.harnesses.openclaw.runtime import OpenClawTurnRuntime

    self._openclaw_runtime = OpenClawTurnRuntime(
        url=self._harness_url,
        token=config.get("harness_token", ""),
        model_ref=str(config.get("model") or ""),
        turn_deadline=self._turn_deadline,
        max_model_calls=config.get("max_model_calls_allowed"),
        multiverse_url=config.get("harness_rest_url", ""),
        session_key=config.get("openclaw_session_key", ""),
        session_id=config.get("openclaw_session_id", ""),
        transcript_filename=config.get("openclaw_transcript_filename", ""),
        run_id=config.get("openclaw_run_id", ""),
        sample_id=config.get("openclaw_sample_id", ""),
        config_dir=config.get("openclaw_config_dir", ""),
        sessions_dir=config.get("openclaw_sessions_dir", ""),
        logs_dir=config.get("openclaw_logs_dir", ""),
        terminal=config.get("openclaw_terminal") or {},
        side_effect_policy_digest=(
            config.get("openclaw_side_effect_policy_digest") or None
        ),
    )

  def _initialize_openhands(self, config: Dict[str, Any]) -> None:
    self._harness_url = None  # OpenHands uses the in-process SDK backend.
    from multiverse.harnesses.openhands.backend import OpenHandsTurnRuntime

    self._openhands_runtime = OpenHandsTurnRuntime(
        turn_deadline=self._turn_deadline,
        max_model_calls=config.get("max_model_calls_allowed"),
        system_prompt_suffix=self._system_prompt,
    )

  def _initialize_hermes(self, config: Dict[str, Any]) -> None:
    self._harness_url = config.get("harness_url", "http://localhost:7102")
    from multiverse.harnesses.hermes.backend import HermesTurnRuntime

    self._hermes_runtime = HermesTurnRuntime(
        url=self._harness_url,
        model_ref=str(config.get("model") or ""),
        turn_deadline=self._turn_deadline,
        max_model_calls=config.get("max_model_calls_allowed"),
        self_improving=bool(config.get("hermes_self_improving", False)),
    )

  def _initialize_opencode(self, config: Dict[str, Any]) -> None:
    self._harness_url = config.get("harness_url", "http://localhost:4096")
    from multiverse.harnesses.opencode.backend import OpenCodeTurnRuntime

    self._opencode_runtime = OpenCodeTurnRuntime(
        url=self._harness_url,
        model_ref=str(config.get("model") or ""),
        turn_deadline=self._turn_deadline,
        max_model_calls=config.get("max_model_calls_allowed"),
    )

  def _build_system_prompt(self, config: Dict[str, Any]) -> str:
    """Build the native system suffix: benchmark instructions, context, DI.

    Only DI is omitted under user placement; it precedes the first user query.
    """
    return build_action_system_prompt(
        is_multiturn=config.get("is_multiturn_sample", False),
        is_cursor=config.get("is_cursor_sample", False),
        model_name=config.get("model", ""),
        developer_instruction_text=self._developer_instruction_text,
        global_context_variables=config.get("global_context_variables"),
        include_developer_instruction=self._developer_instruction_in_system,
    )

  def _verify_developer_instruction_channel(
      self, config: Dict[str, Any]
  ) -> None:
    """Fail closed unless this sample's full system suffix reached the harness.

    Setup-file channels (hermes, opencode) are written by the worker in a
    different process and filesystem, so the only thing the evaluator can check
    is a digest handshake: the worker publishes sha256 of the exact block it
    wrote, and we recompute it here in both DI placements, including no-DI
    samples. A missing or mismatching digest is rejected. Request/agent-context
    channels are injected from this process, so their proof is the per-harness
    payload check instead.
    """
    channel = self._harness_definition.developer_instruction_channel
    expected = action_system_prompt_digest(self._system_prompt)
    published = str(config.get("harness_system_prompt_digest") or "")

    if not channel:
      raise HarnessSecurityError(
          "developer_instruction_channel_mismatch",
          diagnostic={
              "harness": self._harness_type,
              "status": "no_channel",
          },
      )
    if channel != "setup_file":
      # Injected in-process; nothing was published at setup time.
      return
    if published != expected:
      raise HarnessSecurityError(
          "developer_instruction_channel_mismatch",
          diagnostic={
              "harness": self._harness_type,
              "status": (
                  "digest_missing" if not published else "digest_mismatch"
              ),
              "expected_digest": expected or "none",
              "observed_digest": published or "none",
          },
      )

  def developer_instruction_injection(self) -> Dict[str, Any]:
    """Per-sample evidence that the DI was delivered, for the result file.

    Nothing else in a result can prove it: `model_logs` is
    composed by the evaluator and looks identical either way, the native trace
    readers drop system messages, and the provider proxy logs no content. Only
    hashes and booleans are recorded -- never prompt text.

    `verified_by` names what actually checked this run: a digest handshake with
    the worker for setup-file channels, and the harness-side payload/prompt
    guard for the channels injected from this process. Backends that assemble
    their own prompt (OpenHands) report their own evidence too.
    """
    if not self._developer_instruction_in_system:
      # Only DI moves to the user turn; benchmark instructions and context
      # still use the native system-prompt channel.
      return {
          "channel": "user_prompt",
          "placement": self._developer_instruction_placement,
          "needle_present": bool(self._developer_instruction_text),
          "sha256": "",
          "verified_by": "prompt_composition",
      }
    block = self._developer_instruction_block
    record: Dict[str, Any] = {
        "channel": self._developer_instruction_channel,
        "placement": self._developer_instruction_placement,
        "needle_present": bool(block),
        "sha256": (
            developer_instruction_digest(self._developer_instruction_text)
            if block
            else ""
        ),
        "verified_by": (
            "setup_digest_handshake"
            if self._developer_instruction_channel == "setup_file"
            else "harness_payload_guard"
        ),
    }
    backend_evidence = getattr(
        getattr(self, "_openhands_runtime", None),
        "developer_instruction_evidence",
        None,
    )
    if backend_evidence:
      record["backend_evidence"] = dict(backend_evidence)
    return record

  def seal_inference(self) -> dict | None:
    """Terminally seal OpenClaw before assertions or final-state capture."""
    if self._harness_type != "openclaw":
      return None
    return self._openclaw_runtime.seal()

  def _is_secured_openclaw(self) -> bool:
    return self._harness_type == "openclaw" and bool(
        getattr(self, "_openclaw_runtime", None)
        and self._openclaw_runtime.secured
    )

  def _requires_trusted_call_log(self) -> bool:
    """Whether a missing call log would invalidate native reconciliation."""
    # Every supported external harness is reconciled against the independent
    # MultiVerse-server receipt. A missing receipt cannot mean "zero calls";
    # only a successfully fetched, explicitly empty list can establish that.
    return True

  def _raise_call_log_shape_error(self, code: str) -> None:
    """Fail closed without mislabelling ordinary harness damage as security."""
    if self._is_secured_openclaw():
      raise HarnessSecurityError(code)
    raise NativeTraceMalformedError(code)

  def step(
      self, conversation_history: List[Any], call_type: str = "default"
  ) -> Tuple[AIMessage, Dict[str, Any]]:
    """Execute a turn, rolling back an unaccepted required projection."""
    runtime = getattr(self, "_openclaw_runtime", None)
    required_projection = self._is_secured_openclaw()
    if not required_projection:
      return self._step_impl(conversation_history, call_type)

    runtime_fields = (
        "assistant_base",
        "compaction_calls_base",
        "_last_compaction_model_calls",
        "reported_calls",
        "last_usage",
        "last_response_diagnostics",
        "last_response_projection",
        "gate_instance_id",
        "seen_gate_call_ids",
        "projection_event_count",
        "projection_event_digest",
        "projection_calls",
        "projection_evidence_status",
    )
    runtime_checkpoint = {
        field: copy.deepcopy(getattr(runtime, field))
        for field in runtime_fields
    }
    context_checkpoint = copy.deepcopy(self._execution_context.__dict__)
    trusted_failure = copy.deepcopy(self._trusted_tool_failure)
    trusted_unresolved = copy.deepcopy(self._trusted_tool_unresolved_failure)
    last_usage = copy.deepcopy(self._last_usage)
    first_turn = self._is_first_turn
    history_length = len(conversation_history)
    self._projection_transaction_committed = False
    try:
      return self._step_impl(conversation_history, call_type)
    except BaseException:
      if not self._projection_transaction_committed:
        for field, value in runtime_checkpoint.items():
          setattr(runtime, field, value)
        self._execution_context.__dict__.clear()
        self._execution_context.__dict__.update(context_checkpoint)
        self._trusted_tool_failure = trusted_failure
        self._trusted_tool_unresolved_failure = trusted_unresolved
        self._last_usage = last_usage
        self._is_first_turn = first_turn
        del conversation_history[history_length:]
      raise
    finally:
      self._projection_transaction_committed = False

  def _step_impl(
      self, conversation_history: List[Any], call_type: str = "default"
  ) -> Tuple[AIMessage, Dict[str, Any]]:
    """Execute one turn through the external harness."""
    del call_type

    # Reset per-step usage; each backend stashes the real numbers below.
    self._last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Before the external harness is invoked, zero calls is exact. If a
        # trusted preflight such as call-log reset fails, preserve that zero
        # instead of fabricating the generic one-call fallback.
        "model_calls_complete": True,
    }
    runtime = getattr(self, f"_{self._harness_type}_runtime", None)
    if runtime is not None:
      # Clear the prior turn before runtime.execute() so a preflight failure
      # cannot double-count stale work.
      runtime.last_usage = dict(self._last_usage)
      if hasattr(runtime, "last_events"):
        # OpenHands keeps the prior turn's SDK event window on its persistent
        # runtime. Clear it before capacity admission so a failed admission
        # cannot make recovery replay those events as the current turn.
        runtime.last_events = None
    self._runtime_started = False

    last_message = conversation_history[-1]
    if not isinstance(last_message, HumanMessage):
      raise HarnessInternalError(
          harness=self._harness_type,
          error_kind="invalid_conversation_history",
      )

    self._execution_context.clear()
    self._trusted_tool_failure = None
    self._trusted_tool_unresolved_failure = None

    # Clear harness call log before this turn
    try:
      reset_response = requests.delete(
          f"{self._control_url}/_control/call_log",
          headers=self._control_headers,
          timeout=5,
      )
    except Exception as e:  # requests may also expose an adapter-local error
      if self._requires_trusted_call_log():
        _raise_trace_control_request_error(e, operation="call_log_reset")
      print(f"Warning: Could not clear call log: {type(e).__name__}")
    else:
      _raise_trace_control_status(
          reset_response.status_code, operation="call_log_reset"
      )
      try:
        reset_ack = reset_response.json()
      except (TypeError, ValueError) as e:
        self._raise_call_log_shape_error("call_log_reset_ack_invalid")
        raise AssertionError("unreachable") from e
      if reset_ack != {"status": "cleared"}:
        self._raise_call_log_shape_error("call_log_reset_ack_invalid")

    # The evaluator has already prepended user-placed DI to the first query.
    # Benchmark instructions/context use the native system channel instead.
    prompt = last_message.content
    self._is_first_turn = False

    # Send to harness. Capture (rather than re-raise) any exception so the
    # partial trajectory accumulated up to the abort/timeout can still be
    # pulled from the harness server below. Without this, a mid-task abort
    # (turn deadline, model-call cap, or any infra error in the
    # harness call) discards the audit trail of every tool call the model
    # made before the abort — the result file ends up with only the
    # system+human messages and no record of what the agent was doing.
    send_exc: BaseException | None = None
    response_text = ""
    try:
      send = {
          "opencode": self._send_to_opencode,
          "openclaw": self._send_to_openclaw,
          "openhands": self._send_to_openhands,
          "hermes": self._send_to_hermes,
      }[self._harness_type]
      response_text = send(prompt)
    except Exception as e:  # noqa: BLE001
      send_exc = e
      print(f"Harness send raised ({type(e).__name__}): {e}")
      if self._runtime_started:
        print("Attempting to recover partial trajectory before re-raising.")
    if send_exc is not None and not self._runtime_started:
      # Capacity admission failed before runtime.execute. The trusted call log
      # was already cleared and no harness/model work could have started, so
      # reading a persistent runtime here could only replay a prior turn.
      raise send_exc
    # Retrieve tool calls from harness server. Tolerate failures here —
    # when the send already raised, the recovery itself can also fail
    # (e.g. the session was killed), and we still want to re-raise the
    # original error below.
    try:
      self._retrieve_tool_calls()
    except HarnessSecurityError:
      # A trusted integrity failure is never masked by the original send
      # outcome.  Even a provider error does not make a mismatched/replayed
      # trace safe to publish.
      raise
    except NativeTraceInfraError as trace_error:
      if not _send_failure_owns_terminal_outcome(send_exc):
        raise
      # The adapter already supplied a trusted, typed non-score outcome.
      # Preserve it as the root cause; failure to recover its optional partial
      # trace is a secondary diagnostic, not a replacement disposition.
      print(
          "Native trace recovery also failed after a typed harness error:"
          f" {trace_error}"
      )
    except NativeTraceMalformedError as trace_error:
      if not _send_failure_owns_terminal_outcome(send_exc):
        raise
      print(
          "Malformed call-log recovery also followed a typed harness error:"
          f" {trace_error}"
      )
    except UnscoredExecutionError:
      # A successful harness send does not make another typed call-log
      # disposition internal. In particular, required OpenClaw evidence
      # overflow must survive this recovery boundary.
      raise
    except Exception as e:  # noqa: BLE001
      if not _send_failure_owns_terminal_outcome(send_exc):
        raise HarnessInternalError(
            harness=self._harness_type,
            error_kind="call_log_retrieval_failed",
        ) from e
      print(f"Call-log recovery also failed after a typed harness error: {e}")

    # Reconstruct the conversation trajectory for the verifier. All current
    # harnesses (opencode, openhands, openclaw, hermes) expose a native
    # trajectory via _get_native_turns, so native parallel grouping is
    # preserved. Secured OpenClaw is the one nested case: several native exec
    # parents emitted together remain one parallel semantic group, while
    # several MultiVerse requests made by one exec parent become ordered child
    # groups. The flat multiverse call-log fallback below (one call per
    # AIMessage, which always looks sequential to the verifier) only applies
    # to a future harness added without a native extractor.
    #
    # IMPORTANT: This must happen BEFORE the error_gate check so the audit
    # trail of what the model already did is preserved even on infra/
    # malformed responses (e.g., the harness timing out mid-reasoning).
    trace_malformed_exc: NativeTraceMalformedError | None = None
    self._native_trace_fallback = None
    try:
      native_turns = self._get_native_turns()
      native_trace_captured = native_turns is not None
      if (
          native_turns is not None
          and self._harness_definition.reconciles_native_trace
      ):
        native_turns = reconcile_native_turns_with_trusted_calls(
            native_turns,
            list(self._execution_context.tool_calls),
            list(self._execution_context.tool_results),
            self._execution_context.tool_call_request_args,
            harness=self._harness_type,
        )
      if native_turns is None:
        if native_trace_captured and _trusted_call_log_is_complete(
            self._execution_context
        ):
          # Capture succeeded; only strict reconciliation refused (duplicate
          # native ids, argument drift). The trusted MultiVerse log is complete
          # and is the execution authority, so score from the flat fallback
          # below instead of voiding a finished turn as unresolved — this
          # never converged across reruns because each rerun minted new
          # samples. The verifier sees a sequential history, hence the
          # explicit annotation. A missing capture still fails closed.
          print(
              "Native trace captured but not reconciled; scoring from the"
              " trusted flat call log (parallel grouping unavailable)."
          )
          self._native_trace_fallback = {
              "native_trace_reconciliation": "refused",
              "parallel_grouping": "unavailable",
          }
        else:
          raise NativeTraceMalformedError("native_trace_unavailable_after_turn")
    except HarnessSecurityError:
      raise
    except NativeTraceMalformedError as trace_error:
      # Preserve the trusted flat call log for auditability, but never score a
      # completed turn whose native evidence cannot be reconciled.
      print(f"Native trace is malformed: {trace_error}")
      trace_malformed_exc = trace_error
      native_turns = None
    except NativeTraceInfraError as trace_error:
      if not _send_failure_owns_terminal_outcome(send_exc):
        if (
            self._harness_type == "hermes"
            and send_exc is None
            and _trusted_call_log_is_complete(self._execution_context)
        ):
          # The turn completed and every trusted MultiVerse call has its
          # paired result; only the bridge's /turn_log fetch failed (after
          # its own bounded retries). The trusted log is the execution
          # authority, so the flat fallback below can preserve scoring when
          # the optional native trace is unavailable.
          print(
              "Native trace fetch unavailable after a completed turn;"
              f" scoring from the trusted flat call log ({trace_error})."
          )
          self._native_trace_fallback = {
              "native_trace_fetch": "unavailable",
              "parallel_grouping": "unavailable",
          }
          native_turns = None
        else:
          raise
      else:
        print(
            "Native trace reconstruction also failed after a typed harness"
            f" error: {trace_error}"
        )
        native_turns = None
    except Exception as e:  # noqa: BLE001
      if not _send_failure_owns_terminal_outcome(send_exc):
        trace_malformed_exc = NativeTraceMalformedError(
            "native_trace_reconstruction_failed"
        )
        trace_malformed_exc.__cause__ = e
      else:
        print(
            "Native trace reconstruction also failed after a typed harness"
            f" error: {e}"
        )
      native_turns = None

    if send_exc is not None and int(self._last_usage.get("model_calls") or 0):
      # A post-abort native read can exactly enumerate the assistant records
      # that were persisted, but it cannot prove that no provider generation
      # was still in flight or died before persistence. Preserve the recovered
      # lower bound while preventing it from being treated as a closed count.
      self._last_usage["model_calls_complete"] = False

    response_projection = getattr(runtime, "last_response_projection", None)
    if (
        send_exc is None
        and self._harness_type == "openclaw"
        and isinstance(response_projection, dict)
        and response_projection.get("already_projected") is True
    ):
      raise HarnessSecurityError("native_v2_terminal_response_not_text_only")

    if native_turns is not None:
      canonical_turns = self._append_turns_to_history(
          conversation_history, native_turns
      )
      # Rebuild the execution context from the native trajectory so the final
      # `function_calls` log entry carries the SAME tool-call ids as the
      # conversation_history `ai` messages. The results viewer (ChatView)
      # pairs each call to its response by id via that entry — if the ids
      # came from the flat multiverse call log (a different id space than the
      # native trajectory) the responses would not render.
      self._execution_context.clear()
      for turn in canonical_turns:
        for call in turn.semantic_calls:
          self._execution_context.add_call(call.name, call.args, call.id)
          self._execution_context.add_result(call.name, call.result, call.id)
      if hasattr(self, "_projection_transaction_committed"):
        self._projection_transaction_committed = True
    elif self._execution_context.tool_calls and not hasattr(
        self, "_projection_transaction_committed"
    ):
      # Fallback: flat one-call-per-AIMessage reconstruction. Pair by id
      # (not list index): look up each call's result by id.
      results_by_id = {r["id"]: r for r in self._execution_context.tool_results}
      for tool_call in self._execution_context.tool_calls:
        tool_result = results_by_id.get(tool_call["id"])
        if tool_result is None:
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

    # A provider failure raised inside a trusted MultiVerse API must not become
    # an ordinary AppNotFound/tool-error score merely because the external
    # harness observed it as tool-result text. The server binds a structured
    # disposition to its trusted call-log row; raise it only after preserving
    # the partial native trajectory above.
    if self._trusted_tool_unresolved_failure is not None:
      failure = self._trusted_tool_unresolved_failure
      unresolved = failure["unresolved"]
      raise UnscoredExecutionError(
          error_kind=unresolved.error_kind,
          provider=unresolved.provider,
          http_status=unresolved.http_status,
          phase=unresolved.phase or "tool_call",
          detail=f"trusted MultiVerse call {failure['tool_name']} failed",
      )

    if self._trusted_tool_failure is not None:
      failure = self._trusted_tool_failure
      disposition = failure["disposition"]
      raise ProviderInfrastructureError(
          provider=disposition.provider or "unknown",
          error_kind=disposition.error_kind,
          http_status=disposition.http_status,
          phase=disposition.phase or "tool_call",
          disposition=disposition.disposition,
          failure_scope=disposition.failure_scope,
          failure_subtype=disposition.failure_subtype,
          provider_reason=disposition.provider_reason,
          detail=f"trusted MultiVerse call {failure['tool_name']} failed",
      )

    # The partial trajectory is now in conversation_history. Re-raise the
    # captured send error so evaluate.py's execute_model_call sees the
    # harness failure and records it as model_execution_error while retaining
    # the partial trajectory for inspection.
    if send_exc is not None:
      response_diagnostics = getattr(runtime, "last_response_diagnostics", None)
      terminal_code = (
          response_diagnostics.get("terminal_code")
          if isinstance(response_diagnostics, dict)
          and response_diagnostics.get("terminal_outcome")
          == "model_termination"
          and isinstance(response_diagnostics.get("terminal_code"), str)
          else None
      )
      expected_error_kind = {
          "content_filter": "content_filter",
          "context_overflow": "context_window",
          "output_length": "output_limit",
          "output_limit": "output_limit",
          "planning_only_retries_exhausted": "malformed",
          "policy_block": "policy_block",
          "reasoning_only_retries_exhausted": "malformed",
      }.get(terminal_code)
      if (
          self._harness_type == "openclaw"
          and isinstance(send_exc, ScoreableModelError)
          and expected_error_kind == send_exc.error_kind
          and native_turns is not None
          and isinstance(response_projection, dict)
          and response_projection.get("already_projected") is False
          and isinstance(response_projection.get("native_turn_id"), str)
          and bool(response_projection["native_turn_id"])
          and type(response_projection.get("native_turn_index")) is int
          and response_projection["native_turn_index"] >= 0
          and type(response_projection.get("semantic_batch_count")) is int
          and response_projection["semantic_batch_count"] == 0
      ):
        conversation_history.append(
            AIMessage(
                content="",
                terminal_outcome=terminal_outcome(
                    source="openclaw",
                    status=terminal_code,
                    provider=get_provider_for_model_ref(
                        str(self.config.get("model") or "")
                    ),
                ),
                trace_projection_version=2,
                native_turn_id=response_projection["native_turn_id"],
                native_turn_index=response_projection["native_turn_index"],
                projection_role="native_turn_start",
                semantic_batch_count=0,
            )
        )
      raise send_exc

    if trace_malformed_exc is not None:
      if self._harness_type == "openhands":
        # Preserve the source-owned response and its bounded conversion
        # diagnostics in the failed trajectory before routing the sample to
        # an unscored outcome. The exception still prevents scoring from a
        # native trace whose parallel grouping could not be decoded.
        failed_response_diagnostics = getattr(
            runtime, "last_response_diagnostics", None
        )
        conversation_history.append(
            AIMessage(
                content=response_text,
                terminal_outcome=terminal_outcome(
                    source=self._harness_type,
                    status="completed",
                    provider=get_provider_for_model_ref(
                        str(self.config.get("model") or "")
                    ),
                ),
                **(
                    {"response_diagnostics": dict(failed_response_diagnostics)}
                    if isinstance(failed_response_diagnostics, dict)
                    and failed_response_diagnostics
                    else {}
                ),
            )
        )
      raise trace_malformed_exc

    # Do not classify the model-authored response body as infrastructure or a
    # harness failure. Every supported harness has a source-owned terminal
    # channel; letting prose decide scoreability would let a model self-skip
    # merely by saying "429". Empty/unusable final output is handled by the
    # execution engine as a generic unscored execution error.

    runtime = getattr(self, f"_{self._harness_type}_runtime", None)
    response_diagnostics = getattr(runtime, "last_response_diagnostics", None)
    if getattr(self, "_native_trace_fallback", None):
      response_diagnostics = {
          **(
              response_diagnostics
              if isinstance(response_diagnostics, dict)
              else {}
          ),
          **self._native_trace_fallback,
      }
    projection_kwargs = {}
    if self._harness_type == "openclaw" and isinstance(
        response_projection, dict
    ):
      projection_kwargs = {
          "trace_projection_version": 2,
          "native_turn_id": response_projection["native_turn_id"],
          "native_turn_index": response_projection["native_turn_index"],
          "projection_role": "native_turn_start",
          "semantic_batch_count": response_projection["semantic_batch_count"],
      }
    model_response = AIMessage(
        content=response_text,
        terminal_outcome=terminal_outcome(
            source=self._harness_type,
            status="completed",
            provider=get_provider_for_model_ref(
                str(self.config.get("model") or "")
            ),
        ),
        **(
            {"response_diagnostics": dict(response_diagnostics)}
            if isinstance(response_diagnostics, dict) and response_diagnostics
            else {}
        ),
        **projection_kwargs,
    )

    # Hermes: prefer the bridge's native usage (from `state.db.sessions`).
    # Fall back to a cl100k_base estimate only when the bridge couldn't read
    # the DB (e.g. hermes failed before persisting the session row), so result
    # and cost reporting still has a best-effort usage value.
    if self._harness_type == "hermes" and not self._last_usage.get(
        "total_tokens"
    ):
      from multiverse.harnesses.hermes.backend import estimate_usage_tokens

      estimated_usage = estimate_usage_tokens(
          prompt=prompt,
          response_text=response_text,
          tool_calls=list(self._execution_context.tool_calls),
          tool_results=list(self._execution_context.tool_results),
      )
      estimated_usage.update({
          "model_calls": int(self._last_usage.get("model_calls") or 0),
          "model_calls_complete": (
              self._last_usage.get("model_calls_complete") is True
          ),
      })
      self._last_usage = estimated_usage

    response_dict = {
        "function_call": bool(self._execution_context.tool_calls),
        "function_responses": self._execution_context.tool_results,
        # Whole-task token usage from the harness backend, populated in
        # _send_to_{opencode,openclaw,openhands} or estimated above for
        # hermes. Defaults to zeros if the backend didn't report usage.
        "usage": dict(self._last_usage),
    }

    return model_response, response_dict

  def _execute_runtime_turn(
      self,
      runtime: Any,
      prompt: str,
      *,
      capture_provider_error: bool = False,
      **kwargs: Any,
  ) -> str:
    try:
      self._runtime_started = True
      return runtime.execute(prompt, **kwargs)
    finally:
      if capture_provider_error:
        self._last_provider_error = runtime.last_provider_error
      self._last_usage = dict(runtime.last_usage)

  def _send_to_opencode(self, prompt: str) -> str:
    return self._execute_runtime_turn(
        self._opencode_runtime,
        prompt,
        capture_provider_error=True,
        request_client=requests,
    )

  def _send_to_openclaw(self, prompt: str) -> str:
    return self._execute_runtime_turn(
        self._openclaw_runtime,
        prompt,
        current_tool_call_count=lambda: len(self._execution_context.tool_calls),
        request_client=requests,
        system_prompt=self._system_prompt,
    )

  def _send_to_hermes(self, prompt: str) -> str:
    return self._execute_runtime_turn(self._hermes_runtime, prompt)

  def _send_to_openhands(self, prompt: str) -> str:
    return self._execute_runtime_turn(self._openhands_runtime, prompt)

  def run_final_assertions(self, code_blocks) -> tuple[bool, str, int | None]:
    """Run the sample's final assertions in the harness server's process.

    Tools executed against the harness server, so the API modules in this
    runner process hold only initial state. Sending the assertion code to
    POST /_control/run_assertions runs it where the state actually lives
    and avoids round-trip-serialization fidelity questions.

    Returns the same (success, message, failing_line) tuple shape as
    multiverse.utils.notebook_utils.execute_assertion_code.

    Raises UnscoredExecutionError when the verdict could not be
    obtained (timeout / connection / non-2xx / unparseable body / missing or
    non-boolean `success`). Transport failures must remain distinguishable
    from completed assertion failures. The raise carries the anchored
    transient_infra marker, so the sample is skipped/unscored and a plain
    rerun re-attempts it.

    Every request carries one opaque execution ID; the trusted control server
    binds it to the exact assertion code and returns the cached verdict after
    an ambiguous read timeout, so re-polling cannot execute a stateful verifier
    twice. A read timeout means the single-worker server is still executing,
    so the client re-polls until FINAL_ASSERTION_BUDGET_SECONDS elapses, then
    raises
    assertion_budget_exceeded. Other transport failures and retryable HTTP
    statuses retry with bounded backoff up to _ASSERTION_SCORING_ATTEMPTS, then
    raise assertion_control_transport. Completed assertion failures and
    in-band infra verdicts never retry.
    """
    if isinstance(code_blocks, str):
      code_blocks = [code_blocks]
    execution_id = uuid.uuid4().hex
    request_payload = {
        "code_blocks": code_blocks,
        "assertion_execution_id": execution_id,
    }
    last_error = "run_assertions did not return a verdict"
    deadline = real_clock() + FINAL_ASSERTION_BUDGET_SECONDS
    failures = 0
    backoff = 0.0

    while failures < _ASSERTION_SCORING_ATTEMPTS:
      if backoff:
        time.sleep(min(backoff, max(0.0, deadline - real_clock())))
        backoff = 0.0
      remaining = deadline - real_clock()
      if remaining <= 0:
        break
      try:
        resp = requests.post(
            f"{self._control_url}/_control/run_assertions",
            headers=self._control_headers,
            json=request_payload,
            timeout=min(_ASSERTION_POLL_TIMEOUT_SECONDS, remaining),
        )
      except RequestException as error:
        if classify_infra_exception(error) is None:
          raise UnscoredExecutionError(
              error_kind="assertion_control_request_unclassified",
              phase="assertion",
              detail=(
                  "assertion control request failed without transport evidence"
              ),
          ) from error
        last_error = f"run_assertions transport failed: {type(error).__name__}"
        watchdog.heartbeat()
        if isinstance(error, ReadTimeout):
          print(f"run_assertions still running; re-polling: {last_error}")
          continue
        failures += 1
        print(
            "run_assertions attempt"
            f" {failures}/{_ASSERTION_SCORING_ATTEMPTS}: {last_error}"
        )
        backoff = _ASSERTION_SCORING_BACKOFF_SECONDS * (2 ** (failures - 1))
        continue

      status = resp.status_code
      if status == 409:
        raise HarnessSecurityError(
            "assertion_binding_conflict", diagnostic={"status": "409"}
        )
      if status in {401, 403}:
        raise SetupInfrastructureError(
            error_kind="control_authentication",
            phase="assertion",
            detail="assertion control endpoint rejected its control token",
            http_status=status,
        )
      if status in {408, 429} or (
          isinstance(status, int) and 500 <= status <= 599
      ):
        last_error = f"run_assertions returned retryable HTTP {status}"
        failures += 1
        print(
            "run_assertions attempt"
            f" {failures}/{_ASSERTION_SCORING_ATTEMPTS}: {last_error}"
        )
        watchdog.heartbeat()
        backoff = _ASSERTION_SCORING_BACKOFF_SECONDS * (2 ** (failures - 1))
        continue
      if status != 200:
        raise UnscoredExecutionError(
            error_kind="assertion_control_http_status",
            phase="assertion",
            http_status=status if isinstance(status, int) else None,
            detail="assertion control endpoint returned an unexpected status",
        )
      try:
        data = resp.json()
      except (TypeError, ValueError) as error:
        raise UnscoredExecutionError(
            error_kind="assertion_control_json_invalid",
            phase="assertion",
            detail="assertion control endpoint returned invalid JSON",
        ) from error

      if not isinstance(data, dict):
        raise UnscoredExecutionError(
            error_kind="assertion_control_shape_invalid",
            phase="assertion",
            detail="assertion control payload was not an object",
        )

      returned_execution_id = data.get("assertion_execution_id")
      if returned_execution_id is not None and (
          returned_execution_id != execution_id
      ):
        raise HarnessSecurityError(
            "assertion_execution_id_mismatch",
            diagnostic={
                "expected_digest": (
                    hashlib.sha256(execution_id.encode("utf-8")).hexdigest()
                ),
                "observed_digest": (
                    hashlib.sha256(
                        repr(returned_execution_id).encode("utf-8")
                    ).hexdigest()
                ),
            },
        )

      # The harness distinguishes a genuine assertion failure from an infra
      # failure that happened to occur INSIDE assertion code (embedding/search
      # backend timeout, provider 5xx). Only the former is a verdict about the
      # model; the latter must not be scored. No retry: the assertion code has
      # definitely executed, and replay belongs to a fresh sample run.
      if data.get("error_kind") == "infra":
        disposition = EvaluationDisposition.from_mapping(
            data.get("failure_disposition")
        )
        if disposition is not None:
          record = disposition.to_record()
          raise EvaluationDispositionError(
              "final assertion hit infrastructure",
              **{**record, "phase": record.get("phase") or "assertion"},
          )
        raise UnscoredExecutionError(
            error_kind="assertion_infra_evidence_invalid",
            phase="assertion",
            detail="assertion endpoint omitted a valid infrastructure record",
        )
      if data.get("error_kind") == "unresolved":
        failure = UnresolvedFailure.from_mapping(data.get("unresolved_failure"))
        if failure is None:
          raise UnscoredExecutionError(
              error_kind="assertion_unresolved_evidence_invalid",
              phase="assertion",
              detail=(
                  "assertion endpoint returned malformed unresolved evidence"
              ),
          )
        record = failure.to_record()
        raise UnscoredExecutionError(
            error_kind=record["error_kind"],
            phase=record.get("phase") or "assertion",
            provider=record.get("provider"),
            http_status=record.get("http_status"),
            detail="final assertion hit an unclassified provider failure",
        )
      success = data.get("success")
      # Must be a real JSON boolean. bool("false") is True, so coercing here
      # would turn a malformed payload into a silent "pass".
      if not isinstance(success, bool):
        raise UnscoredExecutionError(
            error_kind="assertion_control_success_invalid",
            phase="assertion",
            detail="assertion control payload had no boolean verdict",
        )
      return (
          success,
          str(data.get("message", "")),
          data.get("failing_line"),
      )

    if failures >= _ASSERTION_SCORING_ATTEMPTS:
      raise TransientInfrastructureError(
          error_kind="assertion_control_transport",
          phase="assertion",
          detail=(
              f"unrecoverable after {_ASSERTION_SCORING_ATTEMPTS} attempts:"
              f" {last_error}"
          ),
      )
    raise TransientInfrastructureError(
        error_kind="assertion_budget_exceeded",
        phase="assertion",
        detail=(
            "no verdict within the"
            f" {FINAL_ASSERTION_BUDGET_SECONDS}s final-assertion budget:"
            f" {last_error}"
        ),
    )

  def get_final_db_state(
      self, modules: List[str], *, snapshot_stage: str | None = None
  ) -> dict:
    """Fetch DB state from the harness server for every required module.

    Snapshots are all-or-nothing: this getter serves both the initial and
    final snapshot. A partial snapshot produces a wrong DB comparison
    (a missing module looks unchanged), so an incomplete capture must
    invalidate the snapshot rather than quietly shrink it. Raises
    UnscoredExecutionError, which routes the sample to
    skipped/unscored for a rerun.
    """
    final_state = {}
    for module in modules:
      failure_scope = (
          snapshot_failure_scope(snapshot_stage, module)
          if snapshot_stage is not None
          else None
      )
      fetch_started = time.monotonic()
      for attempt in range(_DB_STATE_FETCH_ATTEMPTS):
        try:
          resp = requests.get(
              f"{self._control_url}/{module}/_db_state",
              headers=self._control_headers,
              timeout=DB_STATE_TIMEOUT_SECONDS,
          )
        except RequestException as error:
          failure_subtype = classify_infra_exception(error)
          if failure_subtype is None:
            raise UnscoredExecutionError(
                error_kind="state_fetch_request_unclassified",
                phase="state_fetch",
                detail=f"DB snapshot request failed for {module}",
            ) from error
          failure_status = http_status_from_exception(error)
          if attempt + 1 < _DB_STATE_FETCH_ATTEMPTS:
            time.sleep(_DB_STATE_FETCH_BACKOFF_SECONDS)
            continue
          raise TransientInfrastructureError(
              error_kind="state_fetch_transport",
              phase="state_fetch",
              detail=f"DB snapshot transport failed for {module}",
              http_status=failure_status,
              failure_scope=failure_scope,
              failure_subtype=failure_subtype,
          ) from error

        status = resp.status_code
        if status in {401, 403}:
          raise SetupInfrastructureError(
              error_kind="control_authentication",
              phase="state_fetch",
              detail="DB snapshot endpoint rejected its control token",
              http_status=status,
          )
        if status in {408, 429} or (
            isinstance(status, int) and 500 <= status <= 599
        ):
          if attempt + 1 < _DB_STATE_FETCH_ATTEMPTS:
            time.sleep(_DB_STATE_FETCH_BACKOFF_SECONDS)
            continue
          raise TransientInfrastructureError(
              error_kind="state_fetch_transport",
              phase="state_fetch",
              detail=(
                  f"DB snapshot endpoint returned HTTP {status} for {module}"
              ),
              http_status=status,
              failure_scope=failure_scope,
              failure_subtype="http_response",
          )
        break
      if status != 200:
        raise UnscoredExecutionError(
            error_kind="state_fetch_http_status",
            phase="state_fetch",
            detail="DB snapshot endpoint returned an unexpected status",
            http_status=status if isinstance(status, int) else None,
        )
      try:
        snapshot = resp.json()
      except (TypeError, ValueError) as error:
        raise UnscoredExecutionError(
            error_kind="state_fetch_json_invalid",
            phase="state_fetch",
            detail=f"DB snapshot JSON was invalid for {module}",
        ) from error
      if not isinstance(snapshot, dict):
        raise UnscoredExecutionError(
            error_kind="state_fetch_shape_invalid",
            phase="state_fetch",
            detail=f"DB snapshot was not an object for {module}",
        )
      final_state[module] = snapshot
      # Record size and duration to help tune snapshot-fetch timeouts.
      print(
          f"DB snapshot for {module}: {len(resp.content or b'')} bytes in"
          f" {time.monotonic() - fetch_started:.1f}s"
      )

    missing = [m for m in modules if m not in final_state]
    if missing:
      raise UnscoredExecutionError(
          error_kind="state_fetch_incomplete",
          phase="state_fetch",
          detail="DB snapshot omitted one or more requested modules",
      )
    print(f"Fetched final DB state from harness for {len(final_state)} modules")
    return final_state

  def _get_native_turns(self):
    """Reconstruct assistant turns from the harness's own trajectory.

    Returns a list of turns — each turn a dict ``{"text": <model's
    text/reasoning for the turn>, "calls": [{name, args, id, result}, ...]}``
    where ``calls`` contains the semantic calls associated with that native
    assistant message. Calls are one parallel batch unless the turn also has
    ``semantic_call_groups``: secured OpenClaw uses those groups to preserve
    ordered MultiVerse children nested inside native exec actions. Returns
    ``None`` for harnesses without a native extractor yet, so the caller falls
    back to the flat multiverse call log.

    Unlike the flat call log (which has no turn boundaries and so always
    looks sequential), the native trajectory preserves how the model
    actually grouped its tool calls — which is what the IF parallelism
    rubrics score.
    """
    read_turns = {
        "opencode": self._get_turns_opencode,
        "openclaw": self._get_turns_openclaw,
        "openhands": self._get_turns_openhands,
        "hermes": self._get_turns_hermes,
    }[self._harness_type]
    turns = read_turns()
    runtime = getattr(self, f"_{self._harness_type}_runtime", None)
    runtime_usage = getattr(runtime, "last_usage", None)
    if isinstance(runtime_usage, dict):
      # Native readers can turn a watchdog/lower-bound count into an exact
      # per-turn enumeration. Resync after the read so step() returns that
      # stronger evidence rather than the pre-read snapshot from `_send_to_*`.
      self._last_usage = dict(runtime_usage)
    return turns

  def _get_turns_hermes(self):
    """Read one bridge window through the Hermes-owned trace decoder."""
    return self._hermes_runtime.read_native_turns(
        tool_calls=list(self._execution_context.tool_calls),
        tool_results=list(self._execution_context.tool_results),
        tool_call_request_args=self._execution_context.tool_call_request_args,
        request_get=requests.get,
    )

  def _get_turns_openclaw(self):
    """Read one transcript window through the OpenClaw-owned decoder."""
    return self._openclaw_runtime.read_native_turns(
        tool_calls=list(self._execution_context.tool_calls),
        tool_results=list(self._execution_context.tool_results),
        tool_call_evidence=list(self._execution_context.tool_call_evidence),
    )

  def _get_turns_openhands(self):
    """Read one event window through the OpenHands-owned trace decoder."""
    return self._openhands_runtime.read_native_turns(
        trusted_calls=list(self._execution_context.tool_calls),
        request_args_by_id=dict(self._execution_context.tool_call_request_args),
    )

  def _get_turns_opencode(self):
    """Read one session window through the OpenCode-owned trace decoder."""
    return self._opencode_runtime.read_native_turns(
        has_trusted_calls=bool(self._execution_context.tool_calls),
        request_get=requests.get,
    )

  def _append_turns_to_history(self, conversation_history, turns):
    """Append native turns to ``conversation_history`` as grouped messages.

    Ordinarily each turn becomes one ``AIMessage`` carrying the model's words
    and all calls emitted together, then one ``ToolMessage`` per call.
    Secured OpenClaw may provide ``semantic_call_groups`` when one native exec
    action made ordered MultiVerse child requests. Each group becomes one
    scorer-visible action batch, but every resulting AI message retains the
    same ``native_turn_id`` plus a batch index/count. This projects semantic
    ordering without fabricating extra native transcript records or model
    calls.

    Turn text is typed by provenance:

    - ``turn["narration"]`` — user-facing assistant text (OpenClaw chat
      `text` blocks, Hermes assistant message content). Rendered as plain
      ``content`` so the verifier-facing execution trace shows it, exactly
      like the LLM-agent path's inter-call narration. Keeping narration
      visible lets the verifier assess instructions such as "summarize
      between tool calls" against the assistant's user-facing text.
    - ``turn["text"]`` — the model's REASONING (thought summaries /
      thinking blocks). Stays a `thinking` content block: present in
      model_logs for audits, excluded from the verifier-facing trace, exactly
      as the LLM-agent path hides its own reasoning. OpenHands/OpenCode
      turn text is reasoning-derived and stays here — promoting it would
      expose CoT to the raters and over-credit those paths.
    """
    canonical_turns = tuple(HarnessTurn.from_mapping(turn) for turn in turns)
    openclaw_runtime = getattr(self, "_openclaw_runtime", None)
    secured_openclaw = (
        getattr(self, "_harness_type", None) == "openclaw"
        and openclaw_runtime is not None
        and openclaw_runtime.secured
    )

    def projection_tool_calls(group):
      projected_calls = []
      for call in group:
        projected = call.as_tool_call()
        if secured_openclaw:
          evidence = openclaw_runtime.projection_calls.get(call.id)
          if evidence is None or evidence.gate_call_id != call.id:
            raise HarnessSecurityError("projection_call_evidence_missing")
          projected.update({
              "projection_native_call_id": evidence.native_call_id,
              "projection_commit_sequence": evidence.commit_sequence,
              "projection_exposure_epoch": evidence.exposure_epoch,
              "projection_side_effect_class": evidence.side_effect_class,
          })
        projected_calls.append(projected)
      return projected_calls

    for turn in canonical_turns:
      narration = turn.narration.strip()
      reasoning = turn.reasoning.strip()
      if narration and reasoning:
        content = [
            {"type": "text", "text": narration},
            {"type": "thinking", "thinking": reasoning},
        ]
      elif narration:
        content = narration
      elif reasoning:
        content = [{"type": "thinking", "thinking": reasoning}]
      else:
        content = ""
      native_blocks = [
          (
              activity.as_invocation_block()
              if secured_openclaw
              else activity.as_content_block()
          )
          for activity in turn.native_activity
      ]
      if native_blocks:
        if isinstance(content, str):
          content = (
              [{"type": "text", "text": content}] if content else []
          ) + native_blocks
        else:
          content = [*content, *native_blocks]
      semantic_groups = turn.semantic_call_groups

      if secured_openclaw:
        if turn.native_turn_id is None or turn.native_turn_index is None:
          raise HarnessSecurityError("native_v2_turn_identity_missing")
        batch_count = len(semantic_groups)
        native_activity_ids = {activity.id for activity in turn.native_activity}
        for group in semantic_groups:
          for call in group:
            evidence = openclaw_runtime.projection_calls.get(call.id)
            if (
                evidence is None
                or evidence.gate_call_id != call.id
                or evidence.native_call_id not in native_activity_ids
            ):
              raise HarnessSecurityError(
                  "projection_native_turn_binding_invalid"
              )
        result_blocks_by_batch = {
            batch_index: [] for batch_index in range(batch_count)
        }
        leading_result_blocks = []
        ordered_native_results = sorted(
            enumerate(turn.native_activity),
            key=lambda item: (
                item[1].result_order
                if item[1].result_order is not None
                else len(turn.native_activity),
                item[0],
            ),
        )
        for _, activity in ordered_native_results:
          result_block = activity.as_result_block()
          result_boundary = activity.result_after_semantic_batch
          if (
              type(result_boundary) is not int
              or result_boundary < -1
              or result_boundary >= batch_count
          ):
            raise HarnessSecurityError("native_v2_result_boundary_invalid")
          if result_boundary == -1:
            leading_result_blocks.append(result_block)
          else:
            result_blocks_by_batch[result_boundary].append(result_block)

        def append_native_result_continuation(result_blocks):
          if not result_blocks:
            return
          conversation_history.append(
              AIMessage(
                  content=result_blocks,
                  tool_calls=[],
                  trace_projection_version=2,
                  native_turn_id=turn.native_turn_id,
                  native_turn_index=turn.native_turn_index,
                  projection_role="native_turn_continuation",
                  continuation_kind="native_activity_result",
                  semantic_batch_count=batch_count,
              )
          )

        groups_to_emit = semantic_groups or ((),)
        for group_index, group in enumerate(groups_to_emit):
          message_kwargs = {
              "trace_projection_version": 2,
              "native_turn_id": turn.native_turn_id,
              "native_turn_index": turn.native_turn_index,
              "projection_role": (
                  "native_turn_start"
                  if group_index == 0
                  else "native_turn_continuation"
              ),
              "semantic_batch_count": batch_count,
          }
          if batch_count:
            message_kwargs["semantic_batch_index"] = group_index
          group_content = content if group_index == 0 else ""
          if group_index == 0 and batch_count and leading_result_blocks:
            group_content = (
                (
                    [{"type": "text", "text": group_content}]
                    if isinstance(group_content, str) and group_content
                    else []
                )
                if isinstance(group_content, str)
                else list(group_content)
            )
            group_content.extend(leading_result_blocks)
          conversation_history.append(
              AIMessage(
                  content=group_content,
                  tool_calls=projection_tool_calls(group),
                  **message_kwargs,
              )
          )
          for call in group:
            conversation_history.append(
                ToolMessage(
                    content=str(call.result),
                    tool_call_id=call.id,
                    name=call.name,
                )
            )
          append_native_result_continuation(
              result_blocks_by_batch.get(group_index, [])
          )

        if not batch_count:
          append_native_result_continuation(leading_result_blocks)
        continue

      groups_to_emit = semantic_groups or ((),)
      for group_index, group in enumerate(groups_to_emit):
        tool_calls = projection_tool_calls(group)
        message_kwargs = {}
        if len(semantic_groups) > 1:
          message_kwargs = {
              "native_turn_id": turn.native_turn_id,
              "semantic_batch_index": group_index,
              "semantic_batch_count": len(semantic_groups),
          }
        conversation_history.append(
            AIMessage(
                content=content if group_index == 0 else "",
                tool_calls=tool_calls,
                **message_kwargs,
            )
        )
        for call in group:
          conversation_history.append(
              ToolMessage(
                  content=str(call.result),
                  tool_call_id=call.id,
                  name=call.name,
              )
          )
    return canonical_turns

  def _retrieve_tool_calls(self):
    """Retrieve tool calls from the harness server's call log."""
    secured_openclaw = self._is_secured_openclaw()
    trusted_call_log_required = self._requires_trusted_call_log()
    try:
      # The log grows with the turn's tool calls; a looping model produced
      # 5,232 calls whose log took longer than 10s to serialize.
      resp = requests.get(
          f"{self._control_url}/_control/call_log",
          headers=self._control_headers,
          timeout=120,
      )
    except Exception as e:
      if trusted_call_log_required:
        _raise_trace_control_request_error(e, operation="call_log")
      print(f"Error retrieving call log: {type(e).__name__}")
      return

    _raise_trace_control_status(resp.status_code, operation="call_log")

    try:
      data = resp.json()
    except (TypeError, ValueError) as e:
      self._raise_call_log_shape_error("call_log_json_invalid")
      raise AssertionError("unreachable") from e

    if (
        not isinstance(data, dict)
        or set(data) != {"calls", "count"}
        or not isinstance(data.get("calls"), list)
        or type(data.get("count")) is not int
        or data["count"] != len(data["calls"])
    ):
      self._raise_call_log_shape_error("call_log_shape_invalid")

    calls = data["calls"]
    call_ids = set()
    for call in calls:
      if not isinstance(call, dict):
        self._raise_call_log_shape_error("call_log_entry_shape_invalid")
      call_id = call.get("id")
      if (
          not isinstance(call_id, str)
          or not call_id
          or call_id in call_ids
          or not isinstance(call.get("tool_name"), str)
          or not call["tool_name"]
          or not isinstance(call.get("args"), dict)
          or call.get("status") not in {"success", "error"}
          or "result" not in call
          or (
              "request_args" in call
              and not isinstance(call.get("request_args"), dict)
          )
      ):
        self._raise_call_log_shape_error("call_log_entry_shape_invalid")
      call_ids.add(call_id)

    if secured_openclaw:
      self._openclaw_runtime.validate_call_log(calls)

    for call in calls:
      call_id = call["id"]
      tool_name = call.get("tool_name", "")
      args = call.get("args", {})
      request_args = call.get("request_args", args)
      result = call.get("result", "")
      evidence = call.get("gate_evidence")
      raw_failure = call.get("failure_disposition")
      raw_unresolved = call.get("unresolved_failure")
      if raw_failure is not None and raw_unresolved is not None:
        self._raise_call_log_shape_error("call_log_outcome_conflict")
      if raw_failure is not None:
        typed_failure = EvaluationDisposition.from_mapping(raw_failure)
        if (
            typed_failure is None
            or typed_failure.disposition
            not in {
                "setup_infra",
                "transient_infra",
            }
            or call.get("status") != "error"
        ):
          self._raise_call_log_shape_error(
              "call_log_failure_disposition_invalid"
          )
        if (
            self._trusted_tool_failure is not None
            and self._trusted_tool_failure["disposition"] != typed_failure
        ):
          raise NativeTraceMalformedError(
              "call_log_failure_disposition_conflict"
          )
        if self._trusted_tool_failure is None:
          self._trusted_tool_failure = {
              "tool_name": tool_name,
              "disposition": typed_failure,
          }
      if raw_unresolved is not None:
        typed_unresolved = UnresolvedFailure.from_mapping(raw_unresolved)
        if typed_unresolved is None or call.get("status") != "error":
          self._raise_call_log_shape_error("call_log_unresolved_invalid")
        if (
            self._trusted_tool_unresolved_failure is not None
            and self._trusted_tool_unresolved_failure["unresolved"]
            != typed_unresolved
        ):
          typed_unresolved = UnresolvedFailure(
              error_kind="trusted_tool_failures_conflict",
              phase="tool_call",
          )
          tool_name = "multiple_tools"
        self._trusted_tool_unresolved_failure = {
            "tool_name": tool_name,
            "unresolved": typed_unresolved,
        }

      if (
          self._trusted_tool_failure is not None
          and self._trusted_tool_unresolved_failure is not None
      ):
        self._trusted_tool_unresolved_failure = {
            "tool_name": "multiple_tools",
            "unresolved": UnresolvedFailure(
                error_kind="trusted_tool_outcomes_conflict",
                phase="tool_call",
            ),
        }

      # Failed calls are logged by serve_harness with result=None and the
      # exception text in "error". Surface that text in the trajectory —
      # otherwise the recorded result is None and the autorater (and any
      # offline analysis) can't distinguish a failed call from one that
      # returned nothing. Mirrors the LLM-agent path's
      # "An error occurred while executing the function: ..." convention.
      if call.get("status") == "error" and result is None:
        result = (
            "An error occurred while executing the function:"
            f" {call.get('error', 'unknown error')}"
        )

      self._execution_context.add_call(
          tool_name,
          args,
          call_id,
          evidence=evidence,
          request_args=request_args if isinstance(request_args, dict) else args,
      )
      self._execution_context.add_result(tool_name, result, call_id)

    print(f"Retrieved {len(calls)} tool calls from harness")
