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

"""Tiny HTTP bridge run inside the Hermes container.

Exposes `POST /chat {"prompt": "..."}` which drives Hermes Agent via the
ACP (Agent Client Protocol) transport and returns
`{"text": "<final response>", "usage": {...}}`.

Session model: ONE `hermes acp` subprocess + ONE ACP session is held alive for
the whole life of this bridge, and every `/chat` issues `conn.prompt()` against
that same session_id. Because the harness runs a fresh container per eval task
(the shared harness lifecycle), one bridge == one task, so the
session spans exactly the task's user turns — giving true multi-turn memory
(hermes feeds the accumulated history back to the model). The connection lives
on a single persistent asyncio loop in a background thread; `/chat` handler
threads submit prompts to it via `run_coroutine_threadsafe` (a fresh
`asyncio.run()` per request cannot drive a long-lived connection). `usage` in
the `/chat` response is THIS turn's delta; GET `/usage` stays cumulative for
model-call accounting and the in-flight model-call watchdog.

The ACP transport reserves stdout for JSON-RPC framing and routes setup
and diagnostic logs to stderr (see acp_adapter/entry.py _setup_logging).
This keeps those logs separate from the agent's answer, unlike collecting
the one-shot CLI's stdout as response text.

Why a bridge: the eval container (where EndUserHarnessAgent runs) has no docker
CLI or socket access, so it can't `docker exec` into the hermes container
directly. The bridge gives us the same HTTP shape as OpenCode/OpenClaw
and keeps the eval container untouched.

Dependencies: stdlib http.server + `acp` (installed via the `[acp]`
extra on hermes-agent). Both already present inside the
`multiverse-hermes` image.
"""

from __future__ import annotations

import argparse
import asyncio
import collections
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import math
import os
import sqlite3
import stat
import subprocess
import sys
import threading
from typing import Optional
from urllib.parse import parse_qs
from urllib.parse import urlsplit
import uuid

_dispatch_admission_module = None


def _dispatch_admission():
  """Lazily import the dispatch-admission module on first use.

  Deferred so importing this file alone (the pinned-schema build-anchor
  checks below COPY this module standalone, before `multiverse_hermes_patches` is
  installed) never requires the package to be present -- only actually
  starting a Hermes session does.
  """
  global _dispatch_admission_module
  if _dispatch_admission_module is None:
    try:
      from multiverse_hermes_patches import dispatch_admission
    except ImportError:  # Host-side unit tests import the repository package.
      from multiverse.harnesses.hermes import dispatch_admission
    _dispatch_admission_module = dispatch_admission
  return _dispatch_admission_module


DEFAULT_PORT = 7102
DEFAULT_PROFILE_DIR = os.environ.get("HERMES_HOME", "/hermes_home")
DEFAULT_TIMEOUT_S = 600
EXPECTED_MODEL_CALL_TIMEOUT_S = float(
    os.environ.get("MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS", "240")
)
if (
    not math.isfinite(EXPECTED_MODEL_CALL_TIMEOUT_S)
    or EXPECTED_MODEL_CALL_TIMEOUT_S <= 0
    or EXPECTED_MODEL_CALL_TIMEOUT_S > 7200
):
  raise RuntimeError("invalid bridge-owned Hermes model-call timeout")

# How many of the agent's most recent stderr lines to retain per turn. When a
# prompt returns empty, the bridge looks only for the fixed SDK-boundary
# disposition marker; 200 lines gives ample room for retry chatter before it.
_STDERR_TAIL_LINES = 200

# Max size of a single newline-delimited ACP JSON-RPC frame read off the
# `hermes acp` subprocess stdout (asyncio StreamReader line-buffer limit). The
# asyncio default is 64KB; a frame larger than that raises a LimitOverrunError
# ("Separator is found, but chunk is longer than limit") and fails the turn.
# 128MB is far above any realistic frame (full multi-turn context + large tool
# results) and only bounds peak per-line buffering, not steady memory.
_ACP_STREAM_LIMIT = 128 * 1024 * 1024

# Curator runs are long (an LLM review pass can take several minutes). This
# separate maintenance-operation deadline prevents consolidation from hanging;
# it is not an evaluation scoring budget.
DEFAULT_CURATOR_TIMEOUT_S = 600
_MAX_DISPATCH_ADMISSION_BYTES = 16 * 1024 * 1024


class _CuratorLock:
  """Mutex shared by `/chat` and `/curator`.

  Wraps `threading.Lock` so tests can deterministically release it between
  cases without the order-dependence of `lock.locked()`. We never block on
  acquire — both endpoints try non-blocking and fail fast (503 / 409) when
  contended, because the right behaviour under contention is to surface the
  race to the caller, not to silently serialise mid-eval requests.
  """

  def __init__(self):
    self._lock = threading.Lock()

  def try_acquire(self) -> bool:
    return self._lock.acquire(blocking=False)

  def acquire(self) -> None:
    """Blocking acquire — only used by tests to simulate a held lock."""
    self._lock.acquire()

  def release(self) -> None:
    try:
      self._lock.release()
    except RuntimeError:
      # Already released (idempotent on the cleanup path).
      pass

  def release_for_test(self) -> None:
    """Force-release for test isolation. No-op when already released."""
    self.release()

  def held(self) -> bool:
    return self._lock.locked()


_curator_lock = _CuratorLock()

# ── Persistent ACP session ────────────────────────────────────────────────
#
# ONE `hermes acp` subprocess + ONE ACP session is held alive for the whole
# lifetime of this bridge (== one eval task: the harness starts a fresh Hermes
# container per sample and tears it down at task end — see common.lifecycle
# start/stop_harness_containers). Every `POST /chat` issues `conn.prompt()`
# against the SAME session_id, so Hermes threads the accumulated conversation
# history back into the model and the agent remembers prior turns. (A fresh
# subprocess + `new_session()` per /chat would start each turn with empty
# history.)
#
# Concurrency: a ClientSideConnection's receive loop, dispatcher and subprocess
# stream readers are all bound to the asyncio loop that created them — they
# cannot be driven from a fresh `asyncio.run()` per request. So we run ONE
# persistent event loop in a background thread and submit prompt coroutines to
# it with `run_coroutine_threadsafe`. The ThreadingHTTPServer keeps serving
# `/usage` and `/abort` on other handler threads while a `/chat` thread blocks
# on the prompt future (required for the real-time budget watchdog).
_session_lock = threading.Lock()  # serialize /chat (one prompt in flight)
_acp_state: dict = {
    "loop": None,  # the persistent asyncio loop (background thread)
    "thread": None,
    "proc": None,  # the single long-lived `hermes acp` subprocess
    "conn": None,  # ClientSideConnection bound to `loop`
    "client": None,  # _AccumulatingAcpClient (reused; chunks reset per turn)
    "drain_task": None,  # stderr drain task on `loop`
    "sid": None,  # the persistent session_id
    "profile_dir": None,
    # Cumulative usage snapshot at the end of the previous turn, so the /chat
    # response reports THIS turn's DELTA (the loop sums usage across step()
    # calls; the session-cumulative figure would double-count).
    "prev_usage": None,
    # THIS turn's agent stderr lines (cleared per prompt), retained only for
    # bounded operator diagnostics. Classification never reads this prose;
    # the structured terminal sideband is authoritative.
    "stderr_tail": collections.deque(maxlen=_STDERR_TAIL_LINES),
    # Private run_conversation terminal-outcome sideband. The bridge owns the
    # open descriptor; the child receives only its path + an unpredictable
    # process nonce. Reading through the original descriptor makes path
    # replacement fail closed as a missing record.
    "sideband_fd": None,
    "sideband_path": None,
    "sideband_nonce": None,
    "sideband_offset": 0,
    "next_terminal_turn_index": 0,
    "last_terminal_outcome": None,
    # Private append-only child->bridge evidence for MultiVerse calls that
    # passed Hermes policy and reached the final registry dispatch boundary.
    "dispatch_admission_fd": None,
    "dispatch_admission_path": None,
    "dispatch_admission_nonce": None,
    # Trusted child->bridge provider-call boundary pipe. The bridge owns the
    # monotonic inactivity timer and kills the whole ACP process if one call
    # stops producing ACP session updates for the configured timeout.
    "model_call_watchdog_task": None,
    # Exact-process termination signal. The trusted watchdog can kill a
    # wedged provider call while ClientSideConnection.prompt() is still
    # blocked on its response future, so _async_prompt races the generation's
    # future against ACP instead of waiting for the larger whole-turn timeout.
    "model_call_generation": None,
    "active_model_call": None,
    "model_call_deadline_failure": None,
    "model_call_watchdog_error": None,
    "model_call_turn_completions": 0,
    "model_call_current_turn_calls": 0,
    "model_call_last_turn_call_count": None,
    "model_call_completed_calls": 0,
    "proc_abort_requested": False,
}

_TERMINAL_RECORD_TYPE = "multiverse_hermes_terminal_outcome"
_TERMINAL_RECORD_VERSION = 3
_TERMINAL_RECORD_FIELDS = {
    "record_type",
    "record_version",
    "stream_nonce",
    "root_session_id",
    "agent_session_id",
    "turn_index",
    "outcome",
    "hermes_turn_exit_reason",
    "completed",
    "failed",
    "partial",
    "interrupted",
    "compression_exhausted",
    "final_response_shape",
    "response_text",
    "terminal_provider_attempt_ordinal",
    "sdk_family",
    "provider_response_type",
    "provider_response_kind",
    "provider_terminal_reason",
    "provider_has_error",
    "provider_content_present",
    "provider_context_code",
    "provider_failure",
    "mcp_failure",
    "exception_type",
}
_TERMINAL_RESPONSE_TYPES = {
    "anthropic": {
        "anthropic_message",
        "sdk_exception",
        "provider_error_response",
    },
    "google": {
        "google_chat_completion",
        "sdk_exception",
        "provider_error_response",
    },
    "openai": {
        "openai_chat_completion",
        "openai_response",
        "sdk_exception",
        "provider_error_response",
    },
}
_TERMINAL_POLICY_REASONS = {
    "anthropic": "refusal",
    "google": "content_filter",
    "openai": "content_filter",
}
_TERMINAL_NORMAL_STOP_REASONS = {
    "anthropic": "end_turn",
    "google": "stop",
    "openai": "stop",
}
_TERMINAL_TOOL_CALL_REASONS = {
    "anthropic": "tool_use",
    "google": "tool_calls",
    "openai": "tool_calls",
}
_TERMINAL_OUTPUT_LIMIT_REASONS = {
    "anthropic": "max_tokens",
    "google": "length",
    "openai": "length",
}
_TERMINAL_PROVIDER_REASONS = {
    "anthropic": {
        "end_turn",
        "max_tokens",
        "model_context_window_exceeded",
        "other",
        "refusal",
        "stop_sequence",
        "tool_use",
    },
    "google": {
        "content_filter",
        "length",
        "malformed_function_call",
        "other",
        "stop",
        "tool_calls",
    },
    "openai": {"content_filter", "length", "other", "stop", "tool_calls"},
}
_TERMINAL_HERMES_EXIT_REASONS = {
    "actionless_model_response",
    "all_retries_exhausted_no_response",
    "budget_exhausted",
    "error_near_max_iterations",
    "fallback_prior_turn_content",
    "guardrail_halt",
    "interrupted_by_user",
    "interrupted_during_api_call",
    "invalid_tool_call_retries_exhausted",
    "max_iterations_reached",
    "ollama_runtime_context_too_small",
    "other",
    "partial_stream_recovery",
    "text_response(finish_reason=content_filter)",
    "text_response(finish_reason=length)",
    "text_response(finish_reason=stop)",
    "text_response(finish_reason=tool_calls)",
    "unknown",
}

_MODEL_CALL_RECORD_TYPE = "multiverse_hermes_model_call"
_MODEL_CALL_RECORD_VERSION = 1
_MODEL_CALL_RECORD_FIELDS = {
    "record_type",
    "record_version",
    "stream_nonce",
    "event",
    "call_id",
    "provider",
    "timeout_seconds",
}
_MODEL_CALL_PROVIDERS = {"anthropic", "google", "openai"}


def _configured_openrouter_route_diagnostics() -> dict:
  """Return trusted request-route provenance for the persisted turn.

  The bridge is a separate trusted process.  It reads the same evaluator-set
  environment value as the request patch, rather than model text or Hermes'
  rendered transcript.  This attests the route *requested* from OpenRouter;
  it deliberately does not claim which serving host ultimately answered.
  """
  encoded = os.environ.get("MULTIVERSE_OPENROUTER_PROVIDER_ROUTING", "")
  if not encoded:
    return {}
  try:
    routing = json.loads(encoded)
  except (TypeError, ValueError) as error:
    raise RuntimeError(
        "invalid trusted OpenRouter provider routing diagnostics"
    ) from error
  if not isinstance(routing, dict) or not routing:
    raise RuntimeError(
        "trusted OpenRouter provider routing diagnostics must be an object"
    )
  return {
      "requested_provider": "openrouter",
      "requested_provider_routing": routing,
  }


