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

"""Fail-closed ASGI boundary for MultiVerse's text-only vLLM service.

The middleware is loaded by vLLM through ``--middleware``.  It intentionally
does not use vLLM's route or request models: authorization, endpoint
allowlisting, and request-size enforcement must happen before a request enters
the serving application.

Only non-secret, server-owned settings are accepted from the process
environment:

``MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256``
    The hexadecimal SHA-256 digest of the independently provisioned inference
    bearer token.  The raw token must never be placed in the container.

``MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES``
    The measured, profile-specific maximum serialized chat request size.  No
    arbitrary fallback is provided: an operator must choose and test the bound.

``MULTIVERSE_VLLM_DEPLOYMENT_ID`` / ``MULTIVERSE_VLLM_PROFILE_HASH`` /
``MULTIVERSE_VLLM_IMAGE_DIGEST``
    Non-secret identity injected by the trusted controller.  The guard adds it
    to authenticated model-list responses so a benchmark cannot reuse a stale
    smoke report against a different process.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
from typing import Any
from typing import Awaitable
from typing import Callable
from typing import Mapping
from typing import MutableMapping

ASGIMessage = MutableMapping[str, Any]
ASGIReceive = Callable[[], Awaitable[ASGIMessage]]
ASGISend = Callable[[ASGIMessage], Awaitable[None]]
ASGIApp = Callable[[Mapping[str, Any], ASGIReceive, ASGISend], Awaitable[None]]

_TOKEN_DIGEST_ENV = "MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256"
_MAX_BODY_ENV = "MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES"
_DEPLOYMENT_ID_ENV = "MULTIVERSE_VLLM_DEPLOYMENT_ID"
_PROFILE_HASH_ENV = "MULTIVERSE_VLLM_PROFILE_HASH"
_IMAGE_DIGEST_ENV = "MULTIVERSE_VLLM_IMAGE_DIGEST"
_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}\Z")
_LOWER_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}\Z")
_DEPLOYMENT_ID_RE = re.compile(r"[0-9a-f]{32}\Z")
_IMAGE_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}\Z")
_TOKEN68_RE = re.compile(rb"[A-Za-z0-9\-._~+/]+={0,}\Z")
_ALLOWED_HTTP_ROUTES = {
    ("GET", "/v1/models"),
    ("POST", "/v1/chat/completions"),
}
_ALLOWED_METHODS_BY_PATH = {
    "/v1/models": {"GET"},
    "/v1/chat/completions": {"POST"},
}
_MEDIA_PART_TYPES = {
    "audio",
    "audio_embeds",
    "file",
    "image",
    "image_embeds",
    "image_pil",
    "image_url",
    "input_audio",
    "input_file",
    "input_image",
    "input_video",
    "video",
    "video_url",
}
_MEDIA_FIELD_NAMES = {
    "audio",
    "audio_embeds",
    "audio_url",
    "file",
    "file_data",
    "file_id",
    "file_url",
    "image",
    "image_embeds",
    "image_pil",
    "image_url",
    "input_audio",
    "input_file",
    "input_image",
    "input_video",
    "video",
    "video_url",
}
_MEDIA_REQUEST_CONTROL_FIELDS = {
    "media_io_kwargs",
    "mm_processor_kwargs",
}
_ATTESTATION_HEADER_NAMES = frozenset({
    b"x-multiverse-deployment-id",
    b"x-multiverse-profile-hash",
    b"x-multiverse-image-digest",
    b"x-multiverse-policy-version",
})


class _ClientDisconnected(Exception):
  """Stop processing a request whose peer has already disconnected."""


class InferenceGuard:
  """Authenticate and narrow vLLM to MultiVerse's required HTTP surface."""

  def __init__(self, app: ASGIApp):
    self._app = app
    self._expected_token_digest = _read_token_digest()
    self._max_body_bytes = _read_max_body_bytes()
    self._attestation_headers = _read_attestation_headers()

  async def __call__(
      self,
      scope: Mapping[str, Any],
      receive: ASGIReceive,
      send: ASGISend,
  ) -> None:
    scope_type = scope.get("type")

    # ASGI lifespan is not an externally reachable endpoint.  vLLM must be
    # able to start and stop its application normally.
    if scope_type == "lifespan":
      await self._app(scope, receive, send)
      return

    if scope_type == "websocket":
      await send({"type": "websocket.close", "code": 1008})
      return

    if scope_type != "http":
      return

    method = str(scope.get("method", "")).upper()
    path = str(scope.get("path", ""))
    if (method, path) not in _ALLOWED_HTTP_ROUTES:
      if path in _ALLOWED_METHODS_BY_PATH:
        await _send_json(send, 405, "method_not_allowed")
      else:
        await _send_json(send, 404, "not_found")
      return

    presented_token = _extract_bearer_token(scope.get("headers", ()))
    if presented_token is None:
      await _send_json(
          send,
          401,
          "unauthorized",
          extra_headers=((b"www-authenticate", b"Bearer"),),
      )
      return

    presented_digest = hashlib.sha256(presented_token).digest()
    if not hmac.compare_digest(presented_digest, self._expected_token_digest):
      await _send_json(
          send,
          401,
          "unauthorized",
          extra_headers=((b"www-authenticate", b"Bearer"),),
      )
      return

    try:
      request_body = await _read_bounded_body(receive, self._max_body_bytes)
    except _ClientDisconnected:
      return
    if request_body is None:
      await _send_json(send, 413, "request_too_large")
      return

    replayed = False

    async def replay_receive() -> ASGIMessage:
      nonlocal replayed
      if not replayed:
        replayed = True
        return {
            "type": "http.request",
            "body": request_body,
            "more_body": False,
        }
      return await receive()

    downstream_scope = _without_authorization(scope)

    if method == "GET":
      if request_body:
        await _send_json(send, 400, "invalid_request")
        return
      await self._app(
          downstream_scope,
          replay_receive,
          _attesting_send(send, self._attestation_headers),
      )
      return

    try:
      payload = json.loads(request_body)
    except (UnicodeDecodeError, json.JSONDecodeError):
      await _send_json(send, 400, "invalid_json")
      return

    if not isinstance(payload, dict):
      await _send_json(send, 400, "invalid_request")
      return

    if _contains_explicit_media(payload):
      await _send_json(send, 400, "media_not_allowed")
      return

    # Forward the original send callable directly.  In particular, do not
    # buffer ``http.response.body`` events: vLLM's streaming response chunks
    # must leave the container unchanged.
    await self._app(downstream_scope, replay_receive, send)


