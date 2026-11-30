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

"""
Gemini client wrapper using the native google-genai SDK.

This module provides a direct interface to Google's Gemini models without
the overhead of langchain abstractions.
"""

import base64
import copy
import hashlib
import json
import os
import selectors
import subprocess
import sys
import tempfile
import threading
from typing import Any
from typing import Dict
from typing import List
from typing import Optional

from google.genai import types

from multiverse.exceptions import is_structured_auth_code
from multiverse.exceptions import ScoreableModelError
from multiverse.providers.base import BaseLLMClient
from multiverse.providers.key_rotation import RotatingKeyMixin
from multiverse.providers.messages import AIMessage
from multiverse.providers.messages import is_message_type as _is_message_type
from multiverse.providers.messages import usage_count
from multiverse.providers.messages import usage_dict
from multiverse.providers.messages import usage_field
from multiverse.providers.terminal_outcome import terminal_outcome
from multiverse.providers.timeout import get_client_timeout
from multiverse.providers.timeout import LLM_REQUEST_TIMEOUT_GEMINI
from multiverse.utils.deadline import current_request_timeout
from multiverse.utils.secure_output import redact_credential_text

# How much longer the killable-process deadline runs than the transport
# timeout.  Normal HTTP stalls should surface through HttpOptions first; this
# margin covers worker startup and response serialization.
_OUTER_WAIT_MARGIN_SECONDS = 30

_WORKER_MODULE = "multiverse.providers.gemini_worker"
# Evaluation containers copy ``multiverse`` into /content instead of
# installing it into the venv. The sandbox then moves the evaluator cwd to a
# per-sample scratch directory. Resolve the package import root before that
# move and give every fresh worker an explicit, stable cwd.
_WORKER_IMPORT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_WORKER_PROTOCOL_VERSION = 2
_MAX_WORKER_OUTPUT_BYTES = 64 * 1024 * 1024
_WORKER_SPOOL_MEMORY_BYTES = 1024 * 1024
_WORKER_STDERR_CAPTURE_BYTES = 64 * 1024
_WORKER_STDERR_READ_CHUNK_BYTES = 16 * 1024
_WORKER_STDERR_TAIL_CHARS = 2000
_WORKER_STDERR_DRAIN_JOIN_SECONDS = 1
_PROCESS_TERMINATE_GRACE_SECONDS = 5
_PROCESS_KILL_GRACE_SECONDS = 5
_CONTEXT_WINDOW_MESSAGE = (
    "input token count exceeds the maximum number of tokens allowed"
)


class GeminiWorkerConnectionError(ConnectionError):
  """A local worker/protocol failure; retryable infra, never a model verdict."""


class GeminiWorkerDeadlineError(TimeoutError):
  """The local killable worker exceeded its deadline and was reaped."""


class GeminiWorkerUnreapedError(RuntimeError):
  """SIGKILL did not reap the child; retrying could overlap unknown live work."""


def _remote_exception_text(
    message: str,
    *,
    remote_module: str,
    remote_type: str,
    status_code=None,
    code=None,
) -> str:
  metadata = []
  if status_code is not None:
    metadata.append(f"status_code={status_code}")
  if code is not None:
    metadata.append(f"code={code}")
  suffix = f" ({', '.join(metadata)})" if metadata else ""
  return f"{remote_module}.{remote_type}{suffix}: {message}"


class GeminiWorkerRemoteError(RuntimeError):
  """A provider exception reconstructed from the worker's JSON error DTO."""

  def __init__(
      self,
      message: str,
      *,
      remote_module: str,
      remote_type: str,
      status_code=None,
      code=None,
      structured_auth_code=None,
  ):
    super().__init__(
        _remote_exception_text(
            message,
            remote_module=remote_module,
            remote_type=remote_type,
            status_code=status_code,
            code=code,
        )
    )
    self.remote_module = remote_module
    self.remote_type = remote_type
    if status_code is not None:
      self.status_code = status_code
    if code is not None:
      self.code = code
    if structured_auth_code is not None:
      self.structured_auth_code = structured_auth_code


class GeminiWorkerRemoteTimeout(TimeoutError):
  """A remote transport timeout reconstructed without losing retry semantics."""

  def __init__(
      self,
      message: str,
      *,
      remote_module: str,
      remote_type: str,
      status_code=None,
      code=None,
      structured_auth_code=None,
  ):
    super().__init__(
        _remote_exception_text(
            message,
            remote_module=remote_module,
            remote_type=remote_type,
            status_code=status_code,
            code=code,
        )
    )
    self.remote_module = remote_module
    self.remote_type = remote_type
    if status_code is not None:
      self.status_code = status_code
    if code is not None:
      self.code = code
    if structured_auth_code is not None:
      self.structured_auth_code = structured_auth_code


