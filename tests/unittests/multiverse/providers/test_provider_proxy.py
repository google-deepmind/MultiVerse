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

"""Per-attempt OpenRouter harness proxy regressions."""

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import logging
import multiprocessing
import os
import socket
import threading
import time
from types import SimpleNamespace

import pytest
import requests

from multiverse.providers.provider_capacity import provider_capacity
from multiverse.providers.provider_proxy import create_openrouter_capacity_proxy
import multiverse.providers.provider_proxy as provider_proxy_module

_OPENROUTER_CLIENT = SimpleNamespace(model_name="openrouter/direct-client")


@pytest.fixture(autouse=True)
def no_openrouter_key_in_the_environment(monkeypatch):
  """Keep the tests independent of the keys of the machine they run on.

  The proxy takes the pool of its capacity slots from a fingerprint of the
  OpenRouter key in the environment. With a key set, the proxy and a client
  without one hold slots of different pools and never contend.
  """
  monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
  monkeypatch.delenv("OPENROUTER_API_KEYS", raising=False)


# A spawned interpreter imports this module's full dependency graph. Keep its
# startup/cleanup allowance separate from the sub-second lock-release contract.
_SPAWN_PROCESS_TIMEOUT_SECONDS = 15


def _start(server):
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  return thread


def _stop(server, thread):
  server.shutdown()
  server.server_close()
  thread.join(5)


def _hold_openrouter_slot_until_killed(capacity_directory, acquired):
  os.environ["MULTIVERSE_PROVIDER_CAPACITY_DIR"] = capacity_directory
  with provider_capacity(_OPENROUTER_CLIENT, capacity=1):
    acquired.set()
    threading.Event().wait(60)