def _ensure_loop():
  """Return the persistent background asyncio loop, starting it on first use."""
  loop = _acp_state["loop"]
  if loop is not None and loop.is_running():
    return loop
  loop = asyncio.new_event_loop()
  thread = threading.Thread(
      target=loop.run_forever, name="hermes-acp-loop", daemon=True
  )
  thread.start()
  _acp_state["loop"] = loop
  _acp_state["thread"] = thread
  return loop


def _proc_alive() -> bool:
  proc = _acp_state["proc"]
  generation = _acp_state.get("model_call_generation")
  if (
      proc is None
      or proc.returncode is not None
      or not isinstance(generation, dict)
      or generation.get("proc") is not proc
  ):
    return False
  termination_future = generation.get("termination_future")
  return isinstance(termination_future, asyncio.Future) and not (
      termination_future.done()
  )


def _signal_model_call_generation(proc, generation=None) -> bool:
  """Wake requests bound to one exact ACP process generation.

  This helper runs only on the persistent ACP event loop. Passing the captured
  generation makes a late callback from process A unable to wake process B.
  """
  current = _acp_state.get("model_call_generation")
  if (
      not isinstance(current, dict)
      or (generation is not None and current is not generation)
      or current.get("proc") is not proc
  ):
    return False
  future = current.get("termination_future")
  if not isinstance(future, asyncio.Future):
    return False
  if not future.done():
    future.set_result(None)
  return True


def _request_model_call_generation_signal(proc, generation) -> None:
  """Thread-safely wake one captured ACP process generation."""
  loop = _acp_state.get("loop")
  try:
    running_loop = asyncio.get_running_loop()
  except RuntimeError:
    running_loop = None
  if loop is not None and loop.is_running() and running_loop is not loop:
    loop.call_soon_threadsafe(_signal_model_call_generation, proc, generation)
    return
  _signal_model_call_generation(proc, generation)


def _abort_current_proc() -> bool:
  """Kill the persistent hermes subprocess, if any. Returns True if killed.

  Used by `POST /abort` (the budget watchdog). Killing the subprocess ends the
  whole session; since a budget abort terminates the task, that's correct — the
  container is torn down next.
  """
  proc = _acp_state["proc"]
  if proc is None or proc.returncode is not None:
    return False
  generation = _acp_state.get("model_call_generation")
  try:
    # Explicit /abort is a trusted bridge event, not provider evidence. Wake
    # the blocked ACP request with a protocol result; the benchmark's budget
    # watchdog retains precedence when it initiated this abort.
    _acp_state["proc_abort_requested"] = True
    if isinstance(generation, dict) and generation.get("proc") is proc:
      _cancel_model_call_inactivity_deadline(generation)
      _acp_state["model_call_watchdog_error"] = "model_call_session_aborted"
      _request_model_call_generation_signal(proc, generation)
    proc.kill()
    return True
  except Exception:  # noqa: BLE001
    return False


def _validate_model_call_record(
    candidate: object, *, expected_nonce: str
) -> Optional[dict]:
  """Validate one trusted child->bridge model-call boundary record."""
  if not isinstance(candidate, dict) or set(candidate) != (
      _MODEL_CALL_RECORD_FIELDS
  ):
    return None
  timeout = candidate.get("timeout_seconds")
  call_id = candidate.get("call_id")
  if (
      candidate.get("record_type") != _MODEL_CALL_RECORD_TYPE
      or candidate.get("record_version") != _MODEL_CALL_RECORD_VERSION
      or candidate.get("stream_nonce") != expected_nonce
      or candidate.get("event") not in {"start", "end", "turn_end"}
      or not isinstance(call_id, str)
      or len(call_id) != 32
      or any(char not in "0123456789abcdef" for char in call_id)
  ):
    return None
  if candidate["event"] == "turn_end":
    if candidate.get("provider") is not None or timeout is not None:
      return None
    return dict(candidate)
  if (
      candidate.get("provider") not in _MODEL_CALL_PROVIDERS
      or isinstance(timeout, bool)
      or not isinstance(timeout, (int, float))
      or not math.isfinite(float(timeout))
      or float(timeout) != EXPECTED_MODEL_CALL_TIMEOUT_S
  ):
    return None
  normalized = dict(candidate)
  normalized["timeout_seconds"] = float(timeout)
  return normalized


def _kill_for_model_call_watchdog(
    proc: asyncio.subprocess.Process,
    *,
    generation=None,
    failure: Optional[dict] = None,
    protocol_error: Optional[str] = None,
) -> None:
  """Record one trusted watchdog outcome, then kill the exact ACP process."""
  current_generation = _acp_state.get("model_call_generation")
  if _acp_state.get("proc") is not proc or (
      generation is not None and current_generation is not generation
  ):
    return
  if failure is not None:
    _acp_state["model_call_deadline_failure"] = dict(failure)
  if protocol_error is not None:
    _acp_state["model_call_watchdog_error"] = protocol_error
  _cancel_model_call_inactivity_deadline(current_generation)
  _signal_model_call_generation(proc, generation)
  _acp_state["active_model_call"] = None
  _acp_state["proc_abort_requested"] = True
  if proc.returncode is None:
    try:
      # This is an OS-level process kill owned by the bridge, not an SDK
      # close. A wedged provider thread cannot delay or ignore it.
      proc.kill()
    except ProcessLookupError:
      pass


def _cancel_model_call_inactivity_deadline(generation) -> None:
  """Cancel and invalidate one generation's current inactivity timer."""
  if not isinstance(generation, dict):
    return
  handle = generation.get("model_call_deadline_handle")
  cancel = getattr(handle, "cancel", None)
  if callable(cancel):
    cancel()
  generation["model_call_deadline_handle"] = None
  generation["model_call_deadline_epoch"] = (
      int(generation.get("model_call_deadline_epoch", 0)) + 1
  )


def _arm_model_call_inactivity_deadline(
    proc: asyncio.subprocess.Process, generation, call: dict
) -> bool:
  """Start a fresh silence window for one exact active provider call."""
  active = _acp_state.get("active_model_call")
  if (
      _acp_state.get("proc") is not proc
      or _acp_state.get("model_call_generation") is not generation
      or _acp_state.get("proc_abort_requested")
      or not isinstance(generation, dict)
      or generation.get("proc") is not proc
      or not isinstance(active, dict)
      or active.get("call_id") != call.get("call_id")
  ):
    return False
  _cancel_model_call_inactivity_deadline(generation)
  epoch = int(generation["model_call_deadline_epoch"])
  generation[
      "model_call_deadline_handle"
  ] = asyncio.get_running_loop().call_later(
      EXPECTED_MODEL_CALL_TIMEOUT_S,
      _expire_model_call,
      proc,
      generation,
      call,
      epoch,
  )
  return True


def _note_model_call_progress(proc, generation) -> bool:
  """Reset silence only for an update from the exact live ACP generation."""
  active = _acp_state.get("active_model_call")
  if not isinstance(active, dict):
    return False
  return _arm_model_call_inactivity_deadline(proc, generation, active)


def _expire_model_call(
    proc: asyncio.subprocess.Process,
    generation,
    call: dict,
    deadline_epoch: Optional[int] = None,
) -> None:
  active = _acp_state.get("active_model_call")
  if (
      _acp_state.get("proc") is not proc
      or _acp_state.get("model_call_generation") is not generation
      or _acp_state.get("proc_abort_requested")
      or (
          deadline_epoch is not None
          and (
              not isinstance(generation, dict)
              or generation.get("model_call_deadline_epoch") != deadline_epoch
          )
      )
      or not isinstance(active, dict)
      or active.get("call_id") != call.get("call_id")
  ):
    return
  if isinstance(generation, dict):
    generation["model_call_deadline_handle"] = None
  _kill_for_model_call_watchdog(
      proc,
      generation=generation,
      failure={
          "disposition": "transient_infra",
          "error_kind": "timeout",
          "http_status": 408,
          "provider": call["provider"],
          "phase": "model_call",
      },
  )


async def _watch_model_call_events(
    proc: asyncio.subprocess.Process,
    generation,
    read_fd: int,
    expected_nonce: str,
) -> None:
  """Arm/cancel the bridge-owned inactivity deadline from trusted events."""
  reader = asyncio.StreamReader(limit=64 * 1024)
  protocol = asyncio.StreamReaderProtocol(reader)
  read_file = os.fdopen(read_fd, "rb", buffering=0)
  transport = None
  try:
    loop = asyncio.get_running_loop()
    transport, _ = await loop.connect_read_pipe(lambda: protocol, read_file)
    while True:
      line = await reader.readline()
      if not line:
        if (
            _acp_state.get("proc") is proc
            and _acp_state.get("model_call_generation") is generation
            and not _acp_state.get("proc_abort_requested")
        ):
          _kill_for_model_call_watchdog(
              proc,
              generation=generation,
              protocol_error="model_call_watchdog_unexpected_eof",
          )
        return
      if len(line) > 4096 or not line.endswith(b"\n"):
        _kill_for_model_call_watchdog(
            proc,
            generation=generation,
            protocol_error="model_call_watchdog_record_malformed",
        )
        return
      try:
        candidate = json.loads(line.decode("utf-8"))
      except (UnicodeDecodeError, ValueError):
        candidate = None
      record = _validate_model_call_record(
          candidate, expected_nonce=expected_nonce
      )
      if record is None:
        _kill_for_model_call_watchdog(
            proc,
            generation=generation,
            protocol_error="model_call_watchdog_record_malformed",
        )
        return
      if (
          _acp_state.get("proc") is not proc
          or _acp_state.get("model_call_generation") is not generation
      ):
        return

      active = _acp_state.get("active_model_call")
      if record["event"] == "turn_end":
        if isinstance(active, dict):
          _kill_for_model_call_watchdog(
              proc,
              generation=generation,
              protocol_error="model_call_watchdog_turn_ended_active",
          )
          return
        _acp_state["model_call_last_turn_call_count"] = int(
            _acp_state.get("model_call_current_turn_calls", 0)
        )
        _acp_state["model_call_current_turn_calls"] = 0
        _acp_state["model_call_turn_completions"] = (
            int(_acp_state.get("model_call_turn_completions", 0)) + 1
        )
        continue
      if record["event"] == "start":
        if isinstance(active, dict):
          _kill_for_model_call_watchdog(
              proc,
              generation=generation,
              protocol_error="model_call_watchdog_overlap",
          )
          return
        _acp_state["active_model_call"] = record
        if not _arm_model_call_inactivity_deadline(proc, generation, record):
          return
        continue

      if (
          not isinstance(active, dict)
          or active.get("call_id") != record["call_id"]
          or active.get("provider") != record["provider"]
          or active.get("timeout_seconds") != record["timeout_seconds"]
      ):
        _kill_for_model_call_watchdog(
            proc,
            generation=generation,
            protocol_error="model_call_watchdog_end_mismatch",
        )
        return
      _cancel_model_call_inactivity_deadline(generation)
      _acp_state["active_model_call"] = None
      _acp_state["model_call_current_turn_calls"] = (
          int(_acp_state.get("model_call_current_turn_calls", 0)) + 1
      )
      _acp_state["model_call_completed_calls"] = (
          int(_acp_state.get("model_call_completed_calls", 0)) + 1
      )
  except asyncio.CancelledError:
    raise
  except Exception:  # noqa: BLE001 — trusted channel itself failed
    _kill_for_model_call_watchdog(
        proc,
        generation=generation,
        protocol_error="model_call_watchdog_unavailable",
    )
  finally:
    _cancel_model_call_inactivity_deadline(generation)
    if (
        _acp_state.get("proc") is proc
        and _acp_state.get("model_call_generation") is generation
    ):
      _acp_state["active_model_call"] = None
    if transport is not None:
      transport.close()
    else:
      read_file.close()


_BRIDGE_DISPOSITION_PREFIX = "multiverse_trusted_provider_disposition_v1:"


def _parse_bridge_provider_disposition(stderr_msg: str) -> Optional[dict]:
  if not stderr_msg.startswith(_BRIDGE_DISPOSITION_PREFIX):
    return None
  try:
    payload = json.loads(stderr_msg[len(_BRIDGE_DISPOSITION_PREFIX) :])
  except (TypeError, ValueError):
    return None
  if not isinstance(payload, dict) or set(payload) != {
      "disposition",
      "error_kind",
      "http_status",
      "phase",
      "provider",
  }:
    return None
  provider = payload.get("provider")
  disposition = payload.get("disposition")
  kind = payload.get("error_kind")
  status = payload.get("http_status")
  if (
      payload.get("phase") != "model_call"
      or provider not in {"anthropic", "google", "openai"}
      or isinstance(status, bool)
      or not isinstance(status, int)
      or not (
          (
              disposition == "transient_infra"
              and (
                  (kind == "rate_limit" and status == 429)
                  or (kind == "timeout" and status == 408)
                  or (kind == "connection" and status == 503)
                  or (kind == "upstream_5xx" and 500 <= status <= 599)
              )
          )
          or (
              disposition == "setup_infra"
              and kind == "auth"
              and status in {400, 401, 403}
          )
      )
  ):
    return None
  return payload


