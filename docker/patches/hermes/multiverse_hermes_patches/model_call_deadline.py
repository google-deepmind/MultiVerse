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

"""Expose Hermes provider-call boundaries to the trusted bridge watchdog.

Provider SDK ``timeout`` values are inactivity limits for streaming requests.
The Hermes child cannot enforce that limit reliably by closing its own SDK
client because a stuck SDK thread may ignore or block in ``close()``. Tool
World therefore mirrors the same inactivity policy in the separate bridge:
the trusted start event arms it and actual ACP session updates reset it.

This patch therefore emits one small, exact-schema ``start``/``end`` pair for
each outermost Hermes provider call over a bridge-created anonymous pipe.  The
separate bridge process owns the monotonic inactivity deadline and can kill
the entire Hermes ACP subprocess when it expires. Model text, tool output,
stderr and the filesystem are not classification inputs; only the fact that
the bound ACP session delivered an update is a liveness signal.

The wrapped methods are Hermes's streaming and non-streaming provider-call
ownership boundaries, the thin Codex/Anthropic methods used by its
max-iteration summary, and the exact ``agent.context_compressor.call_llm``
symbol used for context summaries. The two max-iteration OpenAI-wire calls
invoke :func:`invoke_agent_provider_call` through strict pinned-source anchors.
``_handle_max_iterations`` itself is deliberately not wrapped: it performs
substantial local preprocessing and normalization, so timing the whole helper
would falsely stamp a local hang as a provider timeout. The thread-local
nesting guard matters for Codex and for future upstream refactors: a wrapped
logical call may delegate to another wrapped method, but that is still one
logical call and must arm only one watchdog.
"""

from __future__ import annotations

from collections.abc import Mapping
import functools
import json
import os
import stat
import sys
import threading
from typing import Callable
from typing import Optional
import uuid

_FD_ENV = "MULTIVERSE_HERMES_MODEL_CALL_FD"
_NONCE_ENV = "MULTIVERSE_HERMES_MODEL_CALL_NONCE"
_TIMEOUT_ENV = "MULTIVERSE_HERMES_MODEL_CALL_TIMEOUT_SECONDS"
_RECORD_TYPE = "multiverse_hermes_model_call"
_RECORD_VERSION = 1
_WRITE_LOCK = threading.Lock()
_LOCAL = threading.local()


def _configured_timeout() -> Optional[float]:
  raw = os.environ.get(_TIMEOUT_ENV)
  if raw is None:
    return None
  try:
    timeout = float(raw)
  except (TypeError, ValueError):
    return None
  return timeout if 0 < timeout <= 7200 else None


def _canonical_provider_values(
    provider: object, api_mode: object = ""
) -> Optional[str]:
  provider = str(provider or "").strip().lower()
  api_mode = str(api_mode or "").strip().lower()
  if provider in {"gemini", "google"}:
    return "google"
  if provider == "anthropic" or api_mode == "anthropic_messages":
    return "anthropic"
  # Hermes routes OpenAI, OpenRouter, Kimi, NVIDIA and other compatible
  # providers through its OpenAI-wire request client.
  if provider and provider != "auto":
    return "openai"
  return None


def _canonical_provider(agent: object) -> str:
  provider = _canonical_provider_values(
      getattr(agent, "provider", ""), getattr(agent, "api_mode", "")
  )
  if provider is None:
    raise RuntimeError("unable to attribute Hermes provider call")
  return provider


def _compression_provider(args: tuple, kwargs: dict) -> str:
  """Derive the benchmark's compression route before calling Hermes.

  MultiVerse's generated profile pins ``auxiliary.compression.provider`` to
  ``auto``. At the pinned Hermes revision, ``auto`` first resolves the exact
  ``main_runtime`` tuple passed here by ``ContextCompressor._generate_summary``.
  The per-model credential view exposes only that action provider, so the
  later cross-provider fallback chain has no alternate credential to select.

  Reading the explicit call arguments rather than the compressor object's
  model is important: these are the values the auxiliary resolver actually
  consumes. If upstream stops passing an attributable runtime, fail before a
  provider request instead of stamping a timeout with the wrong provider.
  """
  task = kwargs.get("task", args[0] if args else None)
  if task != "compression":
    raise RuntimeError("unexpected Hermes context-compressor auxiliary task")

  explicit_provider = str(kwargs.get("provider") or "").strip().lower()
  main_runtime = kwargs.get("main_runtime")
  runtime = main_runtime if isinstance(main_runtime, Mapping) else {}
  provider = (
      explicit_provider
      if explicit_provider and explicit_provider != "auto"
      else runtime.get("provider", "")
  )
  api_mode = runtime.get("api_mode", "")
  canonical = _canonical_provider_values(provider, api_mode)
  if canonical is None:
    raise RuntimeError("unable to attribute Hermes compression provider call")
  return canonical


