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

"""Security-contract tests for the vLLM ASGI inference boundary."""

from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from multiverse.vllm_deployment.inference_guard import InferenceGuard

_TOKEN = "test-token-with-more-than-enough-randomness"
_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()
_ENV = {
    "MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256": _DIGEST,
    "MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES": "1048576",
    "MULTIVERSE_VLLM_DEPLOYMENT_ID": "1" * 32,
    "MULTIVERSE_VLLM_PROFILE_HASH": "2" * 64,
    "MULTIVERSE_VLLM_IMAGE_DIGEST": "sha256:" + "3" * 64,
}


class RecordingApp:

  def __init__(self, response_chunks: tuple[bytes, ...] = (b"ok",)):
    self.calls: list[dict[str, Any]] = []
    self.response_chunks = response_chunks

  async def __call__(self, scope, receive, send):
    body = bytearray()
    if scope["type"] == "http" and scope["method"] == "POST":
      while True:
        message = await receive()
        body.extend(message.get("body", b""))
        if not message.get("more_body", False):
          break
    self.calls.append({"scope": scope, "body": bytes(body)})
    if scope["type"] == "lifespan":
      return
    await send({
        "type": "http.response.start",
        "status": 200,
        "headers": [],
    })
    for index, chunk in enumerate(self.response_chunks):
      await send({
          "type": "http.response.body",
          "body": chunk,
          "more_body": index < len(self.response_chunks) - 1,
      })


def _build_guard(app: RecordingApp, **env_overrides: str) -> InferenceGuard:
  env = {**_ENV, **env_overrides}
  with patch.dict("os.environ", env, clear=True):
    return InferenceGuard(app)


def _authorization(token: str = _TOKEN) -> tuple[bytes, bytes]:
  return (b"authorization", f"Bearer {token}".encode("ascii"))


def _invoke(
    guard: InferenceGuard,
    *,
    method: str = "POST",
    path: str = "/v1/chat/completions",
    headers: list[tuple[bytes, bytes]] | None = None,
    chunks: tuple[bytes, ...] | None = None,
    scope_type: str = "http",
) -> list[dict[str, Any]]:
  sent: list[dict[str, Any]] = []
  incoming: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
  if chunks is None:
    chunks = (b'{"messages":[]}',) if method == "POST" else (b"",)
  for index, chunk in enumerate(chunks):
    incoming.put_nowait({
        "type": "http.request",
        "body": chunk,
        "more_body": index < len(chunks) - 1,
    })

  async def receive() -> dict[str, Any]:
    return await incoming.get()

  async def send(message: dict[str, Any]) -> None:
    sent.append(message)

  scope: dict[str, Any] = {
      "type": scope_type,
      "method": method,
      "path": path,
      "headers": headers if headers is not None else [_authorization()],
  }
  asyncio.run(guard(scope, receive, send))
  return sent


def _status(messages: list[dict[str, Any]]) -> int:
  return next(
      message["status"]
      for message in messages
      if message["type"] == "http.response.start"
  )


def _response_body(messages: list[dict[str, Any]]) -> bytes:
  return b"".join(
      message.get("body", b"")
      for message in messages
      if message["type"] == "http.response.body"
  )


@pytest.mark.parametrize(
    "digest",
    ["", "0" * 63, "g" * 64, "0" * 64 + " ", "sha256:" + "0" * 64],
)
def test_startup_rejects_missing_or_malformed_token_digest(digest):
  with (
      patch.dict(
          "os.environ",
          {**_ENV, "MULTIVERSE_VLLM_INFERENCE_TOKEN_SHA256": digest},
          clear=True,
      ),
      pytest.raises(RuntimeError, match="SHA-256 hex digest"),
  ):
    InferenceGuard(RecordingApp())


@pytest.mark.parametrize("bound", ["", "0", "-1", "1.5", " 10", "1_000"])
def test_startup_rejects_missing_or_invalid_body_bound(bound):
  with (
      patch.dict(
          "os.environ",
          {**_ENV, "MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES": bound},
          clear=True,
      ),
      pytest.raises(RuntimeError, match="positive integer"),
  ):
    InferenceGuard(RecordingApp())


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/invocations"),
        ("POST", "/inference/v1/generate"),
        ("POST", "/pause"),
        ("POST", "/resume"),
        ("POST", "/scale_elastic_ep"),
        ("POST", "/update_weights"),
        ("POST", "/abort_requests"),
        ("POST", "/tokenize"),
        ("POST", "/detokenize"),
        ("GET", "/tokenizer_info"),
        ("GET", "/server_info"),
        ("POST", "/collective_rpc"),
        ("GET", "/metrics"),
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/arbitrary"),
    ],
)
def test_all_non_allowlisted_routes_are_blocked_before_downstream(method, path):
  app = RecordingApp()
  messages = _invoke(_build_guard(app), method=method, path=path, headers=[])

  assert _status(messages) == 404
  assert not app.calls


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/v1/models"),
        ("DELETE", "/v1/models"),
        ("GET", "/v1/chat/completions"),
        ("PUT", "/v1/chat/completions"),
    ],
)
def test_wrong_methods_are_blocked_before_downstream(method, path):
  app = RecordingApp()
  messages = _invoke(_build_guard(app), method=method, path=path, headers=[])

  assert _status(messages) == 405
  assert not app.calls


