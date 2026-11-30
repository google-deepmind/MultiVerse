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

"""Trusted evaluator-side terminal controller for the OpenClaw boundary."""

from __future__ import annotations

import hashlib
import hmac
import itertools
import json
import re
import time
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import build_opener
from urllib.request import ProxyHandler
from urllib.request import Request

from multiverse.exceptions import HarnessSecurityError
from multiverse.harnesses.openclaw.rest_gate import DEFAULT_REQUEST_READ_TIMEOUT_SECONDS
from multiverse.harnesses.openclaw.rest_gate import DEFAULT_UPSTREAM_TIMEOUT_SECONDS

_INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
_LEASE_ID = re.compile(r"^[0-9a-f]{32}$")
_DIGEST = re.compile(r"^[0-9a-f]{64}$")
_TERMINAL_SWEEP_ID = "0" * 32
_CONTROL_TIMEOUT_SECONDS = 10.0
# HTTP timeout for the MultiVerse seal request. MultiVerse itself waits at most
# 130s for running calls, but it can answer only after a running synchronous
# tool call returns, so allow more than the gate's full drain window
# (DRAIN_DEADLINE_SECONDS: read + upstream + grace = 370s).
_MULTIVERSE_DRAIN_TIMEOUT_SECONDS = 375.0
_DRAIN_GRACE_SECONDS = 5.0
DRAIN_DEADLINE_SECONDS = (
    DEFAULT_REQUEST_READ_TIMEOUT_SECONDS
    + DEFAULT_UPSTREAM_TIMEOUT_SECONDS
    + _DRAIN_GRACE_SECONDS
)


class OpenClawTerminalSecurityError(HarnessSecurityError):
  """The OpenClaw boundary could not prove its terminal security state."""


class OpenClawTimedOutToolCallError(OpenClawTerminalSecurityError):
  """The only audit difference is tool calls the gate gave up on.

  MultiVerse started (and may have finished or still be running) calls whose
  gate admission is "unknown", which is what a gate upstream timeout records;
  every other call matches. Raised only after the descendant sweep and the
  gate seal succeeded. Callers that do not know a gate timeout happened see
  the base security error. ``gate_state`` is the sealed gate state, so the
  caller can validate its evidence before treating this as a timeout.
  """

  def __init__(self, message: str, *, gate_state: dict):
    super().__init__(message)
    self.gate_state = gate_state


# More "unknown" admissions than this are not matched against MultiVerse's
# call sets; the seal then fails closed as a security error.
_MAX_UNKNOWN_ADMISSIONS = 4


def _call_digest(call_ids) -> str:
  return hashlib.sha256("\n".join(sorted(call_ids)).encode()).hexdigest()


def _only_unknown_admissions_differ(gate: dict, multiverse: dict) -> bool:
  """Whether MultiVerse ran exactly the gate's calls plus unknown-admission ones.

  The gate's ledger records each semantic call's admission. "recorded" calls
  form the gate's audited set; "unknown" ones are calls the gate gave up on.
  MultiVerse's started set must be the recorded calls plus some unknown ones,
  and its completed set the recorded calls plus a subset of those.
  """
  ledger = gate.get("projection_ledger")
  if (
      not isinstance(ledger, dict)
      or ledger.get("evidence_status") == "evidence_overflow"
      or not isinstance(ledger.get("events"), list)
  ):
    return False
  admissions = {"recorded": set(), "unknown": set()}
  for event in ledger["events"]:
    if not isinstance(event, dict) or event.get("kind") != "admission":
      continue
    call_id = event.get("gate_call_id")
    if event.get("outcome") in admissions and isinstance(call_id, str):
      admissions[event["outcome"]].add(call_id)
  recorded, unknown = admissions["recorded"], admissions["unknown"]
  if (
      not unknown
      or len(unknown) > _MAX_UNKNOWN_ADMISSIONS
      or len(recorded) != gate.get("semantic_call_count")
      or _call_digest(recorded) != gate.get("semantic_call_digest")
  ):
    return False
  subsets = [
      set(combination)
      for size in range(len(unknown) + 1)
      for combination in itertools.combinations(sorted(unknown), size)
  ]
  for started_extra in subsets:
    if len(recorded) + len(started_extra) != multiverse.get(
        "started_call_count"
    ) or _call_digest(recorded | started_extra) != multiverse.get(
        "started_call_digest"
    ):
      continue
    for completed_extra in subsets:
      if (
          completed_extra <= started_extra
          and len(recorded) + len(completed_extra)
          == multiverse.get("completed_call_count")
          and _call_digest(recorded | completed_extra)
          == multiverse.get("completed_call_digest")
      ):
        return bool(started_extra)
  return False