def _channel() -> Optional[tuple[int, str]]:
  raw_fd = os.environ.get(_FD_ENV)
  nonce = os.environ.get(_NONCE_ENV, "")
  if raw_fd is None and not nonce:
    # Ordinary standalone Hermes: preserve upstream behavior exactly.
    return None
  if raw_fd is None or not nonce:
    raise RuntimeError("incomplete Hermes model-call watchdog channel")
  try:
    fd = int(raw_fd)
    info = os.fstat(fd)
  except (OSError, TypeError, ValueError) as error:
    raise RuntimeError("invalid Hermes model-call watchdog channel") from error
  if fd <= 2 or not stat.S_ISFIFO(info.st_mode):
    raise RuntimeError("unsafe Hermes model-call watchdog channel")
  return fd, nonce


def _write_event(
    channel: tuple[int, str],
    *,
    event: str,
    call_id: str,
    provider: Optional[str],
    timeout_seconds: Optional[float],
) -> None:
  fd, nonce = channel
  record = {
      "record_type": _RECORD_TYPE,
      "record_version": _RECORD_VERSION,
      "stream_nonce": nonce,
      "event": event,
      "call_id": call_id,
      "provider": provider,
      "timeout_seconds": timeout_seconds,
  }
  encoded = (
      json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
  ).encode("utf-8")
  # A write no larger than PIPE_BUF is atomic. Keep this invariant explicit so
  # concurrent unsupported calls cannot splice two trusted records together.
  if len(encoded) > 4096:
    raise RuntimeError("Hermes model-call watchdog record too large")
  with _WRITE_LOCK:
    try:
      written = os.write(fd, encoded)
    except OSError as error:
      raise RuntimeError(
          "Hermes model-call watchdog channel write failed"
      ) from error
  if written != len(encoded):
    raise RuntimeError("short Hermes model-call watchdog channel write")


def emit_turn_end() -> None:
  """Emit the barrier proving all provider calls for one turn have ended."""
  channel = _channel()
  if channel is None:
    return
  _write_event(
      channel,
      event="turn_end",
      call_id=uuid.uuid4().hex,
      provider=None,
      timeout_seconds=None,
  )


def _invoke_with_deadline(
    original: Callable,
    args: tuple,
    kwargs: dict,
    provider_resolver: Callable[[], str],
):
  depth = int(getattr(_LOCAL, "depth", 0))
  if depth:
    return original(*args, **kwargs)

  channel = _channel()
  if channel is None:
    return original(*args, **kwargs)
  timeout = _configured_timeout()
  if timeout is None:
    # A trusted channel without the bridge-owned deadline is an incomplete
    # MultiVerse launch. Never silently fall back to the SDK's inactivity
    # timeout in that state.
    raise RuntimeError("invalid Hermes bridge-owned model-call timeout")

  provider = provider_resolver()
  call_id = uuid.uuid4().hex
  _write_event(
      channel,
      event="start",
      call_id=call_id,
      provider=provider,
      timeout_seconds=timeout,
  )
  _LOCAL.depth = depth + 1
  try:
    return original(*args, **kwargs)
  finally:
    try:
      _write_event(
          channel,
          event="end",
          call_id=call_id,
          provider=provider,
          timeout_seconds=timeout,
      )
    finally:
      _LOCAL.depth = depth


def _deadline_wrapper(original: Callable) -> Callable:

  @functools.wraps(original)
  def _patched(agent, *args, **kwargs):
    return _invoke_with_deadline(
        original,
        (agent, *args),
        kwargs,
        lambda: _canonical_provider(agent),
    )

  _patched._multiverse_model_call_deadline_installed = True
  return _patched


def invoke_agent_provider_call(
    agent: object, provider_call: Callable, /, *args, **kwargs
):
  """Invoke one exact bound provider method under the bridge deadline.

  Hermes's OpenAI-wire max-iteration path constructs its client locally and
  calls the bound ``chat.completions.create`` method directly. The Docker
  source patch passes only that final bound method here, keeping client setup,
  request construction, and response normalization outside the provider
  watchdog.
  """
  return _invoke_with_deadline(
      provider_call,
      args,
      kwargs,
      lambda: _canonical_provider(agent),
  )


def _compression_deadline_wrapper(original: Callable) -> Callable:

  @functools.wraps(original)
  def _patched(*args, **kwargs):
    return _invoke_with_deadline(
        original,
        args,
        kwargs,
        lambda: _compression_provider(args, kwargs),
    )

  _patched._multiverse_model_call_deadline_installed = True
  _patched._multiverse_compression_call_deadline_installed = True
  return _patched


def install() -> None:
  installed = False
  try:
    import run_agent
  except ImportError:
    run_agent = None
  if run_agent is not None:
    for method_name in (
        "_interruptible_streaming_api_call",
        "_interruptible_api_call",
    ):
      original = getattr(run_agent.AIAgent, method_name)
      if getattr(original, "_multiverse_model_call_deadline_installed", False):
        continue
      setattr(run_agent.AIAgent, method_name, _deadline_wrapper(original))
      installed = True

  try:
    from agent import context_compressor
  except ImportError:
    context_compressor = None
  if context_compressor is not None:
    original_compression_call = context_compressor.call_llm
    if not getattr(
        original_compression_call,
        "_multiverse_compression_call_deadline_installed",
        False,
    ):
      context_compressor.call_llm = _compression_deadline_wrapper(
          original_compression_call
      )
      installed = True

  if not installed:
    return
  print(
      "[hermes-patch] trusted model-call deadline events installed",
      file=sys.stderr,
      flush=True,
  )


install()