@pytest.mark.parametrize(
    "headers",
    [
        [],
        [(b"authorization", b"Basic abc")],
        [(b"authorization", b"Bearer")],
        [(b"authorization", b"Bearer  token")],
        [(b"authorization", b"Bearer token with spaces")],
        [(b"authorization", b"Bearer wrong-token")],
        [
            (b"authorization", f"Bearer {_TOKEN}".encode("ascii")),
            (b"Authorization", f"Bearer {_TOKEN}".encode("ascii")),
        ],
    ],
)
def test_missing_malformed_wrong_and_duplicate_authorization_fail(headers):
  app = RecordingApp()
  messages = _invoke(_build_guard(app), headers=headers)

  assert _status(messages) == 401
  assert json.loads(_response_body(messages)) == {"error": "unauthorized"}
  assert _TOKEN.encode("ascii") not in repr(messages).encode("utf-8")
  assert not app.calls


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/v1/models"),
        ("POST", "/v1/chat/completions"),
    ],
)
def test_only_allowed_endpoint_method_pairs_reach_downstream(method, path):
  app = RecordingApp()
  messages = _invoke(_build_guard(app), method=method, path=path)

  assert _status(messages) == 200
  assert len(app.calls) == 1
  assert not any(
      name.lower() == b"authorization"
      for name, _value in app.calls[0]["scope"]["headers"]
  )


def test_model_list_response_is_bound_to_the_live_guard_instance():
  app = RecordingApp()

  messages = _invoke(_build_guard(app), method="GET", path="/v1/models")

  start = next(
      message
      for message in messages
      if message["type"] == "http.response.start"
  )
  assert dict(start["headers"]) == {
      b"x-multiverse-deployment-id": b"1" * 32,
      b"x-multiverse-profile-hash": b"2" * 64,
      b"x-multiverse-image-digest": b"sha256:" + b"3" * 64,
      b"x-multiverse-policy-version": b"1",
  }


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MULTIVERSE_VLLM_DEPLOYMENT_ID", "x" * 32),
        ("MULTIVERSE_VLLM_PROFILE_HASH", "A" * 64),
        ("MULTIVERSE_VLLM_IMAGE_DIGEST", "3" * 64),
    ],
)
def test_startup_rejects_invalid_live_attestation_identity(name, value):
  with (
      patch.dict("os.environ", {**_ENV, name: value}, clear=True),
      pytest.raises(RuntimeError, match=name),
  ):
    InferenceGuard(RecordingApp())


def test_body_is_counted_without_content_length_and_replayed_exactly():
  body = b'{"messages":[{"role":"user","content":"hello"}]}'
  chunks = (body[:7], body[7:31], body[31:])
  app = RecordingApp()
  guard = _build_guard(
      app, MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES=str(len(body))
  )

  messages = _invoke(guard, headers=[_authorization()], chunks=chunks)

  assert _status(messages) == 200
  assert app.calls[0]["body"] == body


def test_body_one_byte_over_bound_is_rejected_before_downstream():
  body = b'{"messages":[]} '
  app = RecordingApp()
  guard = _build_guard(
      app, MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES=str(len(body) - 1)
  )

  messages = _invoke(guard, chunks=(body[:5], body[5:]))

  assert _status(messages) == 413
  assert not app.calls


def test_get_body_is_counted_and_nonempty_body_is_rejected():
  app = RecordingApp()
  guard = _build_guard(app, MULTIVERSE_VLLM_MAX_REQUEST_BODY_BYTES="2")

  too_large = _invoke(guard, method="GET", path="/v1/models", chunks=(b"abc",))
  nonempty = _invoke(guard, method="GET", path="/v1/models", chunks=(b"x",))

  assert _status(too_large) == 413
  assert _status(nonempty) == 400
  assert not app.calls


@pytest.mark.parametrize("body", [b"{", b"[]", b"null", b'"string"'])
def test_invalid_json_or_non_object_requests_are_rejected(body):
  app = RecordingApp()
  messages = _invoke(_build_guard(app), chunks=(body,))

  assert _status(messages) == 400
  assert not app.calls


@pytest.mark.parametrize(
    "content_part",
    [
        {"type": "image_url", "image_url": {"url": "https://invalid"}},
        {"type": "image_pil", "image_pil": {}},
        {"type": "image_embeds", "image_embeds": [[0.0]]},
        {"type": "audio_embeds", "audio_embeds": [[0.0]]},
        {"type": "input_audio", "input_audio": {"data": "AA=="}},
        {"type": "video_url", "video_url": {"url": "https://invalid"}},
        {"type": "file", "file": {"file_id": "file-123"}},
        {"image_url": "https://invalid"},
        {"image_pil": {}},
        {"image_embeds": [[0.0]]},
        {"audio_embeds": [[0.0]]},
    ],
)
def test_explicit_multimodal_and_file_parts_are_rejected(content_part):
  payload = {
      "messages": [{"role": "user", "content": [content_part]}],
  }
  app = RecordingApp()
  messages = _invoke(
      _build_guard(app), chunks=(json.dumps(payload).encode("utf-8"),)
  )

  assert _status(messages) == 400
  assert json.loads(_response_body(messages)) == {"error": "media_not_allowed"}
  assert not app.calls