def test_proxy_forwards_one_fixed_origin_request(monkeypatch, tmp_path, caplog):
  observed = {}

  class Upstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      length = int(self.headers["Content-Length"])
      observed.update({
          "path": self.path,
          "authorization": self.headers.get("Authorization"),
          "body": json.loads(self.rfile.read(length)),
      })
      payload = b'{"ok":true}'
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(payload)))
      self.end_headers()
      self.wfile.write(payload)

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  try:
    caplog.set_level(logging.INFO, logger=provider_proxy_module.__name__)
    response = requests.post(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions?x=1",
        headers={"Authorization": "Bearer test-key"},
        json={"model": "openai/gpt-oss-120b"},
        timeout=5,
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert observed == {
        "path": "/api/v1/chat/completions?x=1",
        "authorization": "Bearer test-key",
        "body": {"model": "openai/gpt-oss-120b"},
    }
    terminal_deadline = time.monotonic() + 1
    while not any(
        "provider_proxy_terminal" in record.getMessage()
        for record in caplog.records
    ):
      assert time.monotonic() < terminal_deadline
      time.sleep(0.01)
    messages = [record.getMessage() for record in caplog.records]
    request_ids = {
        token.split("=", 1)[1]
        for message in messages
        for token in message.split()
        if token.startswith("request_id=")
    }
    assert len(request_ids) == 1
    for phase in ("capacity_wait", "connect", "first_byte", "streaming"):
      assert any(f"phase={phase}" in message for message in messages)
    assert any(
        "provider_proxy_terminal" in message
        and "terminal=completed" in message
        and "status=200" in message
        for message in messages
    )
  finally:
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_proxy_forwards_exact_model_catalog_without_inference_capacity(
    monkeypatch, tmp_path
):
  observed = {}

  class Upstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_GET(self):  # noqa: N802
      observed.update({
          "path": self.path,
          "authorization": self.headers.get("Authorization"),
          "content_length": self.headers.get("Content-Length"),
      })
      payload = b'{"data":[{"id":"vendor/model","context_length":131072}]}'
      self.send_response(200)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(payload)))
      self.end_headers()
      self.wfile.write(payload)

  def forbidden_inference_capacity(*_args, **_kwargs):
    raise AssertionError("catalog discovery consumed inference capacity")

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  monkeypatch.setattr(
      provider_proxy_module,
      "provider_capacity",
      forbidden_inference_capacity,
  )
  try:
    response = requests.get(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/models",
        headers={"Authorization": "Bearer test-key"},
        timeout=5,
    )
    assert response.status_code == 200
    assert response.json()["data"][0]["context_length"] == 131072
    assert observed == {
        "path": "/api/v1/models",
        "authorization": "Bearer test-key",
        "content_length": None,
    }
  finally:
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_proxy_holds_shared_slot_until_stream_eof(monkeypatch, tmp_path):
  upstream_started = threading.Event()
  release_upstream = threading.Event()

  class StreamingUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      self.rfile.read(int(self.headers["Content-Length"]))
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream")
      self.send_header("Connection", "close")
      self.end_headers()
      self.wfile.write(b"data: first\n\n")
      self.wfile.flush()
      upstream_started.set()
      assert release_upstream.wait(5)
      self.wfile.write(b"data: done\n\n")
      self.wfile.flush()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), StreamingUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      capacity=1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  response_done = threading.Event()
  first_event_received = threading.Event()
  contender_admitted = threading.Event()

  def consume_stream():
    response = requests.post(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions",
        json={"stream": True},
        stream=True,
        timeout=5,
    )
    assert response.headers["Transfer-Encoding"].lower() == "chunked"
    assert "Connection" not in response.headers
    assert response.raw.readline() == b"data: first\n"
    assert response.raw.readline() == b"\n"
    first_event_received.set()
    assert response.raw.read().endswith(b"data: done\n\n")
    response_done.set()

  def contend_directly():
    # Must match the proxy's own pinned capacity=1 above: an unpinned,
    # adaptive call here would see the fresh pool's bootstrap capacity (4)
    # rather than the proxy's static ceiling, and admit into a different,
    # still-free slot index instead of genuinely contending for the one the
    # proxy holds.
    with provider_capacity(_OPENROUTER_CLIENT, capacity=1):
      contender_admitted.set()

  consumer = threading.Thread(target=consume_stream)
  contender = threading.Thread(target=contend_directly)
  try:
    consumer.start()
    assert upstream_started.wait(5)
    assert first_event_received.wait(1)
    contender.start()
    assert not contender_admitted.wait(0.15)
    release_upstream.set()
    assert response_done.wait(5)
    assert contender_admitted.wait(5)
  finally:
    release_upstream.set()
    consumer.join(5)
    contender.join(5)
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_proxy_cancellation_releases_silent_stream_slot(monkeypatch, tmp_path):
  upstream_started = threading.Event()
  release_upstream = threading.Event()

  class SilentUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      self.rfile.read(int(self.headers["Content-Length"]))
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream")
      self.send_header("Connection", "close")
      self.end_headers()
      self.wfile.write(b"data: first\n\n")
      self.wfile.flush()
      upstream_started.set()
      release_upstream.wait(5)

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), SilentUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      capacity=1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  client = socket.create_connection(("127.0.0.1", proxy.server_port), timeout=2)
  client.sendall(
      b"POST /api/v1/chat/completions HTTP/1.1\r\n"
      b"Host: localhost\r\n"
      b"Content-Type: application/json\r\n"
      b"Content-Length: 2\r\n"
      b"Connection: close\r\n\r\n{}"
  )
  try:
    assert upstream_started.wait(5)
    received = b""
    deadline = time.monotonic() + 1
    while b"data: first\n\n" not in received and time.monotonic() < deadline:
      received += client.recv(4096)
    assert b"data: first\n\n" in received
    client.close()

    started = time.monotonic()
    with provider_capacity(_OPENROUTER_CLIENT):
      pass
    assert time.monotonic() - started < 1
  finally:
    client.close()
    release_upstream.set()
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_proxy_cancellation_before_headers_releases_slot(monkeypatch, tmp_path):
  upstream_received_request = threading.Event()
  release_upstream = threading.Event()

  class HeaderlessUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      self.rfile.read(int(self.headers["Content-Length"]))
      upstream_received_request.set()
      # Model an upstream that accepted the request but has not produced even
      # response headers when the harness cancels its attempt.
      release_upstream.wait(5)

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), HeaderlessUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      capacity=1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  client = socket.create_connection(("127.0.0.1", proxy.server_port), timeout=2)
  client.sendall(
      b"POST /api/v1/chat/completions HTTP/1.1\r\n"
      b"Host: localhost\r\n"
      b"Content-Type: application/json\r\n"
      b"Content-Length: 2\r\n"
      b"Connection: close\r\n\r\n{}"
  )
  try:
    assert upstream_received_request.wait(5)
    client.close()

    started = time.monotonic()
    with provider_capacity(_OPENROUTER_CLIENT):
      pass
    assert time.monotonic() - started < 1
  finally:
    client.close()
    release_upstream.set()
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_midstream_upstream_truncation_closes_once_and_releases_slot(
    monkeypatch, tmp_path
):
  class TruncatedUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      self.rfile.read(int(self.headers["Content-Length"]))
      payload = b"partial-stream"
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream")
      self.send_header("Content-Length", str(len(payload) + 100))
      self.end_headers()
      self.wfile.write(payload)
      self.wfile.flush()
      self.connection.shutdown(socket.SHUT_RDWR)
      self.connection.close()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), TruncatedUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      capacity=1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  client = socket.create_connection(("127.0.0.1", proxy.server_port), timeout=2)
  client.sendall(
      b"POST /api/v1/chat/completions HTTP/1.1\r\n"
      b"Host: localhost\r\n"
      b"Content-Length: 2\r\n"
      b"Connection: close\r\n\r\n{}"
  )
  response = b""
  try:
    while True:
      chunk = client.recv(4096)
      if not chunk:
        break
      response += chunk
    assert response.count(b"HTTP/1.1 ") == 1
    assert response.startswith(b"HTTP/1.1 200")
    assert response.endswith(b"partial-stream")

    started = time.monotonic()
    with provider_capacity(_OPENROUTER_CLIENT):
      pass
    assert time.monotonic() - started < 1
  finally:
    client.close()
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_truncated_upstream_chunked_stream_remains_a_transport_error(
    monkeypatch, tmp_path
):
  class MalformedChunkedUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      self.rfile.read(int(self.headers["Content-Length"]))
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream")
      self.send_header("Transfer-Encoding", "chunked")
      self.send_header("Connection", "close")
      self.end_headers()
      self.wfile.write(b"5\r\nhello\r\n")
      self.wfile.flush()
      # Deliberately omit the terminating zero-length chunk.
      self.connection.shutdown(socket.SHUT_RDWR)
      self.connection.close()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), MalformedChunkedUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  try:
    with pytest.raises(requests.exceptions.ChunkedEncodingError):
      requests.post(
          f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions",
          json={"stream": True},
          timeout=5,
      )

    # The failed stream must also relinquish the shared provider slot.
    with provider_capacity(_OPENROUTER_CLIENT):
      pass
  finally:
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