def _consume_model_call_watchdog_outcome() -> Optional[tuple[int, str, str]]:
  """Consume one trusted deadline/protocol result before generic ACP errors."""
  failure = _acp_state.get("model_call_deadline_failure")
  protocol_error = _acp_state.get("model_call_watchdog_error")
  _acp_state["model_call_deadline_failure"] = None
  _acp_state["model_call_watchdog_error"] = None
  if isinstance(failure, dict):
    encoded = _BRIDGE_DISPOSITION_PREFIX + json.dumps(
        failure, sort_keys=True, separators=(",", ":")
    )
    if _parse_bridge_provider_disposition(encoded) is None:
      return 3, "", "model_call_watchdog_failure_malformed"
    return 1, "", encoded
  if isinstance(protocol_error, str) and protocol_error:
    return 3, "", protocol_error
  return None


def _close_terminal_sideband() -> None:
  """Close and unlink the bridge-owned sideband from a previous ACP process."""
  fd = _acp_state.get("sideband_fd")
  path = _acp_state.get("sideband_path")
  _acp_state.update({
      "sideband_fd": None,
      "sideband_path": None,
      "sideband_nonce": None,
      "sideband_offset": 0,
      "next_terminal_turn_index": 0,
      "last_terminal_outcome": None,
  })
  if isinstance(fd, int):
    try:
      os.close(fd)
    except OSError:
      pass
  if isinstance(path, str) and path:
    try:
      os.unlink(path)
    except FileNotFoundError:
      pass
    except OSError:
      # The old descriptor is already closed and will not be trusted again.
      pass


def _create_terminal_sideband(profile_dir: str) -> tuple[int, str, str]:
  """Create a private append-only-by-child terminal record target."""
  _close_terminal_sideband()
  nonce = uuid.uuid4().hex
  path = os.path.join(profile_dir, f".multiverse-terminal-{nonce}.jsonl")
  flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  fd = os.open(path, flags, 0o600)
  info = os.fstat(fd)
  if (
      not stat.S_ISREG(info.st_mode)
      or info.st_uid != os.geteuid()
      or info.st_mode & 0o077
  ):
    os.close(fd)
    raise RuntimeError("unsafe Hermes terminal sideband")
  return fd, path, nonce


def _close_dispatch_admission() -> None:
  """Close and unlink a retired ACP process's admission ledger."""
  fd = _acp_state.get("dispatch_admission_fd")
  path = _acp_state.get("dispatch_admission_path")
  _acp_state.update({
      "dispatch_admission_fd": None,
      "dispatch_admission_path": None,
      "dispatch_admission_nonce": None,
  })
  if isinstance(fd, int):
    try:
      os.close(fd)
    except OSError:
      pass
  if isinstance(path, str) and path:
    try:
      os.unlink(path)
    except FileNotFoundError:
      pass
    except OSError:
      pass


def _create_dispatch_admission(profile_dir: str) -> tuple[int, str, str]:
  """Create a private append-only-by-child dispatch ledger target."""
  _close_dispatch_admission()
  nonce = uuid.uuid4().hex
  path = os.path.join(
      profile_dir, f".multiverse-dispatch-admission-{nonce}.jsonl"
  )
  flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC
  if hasattr(os, "O_NOFOLLOW"):
    flags |= os.O_NOFOLLOW
  fd = os.open(path, flags, 0o600)
  info = os.fstat(fd)
  if (
      not stat.S_ISREG(info.st_mode)
      or info.st_uid != os.geteuid()
      or stat.S_IMODE(info.st_mode) != 0o600
  ):
    os.close(fd)
    raise RuntimeError("unsafe Hermes dispatch-admission ledger")
  return fd, path, nonce


def _read_dispatch_admissions() -> tuple[list[dict] | None, str | None]:
  """Read and validate the current process's bounded ledger via its open FD."""
  fd = _acp_state.get("dispatch_admission_fd")
  nonce = _acp_state.get("dispatch_admission_nonce")
  if not isinstance(fd, int) or not isinstance(nonce, str) or not nonce:
    return None, None
  try:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) != 0o600
        or info.st_size < 0
        or info.st_size > _MAX_DISPATCH_ADMISSION_BYTES
    ):
      return None, "native_trace_admission_ledger_unsafe"
    raw = os.pread(fd, info.st_size, 0)
  except OSError:
    return None, "native_trace_admission_ledger_unreadable"
  if len(raw) != info.st_size or (raw and not raw.endswith(b"\n")):
    return None, "native_trace_admission_ledger_incomplete"

  module = _dispatch_admission()
  records = []
  for line in raw.splitlines():
    if not line or len(line) > module.MAX_RECORD_BYTES:
      return None, "native_trace_admission_record_malformed"
    try:
      candidate = json.loads(line.decode("utf-8"))
    except (UnicodeError, ValueError):
      return None, "native_trace_admission_record_malformed"
    record = module.validate_record(candidate, expected_nonce=nonce)
    if record is None:
      return None, "native_trace_admission_record_malformed"
    records.append(record)
  return records, None


def _validated_terminal_provider_failure(candidate: object) -> Optional[dict]:
  if not isinstance(candidate, dict) or set(candidate) != {
      "disposition",
      "error_kind",
      "http_status",
      "provider",
  }:
    return None
  encoded = _BRIDGE_DISPOSITION_PREFIX + json.dumps({
      **candidate,
      "phase": "model_call",
  })
  parsed = _parse_bridge_provider_disposition(encoded)
  if parsed is None:
    return None
  parsed.pop("phase", None)
  return parsed


def _validated_terminal_mcp_failure(candidate: object) -> Optional[dict]:
  """Accept only the fixed enum emitted by the pinned MCP handler hooks."""
  if (
      not isinstance(candidate, dict)
      or set(candidate) != {"kind"}
      or candidate.get("kind")
      not in {"timeout", "connection", "auth", "unknown"}
  ):
    return None
  return dict(candidate)


def _terminal_provider_fields_are_valid(candidate: dict) -> bool:
  ordinal = candidate.get("terminal_provider_attempt_ordinal")
  sdk_family = candidate.get("sdk_family")
  provider_fields = (
      "provider_response_type",
      "provider_response_kind",
      "provider_terminal_reason",
      "provider_has_error",
      "provider_content_present",
      "provider_context_code",
      "provider_failure",
  )
  if ordinal is None:
    return sdk_family is None and all(
        candidate.get(field) is None for field in provider_fields
    )
  if (
      isinstance(ordinal, bool)
      or not isinstance(ordinal, int)
      or ordinal < 0
      or sdk_family not in _TERMINAL_RESPONSE_TYPES
      or candidate.get("provider_response_type")
      not in _TERMINAL_RESPONSE_TYPES[sdk_family]
      or candidate.get("provider_response_kind")
      not in {
          "text_stop",
          "empty_stop",
          "malformed_tool_call",
          "tool_call",
          "policy",
          "provider_error",
          "unknown",
      }
      or not isinstance(candidate.get("provider_has_error"), bool)
      or (
          candidate.get("provider_content_present") is not None
          and not isinstance(candidate.get("provider_content_present"), bool)
      )
      or (
          candidate.get("provider_terminal_reason") is not None
          and candidate.get("provider_terminal_reason")
          not in _TERMINAL_PROVIDER_REASONS[sdk_family]
      )
      or (
          candidate.get("provider_context_code") is not None
          and candidate.get("provider_context_code")
          not in {
              "CONTEXT_LENGTH_EXCEEDED",
              "CONTEXT_WINDOW_EXCEEDED",
              "MAX_TOKENS_EXCEEDED",
              "PROMPT_TOO_LARGE",
          }
      )
  ):
    return False
  kind = candidate["provider_response_kind"]
  has_error = candidate["provider_has_error"]
  failure = candidate.get("provider_failure")
  if kind == "provider_error":
    return (
        has_error
        and candidate.get("provider_response_type")
        in {"sdk_exception", "provider_error_response"}
        and candidate.get("provider_content_present") is None
        and candidate.get("provider_terminal_reason") is None
        and (
            failure is None
            or (
                _validated_terminal_provider_failure(failure) is not None
                and failure.get("provider") == sdk_family
            )
        )
    )
  return (
      not has_error
      and failure is None
      and candidate.get("provider_context_code") is None
      and candidate.get("provider_response_type")
      not in {"sdk_exception", "provider_error_response"}
  )


def _terminal_normal_flags(candidate: dict) -> bool:
  return (
      candidate["completed"]
      and not candidate["failed"]
      and not candidate["partial"]
      and not candidate["interrupted"]
  )


def _terminal_failed_flags(candidate: dict) -> bool:
  return (
      not candidate["completed"]
      and candidate["failed"]
      and not candidate["partial"]
      and not candidate["interrupted"]
  )


def _expected_terminal_return_outcome(candidate: dict) -> str:
  """Rebuild the producer label from the finite V3 evidence table."""
  if _validated_terminal_mcp_failure(candidate.get("mcp_failure")) is not None:
    return "mcp_transport_failure"

  ordinal = candidate.get("terminal_provider_attempt_ordinal")
  if ordinal is None:
    if (
        candidate["compression_exhausted"]
        and _terminal_failed_flags(candidate)
        and candidate["final_response_shape"] != "unknown"
    ):
      return "model_context_window"
    return "execution_error"

  reason = candidate.get("hermes_turn_exit_reason")
  kind = candidate.get("provider_response_kind")
  sdk_family = candidate.get("sdk_family")
  provider_reason = candidate.get("provider_terminal_reason")
  shape = candidate.get("final_response_shape")
  provider_failure = candidate.get("provider_failure")

  policy = (
      kind == "policy"
      and candidate.get("provider_has_error") is False
      and _TERMINAL_POLICY_REASONS.get(sdk_family) == provider_reason
      and provider_failure is None
  )
  if policy and _terminal_normal_flags(candidate):
    if (
        reason == "text_response(finish_reason=content_filter)"
        and candidate.get("provider_content_present") is True
        and shape == "nonempty"
    ) or (
        reason == "actionless_model_response"
        and candidate.get("provider_content_present") is False
        and shape in {"empty", "multiverse_empty_sentinel"}
    ):
      return "provider_policy"
  failed_anthropic_refusal = (
      policy
      and sdk_family == "anthropic"
      and candidate.get("provider_response_type") == "anthropic_message"
      and candidate.get("provider_content_present") is False
      and reason is None
      and shape == "none"
      and _terminal_failed_flags(candidate)
  )
  if failed_anthropic_refusal:
    return "provider_policy"

  output_limit = (
      kind == "unknown"
      and candidate.get("provider_has_error") is False
      and _TERMINAL_OUTPUT_LIMIT_REASONS.get(sdk_family) == provider_reason
      and provider_failure is None
      and candidate.get("provider_context_code") is None
      and reason is None
      and shape in {"none", "nonempty"}
      and (
          _terminal_failed_flags(candidate)
          or (
              not candidate["completed"]
              and not candidate["failed"]
              and candidate["partial"]
              and not candidate["interrupted"]
          )
      )
  )
  if output_limit:
    return "model_output_limit"

  infra_shape = _terminal_failed_flags(candidate) or (
      reason == "all_retries_exhausted_no_response"
      and not candidate["completed"]
      and not candidate["failed"]
      and not candidate["partial"]
      and not candidate["interrupted"]
  )
  if (
      kind == "provider_error"
      and candidate.get("provider_has_error") is True
      and _validated_terminal_provider_failure(provider_failure) is not None
      and infra_shape
      and shape != "unknown"
  ):
    return "provider_failure"

  if (
      kind == "provider_error"
      and candidate.get("provider_has_error") is True
      and candidate.get("provider_context_code") is not None
      and provider_failure is None
      and _terminal_failed_flags(candidate)
      and shape != "unknown"
  ):
    return "model_context_window"

  if (
      kind == "text_stop"
      and candidate.get("provider_has_error") is False
      and _TERMINAL_NORMAL_STOP_REASONS.get(sdk_family) == provider_reason
      and candidate.get("provider_content_present") is True
      and reason == "text_response(finish_reason=stop)"
      and shape == "nonempty"
      and _terminal_normal_flags(candidate)
  ):
    return "model_response"

  empty_stop = (
      kind == "empty_stop"
      and candidate.get("provider_has_error") is False
      and _TERMINAL_NORMAL_STOP_REASONS.get(sdk_family) == provider_reason
      and candidate.get("provider_content_present") is False
      and _terminal_normal_flags(candidate)
  )
  if empty_stop and (
      (reason == "text_response(finish_reason=stop)" and shape == "empty")
      or (
          reason == "actionless_model_response"
          and shape == "multiverse_empty_sentinel"
      )
  ):
    return "model_malformed"

  if (
      kind == "malformed_tool_call"
      and sdk_family == "google"
      and candidate.get("provider_response_type") == "google_chat_completion"
      and candidate.get("provider_has_error") is False
      and provider_reason == "malformed_function_call"
      and provider_failure is None
      and candidate.get("provider_context_code") is None
      and (
          (
              candidate.get("provider_content_present") is False
              and reason == "actionless_model_response"
              and shape == "multiverse_empty_sentinel"
          )
          or (
              candidate.get("provider_content_present") is True
              and reason == "other"
              and shape == "nonempty"
          )
      )
      and _terminal_normal_flags(candidate)
  ):
    return "model_malformed"

  if (
      kind == "tool_call"
      and candidate.get("provider_has_error") is False
      and _TERMINAL_TOOL_CALL_REASONS.get(sdk_family) == provider_reason
      and reason == "invalid_tool_call_retries_exhausted"
      and not candidate["completed"]
      and not candidate["failed"]
      and candidate["partial"]
      and not candidate["interrupted"]
      and shape == "none"
  ):
    return "model_malformed"
  return "execution_error"


