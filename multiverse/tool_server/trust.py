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

"""Trusted MultiVerse call evidence and terminal-admission state.
# Python package owner: multiverse.tool_server.

This module is vendored into the slim harness image.  It owns the process-
local call log, OpenClaw gateway attribution checks, and the terminal seal
that drains admitted MultiVerse calls before evaluation state is captured.
Agent-facing tool dispatch and evaluator assertion execution remain separate.
"""

from __future__ import annotations

import copy
import hashlib
import re
import threading
import time
from typing import Any
from typing import Dict
from typing import List
from typing import Optional
import uuid

from fastapi import FastAPI
from fastapi import HTTPException
from fastapi import Request
from fastapi.responses import JSONResponse

call_log: List[Dict[str, Any]] = []

TOOL_CALL_DRAIN_TIMEOUT_SECONDS = 130.0
TOOL_CALL_ADMISSION_HEADER = "X-MultiVerse-Call-Admission"


class ToolCallAdmission:
  """MultiVerse-owned terminal admission and active-handler accounting."""

  def __init__(self, *, enabled: bool):
    self._enabled = enabled
    self._condition = threading.Condition()
    self._instance_id = uuid.uuid4().hex
    self._state = "open" if enabled else "disabled"
    self._active_call_ids: set[str] = set()
    self._started_call_ids: set[str] = set()
    self._completed_call_ids: set[str] = set()
    self._integrity_error: str | None = None

  @staticmethod
  def _digest(call_ids: set[str]) -> str:
    return hashlib.sha256("\n".join(sorted(call_ids)).encode()).hexdigest()

  def _snapshot_locked(self) -> Dict[str, Any]:
    return {
        "state": self._state,
        "multiverse_instance_id": self._instance_id,
        "active_call_count": len(self._active_call_ids),
        "started_call_count": len(self._started_call_ids),
        "started_call_digest": self._digest(self._started_call_ids),
        "completed_call_count": len(self._completed_call_ids),
        "completed_call_digest": self._digest(self._completed_call_ids),
        "integrity_error": self._integrity_error,
    }

  def snapshot(self) -> Dict[str, Any]:
    with self._condition:
      return self._snapshot_locked()

  def begin(self, gate_evidence: Dict[str, str]) -> str | None:
    """Admit one authenticated OpenClaw call before any tool code runs."""
    if not self._enabled:
      return None
    gate_call_id = gate_evidence.get("gate_call_id", "")
    with self._condition:
      if self._state != "open":
        raise HTTPException(
            status_code=409, detail="MultiVerse tool-call admission is sealed"
        )
      if gate_call_id in self._started_call_ids:
        self._integrity_error = "duplicate_gate_call_id"
        raise HTTPException(
            status_code=409, detail="MultiVerse gate call ID was already used"
        )
      self._started_call_ids.add(gate_call_id)
      self._active_call_ids.add(gate_call_id)
      return gate_call_id

  def complete(self, gate_call_id: str | None) -> None:
    """Mark a call complete only after execution, logging, and cleanup."""
    if gate_call_id is None:
      return
    with self._condition:
      if gate_call_id not in self._active_call_ids:
        self._integrity_error = "active_call_accounting_underflow"
        self._condition.notify_all()
        raise RuntimeError("MultiVerse active-call accounting underflow")
      self._active_call_ids.remove(gate_call_id)
      self._completed_call_ids.add(gate_call_id)
      self._condition.notify_all()

  def seal(
      self, *, timeout_seconds: float = TOOL_CALL_DRAIN_TIMEOUT_SECONDS
  ) -> Dict[str, Any]:
    """Revoke admission and wait boundedly for every started call to finish."""
    if timeout_seconds <= 0:
      raise ValueError("MultiVerse drain timeout must be positive")
    with self._condition:
      if not self._enabled:
        return self._snapshot_locked()
      if self._state == "sealed":
        return self._snapshot_locked()
      self._state = "sealing"
      deadline = time.monotonic() + timeout_seconds
      while self._active_call_ids:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
          return self._snapshot_locked()
        self._condition.wait(timeout=remaining)
      if self._started_call_ids != self._completed_call_ids:
        self._integrity_error = "started_completed_call_mismatch"
        return self._snapshot_locked()
      self._state = "sealed"
      return self._snapshot_locked()


_OPENCLAW_EVIDENCE_HEADERS = {
    "run_id": "X-MultiVerse-Run-Id",
    "sample_id": "X-MultiVerse-Sample-Id",
    "session_id": "X-MultiVerse-Session-Id",
    "turn_id": "X-MultiVerse-Turn-Id",
    "gate_instance_id": "X-MultiVerse-Gate-Instance-Id",
    "lease_id": "X-MultiVerse-OpenClaw-Lease-Id",
    "native_call_id": "X-MultiVerse-OpenClaw-Native-Call-Id",
    "gate_call_id": "X-MultiVerse-Gate-Call-Id",
}
_OPENCLAW_CONTEXT_ID_RE = re.compile(r"[A-Za-z0-9._:/|-]{1,256}\Z")
_OPENCLAW_HEX_ID_RE = re.compile(r"[0-9a-f]{32}\Z")