def _read_token_digest() -> bytes:
  value = os.environ.get(_TOKEN_DIGEST_ENV, "")
  if not _SHA256_HEX_RE.fullmatch(value):
    raise RuntimeError(
        f"{_TOKEN_DIGEST_ENV} must be exactly one SHA-256 hex digest"
    )
  return bytes.fromhex(value)


def _read_max_body_bytes() -> int:
  value = os.environ.get(_MAX_BODY_ENV, "")
  if not value.isascii() or not value.isdecimal() or len(value) > 20:
    raise RuntimeError(f"{_MAX_BODY_ENV} must be a positive integer")
  result = int(value, 10)
  if result <= 0:
    raise RuntimeError(f"{_MAX_BODY_ENV} must be a positive integer")
  return result


def _read_attestation_headers() -> tuple[tuple[bytes, bytes], ...]:
  deployment_id = os.environ.get(_DEPLOYMENT_ID_ENV, "")
  profile_hash = os.environ.get(_PROFILE_HASH_ENV, "")
  image_digest = os.environ.get(_IMAGE_DIGEST_ENV, "")
  if not _DEPLOYMENT_ID_RE.fullmatch(deployment_id):
    raise RuntimeError(f"{_DEPLOYMENT_ID_ENV} is invalid")
  if not _LOWER_SHA256_HEX_RE.fullmatch(profile_hash):
    raise RuntimeError(f"{_PROFILE_HASH_ENV} is invalid")
  if not _IMAGE_DIGEST_RE.fullmatch(image_digest):
    raise RuntimeError(f"{_IMAGE_DIGEST_ENV} is invalid")
  return (
      (b"x-multiverse-deployment-id", deployment_id.encode("ascii")),
      (b"x-multiverse-profile-hash", profile_hash.encode("ascii")),
      (b"x-multiverse-image-digest", image_digest.encode("ascii")),
      (b"x-multiverse-policy-version", b"1"),
  )


def _without_authorization(scope: Mapping[str, Any]) -> Mapping[str, Any]:
  """Return a downstream scope that cannot expose the raw bearer token."""
  copied = dict(scope)
  raw_headers = scope.get("headers", ())
  headers: list[tuple[bytes, bytes]] = []
  if isinstance(raw_headers, (list, tuple)):
    for item in raw_headers:
      if (
          isinstance(item, (list, tuple))
          and len(item) == 2
          and isinstance(item[0], bytes)
          and isinstance(item[1], bytes)
          and item[0].lower() != b"authorization"
      ):
        headers.append((item[0], item[1]))
  copied["headers"] = headers
  return copied


