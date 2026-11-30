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

"""Evaluator-side OpenClaw session, trace, and terminal-security runtime."""

from __future__ import annotations

from collections.abc import Callable
import hashlib
import json
import logging
import os
import re
import uuid

import requests

from multiverse.exceptions import HarnessInternalError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import NativeTraceInfraError
from multiverse.exceptions import ProviderInfrastructureError
from multiverse.exceptions import ScoreableModelError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.exceptions import UnscoredExecutionError
from multiverse.harnesses.common.execution import ModelCallWatchdog
from multiverse.harnesses.openclaw.projection import call_set_mismatch_diagnostic
from multiverse.harnesses.openclaw.projection import canonical_event_digest
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import validate_projection_snapshot
from multiverse.harnesses.openclaw.projection import ValidatedGateCall
from multiverse.harnesses.openclaw.trace import OPENCLAW_CONTEXT_ID_RE
from multiverse.harnesses.openclaw.trace import OPENCLAW_HEX_ID_RE
from multiverse.harnesses.openclaw.trace import read_secured_openclaw_native_turns
from multiverse.harnesses.openclaw.trace import read_unsecured_openclaw_native_turns
from multiverse.model_registry.model_config import get_provider_for_model_ref

logger = logging.getLogger(__name__)

_STRUCTURED_TERMINAL_FIELDS = {
    "version",
    "outcome",
    "code",
    "session_id",
    "stop_reason",
}
_STRUCTURED_PROVIDER_FIELDS = {
    "disposition",
    "provider",
    "model",
}
_STRUCTURED_TERMINAL_OUTCOMES = {
    "success",
    "model_termination",
    "provider_failure",
    "protocol_failure",
    "unresolved",
}
_STRUCTURED_MODEL_TERMINATIONS = {
    "context_overflow",
    "output_length",
    "content_filter",
    "image_size",
    "token_budget",
    "planning_only_retries_exhausted",
    "reasoning_only_retries_exhausted",
    "incomplete_assistant_turn",
    "malformed_function_call",
}
_STRUCTURED_SUCCESS_STOP_REASONS = {
    "completed",
    "end_turn",
    "stop",
    "tool_calls",
    "tooluse",
}
_STRUCTURED_PROVIDER_DISPOSITIONS = {
    "auth": "setup_infra",
    "auth_permanent": "setup_infra",
    "billing": "setup_infra",
    "model_not_found": "setup_infra",
    "rate_limit": "transient_infra",
    "overloaded": "transient_infra",
    "timeout": "transient_infra",
    # A provider-owned failure whose reason the source could not classify
    # (e.g. an anthropic api_error body with no HTTP status). Retryable:
    # the alternative was unresolved_assistant_error_unclassified forever.
    "unknown": "transient_infra",
}
_STRUCTURED_TOKEN_RE = re.compile(r"^[A-Za-z0-9_.:/@+-]{1,160}$")
_STRUCTURED_CODE_RE = re.compile(r"^[a-z0-9_.-]{1,128}$")
_STRUCTURED_STOP_REASON_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_GATE_TRANSPORT_FAILURE_FIELDS = {
    "version",
    "stage",
    "disposition",
    "request_method",
    "request_class",
    "discovery_route_category",
    "elapsed_time_bucket",
    "turn_id",
    "native_call_id",
}
_GATE_TRANSPORT_FAILURE_STAGES = {
    "call_admission_invalid",
    "client_request_body",
    "discovery_response_invalid",
    "discovery_response_oversized",
    "downstream_client_abort",
    "downstream_response_body",
    "downstream_response_headers",
    "upstream_connection",
    "upstream_framing_invalid",
    "upstream_protocol",
    "upstream_response_incomplete",
    "upstream_timeout",
}
_GATE_TRANSPORT_FAILURE_REQUEST_CONTEXTS = {
    ("GET", "discovery", "root"),
    ("GET", "discovery", "toolset"),
    ("GET", "discovery", "tool"),
    ("POST", "semantic", "none"),
}
_GATE_TRANSPORT_FAILURE_ELAPSED_TIME_BUCKETS = {
    "under_100ms",
    "under_1s",
    "under_10s",
    "under_60s",
    "60s_or_more",
}
_TERMINAL_FIELDS = {
    "gate_control_url",
    "gate_control_key_file",
    "cleanup_control_url",
    "cleanup_control_key_file",
    "multiverse_control_url",
    "multiverse_control_token",
}
_GATE_EVIDENCE_FIELDS = {
    "run_id",
    "sample_id",
    "session_id",
    "turn_id",
    "gate_instance_id",
    "lease_id",
    "native_call_id",
    "gate_call_id",
}


def validate_openclaw_terminal_envelope(
    candidate: object, *, expected_session_id: str
) -> dict:
  """Validate the exact source-owned OpenClaw terminal V1 envelope."""
  if not isinstance(candidate, dict):
    raise HarnessSecurityError(
        "openclaw_terminal_envelope_invalid",
        diagnostic={"harness": "openclaw", "status": "missing"},
    )
  outcome = candidate.get("outcome")
  expected_fields = set(_STRUCTURED_TERMINAL_FIELDS)
  if outcome == "provider_failure":
    expected_fields.update(_STRUCTURED_PROVIDER_FIELDS)
    if "http_status" in candidate:
      expected_fields.add("http_status")
  # Optional sidecar: the source's per-exec forced-sandbox cleanup latch,
  # carried alongside the terminal outcome. The host
  # resolves it at seal against the run-level terminal sweep.
  boundary_failure_code = candidate.get("boundary_failure_code")
  if "boundary_failure_code" in candidate:
    expected_fields.add("boundary_failure_code")
  if (
      set(candidate) != expected_fields
      or (
          "boundary_failure_code" in candidate
          and (
              not isinstance(boundary_failure_code, str)
              or _STRUCTURED_CODE_RE.fullmatch(boundary_failure_code) is None
          )
      )
      or type(candidate.get("version")) is not int
      or candidate.get("version") != 1
      or outcome not in _STRUCTURED_TERMINAL_OUTCOMES
      or not isinstance(candidate.get("code"), str)
      or _STRUCTURED_CODE_RE.fullmatch(candidate["code"]) is None
      or (
          candidate.get("stop_reason") is not None
          and (
              not isinstance(candidate.get("stop_reason"), str)
              or _STRUCTURED_STOP_REASON_RE.fullmatch(candidate["stop_reason"])
              is None
          )
      )
  ):
    raise HarnessSecurityError(
        "openclaw_terminal_envelope_invalid",
        diagnostic={"harness": "openclaw", "status": "malformed"},
    )

  session_id = candidate.get("session_id")
  if session_id != expected_session_id:
    diagnostic = {"harness": "openclaw", "status": "session_mismatch"}
    if isinstance(session_id, str) and _STRUCTURED_TOKEN_RE.fullmatch(
        session_id
    ):
      diagnostic["session_id"] = session_id
    raise HarnessSecurityError(
        "openclaw_terminal_session_mismatch", diagnostic=diagnostic
    )

  code = candidate["code"]
  stop_reason = candidate.get("stop_reason")
  if outcome == "success":
    valid = (
        code == "completed"
        and isinstance(stop_reason, str)
        and stop_reason.lower() in _STRUCTURED_SUCCESS_STOP_REASONS
    )
  elif outcome == "model_termination":
    valid = code in _STRUCTURED_MODEL_TERMINATIONS and stop_reason is None
  elif outcome == "provider_failure":
    status = candidate.get("http_status")
    valid = (
        code in _STRUCTURED_PROVIDER_DISPOSITIONS
        and candidate.get("disposition")
        == _STRUCTURED_PROVIDER_DISPOSITIONS.get(code)
        and stop_reason == "error"
        and isinstance(candidate.get("provider"), str)
        and _STRUCTURED_TOKEN_RE.fullmatch(candidate["provider"]) is not None
        and isinstance(candidate.get("model"), str)
        and _STRUCTURED_TOKEN_RE.fullmatch(candidate["model"]) is not None
        and (status is None or (type(status) is int and 100 <= status <= 599))
    )
  else:
    valid = stop_reason in {None, "error"}
  if not valid:
    raise HarnessSecurityError(
        "openclaw_terminal_envelope_invalid",
        diagnostic={"harness": "openclaw", "status": "inconsistent"},
    )
  return dict(candidate)