def _read_key(path: str, *, label: str) -> str:
  try:
    with open(path, "rb") as file:
      key = file.read(33)
  except OSError as error:
    raise OpenClawTerminalSecurityError(
        f"OpenClaw {label} key is unavailable"
    ) from error
  if len(key) != 32:
    raise OpenClawTerminalSecurityError(
        f"OpenClaw {label} key must contain exactly 32 bytes"
    )
  return key.hex()


def _control_base_url(raw_url: str, *, label: str) -> str:
  parsed = urlsplit(raw_url)
  if (
      parsed.scheme != "http"
      or not parsed.hostname
      or parsed.username
      or parsed.password
      or parsed.query
      or parsed.fragment
      or parsed.path.rstrip("/") != "/_control"
  ):
    raise OpenClawTerminalSecurityError(
        f"OpenClaw {label} control URL is invalid"
    )
  return raw_url.rstrip("/")


def _post_json(
    *,
    base_url: str,
    path: str,
    secret_header: str,
    secret: str,
    body: dict,
    timeout: float = _CONTROL_TIMEOUT_SECONDS,
) -> tuple[int, dict]:
  request_body = json.dumps(body, separators=(",", ":")).encode()
  request = Request(
      base_url + path,
      data=request_body,
      headers={
          "Content-Type": "application/json",
          secret_header: secret,
      },
      method="POST",
  )
  opener = build_opener(ProxyHandler({}))
  try:
    response = opener.open(request, timeout=timeout)
  except HTTPError as error:
    response = error
  try:
    raw = response.read()
    status = response.status
  finally:
    response.close()
  try:
    payload = json.loads(raw)
  except (UnicodeDecodeError, json.JSONDecodeError) as error:
    raise OpenClawTerminalSecurityError(
        f"OpenClaw control {path} returned non-JSON"
    ) from error
  if not isinstance(payload, dict):
    raise OpenClawTerminalSecurityError(
        f"OpenClaw control {path} returned a non-object"
    )
  return status, payload


def _get_json(
    *,
    base_url: str,
    path: str,
    secret_header: str,
    secret: str,
    timeout: float = _CONTROL_TIMEOUT_SECONDS,
) -> tuple[int, dict]:
  request = Request(
      base_url + path,
      headers={secret_header: secret},
      method="GET",
  )
  opener = build_opener(ProxyHandler({}))
  try:
    response = opener.open(request, timeout=timeout)
  except HTTPError as error:
    response = error
  try:
    raw = response.read()
    status = response.status
  finally:
    response.close()
  try:
    payload = json.loads(raw)
  except (UnicodeDecodeError, json.JSONDecodeError) as error:
    raise OpenClawTerminalSecurityError(
        f"OpenClaw control {path} returned non-JSON"
    ) from error
  if not isinstance(payload, dict):
    raise OpenClawTerminalSecurityError(
        f"OpenClaw control {path} returned a non-object"
    )
  return status, payload


def read_projection_ledger(
    *, gate_control_url: str, gate_control_key_file: str
) -> dict:
  """Read the gate's latest immutable, lease-finalized evidence prefix."""
  gate_url = _control_base_url(gate_control_url, label="gate")
  gate_key = _read_key(gate_control_key_file, label="gate")
  status, payload = _get_json(
      base_url=gate_url,
      path="/projection-ledger",
      secret_header="X-MultiVerse-Gate-Control-Secret",
      secret=gate_key,
  )
  if status != 200:
    raise OpenClawTerminalSecurityError(
        "OpenClaw projection ledger read failed"
    )
  return payload