def _request_header_values(request: Request, name: str) -> List[str]:
  """Return every raw value for a header, preserving duplicates."""
  wanted = name.lower().encode("ascii")
  values = []
  for raw_name, raw_value in request.scope.get("headers", []):
    if raw_name.lower() != wanted:
      continue
    try:
      values.append(raw_value.decode("ascii"))
    except UnicodeDecodeError as error:
      raise HTTPException(
          status_code=403, detail=f"invalid trusted header: {name}"
      ) from error
  return values


def openclaw_request_evidence(
    request: Request, *, harness_type: str
) -> Dict[str, str]:
  """Validate gateway-only attribution on an OpenClaw tool request."""
  values = {
      field: _request_header_values(request, header)
      for field, header in _OPENCLAW_EVIDENCE_HEADERS.items()
  }
  supplied = any(values.values())
  if harness_type != "openclaw":
    if supplied:
      raise HTTPException(
          status_code=403,
          detail="trusted OpenClaw headers are not accepted for this harness",
      )
    return {}

  evidence = {}
  for field, header in _OPENCLAW_EVIDENCE_HEADERS.items():
    field_values = values[field]
    if len(field_values) != 1:
      raise HTTPException(
          status_code=403,
          detail=f"expected exactly one trusted header: {header}",
      )
    value = field_values[0]
    pattern = (
        _OPENCLAW_HEX_ID_RE
        if field in {"gate_instance_id", "lease_id", "gate_call_id"}
        else _OPENCLAW_CONTEXT_ID_RE
    )
    if pattern.fullmatch(value) is None:
      raise HTTPException(
          status_code=403, detail=f"invalid trusted header: {header}"
      )
    evidence[field] = value

  if evidence["turn_id"] != evidence["native_call_id"]:
    raise HTTPException(
        status_code=403,
        detail="trusted turn and native-call identifiers do not match",
    )
  return evidence


def snapshot(obj: Any) -> Any:
  """Deep-copy a logged value at call time when possible."""
  try:
    return copy.deepcopy(obj)
  except Exception:
    return obj


def log_call(
    tool_name: str,
    toolset: str,
    function: str,
    args: dict,
    result: Any,
    status: str,
    error: str = None,
    gate_evidence: Optional[Dict[str, str]] = None,
    request_args: Optional[dict] = None,
    failure_disposition: Optional[dict] = None,
    unresolved_failure: Optional[dict] = None,
):
  """Record one immutable-at-call-time tool observation."""
  entry = {
      "id": str(uuid.uuid4()),
      "tool_name": tool_name,
      "toolset": toolset,
      "function": function,
      "args": snapshot(args),
      "result": snapshot(result),
      "status": status,
      "timestamp": time.time(),
  }
  if error:
    entry["error"] = error
  if gate_evidence:
    entry["gate_evidence"] = snapshot(gate_evidence)
  if request_args is not None:
    entry["request_args"] = snapshot(request_args)
  if failure_disposition is not None:
    entry["failure_disposition"] = snapshot(failure_disposition)
  if unresolved_failure is not None:
    entry["unresolved_failure"] = snapshot(unresolved_failure)
  call_log.append(entry)


def install_openclaw_admission_response_evidence(app: FastAPI) -> None:
  """Bind OpenClaw responses to trusted call-log admission.

  This middleware runs outside FastAPI's request-body validation, so even a
  422 response carries an explicit ``rejected`` signal. The REST gate never
  has to parse or rewrite model-controlled JSON to decide whether MultiVerse
  recorded a semantic call.
  """

  @app.middleware("http")
  async def bind_call_admission(request: Request, call_next):
    response = await call_next(request)
    gate_values = _request_header_values(
        request, _OPENCLAW_EVIDENCE_HEADERS["gate_call_id"]
    )
    if not gate_values:
      return response
    recorded = False
    if len(gate_values) == 1 and _OPENCLAW_HEX_ID_RE.fullmatch(gate_values[0]):
      matches = [
          entry
          for entry in call_log
          if isinstance(entry.get("gate_evidence"), dict)
          and entry["gate_evidence"].get("gate_call_id") == gate_values[0]
      ]
      recorded = len(matches) == 1
    response.headers[TOOL_CALL_ADMISSION_HEADER] = (
        "recorded" if recorded else "rejected"
    )
    return response


def register_trust_endpoints(
    app: FastAPI, tool_call_admission: ToolCallAdmission | None = None
) -> None:
  """Register trusted call-log and terminal-seal control routes."""

  @app.get("/_control/call_log", tags=["control"])
  async def get_call_log():
    return {"calls": call_log, "count": len(call_log)}

  @app.delete("/_control/call_log", tags=["control"])
  async def clear_call_log():
    call_log.clear()
    return {"status": "cleared"}

  if tool_call_admission is not None:

    @app.post("/_control/tool_calls/seal", tags=["control"])
    def seal_tool_calls():
      state = tool_call_admission.seal()
      if (
          state.get("state") != "sealed"
          or state.get("active_call_count") != 0
          or state.get("integrity_error") is not None
      ):
        return JSONResponse(status_code=409, content=state)
      return state