def _parse_structured_usage(candidate: object) -> dict[str, int]:
  """Parse optional accounting only after terminal integrity is established."""
  if candidate is None:
    candidate = {}
  if not isinstance(candidate, dict):
    raise HarnessInternalError(
        harness="openclaw", error_kind="structured_usage_invalid"
    )
  values: dict[str, int] = {}
  for field in ("prompt_tokens", "completion_tokens", "total_tokens"):
    value = candidate.get(field)
    if value is None:
      continue
    if type(value) is not int or value < 0:
      raise HarnessInternalError(
          harness="openclaw", error_kind="structured_usage_invalid"
      )
    values[field] = value
  compaction_model_calls = candidate.get("compaction_model_calls")
  if type(compaction_model_calls) is not int or compaction_model_calls < 0:
    raise HarnessInternalError(
        harness="openclaw", error_kind="structured_usage_invalid"
    )
  prompt_tokens = values.get("prompt_tokens", 0)
  completion_tokens = values.get("completion_tokens", 0)
  return {
      "input_tokens": prompt_tokens,
      "output_tokens": completion_tokens,
      "total_tokens": values.get(
          "total_tokens", prompt_tokens + completion_tokens
      ),
      "compaction_model_calls": compaction_model_calls,
  }


DEVELOPER_INSTRUCTION_HEADER = "ADDITIONAL MANDATORY INSTRUCTIONS:"


def _build_openclaw_messages(prompt: str, system_prompt: str) -> list[dict]:
  """Build the chat-completions body and prove it before it leaves the process.

  Two properties are enforced here, both fail-closed:

  * The benchmark suffix rides a system-role message. DI may be in either
    that suffix or the user turn, but it must not be duplicated across both.
  * The body still carries exactly one user turn and no assistant/tool
    history. OpenClaw threads multi-turn continuity server-side via the pinned
    session key; a replayed client-side history here would both corrupt that
    and smuggle prior turns past the gateway's own accounting.
  """
  messages = []
  if system_prompt:
    messages.append({"role": "system", "content": system_prompt})
  messages.append({"role": "user", "content": prompt})

  roles = [message["role"] for message in messages]
  expected_roles = ["system", "user"] if system_prompt else ["user"]
  if roles != expected_roles:
    raise HarnessSecurityError(
        "openclaw_developer_instruction_payload_invalid",
        diagnostic={
            "harness": "openclaw",
            "status": "unexpected_roles",
            "expected_count": len(expected_roles),
            "observed_count": len(roles),
        },
    )
  if system_prompt:
    occurrences = system_prompt.count(DEVELOPER_INSTRUCTION_HEADER)
    if occurrences > 1:
      raise HarnessSecurityError(
          "openclaw_developer_instruction_payload_invalid",
          diagnostic={
              "harness": "openclaw",
              "status": "developer_instruction_occurrences",
              "expected_count": 1,
              "observed_count": occurrences,
          },
      )
    if occurrences and DEVELOPER_INSTRUCTION_HEADER in str(prompt):
      raise HarnessSecurityError(
          "openclaw_developer_instruction_payload_invalid",
          diagnostic={
              "harness": "openclaw",
              "status": "leaked_into_user_turn",
          },
      )
  return messages