def read_gate_state(
    *, gate_control_url: str, gate_control_key_file: str
) -> dict | None:
  """Read the gate's live state snapshot, or None when it is unavailable."""
  gate_url = _control_base_url(gate_control_url, label="gate")
  gate_key = _read_key(gate_control_key_file, label="gate")
  status, payload = _get_json(
      base_url=gate_url,
      path="/state",
      secret_header="X-MultiVerse-Gate-Control-Secret",
      secret=gate_key,
      timeout=2,
  )
  return payload if status == 200 else None


def _pin_instance(expected: str | None, state: dict) -> str:
  instance_id = state.get("gate_instance_id")
  if not isinstance(instance_id, str) or not _INSTANCE_ID.fullmatch(
      instance_id
  ):
    raise OpenClawTerminalSecurityError(
        "OpenClaw gate returned an invalid instance identity"
    )
  if expected is not None and not hmac.compare_digest(expected, instance_id):
    raise OpenClawTerminalSecurityError(
        "OpenClaw gate instance changed before terminal sealing"
    )
  return instance_id


def quiesce_and_seal(
    *,
    gate_control_url: str,
    gate_control_key_file: str,
    cleanup_control_url: str,
    cleanup_control_key_file: str,
    multiverse_control_url: str,
    multiverse_control_token: str,
    expected_gate_instance_id: str | None = None,
) -> dict:
  """Seal MultiVerse execution plus the surrounding OpenClaw boundary."""
  gate_url = _control_base_url(gate_control_url, label="gate")
  cleanup_url = _control_base_url(cleanup_control_url, label="cleanup")
  multiverse_url = _control_base_url(multiverse_control_url, label="MultiVerse")
  gate_key = _read_key(gate_control_key_file, label="gate")
  cleanup_key = _read_key(cleanup_control_key_file, label="cleanup")
  if not isinstance(multiverse_control_token, str) or not re.fullmatch(
      r"[0-9a-f]{32}", multiverse_control_token
  ):
    raise OpenClawTerminalSecurityError(
        "OpenClaw MultiVerse control token is invalid"
    )

  def gate(path: str, body: dict) -> tuple[int, dict]:
    return _post_json(
        base_url=gate_url,
        path=path,
        secret_header="X-MultiVerse-Gate-Control-Secret",
        secret=gate_key,
        body=body,
    )

  status, state = gate("/lease/revoke-active", {})
  if status != 200:
    raise OpenClawTerminalSecurityError("OpenClaw gate revocation failed")
  gate_instance_id = _pin_instance(expected_gate_instance_id, state)
  gate_state = state.get("state")
  if gate_state == "cleanup_pending":
    lease_id = state.get("lease_id")
    if not isinstance(lease_id, str) or not _LEASE_ID.fullmatch(lease_id):
      raise OpenClawTerminalSecurityError(
          "OpenClaw gate lost its pending lease identity"
      )
    sweep_id = lease_id
  elif gate_state in {"idle", "sealed"}:
    lease_id = None
    sweep_id = _TERMINAL_SWEEP_ID
  else:
    raise OpenClawTerminalSecurityError(
        f"OpenClaw gate cannot be sealed from state {gate_state!r}"
    )

  # The proxy's HTTP lifetime is not the MultiVerse function lifetime.  Seal
  # admission inside MultiVerse and wait for its already-started handlers
  # before assertions, call-log retrieval, or DB-state capture can proceed.
  multiverse_status, multiverse_state = _post_json(
      base_url=multiverse_url,
      path="/tool_calls/seal",
      secret_header="X-Control-Token",
      secret=multiverse_control_token,
      body={},
      timeout=_MULTIVERSE_DRAIN_TIMEOUT_SECONDS,
  )
  count_fields = (
      "active_call_count",
      "started_call_count",
      "completed_call_count",
  )
  counts_valid = all(
      isinstance(multiverse_state.get(field), int)
      and not isinstance(multiverse_state.get(field), bool)
      and multiverse_state[field] >= 0
      for field in count_fields
  )
  digests_valid = all(
      isinstance(multiverse_state.get(field), str)
      and _DIGEST.fullmatch(multiverse_state[field]) is not None
      for field in ("started_call_digest", "completed_call_digest")
  )
  if (
      not isinstance(multiverse_state.get("multiverse_instance_id"), str)
      or _INSTANCE_ID.fullmatch(multiverse_state["multiverse_instance_id"])
      is None
      or not counts_valid
      or not digests_valid
      or multiverse_state.get("integrity_error") is not None
  ):
    raise OpenClawTerminalSecurityError(
        "MultiVerse did not seal and drain every admitted tool call"
    )
  drained = (
      multiverse_status == 200
      and multiverse_state.get("state") == "sealed"
      and multiverse_state.get("active_call_count") == 0
      and multiverse_state.get("started_call_count")
      == multiverse_state.get("completed_call_count")
      and multiverse_state.get("started_call_digest")
      == multiverse_state.get("completed_call_digest")
  )
  # Admission is closed ("sealing" refuses new calls), but a call outlived the
  # drain wait. Finish the sweep and gate seal before reporting it.
  undrained = (
      multiverse_status == 409
      and multiverse_state.get("state") == "sealing"
      and multiverse_state["active_call_count"] > 0
      and multiverse_state["active_call_count"]
      == multiverse_state["started_call_count"]
      - multiverse_state["completed_call_count"]
  )
  if not drained and not undrained:
    raise OpenClawTerminalSecurityError(
        "MultiVerse did not seal and drain every admitted tool call"
    )

  cleanup_status, cleanup = _post_json(
      base_url=cleanup_url,
      path="/processes/sweep",
      secret_header="X-MultiVerse-Sandbox-Cleanup-Secret",
      secret=cleanup_key,
      body={"lease_id": sweep_id},
  )
  if (
      cleanup_status != 200
      or not isinstance(cleanup, dict)
      or cleanup != {"status": "clean", "remaining_user_processes": 0}
      # bool and 0.0 compare equal to integer zero in Python. Cleanup evidence
      # is type-exact JSON, so neither may prove the process count.
      or type(cleanup["remaining_user_processes"]) is not int
  ):
    raise OpenClawTerminalSecurityError(
        "OpenClaw descendant sweep did not prove clean"
    )

  if gate_state == "cleanup_pending":
    deadline = time.monotonic() + DRAIN_DEADLINE_SECONDS
    while True:
      status, state = gate("/lease/cleanup-complete", {"lease_id": lease_id})
      _pin_instance(gate_instance_id, state)
      if status == 200 and state.get("state") == "idle":
        break
      if status != 409 or time.monotonic() >= deadline:
        raise OpenClawTerminalSecurityError(
            "OpenClaw gate did not drain accepted requests before the "
            f"{DRAIN_DEADLINE_SECONDS:g}s terminal deadline"
        )
      time.sleep(0.05)
  if gate_state != "sealed":
    status, state = gate("/seal", {})
    _pin_instance(gate_instance_id, state)
    if status != 200 or state.get("state") != "sealed":
      raise OpenClawTerminalSecurityError("OpenClaw gate terminal seal failed")
  if (
      undrained
      or state.get("semantic_call_count")
      != multiverse_state.get("completed_call_count")
      or state.get("semantic_call_digest")
      != multiverse_state.get("completed_call_digest")
  ):
    if _only_unknown_admissions_differ(state, multiverse_state):
      raise OpenClawTimedOutToolCallError(
          "MultiVerse ran tool calls the REST gate gave up on",
          gate_state=state,
      )
    raise OpenClawTerminalSecurityError(
        "MultiVerse completed-call audit does not match the REST gate"
    )
  return {
      **state,
      "multiverse_instance_id": multiverse_state.get("multiverse_instance_id"),
      "multiverse_call_count": multiverse_state.get("completed_call_count"),
      "multiverse_call_digest": multiverse_state.get("completed_call_digest"),
  }