def _attesting_send(
    send: ASGISend,
    attestation_headers: tuple[tuple[bytes, bytes], ...],
) -> ASGISend:
  async def wrapped(message: ASGIMessage) -> None:
    if message.get("type") == "http.response.start":
      copied = dict(message)
      raw_headers = message.get("headers", ())
      headers: list[tuple[bytes, bytes]] = []
      if isinstance(raw_headers, (list, tuple)):
        for item in raw_headers:
          if (
              isinstance(item, (list, tuple))
              and len(item) == 2
              and isinstance(item[0], bytes)
              and isinstance(item[1], bytes)
              and item[0].lower() not in _ATTESTATION_HEADER_NAMES
          ):
            headers.append((item[0], item[1]))
      headers.extend(attestation_headers)
      copied["headers"] = headers
      await send(copied)
      return
    await send(message)

  return wrapped


def _extract_bearer_token(headers: Any) -> bytes | None:
  if not isinstance(headers, (list, tuple)):
    return None

  authorization_values: list[bytes] = []
  for header in headers:
    if not isinstance(header, (list, tuple)) or len(header) != 2:
      return None
    name, value = header
    if not isinstance(name, bytes) or not isinstance(value, bytes):
      return None
    if name.lower() == b"authorization":
      authorization_values.append(value)

  if len(authorization_values) != 1:
    return None

  value = authorization_values[0]
  if len(value) > 4096:
    return None
  pieces = value.split(b" ")
  if len(pieces) != 2 or pieces[0].lower() != b"bearer":
    return None
  token = pieces[1]
  if not _TOKEN68_RE.fullmatch(token):
    return None
  return token


async def _read_bounded_body(
    receive: ASGIReceive, max_body_bytes: int
) -> bytes | None:
  body = bytearray()
  while True:
    message = await receive()
    if message.get("type") == "http.disconnect":
      raise _ClientDisconnected
    if message.get("type") != "http.request":
      continue
    chunk = message.get("body", b"")
    if not isinstance(chunk, bytes):
      return b""
    if len(body) + len(chunk) > max_body_bytes:
      return None
    body.extend(chunk)
    if not message.get("more_body", False):
      return bytes(body)


def _contains_explicit_media(payload: Mapping[str, Any]) -> bool:
  if _mapping_has_media_key(payload) or _mapping_has_any_key(
      payload, _MEDIA_REQUEST_CONTROL_FIELDS
  ):
    return True
  modalities = payload.get("modalities")
  if isinstance(modalities, list) and any(
      not isinstance(item, str) or item.lower() != "text" for item in modalities
  ):
    return True

  messages = payload.get("messages")
  if not isinstance(messages, list):
    return False

  for message in messages:
    if not isinstance(message, dict):
      continue

    if _mapping_has_media_key(message):
      return True

    content = message.get("content")
    if isinstance(content, dict):
      parts = (content,)
    elif isinstance(content, list):
      parts = content
    else:
      continue
    for part in parts:
      if not isinstance(part, dict):
        continue
      part_type = part.get("type")
      if isinstance(part_type, str):
        normalized_type = part_type.lower()
        if normalized_type in _MEDIA_PART_TYPES:
          return True
      if _mapping_has_media_key(part):
        return True
  return False


def _mapping_has_media_key(value: Mapping[str, Any]) -> bool:
  return _mapping_has_any_key(value, _MEDIA_FIELD_NAMES)


def _mapping_has_any_key(value: Mapping[str, Any], names: set[str]) -> bool:
  for key in value:
    if not isinstance(key, str):
      continue
    if key.lower() in names:
      return True
  return False


async def _send_json(
    send: ASGISend,
    status: int,
    error: str,
    *,
    extra_headers: tuple[tuple[bytes, bytes], ...] = (),
) -> None:
  body = json.dumps(
      {"error": error}, separators=(",", ":"), sort_keys=True
  ).encode("utf-8")
  headers = (
      (b"content-type", b"application/json"),
      (b"content-length", str(len(body)).encode("ascii")),
      (b"cache-control", b"no-store"),
  ) + extra_headers
  await send({
      "type": "http.response.start",
      "status": status,
      "headers": list(headers),
  })
  await send({"type": "http.response.body", "body": body})


__all__ = ["InferenceGuard"]