def _validate_terminal_record(
    candidate: object,
    *,
    expected_nonce: str,
    expected_root_session_id: str,
    expected_turn_index: int,
) -> Optional[dict]:
  """Validate V3 fields and independently rebuild the terminal label."""
  if not isinstance(candidate, dict) or set(candidate) != (
      _TERMINAL_RECORD_FIELDS
  ):
    return None
  if (
      candidate.get("record_type") != _TERMINAL_RECORD_TYPE
      or candidate.get("record_version") != _TERMINAL_RECORD_VERSION
      or candidate.get("stream_nonce") != expected_nonce
      or candidate.get("root_session_id") != expected_root_session_id
      or not isinstance(candidate.get("agent_session_id"), str)
      or not candidate.get("agent_session_id")
      or isinstance(candidate.get("turn_index"), bool)
      or candidate.get("turn_index") != expected_turn_index
      or not isinstance(candidate.get("completed"), bool)
      or not isinstance(candidate.get("failed"), bool)
      or not isinstance(candidate.get("partial"), bool)
      or not isinstance(candidate.get("interrupted"), bool)
      or not isinstance(candidate.get("compression_exhausted"), bool)
      or candidate.get("final_response_shape")
      not in {
          "none",
          "empty",
          "multiverse_empty_sentinel",
          "nonempty",
          "unknown",
      }
      or (
          candidate.get("hermes_turn_exit_reason") is not None
          and candidate.get("hermes_turn_exit_reason")
          not in _TERMINAL_HERMES_EXIT_REASONS
      )
      or (
          candidate.get("response_text") is not None
          and not isinstance(candidate.get("response_text"), str)
      )
      or (
          candidate.get("exception_type") is not None
          and (
              not isinstance(candidate.get("exception_type"), str)
              or not candidate.get("exception_type")
              or len(candidate["exception_type"]) > 256
          )
      )
  ):
    return None
  if not _terminal_provider_fields_are_valid(candidate):
    return None

  exception_type = candidate.get("exception_type")
  if exception_type is not None:
    if not (
        not candidate["completed"]
        and candidate["failed"]
        and not candidate["partial"]
        and not candidate["interrupted"]
        and not candidate["compression_exhausted"]
        and candidate["final_response_shape"] == "none"
    ):
      return None
    if candidate.get("hermes_turn_exit_reason") is not None:
      return None
    if (
        _validated_terminal_mcp_failure(candidate.get("mcp_failure"))
        is not None
    ):
      expected = "mcp_transport_failure"
    elif (
        candidate.get("provider_response_kind") == "provider_error"
        and candidate.get("provider_response_type") == "sdk_exception"
        and _validated_terminal_provider_failure(
            candidate.get("provider_failure")
        )
        is not None
    ):
      expected = "provider_failure"
    else:
      expected = "harness_failure"
  else:
    expected = _expected_terminal_return_outcome(candidate)

  response_text = candidate.get("response_text")
  if expected == "model_response":
    text_valid = (
        isinstance(response_text, str)
        and bool(response_text.strip())
        and candidate.get("final_response_shape") == "nonempty"
    )
  else:
    text_valid = response_text is None
  mcp_valid = (
      _validated_terminal_mcp_failure(candidate.get("mcp_failure")) is not None
      if expected == "mcp_transport_failure"
      else candidate.get("mcp_failure") is None
  )
  return (
      dict(candidate)
      if candidate.get("outcome") == expected and text_valid and mcp_valid
      else None
  )


def _read_terminal_record(
    profile_dir: str,
    *,
    expected_root_session_id: str,
) -> tuple[Optional[dict], str]:
  """Consume exactly one terminal record for the completed ACP prompt.

  The bridge keeps the parsed outcome in memory, not the model-authored final
  text on disk.  Once the child has returned (and therefore closed its append
  write), truncate the private stream through the descriptor we created.  This
  also prevents a later turn from being accepted by accidentally re-reading an
  earlier record.
  """
  fd = _acp_state.get("sideband_fd")
  nonce = _acp_state.get("sideband_nonce")
  offset = _acp_state.get("sideband_offset")
  expected_index = _acp_state.get("next_terminal_turn_index")
  if (
      not isinstance(fd, int)
      or not isinstance(nonce, str)
      or not nonce
      or isinstance(offset, bool)
      or not isinstance(offset, int)
      or isinstance(expected_index, bool)
      or not isinstance(expected_index, int)
  ):
    return None, "terminal_sideband_not_initialized"
  try:
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or info.st_mode & 0o077
        or info.st_size < offset
    ):
      return None, "terminal_sideband_target_invalid"
    data = os.pread(fd, info.st_size - offset, offset)
    os.ftruncate(fd, 0)
    os.fsync(fd)
  except OSError:
    return None, "terminal_sideband_unreadable"
  _acp_state["sideband_offset"] = 0
  if not data or not data.endswith(b"\n"):
    return None, "terminal_sideband_record_missing"
  try:
    candidates = [
        json.loads(line) for line in data.decode("utf-8").splitlines()
    ]
  except (UnicodeDecodeError, ValueError):
    return None, "terminal_sideband_record_malformed"

  # One ACP prompt owns one top-level run_conversation call. Extra records are
  # ambiguous even if they came from an internal background helper, so fail
  # closed instead of guessing which invocation produced the final answer.
  if len(candidates) != 1:
    return None, "terminal_sideband_record_count_invalid"
  validated = _validate_terminal_record(
      candidates[0],
      expected_nonce=nonce,
      expected_root_session_id=expected_root_session_id,
      expected_turn_index=expected_index,
  )
  if validated is None:
    return None, "terminal_sideband_record_malformed"

  lineage, lineage_error = _read_session_lineage(
      profile_dir, expected_root_session_id
  )
  if lineage_error is not None:
    return None, lineage_error
  if validated["agent_session_id"] != lineage[-1]:
    return None, "terminal_sideband_session_mismatch"
  _acp_state["next_terminal_turn_index"] = expected_index + 1
  return validated, ""


# Hermes persists per-session usage natively in `$HERMES_HOME/state.db`.
# Schema (relevant columns): id, started_at, ended_at, message_count,
# tool_call_count, input_tokens, output_tokens, reasoning_tokens,
# cache_read_tokens, cache_write_tokens, api_call_count. Verified empirically
# against hermes-agent 0.14.x AND the git@023149f6 pin (schema unchanged across
# the 0.15.x → main bump).
#
# NOTE: Hermes records `input_tokens` as the non-cached prompt tokens only —
# `input_tokens = prompt_total - cache_read_tokens - cache_write_tokens` (see
# the vendored agent/usage_pricing.py). For usage/cost reporting we want the
# full prompt size regardless of provider caching, so we read the cache columns
# too and add them back.
def _session_lineage_from_connection(
    conn: sqlite3.Connection, root_session_id: str
) -> tuple[list[str], Optional[str]]:
  """Resolve only a proven root -> compression-continuation chain.

  Hermes also uses ``parent_session_id`` for subagents and forks. A child is a
  continuation only when its parent ended specifically for ``compression``
  and the child started after that boundary. Ambiguous/cyclic lineages fail
  closed instead of selecting whichever session happened to start newest.
  """
  lineage = [root_session_id]
  seen = {root_session_id}
  current = root_session_id
  expected_parent = None
  while True:
    try:
      row = conn.execute(
          "SELECT id, parent_session_id, started_at, ended_at, end_reason"
          " FROM sessions WHERE id = ?",
          (current,),
      ).fetchone()
    except sqlite3.Error:
      return [], "native_trace_lineage_unavailable"
    if row is None:
      return [], "native_trace_root_session_missing"
    sid, parent, started_at, ended_at, end_reason = row
    if (
        sid != current
        or parent != expected_parent
        or isinstance(started_at, bool)
        or not isinstance(started_at, (int, float))
    ):
      return [], "native_trace_lineage_malformed"
    if end_reason != "compression":
      break
    boundary = ended_at
    if boundary is None:
      return [], "native_trace_lineage_malformed"
    try:
      boundary = float(boundary)
      child_rows = conn.execute(
          "SELECT id, started_at FROM sessions WHERE parent_session_id = ?",
          (current,),
      ).fetchall()
      candidates = [
          child_sid
          for child_sid, child_started in child_rows
          if (
              isinstance(child_sid, str)
              and child_sid
              and not isinstance(child_started, bool)
              and isinstance(child_started, (int, float))
              and float(child_started) >= boundary
          )
      ]
    except (sqlite3.Error, TypeError, ValueError):
      return [], "native_trace_lineage_unavailable"
    if len(candidates) != 1:
      return [], "native_trace_compression_lineage_ambiguous"
    child = candidates[0]
    if child in seen:
      return [], "native_trace_lineage_malformed"
    seen.add(child)
    lineage.append(child)
    expected_parent = current
    current = child
  return lineage, None


def _read_session_lineage(
    profile_dir: str, root_session_id: str
) -> tuple[list[str], Optional[str]]:
  db_path = os.path.join(profile_dir, "state.db")
  if not os.path.exists(db_path):
    return [], "native_trace_db_missing"
  try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
      return _session_lineage_from_connection(conn, root_session_id)
    finally:
      conn.close()
  except sqlite3.Error:
    return [], "native_trace_db_unreadable"


def _empty_usage() -> dict:
  return {
      "input_tokens": 0,
      "output_tokens": 0,
      "reasoning_tokens": 0,
      "cache_read_tokens": 0,
      "cache_write_tokens": 0,
      "uncached_input_tokens": 0,
      "api_call_count": 0,
      "tool_call_count": 0,
      "message_count": 0,
      "total_tokens": 0,
      "model_calls": 0,
  }