def test_single_mapping_media_content_is_also_rejected():
  payload = {
      "messages": [{
          "role": "user",
          "content": {
              "type": "image_url",
              "image_url": {"url": "https://invalid"},
          },
      }]
  }
  app = RecordingApp()

  messages = _invoke(
      _build_guard(app), chunks=(json.dumps(payload).encode("utf-8"),)
  )

  assert _status(messages) == 400
  assert not app.calls


@pytest.mark.parametrize(
    "top_level",
    [
        {"modalities": ["text", "audio"], "audio": {"voice": "alloy"}},
        {"audio": {"format": "wav"}},
        {"input_audio": {"data": "AA=="}},
        {"media_io_kwargs": {"image": {"image_mode": "RGB"}}},
        {"mm_processor_kwargs": {"max_dynamic_patch": 12}},
    ],
)
def test_top_level_media_controls_are_rejected(top_level):
  payload = {"messages": [], **top_level}
  app = RecordingApp()

  messages = _invoke(
      _build_guard(app), chunks=(json.dumps(payload).encode("utf-8"),)
  )

  assert _status(messages) == 400
  assert json.loads(_response_body(messages)) == {"error": "media_not_allowed"}
  assert not app.calls


def test_text_tool_calls_and_arbitrary_tool_schemas_remain_unchanged():
  payload = {
      "model": "qwen3-8b",
      "messages": [
          {"role": "user", "content": "find the file"},
          {
              "role": "assistant",
              "content": None,
              "tool_calls": [{
                  "id": "call-1",
                  "type": "function",
                  "function": {
                      "name": "inspect_file",
                      "arguments": '{"file":"notes.txt"}',
                  },
              }],
          },
          {"role": "tool", "tool_call_id": "call-1", "content": "done"},
      ],
      "tools": [{
          "type": "function",
          "function": {
              "name": "inspect_file",
              "parameters": {
                  "type": "object",
                  "properties": {
                      "file": {"type": "string"},
                      "media_type": {
                          "type": "string",
                          "enum": ["image", "audio", "video"],
                      },
                      "media_io_kwargs": {"type": "object"},
                      "mm_processor_kwargs": {"type": "object"},
                  },
              },
          },
      }],
  }
  body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
  app = RecordingApp()

  messages = _invoke(_build_guard(app), chunks=(body,))

  assert _status(messages) == 200
  assert app.calls[0]["body"] == body


def test_media_substrings_in_ordinary_text_fields_are_not_false_positives():
  payload = {
      "messages": [{
          "role": "user",
          "profile": "audio-file-reviewer",
          "content": [{"type": "text", "text": "profile image file"}],
      }]
  }
  body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
  app = RecordingApp()

  messages = _invoke(_build_guard(app), chunks=(body,))

  assert _status(messages) == 200
  assert app.calls[0]["body"] == body


def test_streaming_response_events_pass_through_unchanged():
  chunks = (b"data: first\n\n", b"data: second\n\n", b"data: [DONE]\n\n")
  app = RecordingApp(response_chunks=chunks)

  messages = _invoke(_build_guard(app))

  response_events = [
      message for message in messages if message["type"] == "http.response.body"
  ]
  assert [message["body"] for message in response_events] == list(chunks)
  assert [message["more_body"] for message in response_events] == [
      True,
      True,
      False,
  ]


def test_lifespan_passes_through_and_websocket_does_not():
  app = RecordingApp()
  guard = _build_guard(app)

  lifespan_messages = _invoke(guard, scope_type="lifespan")
  websocket_messages = _invoke(guard, scope_type="websocket")

  assert lifespan_messages == []
  assert len(app.calls) == 1
  assert websocket_messages == [{"type": "websocket.close", "code": 1008}]


def test_dockerfile_has_immutable_base_contract_and_bakes_exact_guard_path():
  root = Path(__file__).resolve().parents[4]
  text = (root / "docker" / "vllm.Dockerfile").read_text(encoding="utf-8")
  instructions = [
      line.strip()
      for line in text.splitlines()
      if line.strip() and not line.lstrip().startswith("#")
  ]

  assert "ARG VLLM_BASE_IMAGE" in instructions
  assert not any(
      line.startswith("ARG VLLM_BASE_IMAGE=") for line in instructions
  )
  assert "FROM ${VLLM_BASE_IMAGE}" in instructions
  assert "multiverse/vllm_deployment/inference_guard.py" in text
  assert "/opt/multiverse/multiverse/vllm_deployment/inference_guard.py" in text
  lowered = text.lower()
  assert ":latest" not in lowered
  assert "pip install" not in lowered
  assert "apt-get" not in lowered
  assert "curl " not in lowered