class OpenClawTurnRuntime:
  """One task's pinned OpenClaw gateway session and trusted audit state."""

  def __init__(
      self,
      *,
      url: str,
      token: str,
      model_ref: str,
      turn_deadline: int,
      max_model_calls: int | None,
      multiverse_url: str | None,
      session_key: str,
      session_id: str,
      transcript_filename: str,
      run_id: str,
      sample_id: str,
      config_dir: str,
      sessions_dir: str,
      logs_dir: str,
      terminal: dict,
      side_effect_policy_digest: str | None = None,
  ):
    self.url = url
    self.token = token
    self.model_ref = model_ref
    self.turn_deadline = turn_deadline
    self.max_model_calls = max_model_calls
    self.multiverse_url = multiverse_url
    self.session_key = session_key
    self.session_id = session_id
    self.transcript_filename = transcript_filename
    self.run_id = run_id
    self.sample_id = sample_id
    self.config_dir = config_dir
    self.sessions_dir = sessions_dir
    self.logs_dir = logs_dir
    self.terminal = terminal
    if (
        side_effect_policy_digest is not None
        and re.fullmatch(r"[0-9a-f]{64}", side_effect_policy_digest) is None
    ):
      raise ValueError("OpenClaw side-effect policy digest is invalid")
    if self.terminal and side_effect_policy_digest is None:
      raise ValueError(
          "secured OpenClaw trace needs a side-effect policy digest"
      )
    self.side_effect_policy_digest = side_effect_policy_digest

    if self.terminal:
      session_binding = (
          self.session_key,
          self.session_id,
          self.transcript_filename,
          self.run_id,
          self.sample_id,
      )
      if (
          any(
              not isinstance(value, str) or not value
              for value in session_binding
          )
          or re.fullmatch(
              r"agent:main:multiverse-task-[0-9a-f]{32}", self.session_key
          )
          is None
          or re.fullmatch(
              r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}",
              self.session_id,
          )
          is None
          or self.transcript_filename != f"{self.session_id}.jsonl"
      ):
        raise RuntimeError("secured OpenClaw session binding is invalid")
    elif not self.session_key:
      self.session_key = f"multiverse-task-{uuid.uuid4().hex}"

    self.assistant_base = 0
    self.compaction_calls_base = 0
    self._last_compaction_model_calls = 0
    self.reported_calls = 0
    self.terminal_state = None
    # The gate's latched transport failure, once seen mid-turn.
    self._gate_failure = None
    self._gate_state_read_failed = False
    self._boundary_failure_code: str | None = None
    self.gate_instance_id = None
    self.seen_gate_call_ids: set[str] = set()
    # This set is intentionally not part of EndUserHarnessAgent's projection
    # transaction checkpoint. Once the gate ledger and trusted MultiVerse call
    # log agree, terminal sealing must audit those calls even if later native
    # reconstruction makes the turn unscoreable and rolls back scorer state.
    self.terminal_audit_gate_call_ids: set[str] = set()
    self.terminal_audit_gate_instance_id: str | None = None
    self.terminal_audit_event_count = 0
    self.terminal_audit_event_digest = canonical_event_digest(())
    self.projection_event_count = 0
    self.projection_event_digest = canonical_event_digest(())
    self.projection_calls: dict[str, ValidatedGateCall] = {}
    self.projection_evidence_status = "not_observed"
    self.last_response_projection: dict[str, object] | None = None
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Header construction, watchdog priming, and local gateway setup do not
        # invoke the action model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics: dict[str, object] = {}

  @property
  def secured(self) -> bool:
    return bool(self.terminal)

  def execute(
      self,
      prompt: str,
      *,
      current_tool_call_count: Callable[[], int],
      request_client=requests,
      system_prompt: str = "",
  ) -> str:
    """Send one new user turn through the pinned gateway session.

    `system_prompt` carries benchmark instructions, global context, and any
    system-placed developer instructions. The pinned
    gateway folds system/developer-role messages into `extraSystemPrompt`,
    which it APPENDS to its own agent system prompt -- so the harness default
    survives. It is run-scoped rather than session-persisted, so it must ride
    every turn; sending it only on the first turn would silently drop the
    benchmark context from turn 2 onward.
    """
    logger.debug("Sending to OpenClaw: %s...", prompt[:200])
    self.last_usage = {
        "input_tokens": 0,
        "output_tokens": 0,
        "total_tokens": 0,
        "model_calls": 0,
        # Exact until the gateway chat request may invoke the model.
        "model_calls_complete": True,
    }
    self.last_response_diagnostics = {}
    self._last_compaction_model_calls = 0

    try:
      headers = {
          "Content-Type": "application/json",
          "X-Openclaw-Session-Key": self.session_key,
      }
      if self.secured:
        headers.update({
            "X-Openclaw-Multiverse-Terminal": "1",
            "X-Openclaw-Multiverse-Session-Id": self.session_id,
        })
      if self.token:
        headers["Authorization"] = f"Bearer {self.token}"

      def _poll_usage():
        if self.secured and self._gate_failure is None:
          self._stop_on_gate_transport_failure(request_client, headers)
        used_tokens = 0
        compaction_calls = None
        try:
          response = request_client.get(
              f"{self.url}/budget/usage", headers=headers, timeout=2
          )
          if response.ok:
            snapshot = response.json() or {}
            used_tokens = int(snapshot.get("total") or 0)
            candidate = snapshot.get("compactionModelCalls")
            if type(candidate) is int and candidate >= 0:
              compaction_calls = candidate
        except Exception:
          pass
        transcript_calls = self.count_assistant_messages()
        if compaction_calls is not None:
          return used_tokens, transcript_calls + compaction_calls
        if transcript_calls:
          return used_tokens, transcript_calls
        return used_tokens, self.reported_calls + current_tool_call_count()

      watchdog = ModelCallWatchdog(
          label="OpenClaw",
          poll_usage=_poll_usage,
          abort=lambda: request_client.post(
              f"{self.url}/budget/abort", headers=headers, timeout=5
          ),
          max_model_calls=self.max_model_calls,
          track_progress=True,
      )
      watchdog.__enter__()
      try:
        # The gateway request may now enter the model loop. Until its bound
        # native transcript is consumed, the count is only a lower bound.
        self.last_usage["model_calls_complete"] = False
        messages = _build_openclaw_messages(prompt, system_prompt)
        response = request_client.post(
            f"{self.url}/v1/chat/completions",
            headers=headers,
            json={
                "model": "openclaw/default",
                "messages": messages,
            },
            timeout=self.turn_deadline,
        )
      finally:
        watchdog.stop()

      if self._gate_failure is not None:
        self._raise_gate_transport_failure(self._gate_failure)
      watchdog.raise_if_tripped()
      if self.secured and response.status_code != 200:
        if response.status_code in {401, 403}:
          self.last_usage = {
              "input_tokens": 0,
              "output_tokens": 0,
              "total_tokens": 0,
              "model_calls": 0,
              "model_calls_complete": True,
          }
          raise SetupInfrastructureError(
              error_kind="openclaw_gateway_auth",
              phase="openclaw_transport",
              http_status=response.status_code,
              detail=(
                  "OpenClaw runner credentials were rejected by its local"
                  " gateway"
              ),
          )
        if response.status_code in {502, 503, 504}:
          raise TransientInfrastructureError(
              error_kind="openclaw_gateway_http",
              phase="openclaw_transport",
              http_status=response.status_code,
              detail="OpenClaw structured gateway was temporarily unavailable",
          )
        raise HarnessInternalError(
            harness="openclaw",
            error_kind=f"structured_gateway_http_{response.status_code}",
        )
      if not self.secured and response.status_code != 200:
        if response.status_code in {401, 403}:
          # The bearer token protects this local gateway route. Its rejection
          # happens before OpenClaw can enter the action model.
          self.last_usage = {
              "input_tokens": 0,
              "output_tokens": 0,
              "total_tokens": 0,
              "model_calls": 0,
              "model_calls_complete": True,
          }
          raise SetupInfrastructureError(
              error_kind="openclaw_gateway_auth",
              phase="openclaw_transport",
              http_status=response.status_code,
              detail="OpenClaw gateway rejected its local bearer token",
          )
        if response.status_code in {502, 503, 504}:
          raise TransientInfrastructureError(
              error_kind="openclaw_gateway_http",
              phase="openclaw_transport",
              http_status=response.status_code,
              detail="OpenClaw gateway was temporarily unavailable",
          )
        raise HarnessInternalError(
            harness="openclaw",
            error_kind=f"gateway_http_{response.status_code}",
        )
      response.raise_for_status()
      if not (response.content or b"").strip():
        if self.secured:
          raise HarnessSecurityError(
              "openclaw_terminal_envelope_invalid",
              diagnostic={"harness": "openclaw", "status": "empty"},
          )
        raise HarnessInternalError(
            harness="openclaw", error_kind="gateway_response_empty"
        )
      try:
        data = response.json()
      except (TypeError, ValueError) as error:
        if self.secured:
          raise HarnessSecurityError(
              "openclaw_terminal_envelope_invalid",
              diagnostic={"harness": "openclaw", "status": "non_json"},
          ) from error
        raise HarnessInternalError(
            harness="openclaw", error_kind="gateway_response_json_invalid"
        ) from error
      if not isinstance(data, dict):
        if self.secured:
          raise HarnessSecurityError(
              "openclaw_terminal_envelope_invalid",
              diagnostic={"harness": "openclaw", "status": "malformed"},
          )
        raise HarnessInternalError(
            harness="openclaw", error_kind="gateway_response_shape_invalid"
        )

      terminal = None
      structured_response_text = None
      if self.secured:
        # Integrity and session binding must be checked before optional usage
        # accounting. Otherwise a malformed usage field could mask a replayed
        # or mismatched terminal envelope as a generic Python exception.
        terminal = validate_openclaw_terminal_envelope(
            data.get("openclaw_terminal"),
            expected_session_id=self.session_id,
        )
        structured_response_text = self._validated_structured_response_text(
            data=data, terminal=terminal
        )
        self.last_usage = _parse_structured_usage(data.get("usage"))
        self._last_compaction_model_calls = self.last_usage.pop(
            "compaction_model_calls"
        )
      else:
        usage = data.get("usage") or {}
        self.last_usage = {
            "input_tokens": int(usage.get("prompt_tokens") or 0),
            "output_tokens": int(usage.get("completion_tokens") or 0),
            "total_tokens": int(
                usage.get("total_tokens")
                or (
                    usage.get("prompt_tokens", 0)
                    + usage.get("completion_tokens", 0)
                )
            ),
        }
      assistant_calls = max(
          0, self.count_assistant_messages() - self.assistant_base
      )
      self.last_usage["model_calls"] = (
          assistant_calls + self._last_compaction_model_calls
      )
      # This eager transcript read and the REST fallback below race native
      # transcript finalization. The exact count is certified only when
      # read_native_turns validates and advances the bound transcript cursor.
      self.last_usage["model_calls_complete"] = False
      if not assistant_calls and current_tool_call_count():
        rest_calls = current_tool_call_count()
        print(
            "OpenClaw: session transcript missing/empty — model-call budget"
            f" falling back to the REST tool-call log ({rest_calls} calls"
            " this turn, lower bound; parallel batches over-count, text-only"
            " generations under-count)."
        )
        self.last_usage["model_calls"] = (
            rest_calls + self._last_compaction_model_calls
        )
      self.reported_calls += self.last_usage["model_calls"]

      if self.secured:
        return self._resolve_structured_terminal(
            response_text=structured_response_text, terminal=terminal
        )

      if "error" in data:
        error_payload = data["error"]
        if not isinstance(error_payload, dict):
          error_payload = {"message": str(error_payload)}
        error_message = error_payload.get("message", str(error_payload))
        error_code = str(
            error_payload.get("code") or error_payload.get("type") or "error"
        )
        print(f"OpenClaw error: {error_message}")
        if error_code.lower() in {
            "context_length_exceeded",
            "context_window_exceeded",
        }:
          raise UnscoredExecutionError(
              error_kind="context_window",
              phase="openclaw_terminal",
              detail="OpenClaw gateway reported context exhaustion",
              provider=get_provider_for_model_ref(self.model_ref),
          )
        status = error_payload.get("status")
        try:
          status = int(status)
        except (TypeError, ValueError):
          status = None
        normalized_code = re.sub(r"[^a-z0-9]", "", error_code.lower())
        auth_error = status in {401, 402, 403} or any(
            token in normalized_code
            for token in ("authentication", "permissiondenied", "forbidden")
        )
        transient_error = status in {
            408,
            429,
            500,
            502,
            503,
            504,
            529,
        } or any(
            token in normalized_code
            for token in (
                "ratelimit",
                "resourceexhausted",
                "apitimeout",
                "apiconnection",
                "serviceunavailable",
                "internalserver",
            )
        )
        if auth_error or transient_error:
          raise ProviderInfrastructureError(
              provider=get_provider_for_model_ref(self.model_ref),
              error_kind=error_code,
              http_status=status,
              disposition="setup_infra" if auth_error else "transient_infra",
              detail=str(error_message)[:500],
          )
        raise UnscoredExecutionError(
            error_kind="openclaw_error_unclassified",
            phase="openclaw_terminal",
            detail="OpenClaw gateway reported an unclassified terminal error",
            provider=get_provider_for_model_ref(self.model_ref),
            http_status=status,
        )

      response_text = (
          data.get("choices", [{}])[0].get("message", {}).get("content", "")
      )
      logger.debug("OpenClaw response: %s...", response_text[:300])
      return response_text
    except request_client.Timeout as error:
      print(
          "OpenClaw timed out — aborting in-flight call to finalize transcript"
      )
      try:
        request_client.post(
            f"{self.url}/budget/abort", headers=headers, timeout=5
        )
      except Exception as abort_error:  # noqa: BLE001
        print(f"OpenClaw abort after timeout failed: {abort_error}")
      self.stash_usage_on_abort(
          headers, watchdog, request_get=request_client.get
      )
      if self._gate_failure is not None:
        self._raise_gate_transport_failure(self._gate_failure)
      watchdog.raise_for_turn_deadline(seconds=self.turn_deadline, cause=error)
    except requests.ConnectionError as error:
      # Aborting the turn can drop the in-flight chat request.
      if self._gate_failure is not None:
        self._raise_gate_transport_failure(self._gate_failure)
      raise TransientInfrastructureError(
          error_kind="openclaw_gateway_connection",
          phase="openclaw_transport",
          detail="OpenClaw runner could not reach its local gateway",
      ) from error
    except RuntimeError:
      raise
    except Exception as error:
      self.stash_usage_on_abort(
          headers, watchdog, request_get=request_client.get
      )
      if self._gate_failure is not None:
        self._raise_gate_transport_failure(self._gate_failure)
      watchdog.raise_if_tripped(cause=error)
      print(f"OpenClaw error: {error}")
      raise

  def _validated_structured_response_text(
      self, *, data: dict, terminal: dict
  ) -> str:
    """Validate the response body coupled to a valid terminal envelope."""
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) > 1:
      raise HarnessSecurityError(
          "openclaw_terminal_payload_inconsistent",
          diagnostic={"harness": "openclaw", "status": "choices_invalid"},
      )
    response_text = ""
    if choices:
      choice = choices[0]
      message = choice.get("message") if isinstance(choice, dict) else None
      content = message.get("content") if isinstance(message, dict) else None
      if not isinstance(content, str):
        raise HarnessSecurityError(
            "openclaw_terminal_payload_inconsistent",
            diagnostic={
                "harness": "openclaw",
                "status": "content_invalid",
            },
        )
      response_text = content

    if terminal["outcome"] == "success" and not choices:
      raise HarnessSecurityError(
          "openclaw_terminal_payload_inconsistent",
          diagnostic={
              "harness": "openclaw",
              "status": "success_without_choice",
          },
      )
    return response_text

  def _resolve_structured_terminal(
      self, *, response_text: str, terminal: dict
  ) -> str:
    """Apply one validated source-owned terminal outcome without prose scans."""
    outcome = terminal["outcome"]
    code = terminal["code"]
    self.last_response_diagnostics = {
        "terminal_version": terminal["version"],
        "terminal_outcome": outcome,
        "terminal_code": code,
    }
    boundary_failure_code = terminal.get("boundary_failure_code")
    if isinstance(boundary_failure_code, str):
      # A per-exec cleanup proof failed, but the run-level terminal sweep
      # can still establish that the sandbox is clean. Defer classification:
      # seal() clears this latch after a clean quiesce_and_seal result, and
      # quiesce_and_seal raises its own security error otherwise.
      self._boundary_failure_code = boundary_failure_code
      self.last_response_diagnostics["boundary_failure_code"] = (
          boundary_failure_code
      )
      print(
          "OpenClaw: forced-sandbox boundary latch"
          f" {boundary_failure_code!r} deferred to the terminal sweep"
      )
    if outcome == "success":
      logger.debug("OpenClaw response: %s...", response_text[:300])
      return response_text
    if outcome == "provider_failure":
      raise ProviderInfrastructureError(
          provider=terminal["provider"],
          error_kind=code,
          http_status=terminal.get("http_status"),
          disposition=terminal["disposition"],
          detail="OpenClaw source reported a structured provider failure",
      )
    if outcome == "model_termination":
      self.last_response_diagnostics["model_termination"] = code
      if code == "context_overflow":
        raise ScoreableModelError(
            error_kind="context_window",
            detail="OpenClaw source reported model context exhaustion",
        )
      if code == "malformed_function_call":
        # The model's own invalid tool call, scored as in the other harnesses.
        raise ScoreableModelError(
            error_kind="malformed",
            detail="OpenClaw source reported a Gemini malformed function call",
        )
      if code in {
          "planning_only_retries_exhausted",
          "reasoning_only_retries_exhausted",
      }:
        raise ScoreableModelError(
            error_kind="malformed",
            detail=(
                "OpenClaw exhausted its retries because the model produced"
                " no final answer"
            ),
        )
      if code in {
          "content_filter",
          "output_length",
          "output_limit",
          "policy_block",
      }:
        error_kind = "output_limit" if code == "output_length" else code
        raise ScoreableModelError(
            error_kind=error_kind,
            detail="OpenClaw source reported a scoreable model termination",
        )
      if code == "incomplete_assistant_turn":
        # The source ended the turn with no usable assistant payload (empty
        # completion under a non-normal stop reason). The producer already
        # scores the empty-normal-stop shape as success. An incomplete turn
        # with no usable payload is a model_malformed outcome, consistent
        # with the OpenCode adapter.
        raise ScoreableModelError(
            error_kind="malformed",
            detail="OpenClaw source reported an incomplete assistant turn",
        )
      raise UnscoredExecutionError(
          error_kind=code,
          phase="openclaw_terminal",
          detail="OpenClaw source reported a terminal model failure",
          provider=get_provider_for_model_ref(self.model_ref),
      )
    raise HarnessInternalError(
        harness="openclaw", error_kind=f"{outcome}_{code}"
    )

  def transcript_path(self, *, log: bool = False) -> str | None:
    """Return the pre-bound transcript, or the newest one if none is bound."""
    sessions_dir = self.sessions_dir
    if not sessions_dir:
      if not self.config_dir:
        return None
      sessions_dir = os.path.join(self.config_dir, "agents", "main", "sessions")
    if self.transcript_filename:
      if os.path.basename(
          self.transcript_filename
      ) != self.transcript_filename or not self.transcript_filename.endswith(
          ".jsonl"
      ):
        if log:
          print("OpenClaw: exact transcript filename is invalid")
        return None
      return os.path.join(sessions_dir, self.transcript_filename)

    try:
      candidates = [
          os.path.join(sessions_dir, filename)
          for filename in os.listdir(sessions_dir)
          if filename.endswith(".jsonl")
          and ".checkpoint." not in filename
          and ".reset." not in filename
          and ".trajectory." not in filename
      ]
    except OSError as error:
      if log:
        print(f"OpenClaw: cannot list sessions dir {sessions_dir}: {error}")
      return None
    if not candidates:
      if log:
        print(f"OpenClaw: no transcript JSONL in {sessions_dir}")
      return None
    return max(candidates, key=os.path.getmtime)

  def count_assistant_messages(self) -> int:
    """Count every native assistant generation in the live transcript."""
    path = self.transcript_path()
    if not path:
      return 0
    count = 0
    try:
      with open(path) as transcript:
        for line in transcript:
          try:
            record = json.loads(line)
          except ValueError:
            continue
          message = record.get("message")
          if isinstance(message, dict) and message.get("role") == "assistant":
            count += 1
    except OSError:
      return 0
    return count

  def stash_usage_on_abort(
      self, headers: dict, watchdog, *, request_get=None
  ) -> None:
    """Retain in-turn usage even when timeout/abort skips the success path."""
    if request_get is None:
      request_get = requests.get
    try:
      try:
        calls = max(0, self.count_assistant_messages() - self.assistant_base)
      except Exception:  # noqa: BLE001
        calls = 0
      tokens = 0
      compaction_calls = 0
      try:
        response = request_get(
            f"{self.url}/budget/usage", headers=headers, timeout=3
        )
        if response.ok:
          snapshot = response.json() or {}
          tokens = int(snapshot.get("total") or 0)
          candidate = snapshot.get("compactionModelCalls")
          if type(candidate) is int and candidate >= self.compaction_calls_base:
            compaction_calls = candidate - self.compaction_calls_base
      except Exception:  # noqa: BLE001
        pass
      calls += compaction_calls
      tokens = max(tokens, watchdog.last_tokens)
      calls = max(
          calls,
          max(
              0,
              watchdog.last_calls
              - self.assistant_base
              - self.compaction_calls_base,
          ),
      )
      if calls or tokens:
        self.last_usage = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_tokens": tokens,
            "model_calls": calls,
            "model_calls_complete": False,
        }
    except Exception as error:  # noqa: BLE001
      print(f"OpenClaw usage stash failed: {error}")

  def read_native_turns(
      self,
      *,
      tool_calls: list[dict],
      tool_results: list[dict],
      tool_call_evidence: list[dict],
  ):
    """Read and advance this task's exact native transcript window."""
    transcript = self.transcript_path(log=True)
    if not transcript:
      if self.secured:
        raise NativeTraceInfraError("transcript_path_unavailable")
      return None
    previous_assistant_base = self.assistant_base
    if self.secured:
      turns, assistant_base, response_projection = (
          read_secured_openclaw_native_turns(
              transcript_path=transcript,
              session_id=self.session_id,
              assistant_base=self.assistant_base,
              tool_calls=tool_calls,
              tool_results=tool_results,
              tool_call_evidence=tool_call_evidence,
              projection_calls=self.projection_calls,
          )
      )
      self.last_response_projection = response_projection
    else:
      turns, assistant_base = read_unsecured_openclaw_native_turns(
          transcript_path=transcript,
          assistant_base=self.assistant_base,
          has_trusted_calls=bool(tool_calls),
          harness_url=self.multiverse_url,
      )
      self.last_response_projection = None
    self.assistant_base = assistant_base
    if assistant_base > previous_assistant_base:
      self.last_usage["model_calls"] = (
          assistant_base
          - previous_assistant_base
          + self._last_compaction_model_calls
      )
      self.last_usage["model_calls_complete"] = True
      self.compaction_calls_base += self._last_compaction_model_calls
      self._last_compaction_model_calls = 0
      # These are independent cumulative cursors. Keeping their sum aligned
      # prevents a later watchdog fallback from re-counting prior turns while
      # retaining compaction calls that have no assistant transcript record.
      self.reported_calls = self.assistant_base + self.compaction_calls_base
    else:
      # Secured traces reject this for a completed turn. An unsecured reader
      # may return an unchanged cursor while the terminal message is not yet
      # visible; do not certify that stale observation as exact zero.
      self.last_usage["model_calls_complete"] = False
      self.reported_calls = max(self.reported_calls, assistant_base)
    return turns

  def _read_projection_snapshot(self) -> dict:
    from multiverse.harnesses.openclaw.terminal import read_projection_ledger

    return read_projection_ledger(
        gate_control_url=self.terminal.get("gate_control_url", ""),
        gate_control_key_file=self.terminal.get("gate_control_key_file", ""),
    )

  def _validated_gate_transport_failure(self, state: dict) -> dict | None:
    """Validate one trusted gate transport failure without classifying it."""
    raw_failure = state.get("transport_failure")
    if raw_failure is None:
      return None
    if (
        not isinstance(raw_failure, dict)
        or set(raw_failure) != _GATE_TRANSPORT_FAILURE_FIELDS
        or raw_failure.get("version") != 2
        or not isinstance(raw_failure.get("stage"), str)
        or raw_failure.get("stage") not in _GATE_TRANSPORT_FAILURE_STAGES
        or not isinstance(raw_failure.get("disposition"), str)
        or raw_failure.get("disposition")
        not in {"transient_infra", "unresolved"}
        or not isinstance(raw_failure.get("request_method"), str)
        or not isinstance(raw_failure.get("request_class"), str)
        or not isinstance(raw_failure.get("discovery_route_category"), str)
        or (
            raw_failure["request_method"],
            raw_failure["request_class"],
            raw_failure["discovery_route_category"],
        )
        not in _GATE_TRANSPORT_FAILURE_REQUEST_CONTEXTS
        or not isinstance(raw_failure.get("elapsed_time_bucket"), str)
        or raw_failure.get("elapsed_time_bucket")
        not in _GATE_TRANSPORT_FAILURE_ELAPSED_TIME_BUCKETS
        or not isinstance(raw_failure.get("turn_id"), str)
        or OPENCLAW_CONTEXT_ID_RE.fullmatch(raw_failure["turn_id"]) is None
        or not isinstance(raw_failure.get("native_call_id"), str)
        or OPENCLAW_CONTEXT_ID_RE.fullmatch(raw_failure["native_call_id"])
        is None
        or raw_failure["turn_id"] != raw_failure["native_call_id"]
    ):
      raise HarnessSecurityError(
          "terminal_gate_transport_failure_invalid",
          diagnostic={"harness": "openclaw"},
      )
    return raw_failure

  def _validate_sealed_ledger(
      self,
      state: dict,
      *,
      expected_gate_instance_id: str | None,
      transport_failure: dict | None,
      require_complete: bool = False,
  ):
    """Validate the sealed gate ledger and tie a transport failure to a lease.

    Raises ProjectionEvidenceError for invalid evidence; callers map it.
    """
    final_ledger = validate_projection_snapshot(
        state.get("projection_ledger"),
        expected_gate_instance_id=expected_gate_instance_id,
        expected_side_effect_policy_digest=self.side_effect_policy_digest,
        expected_run_id=self.run_id,
        expected_sample_id=self.sample_id,
        expected_session_id=self.session_key,
        previous_event_count=self.terminal_audit_event_count,
        previous_event_digest=self.terminal_audit_event_digest,
        require_complete=require_complete,
        require_sealed=True,
    )
    if transport_failure is not None:
      failure_native_call_id = transport_failure["native_call_id"]
      matching_leases = [
          event
          for event in state["projection_ledger"]["events"]
          if event.get("kind") == "lease_open"
          and event.get("native_call_id") == failure_native_call_id
      ]
      if len(matching_leases) != 1:
        raise ProjectionEvidenceError("projection_transport_context_mismatch")
    return final_ledger

  def _read_gate_transport_failure(self) -> dict | None:
    """Return the gate's latched transport failure, if it has one."""
    from multiverse.harnesses.openclaw.terminal import read_gate_state

    try:
      state = read_gate_state(
          gate_control_url=self.terminal.get("gate_control_url", ""),
          gate_control_key_file=self.terminal.get("gate_control_key_file", ""),
      )
      failure = self._validated_gate_transport_failure(state or {})
    except Exception as error:  # noqa: BLE001 - the seal re-reads and validates it
      if not self._gate_state_read_failed:
        self._gate_state_read_failed = True
        print(f"OpenClaw gate state read failed: {type(error).__name__}")
      return None
    return failure

  def _stop_on_gate_transport_failure(self, request_client, headers) -> None:
    """Abort the turn once the gate latches a transport failure.

    Every gate transport failure already makes the attempt unscored, so
    stopping at the first one only saves work. It also keeps a later tool-call
    timeout from hiding behind an earlier failure: the gate latches only one.
    """
    failure = self._read_gate_transport_failure()
    if failure is None:
      return
    self._gate_failure = failure
    try:
      request_client.post(
          f"{self.url}/budget/abort", headers=headers, timeout=5
      )
    except Exception as error:  # noqa: BLE001 - the turn still raises after
      print(f"OpenClaw gate-failure abort failed: {error}")

  @staticmethod
  def _raise_gate_transport_failure(failure: dict) -> None:
    stage = failure["stage"]
    detail = "OpenClaw REST gate recorded a source-owned transport failure"
    if failure["disposition"] == "transient_infra":
      raise TransientInfrastructureError(
          error_kind=f"openclaw_gate_{stage}",
          phase="openclaw_tool_transport",
          detail=detail,
      )
    raise UnscoredExecutionError(
        error_kind=f"openclaw_gate_{stage}",
        phase="openclaw_tool_transport",
        detail=detail,
    )

  def validate_call_log(
      self, calls: list, *, projection_snapshot: dict | None = None
  ) -> None:
    """Validate and atomically retain one call-log and ledger extension."""
    call_ids = set()
    seen_gate_ids = set(self.seen_gate_call_ids)
    gate_instance_id = self.gate_instance_id
    for call in calls:
      if not isinstance(call, dict):
        raise HarnessSecurityError("call_log_entry_shape_invalid")
      call_id = call.get("id")
      if not isinstance(call_id, str) or not call_id or call_id in call_ids:
        raise HarnessSecurityError("call_log_ids_invalid")
      call_ids.add(call_id)
      if (
          not isinstance(call.get("tool_name"), str)
          or not call["tool_name"]
          or not isinstance(call.get("args"), dict)
          or call.get("status") not in {"success", "error"}
      ):
        raise HarnessSecurityError("call_log_entry_shape_invalid")

      evidence = call.get("gate_evidence")
      if not isinstance(evidence, dict) or set(evidence) != (
          _GATE_EVIDENCE_FIELDS
      ):
        raise HarnessSecurityError("call_log_gate_evidence_incomplete")
      if any(
          not isinstance(value, str)
          or (
              OPENCLAW_HEX_ID_RE.fullmatch(value) is None
              if field in {"gate_instance_id", "lease_id", "gate_call_id"}
              else OPENCLAW_CONTEXT_ID_RE.fullmatch(value) is None
          )
          for field, value in evidence.items()
      ):
        raise HarnessSecurityError("call_log_gate_evidence_invalid")
      if (
          evidence["run_id"] != self.run_id
          or evidence["sample_id"] != self.sample_id
          or evidence["session_id"] != self.session_key
          or evidence["turn_id"] != evidence["native_call_id"]
      ):
        raise HarnessSecurityError("call_log_gate_context_mismatch")
      if evidence["gate_call_id"] in seen_gate_ids:
        raise HarnessSecurityError(
            "call_log_gate_ids_duplicated",
            diagnostic={
                "harness": "openclaw",
                "call_id": call_id,
                "gate_call_id": evidence["gate_call_id"],
            },
        )
      seen_gate_ids.add(evidence["gate_call_id"])
      if gate_instance_id is None:
        gate_instance_id = evidence["gate_instance_id"]
      elif gate_instance_id != evidence["gate_instance_id"]:
        raise HarnessSecurityError(
            "call_log_gate_instance_mismatch",
            diagnostic={
                "harness": "openclaw",
                "call_id": call_id,
                "gate_call_id": evidence["gate_call_id"],
                "gate_instance_id": evidence["gate_instance_id"],
            },
        )

    projection_event_count = self.projection_event_count
    projection_event_digest = self.projection_event_digest
    projection_calls = dict(self.projection_calls)
    projection_evidence_status = self.projection_evidence_status
    projection_evidence_overflow = False
    required_incomplete = False
    try:
      if projection_snapshot is None:
        projection_snapshot = self._read_projection_snapshot()
      validation_kwargs = {
          "expected_gate_instance_id": gate_instance_id,
          "expected_side_effect_policy_digest": self.side_effect_policy_digest,
          "expected_run_id": self.run_id,
          "expected_sample_id": self.sample_id,
          "expected_session_id": self.session_key,
          "previous_event_count": self.projection_event_count,
          "previous_event_digest": self.projection_event_digest,
      }
      try:
        ledger = validate_projection_snapshot(
            projection_snapshot, **validation_kwargs
        )
      except ProjectionEvidenceError as error:
        if error.code != "projection_evidence_incomplete":
          raise
        # A finalized recorded+reset/failed attempt is structurally valid
        # evidence, but it is never scoreable. Retain its exact ledger and
        # call-log join so terminal sealing can classify the gate's trusted
        # transport failure instead of mislabelling it as corruption.
        ledger = validate_projection_snapshot(
            projection_snapshot,
            **validation_kwargs,
            require_complete=False,
        )
        required_incomplete = True
      projection_evidence_overflow = (
          ledger.evidence_status == "evidence_overflow"
      )
      if gate_instance_id is None:
        gate_instance_id = ledger.gate_instance_id
      row_by_gate_id = {
          call["gate_evidence"]["gate_call_id"]: call for call in calls
      }
      new_ledger_calls = {
          gate_call_id: call
          for gate_call_id, call in ledger.calls.items()
          if gate_call_id not in self.seen_gate_call_ids
      }
      if set(new_ledger_calls) != set(row_by_gate_id):
        raise ProjectionEvidenceError(
            "projection_call_log_set_mismatch",
            diagnostic=call_set_mismatch_diagnostic(
                row_by_gate_id, new_ledger_calls
            ),
        )
      for gate_call_id, call in new_ledger_calls.items():
        evidence = row_by_gate_id[gate_call_id]["gate_evidence"]
        if (
            call.gate_call_id != evidence["gate_call_id"]
            or call.lease_id != evidence["lease_id"]
            or call.native_call_id != evidence["native_call_id"]
        ):
          raise ProjectionEvidenceError("projection_call_log_context_mismatch")
      if ledger.gate_instance_id != gate_instance_id:
        raise ProjectionEvidenceError("projection_gate_instance_mismatch")
      projection_event_count = ledger.event_count
      projection_event_digest = ledger.event_digest
      projection_calls = dict(ledger.calls)
      projection_evidence_status = (
          "projection_evidence_overflow"
          if projection_evidence_overflow
          else "projection_evidence_incomplete"
          if required_incomplete
          else "validated"
          if ledger.evidence_status == "complete"
          else "validated_model_attempt_limit"
      )
    except Exception as error:
      if isinstance(error, UnscoredExecutionError):
        raise
      if isinstance(error, ProjectionEvidenceError):
        raise HarnessSecurityError(
            error.code, diagnostic=error.diagnostic
        ) from error
      raise NativeTraceInfraError("projection_ledger_unavailable") from error

    # Commit only after every row and the gate evidence validate.
    self.seen_gate_call_ids = seen_gate_ids
    self.terminal_audit_gate_call_ids = set(seen_gate_ids)
    self.terminal_audit_gate_instance_id = gate_instance_id
    self.terminal_audit_event_count = projection_event_count
    self.terminal_audit_event_digest = projection_event_digest
    self.gate_instance_id = gate_instance_id
    self.projection_event_count = projection_event_count
    self.projection_event_digest = projection_event_digest
    self.projection_calls = projection_calls
    self.projection_evidence_status = projection_evidence_status
    if projection_evidence_overflow:
      raise UnscoredExecutionError(
          error_kind="openclaw_projection_evidence_overflow",
          phase="trace_projection",
          detail="OpenClaw gate evidence exceeded its host-owned capacity",
      )

  def _drop_boundary_latch_after_clean_sweep(self) -> None:
    """Supersede the per-exec forced-sandbox latch with the run-level proof.

    Only called after ``quiesce_and_seal`` returned: the terminal descendant
    sweep proved the sandbox clean (it raises OpenClawTerminalSecurityError
    otherwise), so nothing survived to invalidate the run. The weak, early
    per-exec cleanup failure must not outrank that stronger, later proof.
    """
    if self._boundary_failure_code is None:
      return
    print(
        "OpenClaw: terminal sweep proved the sandbox clean; dropping the"
        f" per-exec boundary latch {self._boundary_failure_code!r}"
    )
    self.last_response_diagnostics["dropped_boundary_failure_code"] = (
        self._boundary_failure_code
    )
    self._boundary_failure_code = None

  def seal(self) -> dict:
    """Terminally seal the secured boundary and match its trusted call set."""
    if self.terminal_state is not None:
      return self.terminal_state
    if set(self.terminal) != _TERMINAL_FIELDS or any(
        not self.terminal[field] for field in _TERMINAL_FIELDS
    ):
      raise RuntimeError("OpenClaw terminal controller is not configured")
    from multiverse.harnesses.openclaw.terminal import OpenClawTimedOutToolCallError
    from multiverse.harnesses.openclaw.terminal import quiesce_and_seal

    expected_gate_instance_id = (
        self.terminal_audit_gate_instance_id
        if self.terminal_audit_gate_instance_id is not None
        else self.gate_instance_id
    )
    try:
      state = quiesce_and_seal(
          **self.terminal,
          expected_gate_instance_id=expected_gate_instance_id,
      )
    except OpenClawTimedOutToolCallError as timed_out:
      # MultiVerse ran calls the gate gave up on and nothing else differs.
      # When the gate recorded an upstream timeout, that is the timed-out call
      # finishing late or still running: the timeout, not a security failure.
      # The sealed evidence must still pass the same validation as a normal
      # seal before the attempt is reported as a timeout.
      if self._gate_failure is None:
        self._gate_failure = self._read_gate_transport_failure()
      if (
          self._gate_failure is None
          or self._gate_failure["stage"] != "upstream_timeout"
      ):
        raise
      sealed_failure = self._validated_gate_transport_failure(
          timed_out.gate_state
      )
      if (
          sealed_failure is None
          or sealed_failure["stage"] != "upstream_timeout"
      ):
        raise
      try:
        sealed_ledger = self._validate_sealed_ledger(
            timed_out.gate_state,
            expected_gate_instance_id=expected_gate_instance_id,
            transport_failure=sealed_failure,
        )
        # Timed-out calls have "unknown" admission and are in neither set;
        # every recorded call must still match the evaluator's call log.
        if set(sealed_ledger.calls) != self.terminal_audit_gate_call_ids:
          raise ProjectionEvidenceError("projection_call_log_set_mismatch")
      except Exception as error:
        if isinstance(error, ProjectionEvidenceError):
          raise HarnessSecurityError(error.code) from error
        raise NativeTraceInfraError("projection_ledger_unavailable") from error
      self._raise_gate_transport_failure(sealed_failure)
    self._drop_boundary_latch_after_clean_sweep()
    transport_failure = self._validated_gate_transport_failure(state)
    raw_final_ledger = state.get("projection_ledger")
    raw_evidence_overflow = (
        isinstance(raw_final_ledger, dict)
        and raw_final_ledger.get("evidence_status") == "evidence_overflow"
    )
    terminal_audit_gate_call_ids = self.terminal_audit_gate_call_ids
    projection_evidence_overflow = False
    try:
      final_ledger = self._validate_sealed_ledger(
          state,
          expected_gate_instance_id=expected_gate_instance_id,
          transport_failure=transport_failure,
          require_complete=(
              transport_failure is None and not raw_evidence_overflow
          ),
      )
      if set(final_ledger.calls) != terminal_audit_gate_call_ids:
        raise ProjectionEvidenceError(
            "projection_call_log_set_mismatch",
            diagnostic=call_set_mismatch_diagnostic(
                terminal_audit_gate_call_ids, final_ledger.calls
            ),
        )
      projection_evidence_overflow = (
          final_ledger.evidence_status == "evidence_overflow"
      )
      self.projection_event_count = final_ledger.event_count
      self.projection_event_digest = final_ledger.event_digest
      self.projection_calls = dict(final_ledger.calls)
      self.projection_evidence_status = (
          "projection_evidence_overflow"
          if projection_evidence_overflow
          else "projection_evidence_incomplete"
          if final_ledger.evidence_status not in {
              "complete",
              "model_attempt_limit_exceeded",
          }
          else "validated_sealed"
          if final_ledger.evidence_status == "complete"
          else "validated_sealed_model_attempt_limit"
      )
    except Exception as error:
      if isinstance(error, ProjectionEvidenceError):
        raise HarnessSecurityError(
            error.code, diagnostic=error.diagnostic
        ) from error
      raise NativeTraceInfraError("projection_ledger_unavailable") from error
    expected_digest = hashlib.sha256(
        "\n".join(sorted(terminal_audit_gate_call_ids)).encode()
    ).hexdigest()
    if (
        state.get("semantic_call_count") != len(terminal_audit_gate_call_ids)
        or state.get("semantic_call_digest") != expected_digest
        or state.get("multiverse_call_count")
        != len(terminal_audit_gate_call_ids)
        or state.get("multiverse_call_digest") != expected_digest
    ):
      raise HarnessSecurityError(
          "terminal_semantic_call_audit_mismatch",
          diagnostic={
              "harness": "openclaw",
              "expected_count": len(terminal_audit_gate_call_ids),
              "expected_digest": expected_digest,
              "observed_count": (
                  state.get("semantic_call_count")
                  if isinstance(state.get("semantic_call_count"), int)
                  else -1
              ),
              "observed_digest": (
                  state.get("semantic_call_digest")
                  if isinstance(state.get("semantic_call_digest"), str)
                  and re.fullmatch(
                      r"[0-9a-f]{64}", state["semantic_call_digest"]
                  )
                  else "invalid"
              ),
          },
      )
    if projection_evidence_overflow:
      raise UnscoredExecutionError(
          error_kind="openclaw_projection_evidence_overflow",
          phase="trace_projection",
          detail="OpenClaw gate evidence exceeded its host-owned capacity",
      )
    if transport_failure is not None:
      self._raise_gate_transport_failure(transport_failure)
    self.terminal_state = state
    return state


__all__ = ["OpenClawTurnRuntime"]