class GeminiWorkerRemoteConnectionError(ConnectionError):
  """A remote SDK transport failure reconstructed with retryable type semantics."""

  def __init__(
      self,
      message: str,
      *,
      remote_module: str,
      remote_type: str,
      status_code=None,
      code=None,
      structured_auth_code=None,
  ):
    super().__init__(
        _remote_exception_text(
            message,
            remote_module=remote_module,
            remote_type=remote_type,
            status_code=status_code,
            code=code,
        )
    )
    self.remote_module = remote_module
    self.remote_type = remote_type
    if status_code is not None:
      self.status_code = status_code
    if code is not None:
      self.code = code
    if structured_auth_code is not None:
      self.structured_auth_code = structured_auth_code


def _close_process_pipes(process: subprocess.Popen) -> None:
  for pipe_name in ("stdin", "stdout", "stderr"):
    pipe = getattr(process, pipe_name, None)
    if pipe is not None:
      try:
        pipe.close()
      except Exception:
        pass


def _terminate_and_reap(process: subprocess.Popen) -> None:
  """Stop a worker and synchronously prove that no child remains alive."""
  try:
    running = process.poll() is None
  except Exception:
    running = True

  if running:
    try:
      process.terminate()
    except (OSError, ProcessLookupError):
      pass
    try:
      process.wait(timeout=_PROCESS_TERMINATE_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
      try:
        process.kill()
      except (OSError, ProcessLookupError):
        pass
      try:
        process.wait(timeout=_PROCESS_KILL_GRACE_SECONDS)
      except subprocess.TimeoutExpired as exc:
        # A process stuck in uninterruptible kernel sleep may not reap even
        # after SIGKILL. Do not hang this process forever, and do not label the
        # call retryable: there is no proof that the worker has stopped.
        raise GeminiWorkerUnreapedError(
            "transient_infra (gemini worker unreaped): worker did not exit"
            " after terminate + kill; refusing a retry while its state is"
            " unknown"
        ) from exc
  else:
    # communicate() normally reaps already, but wait() is idempotent and makes
    # that postcondition explicit for alternate/fake process implementations.
    try:
      process.wait(timeout=_PROCESS_KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired as exc:
      raise GeminiWorkerUnreapedError(
          "transient_infra (gemini worker unreaped): worker reported exit but"
          " could not be reaped"
      ) from exc


def _worker_infra(message: str) -> GeminiWorkerConnectionError:
  return GeminiWorkerConnectionError(
      f"transient_infra (gemini worker): {message}"
  )


class _BoundedStderrCapture:
  """Continuously drain child stderr while retaining only a fixed-size tail.

  ``SpooledTemporaryFile(max_size=...)`` does not cap a file: it merely moves
  it from memory to disk after the threshold. A noisy or stuck SDK could
  therefore fill disk, and reading that file back to slice its tail could OOM
  the parent. This pipe is drained concurrently so the child cannot deadlock;
  only the last ``max_bytes`` ever live in the long-lived parent.
  """

  def __init__(self, max_bytes: int):
    if max_bytes <= 0:
      raise ValueError("stderr capture limit must be positive")
    self._max_bytes = max_bytes
    self._tail = bytearray()
    self._tail_lock = threading.Lock()
    self._finish_lock = threading.Lock()
    self._stop = threading.Event()
    self._finished = False
    self._read_fd, self._write_fd = os.pipe()
    os.set_blocking(self._read_fd, False)
    self._write_closed = False
    self._thread = threading.Thread(
        target=self._drain,
        name="gemini-worker-stderr",
        daemon=True,
    )
    try:
      self._thread.start()
    except BaseException:
      os.close(self._read_fd)
      os.close(self._write_fd)
      self._write_closed = True
      raise

  @property
  def child_fd(self) -> int:
    """File descriptor Popen duplicates onto the child's stderr."""
    return self._write_fd

  def close_parent_writer(self) -> None:
    """Drop the parent's writer copy so child exit produces reader EOF."""
    if self._write_closed:
      return
    self._write_closed = True
    try:
      os.close(self._write_fd)
    except OSError:
      pass

  def _drain(self) -> None:
    try:
      with selectors.DefaultSelector() as selector:
        selector.register(self._read_fd, selectors.EVENT_READ)
        while not self._stop.is_set():
          if not selector.select(timeout=0.05):
            continue
          try:
            chunk = os.read(self._read_fd, _WORKER_STDERR_READ_CHUNK_BYTES)
          except BlockingIOError:
            continue
          if not chunk:
            break
          with self._tail_lock:
            if len(chunk) >= self._max_bytes:
              self._tail[:] = chunk[-self._max_bytes :]
            else:
              self._tail.extend(chunk)
              overflow = len(self._tail) - self._max_bytes
              if overflow > 0:
                del self._tail[:overflow]
    except OSError:
      # Cleanup can close the descriptor while a daemon reader is unwinding.
      pass
    finally:
      try:
        os.close(self._read_fd)
      except OSError:
        pass

  def finish(self) -> None:
    """Close descriptors and make a bounded, idempotent wait for the tail."""
    with self._finish_lock:
      if self._finished:
        return
      self.close_parent_writer()
      # Normal worker exit closes fd 2 and produces EOF immediately. If a
      # descendant inherited stderr, it could keep the pipe open forever;
      # explicitly stop the nonblocking poller after one bounded EOF grace.
      self._thread.join(timeout=_WORKER_STDERR_DRAIN_JOIN_SECONDS)
      if self._thread.is_alive():
        self._stop.set()
        self._thread.join(timeout=_WORKER_STDERR_DRAIN_JOIN_SECONDS)
      # A second caller (notably the outer finally block) gets another bounded
      # cleanup attempt if an extremely delayed scheduler wakeup outlives both
      # joins. Under normal selector polling this is already false.
      self._finished = not self._thread.is_alive()

  def tail_text(self, max_chars: int) -> str:
    with self._tail_lock:
      raw = bytes(self._tail)
    text = raw.decode("utf-8", "replace").strip()
    return text[-max_chars:]


def _remote_error_from_dto(error: Any) -> Exception:
  if not isinstance(error, dict):
    return _worker_infra("malformed error envelope")

  remote_module = error.get("module")
  remote_type = error.get("type")
  message = error.get("message")
  if not all(isinstance(v, str) for v in (remote_module, remote_type, message)):
    return _worker_infra("malformed error fields")
  infra = error.get("infra")
  if not isinstance(infra, bool):
    return _worker_infra("malformed error infra field")
  structured_auth_code = error.get("auth_code")
  if structured_auth_code is not None and not is_structured_auth_code(
      structured_auth_code
  ):
    return _worker_infra("malformed remote auth_code")
  if infra:
    return _worker_infra(f"{remote_module}.{remote_type}: {message}")

  status_code = error.get("status_code")
  code = error.get("code")
  for name, value in (("status_code", status_code), ("code", code)):
    if value is not None and (
        isinstance(value, (dict, list)) or isinstance(value, bool)
    ):
      return _worker_infra(f"malformed remote {name}")

  # google-genai exposes context overflow as a generic ClientError/HTTP 400.
  # Preserve that provider-owned terminal outcome at the worker boundary;
  # once wrapped as GeminiWorkerRemoteError it is indistinguishable from
  # unrelated INVALID_ARGUMENT failures.
  if (
      remote_module == "google.genai.errors"
      and remote_type == "ClientError"
      and code in {400, "400"}
      and _CONTEXT_WINDOW_MESSAGE in message.lower()
  ):
    return ScoreableModelError(
        error_kind="context_window",
        detail="Gemini input exceeded the model context window",
    )

  timeout_signal = "TIMEOUT" in remote_type.upper() or any(
      token in str(code).upper()
      for token in ("DEADLINE_EXCEEDED", "TIMEOUT", "TIMED_OUT")
  )
  transport_signal = remote_module.startswith(
      ("httpx", "httpcore", "requests", "urllib3")
  ) and any(
      token in remote_type.upper()
      for token in (
          "CONNECT",
          "NETWORK",
          "PROTOCOL",
          "READERROR",
          "TRANSPORT",
          "WRITEERROR",
      )
  )
  if timeout_signal:
    error_type = GeminiWorkerRemoteTimeout
  elif transport_signal:
    error_type = GeminiWorkerRemoteConnectionError
  else:
    error_type = GeminiWorkerRemoteError
  return error_type(
      message,
      remote_module=remote_module,
      remote_type=remote_type,
      status_code=status_code,
      code=code,
      structured_auth_code=structured_auth_code,
  )


def _decode_worker_response(
    raw: bytes,
    return_code: int,
    *,
    stderr_tail: str = "",
) -> dict[str, Any]:
  if len(raw) > _MAX_WORKER_OUTPUT_BYTES:
    raise _worker_infra(f"output exceeded {_MAX_WORKER_OUTPUT_BYTES} bytes")
  if return_code != 0:
    detail = f"exited with status {return_code} and no valid result"
    if stderr_tail:
      detail += f"; worker stderr tail: {stderr_tail}"
    raise _worker_infra(detail)
  try:
    envelope = json.loads(raw.decode("utf-8"))
  except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
    raise _worker_infra("returned malformed JSON") from exc
  if not isinstance(envelope, dict):
    raise _worker_infra("response envelope is not an object")
  if envelope.get("protocol_version") != _WORKER_PROTOCOL_VERSION:
    raise _worker_infra("response protocol version is missing or unsupported")
  ok = envelope.get("ok")
  if not isinstance(ok, bool):
    raise _worker_infra("response envelope has no Boolean ok field")
  if not ok:
    raise _remote_error_from_dto(envelope.get("error"))
  response = envelope.get("response")
  if not isinstance(response, dict):
    raise _worker_infra("success envelope has no response object")
  return response


def _run_worker_process(
    request: dict[str, Any],
    *,
    deadline_seconds: float,
) -> dict[str, Any]:
  """Run one importable worker process and return its response DTO."""
  try:
    request_bytes = json.dumps(
        request,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
  except (TypeError, ValueError) as exc:
    raise _worker_infra("request could not be serialized") from exc

  output_file = tempfile.SpooledTemporaryFile(
      max_size=_WORKER_SPOOL_MEMORY_BYTES,
      mode="w+b",
  )
  try:
    stderr_capture = _BoundedStderrCapture(_WORKER_STDERR_CAPTURE_BYTES)
  except (OSError, RuntimeError, ValueError) as exc:
    output_file.close()
    raise _worker_infra(
        f"could not initialize stderr capture: {type(exc).__name__}: {exc}"
    ) from exc
  except BaseException:
    output_file.close()
    raise

  process = None
  try:
    try:
      process = subprocess.Popen(
          [sys.executable, "-m", _WORKER_MODULE],
          stdin=subprocess.PIPE,
          stdout=output_file,
          # A dedicated drain thread keeps this OS pipe flowing and retains
          # only a fixed-size diagnostic tail. It is neither an unbounded
          # communicate() PIPE nor an unbounded temporary file.
          stderr=stderr_capture.child_fd,
          start_new_session=True,
          cwd=_WORKER_IMPORT_ROOT,
      )
    except (OSError, subprocess.SubprocessError) as exc:
      raise _worker_infra(
          f"could not start: {type(exc).__name__}: {exc}"
      ) from exc
    finally:
      # Popen has duplicated this descriptor for the child. Keeping the
      # parent's copy open would prevent the drain thread from seeing EOF.
      stderr_capture.close_parent_writer()

    try:
      process.communicate(
          input=request_bytes,
          timeout=max(0.001, float(deadline_seconds)),
      )
    except subprocess.TimeoutExpired as exc:
      _terminate_and_reap(process)
      stderr_capture.finish()
      tail = stderr_capture.tail_text(_WORKER_STDERR_TAIL_CHARS)
      raise GeminiWorkerDeadlineError(
          "transient_infra (gemini worker): subprocess timed out after"
          f" its killable {deadline_seconds:.3f}s deadline and was terminated"
          + (f"; worker stderr tail: {tail}" if tail else "")
      ) from exc
    except BaseException:
      _terminate_and_reap(process)
      raise

    # communicate() waited for exit. Decode only after the child is known dead,
    # so neither a provider exception nor malformed output can race a retry.
    stderr_capture.finish()
    output_file.seek(0)
    stdout = output_file.read(_MAX_WORKER_OUTPUT_BYTES + 1)
    stderr_tail = stderr_capture.tail_text(_WORKER_STDERR_TAIL_CHARS)
    api_key = request.get("api_key")
    if stderr_tail and isinstance(api_key, str) and api_key:
      stderr_tail = redact_credential_text(stderr_tail, (api_key,))
    return _decode_worker_response(
        stdout,
        process.returncode,
        stderr_tail=stderr_tail,
    )
  except GeminiWorkerUnreapedError:
    # A second cleanup attempt cannot improve an uninterruptible process and
    # could add another bounded delay. This error is intentionally not
    # retryable.
    raise
  except BaseException:
    # Post-communicate parsing can also be interrupted. wait() is cheap when
    # the process is already reaped and preserves one unconditional invariant.
    if process is not None:
      _terminate_and_reap(process)
    raise
  finally:
    if process is not None:
      _close_process_pipes(process)
    stderr_capture.finish()
    output_file.close()


class GeminiClient(RotatingKeyMixin, BaseLLMClient):
  """Client for interacting with Google Gemini models."""

  requires_terminal_outcome = True

  def __init__(
      self,
      api_keys,
      model_name: str,
      temperature: float | None = 1.0,
      supports_thinking: bool = False,
      thinking_level: str = None,
      max_tokens: int | None = None,
  ):
    """
    Initialize the Gemini client.

    Args:
        api_keys: One or more Google AI Studio API keys. A single key (or
            single-element list) disables rotation; multiple keys enable
            rotation on rate-limit / invalid-key errors.
        model_name: Name of the Gemini model to use
        temperature: Temperature for generation, or None to omit sampling.
        supports_thinking: Whether to include thinking/reasoning output
        thinking_level: Thinking level (e.g. "HIGH", "LOW", None)
        max_tokens: Optional output limit, including thinking tokens.
    """
    # Must precede _rebuild_client: the SDK client is constructed with the
    # transport timeout derived from it.
    self.timeout = get_client_timeout(LLM_REQUEST_TIMEOUT_GEMINI)
    self._init_rotation(api_keys)
    self._rebuild_client(self._current_key or "")

    self.model_name = model_name
    self.temperature = temperature
    self.supports_thinking = supports_thinking
    self.thinking_level = thinking_level
    self.max_tokens = max_tokens
    self.tools = None
    self.system_instruction = None
    self._call_counter = 0

  def _rebuild_client(self, api_key: str) -> None:
    # The killable worker, not this long-lived parent object, owns the native
    # SDK client.  Rotation still calls this mixin hook before publishing the
    # new _current_key; there is deliberately no in-process transport to
    # rebuild or leak.
    del api_key
    self.client = None

  def bind_tools(self, tools: List[Dict[str, Any]]) -> "GeminiClient":
    """
    Bind tools/functions to the LLM for function calling.

    Args:
        tools: List of tool/function schemas in JSON format

    Returns:
        Self with tools bound
    """
    # Convert tools to Gemini format
    self.tools = self._convert_tools_to_gemini_format(tools)
    return self

  def _convert_tools_to_gemini_format(
      self, tools: List[Dict[str, Any]]
  ) -> List[types.Tool]:
    """
    Convert tool schemas to Gemini Tool format.

    New SDK uses lowercase types ('object', 'string', etc.) which is more intuitive.

    Args:
        tools: List of tool schemas

    Returns:
        List of Gemini Tool objects
    """
    function_declarations = []

    for tool in tools:
      params_kwarg = (
          {"parameters": tool["_gemini_parameters"]}
          if "_gemini_parameters" in tool
          else {"parameters_json_schema": tool.get("parameters", {})}
      )
      function_declarations.append(
          types.FunctionDeclaration(
              name=tool.get("name"),
              description=tool.get("description", ""),
              **params_kwarg,
          )
      )

    # Log tool schema stats for debugging 400 INVALID_ARGUMENT errors
    total_bytes = 0
    print(
        f"\n--- GeminiClient Tool Schema Summary ({len(function_declarations)}"
        " tools) ---"
    )
    for fd in function_declarations:
      fd_json = json.dumps(type(fd).to_json_dict(fd), default=str)
      size = len(fd_json.encode("utf-8"))
      total_bytes += size
      print(f"  {fd.name}: {size:,} bytes")
    print(f"  TOTAL: {total_bytes:,} bytes ({total_bytes / 1024:.1f} KB)")
    print("---\n", flush=True)

    # Wrap all functions in a single Tool object
    return [types.Tool(function_declarations=function_declarations)]

  @staticmethod
  def _tool_call_to_gemini_part(tool_call: Dict[str, Any]) -> types.Part:
    signature = tool_call.get("signature")
    if signature:
      signature = base64.b64decode(signature.encode("utf-8"))
    return types.Part(
        thought_signature=signature,
        function_call=types.FunctionCall(
            id=tool_call.get("id", ""),
            name=tool_call.get("name"),
            args=tool_call.get("args", {}),
        ),
    )

  def _messages_to_gemini_format(
      self, messages: List[Any]
  ) -> tuple[Optional[str], List[types.Content]]:
    """
    Convert custom or langchain messages to Gemini Content format.

    Args:
        messages: List of message objects (custom or langchain)

    Returns:
        Tuple of (system_instruction, contents)
    """
    system_instruction = None
    contents = []

    for msg in messages:
      # Get content from message
      content = getattr(msg, "content", "")

      if _is_message_type(msg, "system"):
        # System messages become system instruction
        if system_instruction is not None:
          system_instruction = (
              f"{system_instruction}\n{content}"
              if isinstance(content, str)
              else str(content)
          )
        else:
          system_instruction = (
              content if isinstance(content, str) else str(content)
          )

      elif _is_message_type(msg, "human"):
        # User message. Text only: `additional_data` is carried through
        # verbatim as text, and a URL appearing in it is never probed or
        # downloaded.
        parts = [
            types.Part(
                text=content if isinstance(content, str) else str(content)
            )
        ]

        contents.append(types.Content(role="user", parts=parts))

      elif _is_message_type(msg, "ai"):
        # Gemini signs individual native parts. Reassembling separately stored
        # text and tool calls changes their order and can lose signature-only
        # parts. Parsed SDK responses therefore carry their original parts.
        replay = getattr(msg, "gemini_replay", None)
        if replay is not None:
          if (
              not isinstance(replay, dict)
              or replay.get("content") != content
              or replay.get("tool_calls") != getattr(msg, "tool_calls", [])
          ):
            raise ValueError(
                "Gemini message was edited after its native parts were saved;"
                " refusing to replay stale signed content"
            )
          parts = [types.Part.model_validate(part) for part in replay["parts"]]
          if parts:
            contents.append(types.Content(role="model", parts=parts))
          continue

        # A message without a native part record (for example one constructed
        # by hand) is converted from its content and tool calls.
        parts = []
        tool_calls = getattr(msg, "tool_calls", None) or []
        calls_by_id = {
            call["id"]: call
            for call in tool_calls
            if call.get("id") is not None
        }
        seen_call_ids = set()

        # Add text content
        if content:
          if isinstance(content, str):
            parts.append(types.Part(text=content))
          elif isinstance(content, list):
            # Handle structured content
            for item in content:
              if isinstance(item, dict) and item.get("type") == "text":
                sig = item.get("signature", None)
                if sig:
                  sig = base64.b64decode(sig.encode("utf-8"))
                parts.append(
                    types.Part(
                        text=item.get("text", ""),
                        thought_signature=sig,
                    )
                )
              elif isinstance(item, dict) and item.get("type") == "thinking":
                sig = item.get("signature", None)
                if sig:
                  sig = base64.b64decode(sig.encode("utf-8"))
                parts.append(
                    types.Part(
                        text=item.get("thinking", ""),
                        thought=True,
                        thought_signature=sig,
                    )
                )
              elif isinstance(item, dict) and item.get("type") == "tool_use":
                call_id = item.get("id")
                if call_id is not None and call_id in seen_call_ids:
                  continue
                inline_call = {
                    "id": call_id,
                    "name": item.get("name"),
                    "args": item.get("input", {}),
                }
                call = calls_by_id.get(call_id, inline_call)
                if any(
                    call.get(key) != value for key, value in inline_call.items()
                ):
                  raise ValueError(
                      "Gemini inline tool call conflicts with normalized"
                      " tool_calls"
                  )
                parts.append(self._tool_call_to_gemini_part(call))
                if call_id is not None:
                  seen_call_ids.add(call_id)
              else:
                parts.append(types.Part(text=str(item)))

        # Add function calls if present
        if tool_calls:
          for tool_call in tool_calls:
            if tool_call.get("id") in seen_call_ids:
              continue
            parts.append(self._tool_call_to_gemini_part(tool_call))

        if parts:
          contents.append(types.Content(role="model", parts=parts))

      elif _is_message_type(msg, "tool"):
        # Keep the canonical Gemini shape: when a single AIMessage emits N tool
        # calls, the N ToolMessages collapse into one Content with N
        # function_response parts.
        tool_name = getattr(msg, "name", "")
        # Fallback: extract name from tool_call_id if missing
        if not tool_name:
          tool_call_id = getattr(msg, "tool_call_id", "") or ""
          if tool_call_id.startswith("call_"):
            id_parts = tool_call_id.split("_")
            if len(id_parts) >= 2:
              tool_name = id_parts[1]
        response_part = types.Part(
            function_response=types.FunctionResponse(
                id=msg.tool_call_id,
                name=tool_name,
                response={"response": content},
            )
        )
        # Merge into the previous Content if it's an existing function_response
        # turn (i.e. role=user and every part is a function_response); otherwise
        # start a new one.
        if (
            contents
            and contents[-1].role == "user"
            and contents[-1].parts
            and all(
                getattr(p, "function_response", None) is not None
                for p in contents[-1].parts
            )
        ):
          contents[-1].parts.append(response_part)
        else:
          contents.append(types.Content(role="user", parts=[response_part]))

    return system_instruction, contents

  def _parse_gemini_response(self, response: Any) -> AIMessage:
    """
    Parse Gemini response into custom AIMessage format.

    Args:
        response: Gemini response object

    Returns:
        AIMessage with content and tool calls
    """
    content_parts = []
    tool_calls = []
    native_parts = []
    all_parts_native = True

    # Only iterate candidate.content.parts for consistent structured output.
    # Do NOT append response.text as a raw string — it duplicates text already
    # in parts, loses signature metadata, and breaks round-tripping through
    # _messages_to_gemini_format() which expects all items to be dicts.
    if hasattr(response, "candidates") and response.candidates:
      for candidate in response.candidates:
        if hasattr(candidate, "content") and hasattr(
            candidate.content, "parts"
        ):
          for part in candidate.content.parts or []:
            if isinstance(part, types.Part):
              native_part = part.model_dump(mode="json", exclude_none=True)
              native_parts.append(native_part)
            else:
              # A caller may supply objects that are not SDK Parts. The
              # normalized message is built without a native part record.
              native_part = None
              all_parts_native = False
            signature = (
                part.thought_signature
                if hasattr(part, "thought_signature") and part.thought_signature
                else None
            )
            if signature:
              base64_bytes = base64.b64encode(signature)
              signature = base64_bytes.decode("utf-8")

            # Check for thinking/thought content (Gemini thinking mode)
            if hasattr(part, "thought") and part.thought:
              content_parts.append({
                  "type": "thinking",
                  "thinking": part.text,
                  "signature": signature,
              })
            elif hasattr(part, "text") and part.text is not None:
              content_parts.append(
                  {"type": "text", "text": part.text, "signature": signature}
              )

            # Check for function calls
            if hasattr(part, "function_call") and part.function_call:
              fc = part.function_call
              # Parsing happens after the subprocess has been reaped, and
              # concurrent invokes on one client can parse in parallel.
              # Keep the per-client sequence atomic so identical calls never
              # receive the same tool-call id.
              with self._get_client_state_lock():
                self._call_counter = getattr(self, "_call_counter", 0) + 1
                call_counter = self._call_counter

              # Gemini 3 returns a unique provider-issued id with every
              # functionCall and requires the matching functionResponse to
              # preserve it exactly (see Google's function-calling docs).
              # Prefer it over a synthetic id so identity survives intact;
              # a response (or model) that does not provide one gets the
              # synthetic id below.
              provider_call_id = getattr(fc, "id", None)
              if isinstance(provider_call_id, str) and provider_call_id:
                call_id = provider_call_id
              else:
                args_str = json.dumps(fc.args, sort_keys=True)
                args_hash = hashlib.md5(args_str.encode()).hexdigest()[:8]
                # Format: call_<function_name>_<hash>_<counter>
                call_id = f"call_{fc.name}_{args_hash}_{call_counter}"
                if native_part is not None:
                  # Some providers omit IDs. Record the synthetic id in the
                  # saved part without mutating the provider response object.
                  native_part["function_call"]["id"] = call_id
              tool_call = {
                  "id": call_id,
                  "name": fc.name,
                  "args": dict(fc.args) if hasattr(fc, "args") else {},
                  "signature": signature,
              }
              tool_calls.append(tool_call)
              # Keep the position visible to verifier renderers, which already
              # understand this canonical inline shape. Execution still uses
              # tool_calls above; renderers deduplicate the shared call ID.
              content_parts.append({
                  "type": "tool_use",
                  "id": call_id,
                  "name": fc.name,
                  "input": copy.deepcopy(tool_call["args"]),
              })

    # Fallback: if no content was extracted from parts, use response.text
    # as a structured dict (not raw string) to handle edge cases.
    if not content_parts and not tool_calls:
      try:
        fallback_text = response.text if hasattr(response, "text") else None
      except Exception:
        fallback_text = None
      if fallback_text:
        content_parts.append(
            {"type": "text", "text": fallback_text, "signature": None}
        )

    # Attach token usage for reporting and cost accounting. google-genai
    # counts the reply and the model's thoughts separately, and counts the
    # results of built-in tools that are fed back to the model apart from the
    # prompt; its total is the sum of the four. Each goes where it is paid
    # for: thoughts are output, fed-back tool results are input.
    um = getattr(response, "usage_metadata", None)
    prompt = usage_count(usage_field(um, "prompt_token_count"))
    tool_prompt = usage_count(usage_field(um, "tool_use_prompt_token_count"))
    candidates = usage_count(usage_field(um, "candidates_token_count"))
    thoughts = usage_count(usage_field(um, "thoughts_token_count"))
    usage = usage_dict(
        (
            None
            if prompt is None and tool_prompt is None
            else (prompt or 0) + (tool_prompt or 0)
        ),
        (
            None
            if candidates is None and thoughts is None
            else (candidates or 0) + (thoughts or 0)
        ),
        usage_field(um, "total_token_count"),
        cache_read_tokens=usage_field(um, "cached_content_token_count"),
        reasoning_tokens=thoughts,
    )
    # Preserve provider-owned enums; invoke_with_retry enforces this record
    # before any body (including partial text) can enter scoring.
    finish_reason = None
    block_reason = None
    candidates = list(getattr(response, "candidates", None) or [])
    if candidates:
      fr = getattr(candidates[0], "finish_reason", None)
      if fr is not None:
        finish_reason = getattr(fr, "name", None) or str(fr)
    prompt_feedback = getattr(response, "prompt_feedback", None)
    if prompt_feedback is not None:
      raw_block_reason = getattr(prompt_feedback, "block_reason", None)
      if raw_block_reason is not None:
        block_reason = getattr(raw_block_reason, "name", None) or str(
            raw_block_reason
        )
        if str(block_reason).upper().endswith("UNSPECIFIED"):
          block_reason = None
        else:
          # Any concrete PromptFeedback.block_reason proves that Gemini
          # blocked the prompt. Normalize it to the semantic category so new
          # SDK enum members cannot silently become generic/unknown failures.
          block_reason = "policy_block"
    if block_reason is None and len(candidates) != 1:
      # The benchmark asks Gemini for one candidate. Combining bodies from
      # multiple candidates while trusting only candidate zero's finish reason
      # could admit text/tool calls from a blocked secondary candidate.
      block_reason = "candidate_count_invalid"
    replay_metadata = {}
    if native_parts and all_parts_native:
      replay_metadata["gemini_replay"] = {
          "parts": native_parts,
          # Independent snapshots detect later normalized-message edits;
          # replay must not silently send a different text/tool-call history.
          "content": copy.deepcopy(content_parts),
          "tool_calls": copy.deepcopy(tool_calls),
      }
    return AIMessage(
        content=content_parts,
        tool_calls=tool_calls,
        usage_metadata=usage,
        finish_reason=finish_reason,
        terminal_outcome=terminal_outcome(
            source="gemini",
            # A malformed reply that still carries valid tool calls proceeds
            # as tool use, as in every harness; finish_reason keeps the enum.
            status=(
                "STOP"
                if finish_reason == "MALFORMED_FUNCTION_CALL" and tool_calls
                else finish_reason
            ),
            detail_code=block_reason,
            provider="google",
        ),
        **replay_metadata,
    )

  def _generation_payload(self, system_instruction, contents):
    """Build the native SDK payload without worker controls or credentials."""
    config_kwargs = {}
    if self.temperature is not None:
      config_kwargs["temperature"] = self.temperature
    if self.max_tokens is not None:
      config_kwargs["max_output_tokens"] = self.max_tokens

    if system_instruction:
      config_kwargs["system_instruction"] = system_instruction

    if self.tools:
      config_kwargs["tools"] = self.tools

    if self.supports_thinking:
      thinking_kwargs = {"include_thoughts": True}
      if self.thinking_level:
        thinking_kwargs["thinking_level"] = self.thinking_level
      config_kwargs["thinking_config"] = types.ThinkingConfig(**thinking_kwargs)

    generate_config = types.GenerateContentConfig(**config_kwargs)
    return {
        "model_name": self.model_name,
        "contents": [
            content.model_dump(mode="json", exclude_none=True)
            for content in contents
        ],
        "config": generate_config.model_dump(mode="json", exclude_none=True),
    }

  def request_payload_bytes(self, messages: List[Any]) -> int:
    """Measure the native SDK payload, not duplicated audit/replay snapshots.

    Conversion validates native replay exactly as invoke does. This method
    neither sends a request nor updates the sticky system instruction. It
    includes every signed native part and the actual bound tool/config fields;
    credentials, timeout controls, and the worker envelope are excluded. This
    is serialized SDK payload size, not a token count or HTTP wire-byte count.
    """
    system_instruction, contents = self._messages_to_gemini_format(messages)
    with self._get_client_state_lock():
      effective_system_instruction = (
          system_instruction
          if system_instruction is not None
          else self.system_instruction
      )
    payload = self._generation_payload(effective_system_instruction, contents)
    return len(
        json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode()
    )

  def invoke(self, messages: List[Any]) -> AIMessage:
    """Invoke Gemini, preserving its native parts and sticky system state."""
    system_instruction, contents = self._messages_to_gemini_format(messages)

    # The system instruction is sticky: a caller that omits the system
    # message on a later turn reuses the last explicit one. Never build this
    # request from another concurrent invocation's explicit instruction.
    with self._get_client_state_lock():
      if system_instruction is not None:
        self.system_instruction = system_instruction
      effective_system_instruction = (
          system_instruction
          if system_instruction is not None
          else self.system_instruction
      )
    payload = self._generation_payload(effective_system_instruction, contents)

    # Snapshot the exact credential this request will use.  The child owns its
    # SDK client, so the parent lock is needed only for this atomic read, not
    # for the network lifetime.  If an older request fails after another call
    # has rotated the pool, _handle_key_failure marks the older failed_key and
    # never cools/rebuilds the replacement.
    with self._get_client_state_lock():
      failed_key = self._current_key

    request_timeout = current_request_timeout(self.timeout)
    request = {
        "protocol_version": _WORKER_PROTOCOL_VERSION,
        "api_key": failed_key or "",
        "timeout_ms": max(1, int(request_timeout * 1000)),
        **payload,
    }

    try:
      response_payload = _run_worker_process(
          request,
          deadline_seconds=current_request_timeout(
              self.timeout + _OUTER_WAIT_MARGIN_SECONDS
          ),
      )
      try:
        response = types.GenerateContentResponse.model_validate(
            response_payload
        )
      except Exception as exc:
        raise _worker_infra(
            "success payload is not a valid GenerateContentResponse"
        ) from exc
    except Exception as exc:
      # Do this only after _run_worker_process has synchronously reaped the
      # child.  A retry can therefore never overlap a live local SDK request.
      self._handle_key_failure(exc, failed_key)
      raise

    # Parse in the parent so call-id counters and the existing AIMessage
    # contract remain unchanged across the process boundary.
    return self._parse_gemini_response(response)