@pytest.mark.parametrize(
    ("overload_status", "retry_after"),
    ((429, "0.25"), (429, "NaN"), (503, None), (529, None)),
)
def test_proxy_overload_retry_reacquires_after_shared_cooldown(
    monkeypatch, tmp_path, overload_status, retry_after
):
  call_count = 0
  call_times: list[float] = []

  class RateLimitedUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      nonlocal call_count
      self.rfile.read(int(self.headers["Content-Length"]))
      call_times.append(time.monotonic())
      call_count += 1
      if call_count == 1:
        payload = b'{"error":{"message":"slow down"}}'
        status = overload_status
      else:
        payload = b'{"ok":true}'
        status = 200
      self.send_response(status)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(payload)))
      if call_count == 1 and retry_after is not None:
        self.send_header("Retry-After", retry_after)
      self.end_headers()
      self.wfile.write(payload)

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), RateLimitedUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      capacity=1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  monkeypatch.setenv("MULTIVERSE_OPENROUTER_DEFAULT_COOLDOWN_SECONDS", "0.25")
  try:
    first = requests.post(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions",
        json={},
        timeout=5,
    )
    assert first.status_code == overload_status
    second = requests.post(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions",
        json={},
        timeout=5,
    )
    assert second.status_code == 200
    assert second.json() == {"ok": True}
    assert call_count == 2
    assert call_times[1] - call_times[0] >= 0.18
  finally:
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_proxy_rejects_incomplete_request_without_calling_upstream(
    monkeypatch, tmp_path
):
  upstream_called = threading.Event()

  class Upstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      upstream_called.set()
      self.send_response(500)
      self.end_headers()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))

  client = socket.create_connection(("127.0.0.1", proxy.server_port), timeout=2)
  try:
    client.sendall(
        b"POST /api/v1/chat/completions HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Content-Length: 100\r\n"
        b"Connection: close\r\n\r\n{}"
    )
    client.shutdown(socket.SHUT_WR)
    response = b""
    while True:
      chunk = client.recv(4096)
      if not chunk:
        break
      response += chunk
    assert b" 400 " in response.split(b"\r\n", 1)[0]
    assert not upstream_called.wait(0.2)
  finally:
    client.close()
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)


