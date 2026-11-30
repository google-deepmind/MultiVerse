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

"""Killable subprocess boundary for one native Gemini SDK request.

The parent sends one JSON request on stdin and receives one JSON envelope on
stdout.  Credentials are deliberately part of the stdin payload rather than
argv, so they do not appear in process listings.  SDK objects never cross the
process boundary: google-genai Pydantic models are reconstructed from JSON in
the worker and the response is converted back to JSON before exit.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
from typing import Any

# Gemini support is AI Studio-only.  Clear the google-genai SDK's ambient
# Vertex switch before importing the SDK, and repeat the scrub at request time
# in case a long-lived caller mutates the process environment after import.
os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)

from google import genai
from google.genai import types

from multiverse.exceptions import structured_auth_code_from_exception

PROTOCOL_VERSION = 2
MAX_REQUEST_BYTES = 64 * 1024 * 1024
MAX_RESPONSE_BYTES = 64 * 1024 * 1024

_RESPONSE_EXCLUDE_FIELDS = {
    # The evaluator consumes candidates, usage, and finish reason.  The raw
    # HTTP response owns transport objects and ``parsed`` may be an arbitrary
    # caller-defined Pydantic model, so neither belongs on the wire.
    "sdk_http_response",
    "parsed",
}


def _json_error_attribute(exc: Exception, name: str) -> Any:
  """Return one exception attribute in a JSON-safe, classification-friendly form."""
  value = getattr(exc, name, None)
  if callable(value):
    try:
      value = value()
    except Exception:
      return None
  if value is None or isinstance(value, (str, int, float, bool)):
    return value
  enum_value = getattr(value, "value", None)
  if isinstance(enum_value, (str, int, float, bool)):
    return enum_value
  try:
    return int(value)
  except (TypeError, ValueError):
    return str(value)


def _error_envelope(exc: Exception, *, infra: bool = False) -> dict[str, Any]:
  return {
      "protocol_version": PROTOCOL_VERSION,
      "ok": False,
      "error": {
          "module": type(exc).__module__,
          "type": type(exc).__name__,
          "message": str(exc),
          "status_code": _json_error_attribute(exc, "status_code"),
          "code": _json_error_attribute(exc, "code"),
          # Preserve only an exact, fixed-vocabulary machine code. Raw error
          # details and arbitrary reason prose never receive skip authority.
          "auth_code": structured_auth_code_from_exception(exc),
          "infra": bool(infra),
      },
  }


def _validate_request(payload: Any) -> dict[str, Any]:
  if not isinstance(payload, dict):
    raise ValueError("worker request must be a JSON object")
  if payload.get("protocol_version") != PROTOCOL_VERSION:
    raise ValueError("unsupported Gemini worker protocol version")

  model_name = payload.get("model_name")
  if not isinstance(model_name, str) or not model_name:
    raise ValueError("worker request has no valid model_name")
  timeout_ms = payload.get("timeout_ms")
  if (
      not isinstance(timeout_ms, int)
      or isinstance(timeout_ms, bool)
      or timeout_ms <= 0
  ):
    raise ValueError("worker request has no valid timeout_ms")
  contents = payload.get("contents")
  if not isinstance(contents, list):
    raise ValueError("worker request contents must be a list")
  config = payload.get("config")
  if not isinstance(config, dict):
    raise ValueError("worker request config must be an object")

  # Vertex AI routing is not supported; a request that names it is rejected.
  vertex_fields = {
      "use_vertex",
      "vertex_project",
      "vertex_location",
  }.intersection(payload)
  if vertex_fields:
    raise ValueError("Gemini worker request contains unsupported Vertex fields")
  api_key = payload.get("api_key")
  if not isinstance(api_key, str) or not api_key:
    raise ValueError("AI Studio worker request has no API key")
  return payload


def execute_request(payload: dict[str, Any]) -> dict[str, Any]:
  """Execute one validated request and return a JSON-safe success envelope."""
  os.environ.pop("GOOGLE_GENAI_USE_VERTEXAI", None)
  payload = _validate_request(payload)
  timeout_ms = payload["timeout_ms"]
  http_options = types.HttpOptions(timeout=timeout_ms)

  # These model_validate calls are the explicit wire boundary.  In particular,
  # Pydantic restores thought_signature bytes from their JSON base64 form.
  contents = [
      types.Content.model_validate(item) for item in payload["contents"]
  ]
  config = types.GenerateContentConfig.model_validate(payload["config"])

  client = genai.Client(
      vertexai=False,
      api_key=payload["api_key"],
      http_options=http_options,
  )

  try:
    response = client.models.generate_content(
        model=payload["model_name"],
        contents=contents,
        config=config,
    )
    response_payload = response.model_dump(
        mode="json",
        exclude_none=True,
        exclude=_RESPONSE_EXCLUDE_FIELDS,
    )
    return {
        "protocol_version": PROTOCOL_VERSION,
        "ok": True,
        "response": response_payload,
    }
  finally:
    # Explicit close matters for a short-lived process too: it releases the
    # HTTP pool before the success envelope is written and process exit begins.
    # Cleanup must not replace a provider error (and process exit is the final
    # resource boundary if a buggy SDK close itself fails).
    try:
      client.close()
    except Exception:
      pass


def _encode_envelope(envelope: dict[str, Any]) -> bytes:
  encoded = json.dumps(
      envelope,
      ensure_ascii=False,
      separators=(",", ":"),
  ).encode("utf-8")
  if len(encoded) <= MAX_RESPONSE_BYTES:
    return encoded
  fallback = _error_envelope(
      RuntimeError(
          "Gemini worker response exceeded"
          f" {MAX_RESPONSE_BYTES} bytes and was not returned"
      ),
      infra=True,
  )
  return json.dumps(fallback, separators=(",", ":")).encode("utf-8")


def main() -> int:
  try:
    raw = sys.stdin.buffer.read(MAX_REQUEST_BYTES + 1)
    if len(raw) > MAX_REQUEST_BYTES:
      raise ValueError(
          f"Gemini worker request exceeded {MAX_REQUEST_BYTES} bytes"
      )
    payload = json.loads(raw.decode("utf-8"))
    # Keep the protocol channel clean even if the SDK or auth stack prints.
    with contextlib.redirect_stdout(sys.stderr):
      envelope = execute_request(payload)
  except Exception as exc:  # noqa: BLE001 - errors cross as a typed DTO
    envelope = _error_envelope(exc, infra=not _looks_like_provider_error(exc))

  sys.stdout.buffer.write(_encode_envelope(envelope))
  sys.stdout.buffer.flush()
  return 0


def _looks_like_provider_error(exc: Exception) -> bool:
  """Distinguish SDK/provider failures from malformed worker requests."""
  if isinstance(exc, (TimeoutError, ConnectionError)):
    return True
  module = type(exc).__module__
  return module.startswith((
      "google.",
      "httpx",
      "httpcore",
      "requests",
      "urllib3",
  ))


if __name__ == "__main__":
  raise SystemExit(main())