def _read_latest_usage(
    profile_dir: str, root_session_id: Optional[str] = None
) -> dict:
  """Read usage only from the active ACP root's compression lineage.

  Returns the zero-shaped dict when the DB is missing / unreadable so the
  bridge never fails the /chat response just because we couldn't grab usage.
  """
  db_path = os.path.join(profile_dir, "state.db")
  if not os.path.exists(db_path):
    return _empty_usage()
  try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
      root = root_session_id or _acp_state.get("sid")
      if not isinstance(root, str) or not root:
        row = conn.execute(
            "SELECT id FROM sessions ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        root = row[0] if row else None
      if not isinstance(root, str) or not root:
        return _empty_usage()
      lineage, lineage_error = _session_lineage_from_connection(conn, root)
      if lineage_error is not None:
        return _empty_usage()
      placeholders = ",".join("?" for _ in lineage)
      rows = conn.execute(
          "SELECT id, input_tokens, output_tokens, reasoning_tokens,"
          " api_call_count, tool_call_count, message_count,"
          " cache_read_tokens, cache_write_tokens FROM sessions"
          f" WHERE id IN ({placeholders})",
          lineage,
      ).fetchall()
    finally:
      conn.close()
  except sqlite3.Error:
    return _empty_usage()
  if not rows:
    return _empty_usage()
  by_id = {row[0]: row[1:] for row in rows}
  if set(by_id) != set(lineage):
    return _empty_usage()
  sums = [0] * 8
  for sid in lineage:
    values = [int(v or 0) for v in by_id[sid]]
    for index in (0, 1, 2, 3, 6, 7):
      sums[index] += values[index]
  # ACP atomically rewrites the root row with the canonical conversation
  # history after every prompt. Child rows can contain the same messages, so
  # message/tool counts come from the root only while provider usage is summed
  # across the compression chain.
  root_values = [int(v or 0) for v in by_id[lineage[0]]]
  sums[4] = root_values[4]
  sums[5] = root_values[5]
  in_t, out_t, reason_t, api_n, tool_n, msg_n, cache_r, cache_w = sums
  # FULL prompt input = non-cached input + cached (read + write). We report
  # this as `input_tokens` so the budget counts the real prompt size whether or
  # not the provider served part of it from cache. `uncached_input_tokens`
  # keeps the raw non-cached figure for reference / cost. Reasoning tokens fold
  # into output (same shape as OpenCode's usage block).
  full_input = in_t + cache_r + cache_w
  return {
      "input_tokens": full_input,
      "output_tokens": out_t + reason_t,
      "reasoning_tokens": reason_t,
      "cache_read_tokens": cache_r,
      "cache_write_tokens": cache_w,
      "uncached_input_tokens": in_t,
      "api_call_count": api_n,
      "tool_call_count": tool_n,
      "message_count": msg_n,
      "total_tokens": full_input + out_t + reason_t,
      "model_calls": api_n,
  }


def _read_profile_usage_total(profile_dir: str) -> tuple[dict | None, str]:
  """Read raw provider usage across every session in one Hermes profile.

  Curator runs use their own session rather than the active ACP session.  A
  profile-wide snapshot before and after ``hermes curator run`` is therefore
  the only Hermes-owned accounting boundary that includes the curator call
  without guessing which newly-created session belongs to it.  The curator
  mutex prevents a chat or second curator from mutating the profile between
  the two snapshots.
  """
  db_path = os.path.join(profile_dir, "state.db")
  if not os.path.exists(db_path):
    return _empty_usage(), ""
  try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
      row = conn.execute(
          "SELECT COALESCE(SUM(input_tokens), 0),"
          " COALESCE(SUM(output_tokens), 0),"
          " COALESCE(SUM(reasoning_tokens), 0),"
          " COALESCE(SUM(cache_read_tokens), 0),"
          " COALESCE(SUM(cache_write_tokens), 0),"
          " COALESCE(SUM(api_call_count), 0),"
          " COALESCE(SUM(tool_call_count), 0),"
          " COALESCE(SUM(message_count), 0) FROM sessions"
      ).fetchone()
    finally:
      conn.close()
  except sqlite3.Error:
    return None, "state_db_unreadable"
  if row is None or len(row) != 8:
    return None, "state_db_usage_missing"
  try:
    values = [int(value or 0) for value in row]
  except (TypeError, ValueError):
    return None, "state_db_usage_malformed"
  if any(value < 0 for value in values):
    return None, "state_db_usage_malformed"
  in_t, out_t, reason_t, cache_r, cache_w, api_n, tool_n, msg_n = values
  full_input = in_t + cache_r + cache_w
  return {
      "input_tokens": full_input,
      "output_tokens": out_t + reason_t,
      "reasoning_tokens": reason_t,
      "cache_read_tokens": cache_r,
      "cache_write_tokens": cache_w,
      "uncached_input_tokens": in_t,
      "api_call_count": api_n,
      "tool_call_count": tool_n,
      "message_count": msg_n,
      "total_tokens": full_input + out_t + reason_t,
      "model_calls": api_n,
  }, ""


def _curator_usage_delta(
    before: dict | None,
    before_error: str,
    after: dict | None,
    after_error: str,
) -> dict:
  """Return an explicit curator-usage envelope, never an implicit zero."""
  if before is None or after is None:
    reasons = [reason for reason in (before_error, after_error) if reason]
    return {
        "schema_version": 1,
        "status": "unavailable",
        "source": "hermes_state_db_profile_delta",
        "reason": ",".join(reasons) or "state_db_usage_unavailable",
    }
  delta = _usage_delta(after, before)
  return {
      "schema_version": 1,
      "status": "reported",
      "source": "hermes_state_db_profile_delta",
      **delta,
  }


def _usage_delta(cumulative: dict, prev: Optional[dict]) -> dict:
  """This turn's usage = cumulative-now minus the previous turn's cumulative.

  Hermes accumulates usage per state.db session. `_read_latest_usage` sums the
  validated compression lineage into one running task total. The
  /chat response must report only THIS turn's delta because the loop sums
  `usage` across step() calls (a cumulative figure would double-count). GET
  /usage stays cumulative for the in-flight model-call watchdog. Every numeric field
  is subtracted and clamped at 0 (clock/cache columns can briefly regress).
  """
  if not prev:
    return dict(cumulative)
  out = {}
  for k, v in cumulative.items():
    if isinstance(v, (int, float)):
      out[k] = max(0, v - int(prev.get(k, 0) or 0))
    else:
      out[k] = v
  return out


def _with_trusted_model_call_count(usage: dict) -> dict:
  """Overlay the completed-call count from the bridge-owned event pipe.

  Hermes persists usage to SQLite asynchronously with respect to the terminal
  sideband.  On an exhausted empty turn the sideband and model-call pipe can
  both be complete while ``sessions.api_call_count`` is still one call behind.
  The private pipe observes every completed model-call boundary directly, so
  it is the stronger count.  Token fields remain sourced from state.db.
  """
  trusted = _acp_state.get("model_call_completed_calls")
  if isinstance(trusted, bool) or not isinstance(trusted, int) or trusted < 0:
    return dict(usage)
  result = dict(usage)
  persisted = result.get("model_calls", 0)
  if isinstance(persisted, bool) or not isinstance(persisted, (int, float)):
    persisted = 0
  authoritative = max(int(persisted), trusted)
  result["model_calls"] = authoritative
  result["api_call_count"] = authoritative
  return result


# Turn structure is read from the append-only execution journal in state.db.
# It records Hermes's actual conversation appends before compaction can rewrite
# model context. Each assistant row is ONE LLM generation; its `tool_calls`
# JSON array is that generation's parallel batch. We expose this (not the ACP event stream)
# because:
#   1. state.db is the authoritative record — no event-timing inference.
#   2. It's written incrementally, so it survives a mid-run budget abort.
#   3. It retains calls that never reached MultiVerse, including native policy
#      denials and MCP validation failures, without making them semantic calls.
#
# Hermes prefixes MCP tool names with `mcp_<server>_`; our MCP server is
# named "multiverse" (serve_harness.create_mcp_server → Server("multiverse")),
# so MultiVerse calls are `mcp_multiverse_<tool>`. Only those are eligible to
# align with the trusted call log, and their prefix is stripped. Native names
# remain unmodified and are carried as non-scoring audit evidence; the decoder
# separately proves whether the MultiVerse policy denied them before dispatch.
#
# The public endpoint accepts an ``after_turn_id`` cursor. The bridge reads
# full message bodies only from the first unconsumed assistant generation
# onward. It reads the whole session's compact tool-call metadata to validate
# dispatch admissions globally.
#
# The recorder creates the journal, and the session's row in it, when the
# session's first conversation loop starts. Before any journal exists, a
# session with no assistant rows in the messages table has generated nothing
# and its trace is empty. Assistant rows without a journal, and a journal
# without the session's row, are ``unavailable``. The messages table is never
# read as the trace, because ACP's SessionManager._persist replaces its rows
# with the current model context, which compaction rewrites.
#
# Tool-result rows in the returned window are included so both native policy
# denials and MCP validation failures that never reached MultiVerse remain
# visible audit evidence instead of shifting every later call.
# `content` is the assistant message's USER-FACING text (what hermes shows
# in chat) — NOT reasoning_content, which stays out of the verifier-facing
# trace by design. It rides on each turn entry as `text` so the harness can
# reconstruct rater-visible narration between tool calls.
_MCP_MULTIVERSE_PREFIX = "mcp_multiverse_"
_TURN_LOG_TRACE_VERSION = 2


def _turn_log_failure(status: str, error: str) -> dict:
  return {
      "trace_version": _TURN_LOG_TRACE_VERSION,
      "status": status,
      "error": error,
  }


def _read_latest_turn_log(
    profile_dir: str,
    root_session_id: Optional[str] = None,
    after_turn_id: int = -1,
) -> dict:
  """Build a typed native-trace envelope from Hermes's state database.

  The successful envelope binds records to Hermes's persistent ``session_id``
  and advances ``latest_turn_id`` for every assistant generation, including a
  legitimate generation with no tool calls. This makes a valid empty trace
  distinguishable from a missing/unreadable database. The flat ``turns`` list
  retains both MultiVerse MCP attempts and native built-in attempts; calls
  sharing a ``turn_id`` were emitted in one provider generation. Only records
  after ``after_turn_id`` are returned, while the envelope's aggregate counts
  continue to describe the full session.

  Missing storage is ``unavailable`` and malformed persisted evidence is
  ``malformed``. Neither is represented as an empty successful trace.
  """
  if (
      isinstance(after_turn_id, bool)
      or not isinstance(after_turn_id, int)
      or after_turn_id < -1
  ):
    return _turn_log_failure("malformed", "native_trace_cursor_invalid")
  db_path = os.path.join(profile_dir, "state.db")
  if not os.path.exists(db_path):
    return _turn_log_failure("unavailable", "native_trace_db_missing")
  try:
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
      root = root_session_id or _acp_state.get("sid")
      if not isinstance(root, str) or not root:
        sid_row = conn.execute(
            "SELECT id FROM sessions ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        root = sid_row[0] if sid_row else None
      if not isinstance(root, str) or not root:
        return _turn_log_failure("unavailable", "native_trace_session_missing")
      lineage, lineage_error = _session_lineage_from_connection(conn, root)
      if lineage_error is not None:
        return _turn_log_failure("malformed", lineage_error)
      journal_present = conn.execute(
          "SELECT 1 FROM sqlite_master WHERE type='table'"
          " AND name='multiverse_execution_sessions'"
      ).fetchone()
      if journal_present:
        columns = {
            row[1]
            for row in conn.execute(
                "PRAGMA table_info(multiverse_execution_messages)"
            )
        }
        if "execution_session_id" not in columns:
          return _turn_log_failure(
              "malformed", "native_trace_journal_schema_invalid"
          )
        journal = conn.execute(
            "SELECT error FROM multiverse_execution_sessions WHERE"
            " session_id=?",
            (root,),
        ).fetchone()
        if journal is None:
          return _turn_log_failure(
              "unavailable", "native_trace_journal_missing"
          )
        if journal[0]:
          return _turn_log_failure("malformed", "native_trace_recording_failed")
        assistant_turn_count = conn.execute(
            "SELECT COUNT(*) FROM multiverse_execution_messages WHERE"
            " session_id=? AND role='assistant'",
            (root,),
        ).fetchone()[0]
        all_call_rows = conn.execute(
            "SELECT tool_calls, execution_session_id FROM"
            " multiverse_execution_messages WHERE session_id=? AND"
            " role='assistant' AND tool_calls IS NOT NULL ORDER BY id",
            (root,),
        ).fetchall()
        first_turn_id = after_turn_id + 1
        if first_turn_id < assistant_turn_count:
          boundary = conn.execute(
              "SELECT id FROM multiverse_execution_messages WHERE session_id=?"
              " AND role='assistant' ORDER BY id LIMIT 1 OFFSET ?",
              (root, first_turn_id),
          ).fetchone()
          if boundary is None:
            return _turn_log_failure(
                "malformed", "native_trace_cursor_boundary_missing"
            )
          rows = conn.execute(
              "SELECT role, content, tool_call_id, tool_calls,"
              " execution_session_id FROM multiverse_execution_messages WHERE"
              " session_id=? AND id>=? ORDER BY id",
              (root, boundary[0]),
          ).fetchall()
        else:
          rows = []
      else:
        # No conversation loop has started in this profile, so no journal
        # exists. A session without assistant rows in the messages table has
        # generated nothing: its trace is valid and empty. Assistant rows
        # without a journal are generations that were never recorded.
        generated = conn.execute(
            "SELECT 1 FROM messages WHERE session_id = ? AND role = 'assistant'"
            " LIMIT 1",
            (root,),
        ).fetchone()
        if generated:
          return _turn_log_failure(
              "unavailable", "native_trace_journal_missing"
          )
        assistant_turn_count = 0
        all_call_rows = []
        rows = []
    finally:
      conn.close()
  except sqlite3.Error:
    return _turn_log_failure("unavailable", "native_trace_db_unreadable")

  session_id = root
  if not isinstance(session_id, str) or not session_id:
    return _turn_log_failure("malformed", "native_trace_session_invalid")

  admission_records, admission_error = _read_dispatch_admissions()
  if admission_error is not None:
    return _turn_log_failure("malformed", admission_error)
  admission_enabled = admission_records is not None
  lineage_ids = set(lineage)
  if any(row[4] not in lineage_ids for row in rows) or any(
      row[1] not in lineage_ids for row in all_call_rows
  ):
    return _turn_log_failure(
        "malformed", "native_trace_execution_session_invalid"
    )

  def scoped_id(execution_session_id, native_call_id):
    # Providers may restart their call-id counter after memory compaction.
    # Preserve raw provider ids in model context; only trace identity is
    # qualified by the proven originating execution session. JSON encoding
    # keeps the pair unambiguous even if either component contains separators.
    return json.dumps(
        [execution_session_id, native_call_id], separators=(",", ":")
    )

  def persisted_call_ids(call_rows):
    call_ids = set()
    for tcs_json, execution_session_id in call_rows:
      if not tcs_json:
        continue
      try:
        calls = json.loads(tcs_json)
      except (ValueError, TypeError):
        return None, "native_trace_calls_invalid"
      if not isinstance(calls, list):
        return None, "native_trace_calls_invalid"
      for call in calls:
        if not isinstance(call, dict):
          return None, "native_trace_call_invalid"
        native_call_id = call.get("id")
        if not isinstance(native_call_id, str) or not native_call_id:
          return None, "native_trace_call_invalid"
        native_call_id = scoped_id(execution_session_id, native_call_id)
        call_ids.add(native_call_id)
    return call_ids, None

  all_native_call_ids, all_call_error = persisted_call_ids(all_call_rows)
  window_native_call_ids, window_call_error = persisted_call_ids(
      [(row[3], row[4]) for row in rows if row[0] == "assistant" and row[3]]
  )
  call_error = all_call_error or window_call_error
  if call_error is not None:
    return _turn_log_failure("malformed", call_error)
  assert all_native_call_ids is not None
  assert window_native_call_ids is not None

  admissions_by_id = {}
  if admission_enabled:
    assert admission_records is not None
    for record in admission_records:
      native_call_id = scoped_id(record["session_id"], record["native_call_id"])
      if record["session_id"] not in lineage_ids:
        return _turn_log_failure(
            "malformed", "native_trace_admission_session_invalid"
        )
      if native_call_id in admissions_by_id:
        return _turn_log_failure(
            "malformed", "native_trace_admission_id_duplicate"
        )
      admissions_by_id[native_call_id] = record
    if set(admissions_by_id) - all_native_call_ids:
      return _turn_log_failure("malformed", "native_trace_admission_orphan")
    admissions_by_id = {
        native_call_id: record
        for native_call_id, record in admissions_by_id.items()
        if native_call_id in window_native_call_ids
    }

  native_results = {}
  for role, content, tool_call_id, _tool_calls, execution_session_id in rows:
    if role != "tool" or not tool_call_id:
      continue
    if not isinstance(tool_call_id, str):
      return _turn_log_failure("malformed", "native_trace_result_invalid")
    tool_call_id = scoped_id(execution_session_id, tool_call_id)
    if (
        not isinstance(tool_call_id, str)
        or tool_call_id in native_results
        or not isinstance(content, str)
    ):
      return _turn_log_failure("malformed", "native_trace_result_invalid")
    native_results[tool_call_id] = content

  turns: list = []
  turn_id = after_turn_id + 1
  native_call_ids = set()
  for role, content, _tool_call_id, tcs_json, execution_session_id in rows:
    if role != "assistant":
      continue
    if not tcs_json:
      turn_id += 1
      continue
    try:
      arr = json.loads(tcs_json)
    except (ValueError, TypeError):
      return _turn_log_failure("malformed", "native_trace_calls_invalid")
    if not isinstance(arr, list):
      return _turn_log_failure("malformed", "native_trace_calls_invalid")
    for tc in arr:
      if not isinstance(tc, dict):
        return _turn_log_failure("malformed", "native_trace_call_invalid")
      fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
      name = fn.get("name") or tc.get("name") or ""
      native_call_id = tc.get("id")
      if isinstance(native_call_id, str) and native_call_id:
        native_call_id = scoped_id(execution_session_id, native_call_id)
      if (
          not isinstance(name, str)
          or not name
          or not isinstance(native_call_id, str)
          or not native_call_id
          or native_call_id in native_call_ids
      ):
        return _turn_log_failure("malformed", "native_trace_call_invalid")
      native_call_ids.add(native_call_id)
      args = fn.get("arguments")
      if args is None:
        args = tc.get("arguments")
      if args is None:
        args = tc.get("args")
      if isinstance(args, str):
        try:
          args = json.loads(args)
        except (ValueError, TypeError):
          args = {"_raw": args}
      if args is None:
        args = {}
      if not isinstance(args, dict):
        return _turn_log_failure("malformed", "native_trace_args_invalid")
      is_multiverse = name.startswith(_MCP_MULTIVERSE_PREFIX)
      stripped_name = (
          name[len(_MCP_MULTIVERSE_PREFIX) :] if is_multiverse else name
      )
      admission = admissions_by_id.pop(native_call_id, None)
      dispatch_args_sha256 = ""
      if admission_enabled and is_multiverse and admission is None:
        kind = "unadmitted_multiverse"
      elif admission_enabled and is_multiverse:
        assert admission is not None
        try:
          source_digest = _dispatch_admission().canonical_args_sha256(args)
        except RuntimeError:
          return _turn_log_failure(
              "malformed", "native_trace_admission_args_invalid"
          )
        if (
            admission["name"] != stripped_name
            or admission["source_args_sha256"] != source_digest
        ):
          return _turn_log_failure(
              "malformed", "native_trace_admission_binding_mismatch"
          )
        kind = "multiverse"
        dispatch_args_sha256 = admission["dispatch_args_sha256"]
      elif admission_enabled and admission is not None:
        return _turn_log_failure(
            "malformed", "native_trace_admission_binding_mismatch"
        )
      else:
        kind = "multiverse" if is_multiverse else "native"
      turn_record = {
          "turn_id": turn_id,
          "kind": kind,
          "name": stripped_name,
          "args": args,
          "text": content if isinstance(content, str) else "",
          "native_call_id": native_call_id,
          "native_result_present": native_call_id in native_results,
          "native_result": native_results.get(native_call_id, ""),
      }
      if admission_enabled:
        turn_record["dispatch_args_sha256"] = dispatch_args_sha256
      turns.append(turn_record)
    turn_id += 1
  if admissions_by_id:
    return _turn_log_failure("malformed", "native_trace_admission_orphan")
  return {
      "trace_version": 2 if admission_enabled else 1,
      "status": "ok",
      "session_id": session_id,
      "latest_turn_id": assistant_turn_count - 1,
      "assistant_turn_count": assistant_turn_count,
      "turns": turns,
  }


# ── ACP transport ────────────────────────────────────────────────────────


class _AccumulatingAcpClient:
  """ACP Client implementation: auto-approve permissions, collect agent text.

  Implements the minimum surface required by `acp.client.connection.
  ClientSideConnection`. We only care about:
    * `session_update` — retain ACP message chunks for diagnostics only. The
      final answer comes exclusively from the run_conversation sideband.
    * `request_permission` — auto-approve every tool call (we trust the
      eval framework's sample harness).

  Everything else (file ops, terminals, plan updates, etc.) is stubbed.
  The multiverse MCP server handles real tool calls server-side, so we
  never need to satisfy `read_text_file` / `create_terminal` requests.

  `_async_prompt` drains pending notifications before returning (queue.join +
  supervisor-task gather), so this class doesn't need any timing or
  termination signals of its own. `text_chunks` is reset by `_async_prompt`
  at the start of every turn (the client is reused across the task's turns).
  """

  def __init__(self, model_call_generation=None) -> None:
    self.text_chunks: list[str] = []
    self.model_call_generation = model_call_generation
    self.session_id: Optional[str] = None

  async def request_permission(self, options, session_id, tool_call, **kwargs):
    from acp.schema import AllowedOutcome
    from acp.schema import RequestPermissionResponse

    # Pick the first "allow"-flavoured option; fall back to options[0].
    chosen = options[0]
    for opt in options:
      kind = (getattr(opt, "kind", "") or "").lower()
      if "allow" in kind:
        chosen = opt
        break
    return RequestPermissionResponse(
        outcome=AllowedOutcome(outcome="selected", option_id=chosen.option_id),
    )

  async def session_update(self, session_id, update, **kwargs):
    from acp.schema import AgentMessageChunk

    # Diagnostic: log every chunk type so empty-response failures stay
    # debuggable from container stderr. Volume is small (a few hundred
    # chunks max per session).
    print(
        f"[hermes_bridge:acp] update type={type(update).__name__}",
        file=sys.stderr,
        flush=True,
    )
    # ACP delivers this callback only when the child has emitted an actual
    # session update. Treat that arrival as liveness, but bind it to both the
    # expected session and the exact process generation so a delayed callback
    # from a retired child cannot extend its replacement's provider call.
    generation = self.model_call_generation
    if (
        isinstance(generation, dict)
        and isinstance(self.session_id, str)
        and session_id == self.session_id
    ):
      proc = generation.get("proc")
      if proc is not None:
        _note_model_call_progress(proc, generation)
    if isinstance(update, AgentMessageChunk):
      content = update.content
      text = getattr(content, "text", None)
      if text:
        self.text_chunks.append(text)

  async def write_text_file(self, *a, **kw):
    return None

  async def read_text_file(self, *a, **kw):
    from acp.schema import ReadTextFileResponse

    return ReadTextFileResponse(content="")

  async def create_terminal(self, *a, **kw):
    raise RuntimeError("terminal tools are not available in this client")

  async def terminal_output(self, *a, **kw):
    raise RuntimeError("terminal tools are not available")

  async def release_terminal(self, *a, **kw):
    return None

  async def wait_for_terminal_exit(self, *a, **kw):
    raise RuntimeError("terminal tools are not available")

  async def kill_terminal(self, *a, **kw):
    return None

  async def ext_method(self, method, params):
    return {}

  async def ext_notification(self, method, params):
    return None

  def on_connect(self, conn):
    pass


async def _await_acp_generation_operation(operation, generation):
  """Await one ACP operation, but never outlive its exact child process."""
  termination_future = generation.get("termination_future")
  if not isinstance(termination_future, asyncio.Future):
    raise RuntimeError("model_call_generation_unavailable")
  operation_task = asyncio.create_task(operation)
  try:
    done, _ = await asyncio.wait(
        {operation_task, termination_future},
        return_when=asyncio.FIRST_COMPLETED,
    )
    if termination_future in done or termination_future.done():
      operation_task.cancel()
      await asyncio.gather(operation_task, return_exceptions=True)
      raise RuntimeError("acp_process_generation_terminated")
    return operation_task.result()
  finally:
    if not operation_task.done():
      operation_task.cancel()
    await asyncio.gather(operation_task, return_exceptions=True)


async def _async_retire_model_call_generation(generation) -> None:
  """Close, cancel, and reap one exact ACP process before replacement."""
  if (
      not isinstance(generation, dict)
      or _acp_state.get("model_call_generation") is not generation
  ):
    return
  proc = generation.get("proc")
  if proc is None:
    return

  _acp_state["proc_abort_requested"] = True
  _cancel_model_call_inactivity_deadline(generation)
  _signal_model_call_generation(proc, generation)
  if proc.returncode is None:
    try:
      proc.kill()
    except ProcessLookupError:
      pass

  conn = generation.get("conn")
  if conn is not None:
    try:
      await asyncio.wait_for(conn.close(), timeout=2.0)
    except Exception:  # noqa: BLE001 — teardown continues and fails closed
      pass

  tasks = [
      task
      for task in (
          generation.get("watchdog_task"),
          generation.get("drain_task"),
      )
      if isinstance(task, asyncio.Task)
  ]
  for task in tasks:
    if not task.done():
      task.cancel()
  if tasks:
    await asyncio.gather(*tasks, return_exceptions=True)

  wait = getattr(proc, "wait", None)
  if callable(wait):
    try:
      await asyncio.wait_for(wait(), timeout=5.0)
    except asyncio.TimeoutError as exc:
      raise RuntimeError("hermes_acp_process_reap_timeout") from exc

  if _acp_state.get("model_call_generation") is generation:
    _acp_state.update({
        "proc": None,
        "conn": None,
        "client": None,
        "drain_task": None,
        "model_call_watchdog_task": None,
        "model_call_generation": None,
        "sid": None,
    })
    _close_terminal_sideband()
    _close_dispatch_admission()


async def _async_start_session(profile_dir: str):
  """Spawn the persistent `hermes acp` subprocess, open the ACP connection and
  create ONE session. Runs on the persistent background loop.

  Returns ``(proc, conn, client, drain_task, watchdog_task, session_id)``. The
  handles are stored in `_acp_state` and reused for every `/chat` of the task,
  so the subprocess (and its session_id) live until the container is torn down
  or an `/abort`/provider-call deadline kills it.
  """
  from acp.client.connection import ClientSideConnection
  from acp.schema import ClientCapabilities
  from acp.schema import Implementation

  old_generation = _acp_state.get("model_call_generation")
  if isinstance(old_generation, dict):
    await _async_retire_model_call_generation(old_generation)

  sideband_fd, sideband_path, sideband_nonce = _create_terminal_sideband(
      profile_dir
  )
  try:
    admission_fd, admission_path, admission_nonce = _create_dispatch_admission(
        profile_dir
    )
  except BaseException:
    _close_terminal_sideband()
    raise
  # Publish ownership immediately. os.pipe2() and cancellation of an old
  # watcher happen before process creation and can fail independently; without
  # this early state binding, their exception path had no way to close/unlink
  # the just-created sideband.
  _acp_state.update({
      "sideband_fd": sideband_fd,
      "sideband_path": sideband_path,
      "sideband_nonce": sideband_nonce,
      "sideband_offset": 0,
      "next_terminal_turn_index": 0,
      "last_terminal_outcome": None,
      "dispatch_admission_fd": admission_fd,
      "dispatch_admission_path": admission_path,
      "dispatch_admission_nonce": admission_nonce,
      "active_model_call": None,
      "model_call_deadline_failure": None,
      "model_call_watchdog_error": None,
      "model_call_turn_completions": 0,
      "model_call_current_turn_calls": 0,
      "model_call_last_turn_call_count": None,
      "model_call_completed_calls": 0,
      "proc_abort_requested": False,
  })
  model_call_read_fd = None
  model_call_write_fd = None
  try:
    model_call_read_fd, model_call_write_fd = os.pipe2(os.O_CLOEXEC)
    model_call_nonce = uuid.uuid4().hex
  except BaseException:
    for descriptor in (model_call_read_fd, model_call_write_fd):
      if isinstance(descriptor, int):
        try:
          os.close(descriptor)
        except OSError:
          pass
    _close_terminal_sideband()
    _close_dispatch_admission()
    raise
  env = {
      **os.environ,
      "HERMES_HOME": profile_dir,
      "MULTIVERSE_HERMES_TERMINAL_SIDEBAND": sideband_path,
      "MULTIVERSE_HERMES_TERMINAL_NONCE": sideband_nonce,
      "MULTIVERSE_HERMES_MODEL_CALL_FD": str(model_call_write_fd),
      "MULTIVERSE_HERMES_MODEL_CALL_NONCE": model_call_nonce,
      _dispatch_admission().PATH_ENV: admission_path,
      _dispatch_admission().NONCE_ENV: admission_nonce,
  }
  try:
    proc = await asyncio.create_subprocess_exec(
        "hermes",
        "acp",
        "--accept-hooks",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        # Capture stderr so /abort callers see why a run failed; pipe it
        # back to our own stderr in a background drain task so it doesn't
        # back-pressure the agent.
        stderr=asyncio.subprocess.PIPE,
        # ACP frames are newline-delimited JSON-RPC read off stdout by the
        # connection's StreamReader. The asyncio default line buffer is only 64KB
        # (2**16); a single frame bigger than that raises
        #   ValueError: Separator is found, but chunk is longer than limit
        # which fails the turn. The PERSISTENT session accumulates the whole
        # task's conversation, so by a later turn a frame (a large agent message,
        # a big tool result, or replayed context) can exceed 64KB. Use a larger
        # limit to accommodate these frames. It bounds peak buffer
        # per line, not steady memory.
        limit=_ACP_STREAM_LIMIT,
        env=env,
        pass_fds=(model_call_write_fd,),
    )
  except BaseException:
    os.close(model_call_read_fd)
    os.close(model_call_write_fd)
    _close_terminal_sideband()
    _close_dispatch_admission()
    raise
  else:
    # Only the child writes. Closing the bridge's duplicate is what makes EOF
    # observable when the exact ACP process exits.
    os.close(model_call_write_fd)

  generation = {
      "proc": proc,
      "nonce": model_call_nonce,
      "termination_future": asyncio.get_running_loop().create_future(),
      "conn": None,
      "watchdog_task": None,
      "drain_task": None,
      "model_call_deadline_handle": None,
      "model_call_deadline_epoch": 0,
  }
  _acp_state.update({
      "proc": proc,
      "model_call_generation": generation,
  })
  watchdog_task = asyncio.create_task(
      _watch_model_call_events(
          proc, generation, model_call_read_fd, model_call_nonce
      )
  )
  generation["watchdog_task"] = watchdog_task
  _acp_state["model_call_watchdog_task"] = watchdog_task

  async def _drain_stderr():
    assert proc.stderr is not None
    while True:
      line = await proc.stderr.readline()
      if not line:
        return
      try:
        sys.stderr.buffer.write(b"[hermes acp] " + line)
        sys.stderr.buffer.flush()
      except Exception:
        pass
      # Retain a bounded tail for operators. It has no classification or score
      # authority because Hermes and model-authored text share log channels.
      try:
        _acp_state["stderr_tail"].append(
            line.decode("utf-8", errors="replace").rstrip()
        )
      except Exception:
        pass

  drain_task = asyncio.create_task(_drain_stderr())
  generation["drain_task"] = drain_task
  try:
    client = _AccumulatingAcpClient(generation)
    assert proc.stdin is not None
    assert proc.stdout is not None
    conn = ClientSideConnection(lambda _agent: client, proc.stdin, proc.stdout)
    generation["conn"] = conn
    await _await_acp_generation_operation(
        conn.initialize(
            protocol_version=1,
            client_capabilities=ClientCapabilities(fs=None, terminal=False),
            client_info=Implementation(name="multiverse-bridge", version="1.0"),
        ),
        generation,
    )
    new_sess = await _await_acp_generation_operation(
        conn.new_session(cwd=profile_dir), generation
    )
    client.session_id = new_sess.session_id
  except BaseException:
    await _async_retire_model_call_generation(generation)
    raise
  print(
      f"[hermes_bridge:acp] started persistent session={new_sess.session_id}",
      file=sys.stderr,
      flush=True,
  )
  return proc, conn, client, drain_task, watchdog_task, new_sess.session_id


async def _wait_for_model_call_turn_barrier(
    proc: asyncio.subprocess.Process,
    previous_completions: int,
    *,
    timeout_seconds: float = 5.0,
) -> None:
  """Wait until the trusted pipe proves the just-finished turn is drained."""
  loop = asyncio.get_running_loop()
  deadline = loop.time() + timeout_seconds
  while True:
    completions = int(_acp_state.get("model_call_turn_completions", 0))
    if completions > previous_completions:
      if completions != previous_completions + 1:
        _kill_for_model_call_watchdog(
            proc, protocol_error="model_call_watchdog_turn_sequence_invalid"
        )
      return
    if (
        _acp_state.get("model_call_deadline_failure") is not None
        or _acp_state.get("model_call_watchdog_error") is not None
        or _acp_state.get("proc") is not proc
        or proc.returncode is not None
    ):
      return
    if loop.time() >= deadline:
      _kill_for_model_call_watchdog(
          proc, protocol_error="model_call_watchdog_turn_barrier_missing"
      )
      return
    await asyncio.sleep(0.005)


async def _async_prompt(prompt: str, timeout_s: int) -> tuple[int, str, str]:
  """Issue ONE prompt against the persistent session and drain notifications.

  Reuses the long-lived connection/session in `_acp_state` — so hermes feeds
  the accumulated conversation history back into the model and prior turns are
  remembered. Returns `(returncode, text, diagnostic)`: 0 healthy model
  response, 1 structured provider failure, 2 model failure, 3 terminal
  protocol/harness failure, or 124 timeout.

  Turn structure is NOT derived from this ACP stream — it's read from hermes'
  own state.db (ground truth) by `_read_latest_turn_log`, so the client here
  only accumulates final text.
  """
  from acp.schema import TextContentBlock

  conn = _acp_state["conn"]
  client = _acp_state["client"]
  sid = _acp_state["sid"]
  proc = _acp_state["proc"]
  previous_model_call_turn_completions = int(
      _acp_state.get("model_call_turn_completions", 0)
  )
  generation = _acp_state.get("model_call_generation")
  if not isinstance(generation, dict) or generation.get("proc") is not proc:
    _abort_current_proc()
    return 3, "", "model_call_generation_unavailable"
  termination_future = generation.get("termination_future")
  if not isinstance(termination_future, asyncio.Future):
    _abort_current_proc()
    return 3, "", "model_call_generation_unavailable"
  # The client is reused across turns, so reset its diagnostic chunk buffer.
  client.text_chunks = []
  # Same for the stderr tail: retain only THIS turn's operator diagnostics.
  _acp_state["stderr_tail"].clear()
  _acp_state["last_prompt_diagnostics"] = {
      "acp_stop_reason": None,
      "acp_message_chunks": 0,
  }
  _acp_state["last_terminal_outcome"] = None

  async def _one_prompt() -> str:
    prompt_resp = await conn.prompt(
        prompt=[TextContentBlock(type="text", text=prompt)],
        session_id=sid,
        message_id=str(uuid.uuid4()),
    )
    # Diagnostic: surface stop_reason + chunk count so empty responses
    # are debuggable from the eval log. ACP can return end_turn with
    # no message chunks when the server's _run_agent raises (caught
    # exception path in acp_adapter/server.py prompt()) or when the
    # model finished tool-only with no final text.
    print(
        f"[hermes_bridge:acp] stop_reason={prompt_resp.stop_reason} "
        f"chunks={len(client.text_chunks)} session={sid}",
        file=sys.stderr,
        flush=True,
    )
    _acp_state["last_prompt_diagnostics"] = {
        "acp_stop_reason": str(prompt_resp.stop_reason),
        "acp_message_chunks": len(client.text_chunks),
    }
    # DETERMINISTIC DRAIN — structural, no timing, no content-specific
    # signals. ACP notifications go through `Connection._queue`, then a
    # `DefaultMessageDispatcher` fires them as fire-and-forget supervisor
    # tasks (acp/connection.py::_process_message + acp/task/dispatcher.py).
    # Responses bypass the queue and resolve futures directly via
    # `_handle_response`, so prompt() can return before queued
    # AgentMessageChunk notifications dispatch.
    #
    #   1. `await self._conn._queue.join()` blocks until task_done() has
    #      fired for every queued task (the dispatcher calls it after handing
    #      each notification to the supervisor).
    #   2. `await asyncio.gather(*notification_tasks)` waits for the per-
    #      notification supervisor tasks ("acp.Dispatcher.notification") to
    #      finish. We skip the dispatcher's own infinite "acp.Dispatcher.loop"
    #      and the "acp.Connection.receive" task — those live for the
    #      WHOLE task (the persistent connection), so they'd never complete;
    #      the name filter already excludes them.
    #
    # Together these guarantee every notification on the wire at response time
    # has reached our session_update handler.
    await conn._conn._queue.join()
    notif_tasks = [
        t
        for t in list(conn._conn._tasks._tasks)
        if not t.done() and "Dispatcher.notification" in (t.get_name() or "")
    ]
    if notif_tasks:
      await asyncio.gather(*notif_tasks, return_exceptions=True)
    return "".join(client.text_chunks)

  prompt_task = asyncio.create_task(_one_prompt())
  try:
    done, _ = await asyncio.wait(
        {prompt_task, termination_future},
        timeout=timeout_s,
        return_when=asyncio.FIRST_COMPLETED,
    )
    # The bridge-owned watchdog is authoritative even if killing the child
    # resolves the ACP future in the same event-loop tick. Consume its typed
    # outcome before the generic connection exception can flatten it.
    if termination_future in done or termination_future.done():
      prompt_task.cancel()
      await asyncio.gather(prompt_task, return_exceptions=True)
      watchdog_outcome = _consume_model_call_watchdog_outcome()
      if watchdog_outcome is not None:
        return watchdog_outcome
      _abort_current_proc()
      return 3, "", "model_call_generation_terminated_without_outcome"
    if prompt_task not in done:
      prompt_task.cancel()
      await asyncio.gather(prompt_task, return_exceptions=True)
      watchdog_outcome = _consume_model_call_watchdog_outcome()
      if watchdog_outcome is not None:
        return watchdog_outcome
      # Kill the subprocess; a later `/chat` would lazily start a fresh
      # session, though normal task teardown follows this timeout.
      _abort_current_proc()
      return 124, "", f"timed out after {timeout_s}s"
    try:
      prompt_task.result()
    except Exception as e:  # noqa: BLE001 — protocol/connection error
      watchdog_outcome = _consume_model_call_watchdog_outcome()
      if watchdog_outcome is not None:
        return watchdog_outcome
      # Most commonly: a concurrent /abort killed the subprocess, breaking
      # the JSON-RPC stream mid-prompt. Surface as a non-zero exit so /chat
      # 500s and the harness maps it to the right budget reason.
      return 1, "", f"ACP prompt error: {type(e).__name__}: {e}"
  finally:
    if not prompt_task.done():
      prompt_task.cancel()
    await asyncio.gather(prompt_task, return_exceptions=True)

  await _wait_for_model_call_turn_barrier(
      proc, previous_model_call_turn_completions
  )
  watchdog_outcome = _consume_model_call_watchdog_outcome()
  if watchdog_outcome is not None:
    return watchdog_outcome

  profile_dir = _acp_state.get("profile_dir")
  if not isinstance(profile_dir, str) or not profile_dir:
    return 3, "", "terminal_sideband_profile_missing"
  terminal, terminal_error = _read_terminal_record(
      profile_dir, expected_root_session_id=sid
  )
  if terminal is None:
    # ACP's text stream and state.db cannot substitute for this record: both
    # flatten or rewrite the outcome after run_conversation returns.
    return 3, "", terminal_error
  _acp_state["last_terminal_outcome"] = {
      "outcome": terminal["outcome"],
      "hermes_turn_exit_reason": terminal["hermes_turn_exit_reason"],
      "provider_terminal_reason": terminal["provider_terminal_reason"],
      "terminal_provider_attempt_ordinal": terminal[
          "terminal_provider_attempt_ordinal"
      ],
      "sdk_family": terminal["sdk_family"],
      "agent_session_id": terminal["agent_session_id"],
      "turn_index": terminal["turn_index"],
      "mcp_failure": terminal["mcp_failure"],
  }
  if terminal["outcome"] in {
      "model_response",
      "model_malformed",
      "model_context_window",
      "model_output_limit",
      "provider_policy",
      "provider_failure",
      "mcp_transport_failure",
  } and (
      not isinstance(_acp_state.get("model_call_last_turn_call_count"), int)
      or int(_acp_state["model_call_last_turn_call_count"]) < 1
  ):
    _kill_for_model_call_watchdog(
        proc, protocol_error="model_call_watchdog_turn_uncovered"
    )
    uncovered = _consume_model_call_watchdog_outcome()
    return uncovered or (3, "", "model_call_watchdog_turn_uncovered")
  if terminal["outcome"] == "model_response":
    return 0, terminal["response_text"], ""
  if terminal["outcome"] == "model_malformed":
    return (
        2,
        "",
        terminal.get("hermes_turn_exit_reason") or "model_malformed",
    )
  if terminal["outcome"] == "model_context_window":
    return 2, "", "context_window"
  if terminal["outcome"] == "model_output_limit":
    return 2, "", "output_limit"
  if terminal["outcome"] == "provider_policy":
    return 6, "", "provider_policy"
  if terminal["outcome"] == "provider_failure":
    failure = {
        **terminal["provider_failure"],
        "phase": "model_call",
    }
    return (
        1,
        "",
        _BRIDGE_DISPOSITION_PREFIX
        + json.dumps(failure, sort_keys=True, separators=(",", ":")),
    )
  if terminal["outcome"] == "mcp_transport_failure":
    return 4, "", terminal["mcp_failure"]["kind"]
  if terminal["outcome"] == "execution_error":
    return (
        5,
        "",
        terminal.get("hermes_turn_exit_reason") or "execution_error",
    )
  return 3, "", terminal.get("exception_type") or "harness_failure"


def _run_hermes_acp(
    prompt: str, profile_dir: str, timeout_s: int
) -> tuple[int, str, str]:
  """Drive ONE turn against the persistent ACP session, starting it lazily.

  Serialized by `_session_lock` (one prompt in flight per session — matches
  the eval's one-prompt-per-turn shape). Submits the prompt coroutine to the
  persistent background loop and blocks the HTTP handler thread on the future;
  the ThreadingHTTPServer keeps serving `/usage` and `/abort` meanwhile.
  """
  from concurrent.futures import TimeoutError as _FuturesTimeout

  with _session_lock:
    loop = _ensure_loop()
    _acp_state["profile_dir"] = profile_dir
    # Lazily (re)start the session: first turn of the task, or after an /abort
    # or timeout killed the subprocess.
    if not _proc_alive():
      try:
        fut = asyncio.run_coroutine_threadsafe(
            _async_start_session(profile_dir), loop
        )
        (
            proc,
            conn,
            client,
            drain_task,
            watchdog_task,
            sid,
        ) = fut.result(timeout=120)
      except _FuturesTimeout:
        fut.cancel()
        _abort_current_proc()
        return 124, "", "timed out starting hermes acp session after 120s"
      except Exception as e:  # noqa: BLE001
        return 1, "", f"failed to start hermes acp session: {e}"
      _acp_state.update({
          "proc": proc,
          "conn": conn,
          "client": client,
          "drain_task": drain_task,
          "model_call_watchdog_task": watchdog_task,
          "sid": sid,
          "prev_usage": _empty_usage(),
      })
    fut = asyncio.run_coroutine_threadsafe(
        _async_prompt(prompt, timeout_s), loop
    )
    try:
      # Outer backstop in case _async_prompt's own wait_for doesn't fire.
      rc, text, stderr_msg = fut.result(timeout=timeout_s + 30)
      return rc, text, stderr_msg
    except _FuturesTimeout:
      # Cancellation propagates onto the persistent event loop, where
      # _async_prompt cancels and awaits its child prompt task. Killing the
      # exact process then releases any pinned SDK/provider resources.
      fut.cancel()
      _abort_current_proc()
      return 124, "", f"timed out after {timeout_s}s (future)"


def _run_curator(profile_dir: str, timeout_s: int):
  """Invoke `hermes curator run` against the given profile.

  Runs in foreground (NOT `--background`) so the bridge can hold the mutex
  for the lifetime of the consolidation pass. Backgrounding here would
  release the lock the moment hermes returns, letting `/chat` proceed
  before the actual review LLM call finishes.

  Upstream `hermes curator run` honours `curator.enabled`, but its top-level
  CLI discards the handler's integer return. The pinned image patch makes a
  disabled or failed synchronous review exit nonzero after state/report
  finalization. The bridge therefore trusts only the process return code,
  never the command's prose. The manual pass is the sanctioned mutation
  window, so enable the flag just for this invocation and restore it after.
  """
  import yaml

  config_path = os.path.join(profile_dir, "config.yaml")
  original = None
  try:
    with open(config_path) as f:
      original = f.read()
    cfg = yaml.safe_load(original) or {}
    cfg["curator"] = {**(cfg.get("curator") or {}), "enabled": True}
    with open(config_path, "w") as f:
      yaml.safe_dump(cfg, f)
  except OSError:
    pass  # no config.yaml — let hermes surface its own error
  try:
    argv = ["hermes", "curator", "run", "--sync"]
    return subprocess.run(
        argv,
        capture_output=True,
        timeout=timeout_s,
        env={**os.environ, "HERMES_HOME": profile_dir},
    )
  finally:
    if original is not None:
      with open(config_path, "w") as f:
        f.write(original)


class _Handler(BaseHTTPRequestHandler):

  def _json(self, status: int, payload: dict):
    body = json.dumps(payload).encode("utf-8")
    self.send_response(status)
    self.send_header("Content-Type", "application/json")
    self.send_header("Content-Length", str(len(body)))
    self.end_headers()
    self.wfile.write(body)

  def do_GET(self):  # noqa: N802 (HTTP server convention)
    if self.path == "/healthz":
      self._json(200, {"status": "ok"})
      return
    if self.path == "/usage":
      # Live cumulative usage of the in-flight (or last) session, read from
      # state.db. Polled by the harness budget watchdog while /chat is blocked.
      root = _acp_state.get("sid")
      usage = (
          _with_trusted_model_call_count(
              _read_latest_usage(DEFAULT_PROFILE_DIR, root)
          )
          if isinstance(root, str) and root
          else _empty_usage()
      )
      self._json(200, {"usage": usage})
      return
    parsed_path = urlsplit(self.path)
    if parsed_path.path == "/turn_log":
      # Typed state.db evidence after the caller's durable turn cursor. The
      # aggregate count and latest id still describe the whole persistent
      # session, so a valid no-tool generation remains status=ok with an
      # advanced latest_turn_id. Missing or malformed evidence is a non-200
      # typed envelope and can never be mistaken for empty success.
      query = parse_qs(parsed_path.query, keep_blank_values=True)
      cursor_values = query.get("after_turn_id", ["-1"])
      try:
        if set(query) - {"after_turn_id"} or len(cursor_values) != 1:
          raise ValueError
        after_turn_id = int(cursor_values[0])
        if str(after_turn_id) != cursor_values[0] or after_turn_id < -1:
          raise ValueError
      except ValueError:
        self._json(
            400,
            _turn_log_failure("malformed", "native_trace_cursor_invalid"),
        )
        return
      root = _acp_state.get("sid")
      payload = (
          _read_latest_turn_log(DEFAULT_PROFILE_DIR, root, after_turn_id)
          if isinstance(root, str) and root
          else _turn_log_failure("unavailable", "native_trace_session_missing")
      )
      self._json(200 if payload.get("status") == "ok" else 503, payload)
      return
    self._json(404, {"error": "not_found"})

  def do_POST(self):  # noqa: N802
    if self.path == "/chat":
      self._handle_chat()
    elif self.path == "/curator":
      self._handle_curator()
    elif self.path == "/abort":
      self._handle_abort()
    else:
      self._json(404, {"error": "not_found"})

  def _handle_abort(self):
    # Kill the persistent `hermes acp` so an over-budget run stops immediately
    # (real-time enforcement) instead of running to completion. This ends the
    # session; since a budget abort terminates the task that's correct (the
    # container is torn down next). A later /chat lazily restarts a session.
    killed = _abort_current_proc()
    self._json(200, {"status": "aborted" if killed else "no_active_run"})

  def _read_json_body(self):
    length = int(self.headers.get("Content-Length", "0"))
    try:
      return json.loads(self.rfile.read(length) or b"{}")
    except json.JSONDecodeError:
      return None

  def _handle_chat(self):
    # Reserve the shared profile before inspecting or executing the request.
    # A separate held() check is racy: the curator can acquire the mutex after
    # the check but before the chat enters Hermes. Both endpoints therefore
    # use the same non-blocking acquisition protocol and hold the mutex across
    # their complete profile-accessing operation.
    if not _curator_lock.try_acquire():
      self._json(503, {"error": "curator_in_progress"})
      return
    try:
      body = self._read_json_body()
      if body is None:
        self._json(400, {"error": "invalid_json"})
        return
      prompt = body.get("prompt")
      if not isinstance(prompt, str):
        self._json(400, {"error": "prompt_required"})
        return
      timeout_s = int(body.get("timeout_s", DEFAULT_TIMEOUT_S))
      profile_dir = body.get("profile_dir", DEFAULT_PROFILE_DIR)
      rc, text, stderr_msg = _run_hermes_acp(prompt, profile_dir, timeout_s)
      if rc == 124:
        self._json(504, {"error": "timeout", "timeout_s": timeout_s})
        return
      if rc == 2:
        self._json(
            422,
            {
                "error": "model_terminal_failure",
                "turn_exit_reason": stderr_msg,
            },
        )
        return
      if rc == 6:
        terminal = _acp_state.get("last_terminal_outcome") or {}
        self._json(
            422,
            {
                "error": "provider_policy_block",
                "provider_terminal_reason": terminal.get(
                    "provider_terminal_reason"
                ),
                "sdk_family": terminal.get("sdk_family"),
            },
        )
        return
      if rc == 5:
        self._json(
            422,
            {
                "error": "execution_terminal_failure",
                "turn_exit_reason": stderr_msg,
            },
        )
        return
      if rc == 4:
        status = 503 if stderr_msg in {"timeout", "connection"} else 422
        self._json(
            status,
            {
                "error": "mcp_transport_failure",
                "error_kind": stderr_msg,
            },
        )
        return
      if rc == 3:
        terminal = _acp_state.get("last_terminal_outcome")
        is_harness_failure = (
            isinstance(terminal, dict)
            and terminal.get("outcome") == "harness_failure"
        )
        self._json(
            502,
            {
                "error": (
                    "terminal_harness_failure"
                    if is_harness_failure
                    else "terminal_protocol_failure"
                ),
                "error_kind": stderr_msg,
            },
        )
        return
      if rc != 0:
        failure = _parse_bridge_provider_disposition(stderr_msg)
        self._json(
            500,
            {
                "error": "non_zero_exit",
                "code": rc,
                "stderr": stderr_msg,
                "stdout": text,
                **({"failure_disposition": failure} if failure else {}),
            },
        )
        return
      # Hermes accumulates usage per session; with one session per task the
      # state.db figure is the running task total. Report THIS turn's delta so
      # the loop (which sums usage across step() calls) doesn't double-count.
      # GET /usage stays cumulative for the in-flight model-call watchdog.
      root = _acp_state.get("sid")
      cumulative = _with_trusted_model_call_count(
          _read_latest_usage(
              profile_dir, root if isinstance(root, str) else None
          )
      )
      delta = _usage_delta(cumulative, _acp_state.get("prev_usage"))
      _acp_state["prev_usage"] = cumulative
      self._json(
          200,
          {
              "text": text.strip(),
              "usage": delta,
              "response_diagnostics": {
                  **dict(_acp_state.get("last_prompt_diagnostics") or {}),
                  **dict(_acp_state.get("last_terminal_outcome") or {}),
                  **_configured_openrouter_route_diagnostics(),
                  "terminal_source": "run_conversation_sideband_v3",
              },
          },
      )
    finally:
      _curator_lock.release()

  def _handle_curator(self):
    # Non-blocking acquire. Two concurrent /curator hits → second gets 409;
    # we never fire two curator passes in parallel against the same profile
    # (state.db / skills/ are not designed for that).
    if not _curator_lock.try_acquire():
      self._json(409, {"error": "curator_already_running"})
      return
    try:
      body = self._read_json_body() or {}
      timeout_s = int(body.get("timeout_s", DEFAULT_CURATOR_TIMEOUT_S))
      profile_dir = body.get("profile_dir", DEFAULT_PROFILE_DIR)
      before_usage, before_usage_error = _read_profile_usage_total(profile_dir)
      try:
        result = _run_curator(profile_dir, timeout_s)
      except subprocess.TimeoutExpired:
        after_usage, after_usage_error = _read_profile_usage_total(profile_dir)
        self._json(
            504,
            {
                "error": "timeout",
                "timeout_s": timeout_s,
                "usage": _curator_usage_delta(
                    before_usage,
                    before_usage_error,
                    after_usage,
                    after_usage_error,
                ),
            },
        )
        return
      stdout = result.stdout.decode("utf-8", errors="replace")
      stderr = result.stderr.decode("utf-8", errors="replace")
      after_usage, after_usage_error = _read_profile_usage_total(profile_dir)
      usage = _curator_usage_delta(
          before_usage,
          before_usage_error,
          after_usage,
          after_usage_error,
      )
      if result.returncode != 0:
        self._json(
            500,
            {
                "error": "curator_process_failed",
                "code": result.returncode,
                # Diagnostics only. The return code is the authority, and
                # these bounded texts are never phrase-classified.
                "stderr": stderr[:2048],
                "stdout": stdout[:2048],
                "usage": usage,
            },
        )
        return
      self._json(
          200,
          {
              "status": "ok",
              "stdout": stdout.strip(),
              "usage": usage,
          },
      )
    finally:
      _curator_lock.release()

  def log_message(self, fmt: str, *args):
    print("[hermes_bridge]", fmt % args, flush=True)


def serve(port: int = DEFAULT_PORT, host: str = "0.0.0.0"):
  # Threaded so /usage and /abort are served concurrently with a /chat that is
  # blocked in the ACP session — required for real-time budget enforcement.
  server = ThreadingHTTPServer((host, port), _Handler)
  print(
      f"[hermes_bridge] listening on {host}:{port} (transport=acp)", flush=True
  )
  server.serve_forever()


if __name__ == "__main__":
  p = argparse.ArgumentParser()
  p.add_argument("--port", type=int, default=DEFAULT_PORT)
  p.add_argument("--host", default="0.0.0.0")
  args = p.parse_args()
  serve(port=args.port, host=args.host)