def test_capacity_slot_is_released_when_owning_process_dies(
    monkeypatch, tmp_path
):
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  context = multiprocessing.get_context("spawn")
  acquired = context.Event()
  owner = context.Process(
      target=_hold_openrouter_slot_until_killed,
      args=(str(tmp_path), acquired),
  )
  owner.start()
  try:
    assert acquired.wait(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    owner.terminate()
    owner.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)
    assert not owner.is_alive()

    started = time.monotonic()
    with provider_capacity(_OPENROUTER_CLIENT, capacity=1):
      pass
    assert time.monotonic() - started < 1
  finally:
    if owner.is_alive():
      owner.terminate()
      owner.join(_SPAWN_PROCESS_TIMEOUT_SECONDS)


def test_proxy_rejects_general_forward_proxy_surfaces(monkeypatch, tmp_path):
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin="http://127.0.0.1:9",
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  try:
    base = f"http://127.0.0.1:{proxy.server_port}"
    assert requests.get(base + "/other", timeout=5).status_code == 404
    assert (
        requests.get(
            base + "/api/v1/models?provider=evil", timeout=5
        ).status_code
        == 404
    )
    assert requests.post(base + "/other", json={}, timeout=5).status_code == 404
    assert (
        requests.post(
            base + "/api/v1/%2e%2e/admin", json={}, timeout=5
        ).status_code
        == 404
    )
    assert (
        requests.post(base + "/api/v1/models", json={}, timeout=5).status_code
        == 404
    )
  finally:
    _stop(proxy, proxy_thread)


def test_proxy_total_deadline_bounds_capacity_and_upstream_wait(
    monkeypatch, tmp_path
):
  class SlowUpstream(BaseHTTPRequestHandler):

    def log_message(self, format, *args):  # noqa: A002
      del format, args

    def do_POST(self):  # noqa: N802
      length = int(self.headers["Content-Length"])
      self.rfile.read(length)
      time.sleep(0.35)
      payload = b'{"too":"late"}'
      self.send_response(200)
      self.send_header("Content-Length", str(len(payload)))
      self.end_headers()
      try:
        self.wfile.write(payload)
      except BrokenPipeError:
        pass

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), SlowUpstream)
  upstream_thread = _start(upstream)
  proxy = create_openrouter_capacity_proxy(
      host="127.0.0.1",
      port=0,
      upstream_origin=f"http://127.0.0.1:{upstream.server_port}",
      upstream_timeout_seconds=0.1,
  )
  proxy_thread = _start(proxy)
  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  started = time.monotonic()
  try:
    response = requests.post(
        f"http://127.0.0.1:{proxy.server_port}/api/v1/chat/completions",
        json={"model": "test/model"},
        timeout=2,
    )
    assert response.status_code == 504
    assert response.json()["error"]["code"] == "upstream_timeout"
    assert time.monotonic() - started < 0.3
  finally:
    _stop(proxy, proxy_thread)
    _stop(upstream, upstream_thread)
