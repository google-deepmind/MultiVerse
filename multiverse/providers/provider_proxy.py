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

"""Trusted per-HTTP-attempt admission proxy for OpenRouter harness calls.

External harness SDKs own their retry loops.  Gating the evaluator's complete
``runtime.execute()`` call therefore holds a scarce provider slot while the
model runs tools or sleeps between retries.  This fixed-origin proxy places the
same cross-process capacity lease around each actual OpenRouter HTTP request
instead, and holds it until the response stream closes.

The proxy is intentionally not a general forward proxy: it accepts only model
inference at ``POST /api/v1/chat/completions`` plus OpenRouter's model catalog
at ``GET /api/v1/models``, and always connects to the configured OpenRouter
origin. It stores no credential; the selected harness client supplies its
ordinary Authorization header on each request. Catalog discovery is not a
model invocation and therefore does not consume or publish inference capacity.
"""

from __future__ import annotations

from contextlib import nullcontext
import hashlib
import hmac
from http import HTTPStatus
from http.client import HTTPConnection
from http.client import HTTPSConnection
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import logging
import os
import select
import socket
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit
import uuid

from multiverse.exceptions import TransientInfrastructureError
from multiverse.providers.provider_capacity import provider_capacity
from multiverse.providers.provider_capacity import publish_provider_http_cooldown

OPENROUTER_ORIGIN = "https://openrouter.ai"
OPENROUTER_BASE_PATH = "/api/v1"
OPENROUTER_CHAT_COMPLETIONS_PATH = "/api/v1/chat/completions"
OPENROUTER_MODELS_PATH = "/api/v1/models"
_BUFFER_SIZE = 64 * 1024
_CONNECT_TIMEOUT_SECONDS = 15.0
DEFAULT_PROXY_REQUEST_TIMEOUT_SECONDS = 240.0
_HOP_BY_HOP_HEADERS = frozenset({
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "proxy-connection",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
})
logger = logging.getLogger(__name__)


def _openrouter_credential_pool_id() -> str:
  """A minimal, self-contained stand-in for
  `credentials.rotation.resolve_api_keys` + `credential_pool_fingerprint`,
  covering only `OPENROUTER_API_KEY`/`OPENROUTER_API_KEYS` read straight
  from the process environment.

  This boundary image is deliberately slim (see
  test_harness_image_contract.py) and does not copy the full `credentials`
  package -- that would pull dotenv/EnvConfig/.env-loading machinery this
  container has no use for, since it only ever receives credentials via
  forwarded environment variables, never a `.env` file. Must stay faithful
  to `resolve_api_keys`'s plural-over-singular precedence so this identity
  keeps matching a direct `OpenRouterClient`'s real credential pool.
  """
  raw = os.environ.get("OPENROUTER_API_KEYS") or os.environ.get(
      "OPENROUTER_API_KEY", ""
  )
  api_keys = [key.strip() for key in raw.split(",") if key.strip()]
  if not api_keys:
    return ""
  canonical = "\x1f".join(sorted(api_keys))
  return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:12]


def _capacity_identity() -> SimpleNamespace:
  """Build the fixed-model-name capacity identity for one request.

  Rebuilt per-request rather than cached at import time: computing
  `credential_pool_id` once at module import would risk running before
  environment setup completes, and a stale value would incorrectly diverge
  from a direct `OpenRouterClient` constructed later in the same process --
  they must fingerprint identically so the harness proxy pool and the
  corresponding direct-call pool share adaptive-capacity/cooldown evidence
  for the same real OpenRouter credential pool (see provider_capacity.py's
  `_route_fingerprint_suffix`).
  """
  return SimpleNamespace(
      model_name="openrouter/harness-attempt",
      credential_pool_id=_openrouter_credential_pool_id(),
  )


def _connection_for_origin(origin: str, *, timeout: float):
  parsed = urlsplit(origin)
  if parsed.scheme not in {"http", "https"} or not parsed.hostname:
    raise ValueError("provider proxy origin must be an absolute HTTP URL")
  if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
    raise ValueError("provider proxy origin must not contain a path")
  connection_type = (
      HTTPSConnection if parsed.scheme == "https" else HTTPConnection
  )
  port = parsed.port or (443 if parsed.scheme == "https" else 80)
  return connection_type(parsed.hostname, port, timeout=timeout)


def _proxy_handler(
    *,
    origin: str,
    base_path: str,
    upstream_timeout_seconds: float,
    capacity: int | None = None,
    capacity_identity_factory=None,
    expected_api_key: str | None = None,
    upstream_api_key: str | None = None,
):
  class FixedOriginProviderProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - stdlib signature.
      # The harness server's structured logs already report request failures;
      # avoid duplicating Authorization-adjacent HTTP request metadata here.
      del format, args

    def _send_json_error(self, status: int, code: str) -> None:
      payload = json.dumps(
          {
              "error": {
                  "message": "MultiVerse provider transport failed",
                  "type": "provider_transport_error",
                  "code": code,
              }
          },
          separators=(",", ":"),
      ).encode("utf-8")
      self.send_response(status)
      self.send_header("Content-Type", "application/json")
      self.send_header("Content-Length", str(len(payload)))
      self.send_header("Connection", "close")
      self.end_headers()
      self.wfile.write(payload)
      self.close_connection = True

    def _validated_request_body(self) -> bytes | None:
      if self.headers.get("Transfer-Encoding"):
        self._send_json_error(HTTPStatus.BAD_REQUEST, "chunked_request")
        return None
      raw_length = self.headers.get("Content-Length")
      try:
        content_length = int(raw_length) if raw_length is not None else -1
      except ValueError:
        content_length = -1
      if content_length < 0:
        self._send_json_error(HTTPStatus.LENGTH_REQUIRED, "content_length")
        return None
      body = self.rfile.read(content_length)
      if len(body) != content_length:
        try:
          self._send_json_error(HTTPStatus.BAD_REQUEST, "incomplete_body")
        except (BrokenPipeError, ConnectionResetError):
          self.close_connection = True
        return None
      return body

    def _validated_upstream_path(self, method: str) -> str | None:
      parsed = urlsplit(self.path)
      if parsed.scheme or parsed.netloc or parsed.fragment:
        return None
      # An exact method+endpoint allowlist keeps encoded dot segments and
      # future, unrelated OpenRouter APIs outside this credential-bearing
      # boundary. Query parameters remain available only to the inference
      # endpoint; Hermes's catalog discovery uses one exact stable URL.
      if method == "POST" and parsed.path == base_path + "/chat/completions":
        return parsed.path + (("?" + parsed.query) if parsed.query else "")
      if method == "GET" and parsed.path == base_path + "/models":
        return parsed.path if not parsed.query else None
      return None

    def _request_headers(self, body_length: int | None) -> dict[str, str]:
      headers = {
          name: value
          for name, value in self.headers.items()
          if name.lower() not in _HOP_BY_HOP_HEADERS
          and name.lower() not in {"host", "content-length"}
          and (expected_api_key is None or name.lower() != "authorization")
      }
      if expected_api_key is not None:
        # The selected credential, not the client's token or another duplicate
        # header value, is the only authorization the vLLM upstream may see.
        headers["Authorization"] = "Bearer " + (
            upstream_api_key or expected_api_key
        )
      if body_length is not None:
        headers["Content-Length"] = str(body_length)
      headers["Connection"] = "close"
      return headers

    @staticmethod
    def _upstream_response_socket(upstream, response):
      upstream_socket = getattr(upstream, "sock", None)
      if upstream_socket is not None:
        return upstream_socket
      response_file = getattr(response, "fp", None)
      raw = getattr(response_file, "raw", None)
      return getattr(raw, "_sock", None)

    def _watch_downstream_disconnect(
        self, upstream, response_holder, stop
    ) -> None:
      """Interrupt any upstream phase when the harness cancels.

      The watcher starts before connect/send. OpenRouter can be silent before
      sending headers as well as between stream events; waiting until response
      forwarding begins would strand the capacity lease throughout the
      complete upstream timeout in the former case. The pinned harness HTTP
      stacks do not half-close their request side while awaiting a response;
      for this private boundary, a downstream FIN is therefore cancellation.
      """
      while not stop.wait(0.05):
        try:
          readable, _, exceptional = select.select(
              [self.connection], [], [self.connection], 0
          )
        except (OSError, ValueError):
          # Relay shutdown closes accepted sockets from another thread.
          # Treat that as cancellation so an active upstream call unwinds.
          readable = []
          exceptional = [self.connection]
        if exceptional:
          disconnected = True
        elif not readable:
          continue
        else:
          try:
            disconnected = (
                self.connection.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
                == b""
            )
          except BlockingIOError:
            continue
          except OSError:
            disconnected = True
        if not disconnected:
          # A pipelined byte is not a cancellation. The proxy closes every
          # response, so it deliberately does not consume another request.
          continue
        # HTTPConnection detaches `sock` when a Connection: close response is
        # returned; HTTPResponse's buffered SocketIO then owns the live socket.
        while not stop.is_set():
          response = response_holder[0]
          upstream_socket = self._upstream_response_socket(upstream, response)
          if upstream_socket is None:
            # The downstream may close while DNS/connect is still in flight.
            # Keep watching until the socket appears or the request unwinds.
            stop.wait(0.01)
            continue
          try:
            upstream_socket.shutdown(socket.SHUT_RDWR)
          except OSError:
            pass
          try:
            upstream_socket.close()
          except OSError:
            pass
          return
        return

    @staticmethod
    def _log_phase(
        request_id: str,
        phase: str,
        elapsed_seconds: float,
        *,
        outcome: str = "completed",
    ) -> None:
      """Emit correlation-safe provider timing without request content."""
      logger.info(
          "provider_proxy_phase request_id=%s phase=%s outcome=%s"
          " elapsed_seconds=%.3f",
          request_id,
          phase,
          outcome,
          elapsed_seconds,
      )

    def _forward_response(
        self,
        response,
        *,
        deadline: float,
        upstream,
        request_id: str,
        first_byte_started: float,
    ) -> None:
      self.send_response(response.status, response.reason)
      for name, value in response.getheaders():
        lowered = name.lower()
        if lowered in _HOP_BY_HOP_HEADERS or lowered in {
            "content-length",
            "connection",
        }:
          continue
        self.send_header(name, value)
      raw_length = response.getheader("Content-Length")
      body_is_forbidden = 100 <= response.status < 200 or response.status in {
          204,
          304,
      }
      downstream_chunked = raw_length is None and not body_is_forbidden
      if raw_length is not None:
        self.send_header("Content-Length", raw_length)
      elif downstream_chunked:
        # Keep a structural completion marker on streaming/unknown-length
        # responses. A close-delimited downstream body would turn an upstream
        # chunked truncation into an apparently successful EOF.
        self.send_header("Transfer-Encoding", "chunked")
      if not downstream_chunked:
        self.send_header("Connection", "close")
      self.end_headers()

      first_byte_at = None
      stream_outcome = "failed"
      try:
        while True:
          remaining = deadline - time.monotonic()
          if remaining <= 0:
            raise TimeoutError("provider proxy request deadline exceeded")
          upstream_socket = self._upstream_response_socket(upstream, response)
          if upstream_socket is not None:
            upstream_socket.settimeout(remaining)
          # read(amt) is allowed to buffer until `amt` bytes or EOF and turned
          # small SSE events into completed-body delivery. read1 returns the
          # bytes already available from one underlying socket read.
          chunk = response.read1(_BUFFER_SIZE)
          if not chunk:
            break
          if first_byte_at is None:
            first_byte_at = time.monotonic()
            self._log_phase(
                request_id,
                "first_byte",
                first_byte_at - first_byte_started,
            )
          if downstream_chunked:
            self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii"))
            self.wfile.write(chunk)
            self.wfile.write(b"\r\n")
          else:
            self.wfile.write(chunk)
          self.wfile.flush()
        if downstream_chunked:
          # Write the terminal chunk only after a clean upstream EOF. If
          # read1 raises on malformed/truncated upstream framing, do_POST
          # closes the connection without this marker and downstream SDKs
          # retain a typed transport failure.
          self.wfile.write(b"0\r\n\r\n")
          self.wfile.flush()
        stream_outcome = "completed"
      finally:
        finished_at = time.monotonic()
        if first_byte_at is None:
          self._log_phase(
              request_id,
              "first_byte",
              finished_at - first_byte_started,
              outcome=(
                  "bodyless_response"
                  if stream_outcome == "completed"
                  else "failed"
              ),
          )
        self._log_phase(
            request_id,
            "streaming",
            0.0 if first_byte_at is None else finished_at - first_byte_at,
            outcome=stream_outcome,
        )
        self.close_connection = True

    def _forward_upstream_request(
        self,
        *,
        method: str,
        upstream_path: str,
        body: bytes | None,
        inference_request: bool,
    ) -> None:
      upstream = None
      response_started = False
      stop_watcher = threading.Event()
      watcher = None
      response_holder = [None]
      request_id = uuid.uuid4().hex[:12]
      request_started = time.monotonic()
      request_deadline = request_started + upstream_timeout_seconds
      terminal = "upstream_unavailable"
      terminal_status = None
      try:
        capacity_identity = (
            capacity_identity_factory()
            if capacity_identity_factory is not None
            else _capacity_identity()
        )
        capacity_admission = (
            provider_capacity(
                capacity_identity, deadline=request_deadline, capacity=capacity
            )
            if inference_request
            else nullcontext()
        )
        capacity_started = time.monotonic()
        with capacity_admission as lease:
          self._log_phase(
              request_id,
              "capacity_wait",
              time.monotonic() - capacity_started,
          )
          remaining = request_deadline - time.monotonic()
          if remaining <= 0:
            raise TimeoutError("provider proxy request deadline exceeded")
          upstream = _connection_for_origin(
              origin,
              timeout=min(
                  remaining,
                  _CONNECT_TIMEOUT_SECONDS,
              ),
          )
          watcher = threading.Thread(
              target=self._watch_downstream_disconnect,
              args=(upstream, response_holder, stop_watcher),
              daemon=True,
          )
          watcher.start()
          connect_started = time.monotonic()
          upstream.connect()
          self._log_phase(
              request_id,
              "connect",
              time.monotonic() - connect_started,
          )
          first_byte_started = time.monotonic()
          upstream_socket = getattr(upstream, "sock", None)
          if upstream_socket is not None:
            remaining = request_deadline - time.monotonic()
            if remaining <= 0:
              raise TimeoutError("provider proxy request deadline exceeded")
            upstream_socket.settimeout(remaining)
          upstream.request(
              method,
              upstream_path,
              body=body,
              headers=self._request_headers(
                  len(body) if body is not None else None
              ),
          )
          response = upstream.getresponse()
          response_holder[0] = response
          terminal_status = response.status
          if inference_request:
            publish_provider_http_cooldown(
                capacity_identity,
                status_code=response.status,
                retry_after=response.getheader("Retry-After"),
                lease=lease,
            )
          response_started = True
          self._forward_response(
              response,
              deadline=request_deadline,
              upstream=upstream,
              request_id=request_id,
              first_byte_started=first_byte_started,
          )
          terminal = "completed"
      except (BrokenPipeError, ConnectionResetError):
        # Client cancellation is a normal stream terminal. Exiting the
        # capacity context releases the cross-process lease immediately.
        terminal = "downstream_cancelled"
        self.close_connection = True
      except TransientInfrastructureError as error:
        terminal = error.error_kind
        logger.warning(
            "provider proxy admission failed kind=%s elapsed_seconds=%.3f",
            error.error_kind,
            time.monotonic() - request_started,
        )
        if not response_started and not self.wfile.closed:
          self._send_json_error(
              HTTPStatus.SERVICE_UNAVAILABLE, error.error_kind
          )
        else:
          self.close_connection = True
      except TimeoutError:
        terminal = "upstream_timeout"
        logger.warning(
            "provider proxy request timed out elapsed_seconds=%.3f",
            time.monotonic() - request_started,
        )
        if not response_started and not self.wfile.closed:
          self._send_json_error(HTTPStatus.GATEWAY_TIMEOUT, "upstream_timeout")
        else:
          self.close_connection = True
      except Exception:
        terminal = "upstream_unavailable"
        if response_started:
          # Once status/headers are visible, closing the stream is the only
          # honest signal. A second synthetic response would corrupt the HTTP
          # framing and could be mistaken for model content by an SDK.
          self.close_connection = True
        elif not self.wfile.closed:
          try:
            self._send_json_error(
                HTTPStatus.BAD_GATEWAY, "upstream_unavailable"
            )
          except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
      finally:
        logger.info(
            "provider_proxy_terminal request_id=%s terminal=%s status=%s"
            " elapsed_seconds=%.3f",
            request_id,
            terminal,
            terminal_status,
            time.monotonic() - request_started,
        )
        stop_watcher.set()
        if watcher is not None:
          watcher.join(0.5)
        if upstream is not None:
          upstream.close()

    def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
      upstream_path = self._validated_upstream_path("POST")
      if upstream_path is None:
        self._send_json_error(HTTPStatus.NOT_FOUND, "path_not_allowed")
        return
      if not self._authorized():
        return
      body = self._validated_request_body()
      if body is None:
        return
      self._forward_upstream_request(
          method="POST",
          upstream_path=upstream_path,
          body=body,
          inference_request=True,
      )

    def do_CONNECT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
      self._send_json_error(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")

    def do_GET(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
      upstream_path = self._validated_upstream_path("GET")
      if upstream_path is None:
        self._send_json_error(HTTPStatus.NOT_FOUND, "path_not_allowed")
        return
      if not self._authorized():
        return
      self._forward_upstream_request(
          method="GET",
          upstream_path=upstream_path,
          body=None,
          inference_request=False,
      )

    def _authorized(self) -> bool:
      if expected_api_key is None:
        return True
      values = self.headers.get_all("Authorization", [])
      if len(values) != 1:
        self._send_json_error(
            HTTPStatus.UNAUTHORIZED, "credential_not_selected"
        )
        return False
      supplied = values[0].encode("utf-8")
      expected = ("Bearer " + expected_api_key).encode("utf-8")
      if hmac.compare_digest(supplied, expected):
        return True
      self._send_json_error(HTTPStatus.UNAUTHORIZED, "credential_not_selected")
      return False

    def do_PUT(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
      self._send_json_error(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")

    def do_DELETE(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler API.
      self._send_json_error(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed")

  return FixedOriginProviderProxyHandler


class _VllmCapacityProxyServer(ThreadingHTTPServer):
  """Track accepted clients so bridge cleanup can cancel every handler."""

  def __init__(self, address, handler, *, request_timeout_seconds: float):
    self._active_condition = threading.Condition()
    self._active_connections: set[socket.socket] = set()
    self._active_threads: set[threading.Thread] = set()
    self._request_timeout_seconds = request_timeout_seconds
    super().__init__(address, handler)
    self.daemon_threads = True

  def get_request(self):
    connection, address = super().get_request()
    # Bound clients that stop partway through their request headers or body.
    connection.settimeout(self._request_timeout_seconds)
    with self._active_condition:
      self._active_connections.add(connection)
    return connection, address

  def close_request(self, request):
    try:
      super().close_request(request)
    finally:
      with self._active_condition:
        self._active_connections.discard(request)
        self._active_condition.notify_all()

  def process_request_thread(self, request, client_address):
    current = threading.current_thread()
    with self._active_condition:
      self._active_threads.add(current)
    try:
      super().process_request_thread(request, client_address)
    finally:
      with self._active_condition:
        self._active_threads.discard(current)
        self._active_condition.notify_all()

  def close_active_requests(self, timeout_seconds: float) -> None:
    with self._active_condition:
      active = tuple(self._active_connections)
    for connection in active:
      try:
        connection.shutdown(socket.SHUT_RDWR)
      except OSError:
        pass
      try:
        connection.close()
      except OSError:
        pass
    with self._active_condition:
      stopped = self._active_condition.wait_for(
          lambda: not self._active_connections and not self._active_threads,
          timeout=timeout_seconds,
      )
    if not stopped:
      raise RuntimeError("vLLM bridge relay still has active requests")


def create_openrouter_capacity_proxy(
    *,
    host: str,
    port: int,
    upstream_origin: str = OPENROUTER_ORIGIN,
    upstream_timeout_seconds: float = DEFAULT_PROXY_REQUEST_TIMEOUT_SECONDS,
    capacity: int | None = None,
) -> ThreadingHTTPServer:
  """Create, but do not start, one fixed-origin OpenRouter attempt proxy.

  Concurrency is adaptive by default (see provider_capacity.py). Passing an
  explicit `capacity` pins it to that exact static value instead -- a
  test-only hook for deterministic slot-contention behavior; production
  never does this.
  """
  if upstream_timeout_seconds <= 0:
    raise ValueError("provider proxy timeout must be positive")
  # Validate before binding the listener so startup fails atomically.
  connection = _connection_for_origin(
      upstream_origin, timeout=upstream_timeout_seconds
  )
  connection.close()
  handler = _proxy_handler(
      origin=upstream_origin,
      base_path=OPENROUTER_BASE_PATH,
      upstream_timeout_seconds=upstream_timeout_seconds,
      capacity=capacity,
  )
  server = ThreadingHTTPServer((host, port), handler)
  server.daemon_threads = True
  return server


def create_vllm_capacity_proxy(
    *,
    host: str,
    port: int,
    api_base: str,
    api_key: str,
    client_token: str,
    credential_pool_id: str,
    upstream_timeout_seconds: float = DEFAULT_PROXY_REQUEST_TIMEOUT_SECONDS,
) -> ThreadingHTTPServer:
  """Relay one frozen loopback vLLM route onto the gateway's trusted bridge.

  The lifecycle derives the listener address from its owned bridge. The
  endpoint is never taken from a client request; only inference and catalog
  requests bearing the per-run `client_token` pass, and the relay alone sends
  `api_key` upstream. The bridge address is reachable from other containers on
  the host, and a keyless local server's placeholder key is public. Reuse the streaming/deadline
  implementation while keeping vLLM's own provider-capacity identity.
  """
  # The caller validates `api_base` against the selected vLLM profile
  # (multiverse.harnesses.openclaw.vllm_relay). This module ships in the slim
  # tool-server image, which does not carry the credential views.
  if not api_key or not client_token or upstream_timeout_seconds <= 0:
    raise ValueError(
        "vLLM relay requires a selected key, a client token and positive"
        " timeout"
    )
  parsed = urlsplit(api_base)
  origin = f"{parsed.scheme}://{parsed.netloc}"
  identity = SimpleNamespace(
      model_name="vllm/harness-attempt",
      api_base=api_base.rstrip("/"),
      credential_pool_id=credential_pool_id,
  )
  handler = _proxy_handler(
      origin=origin,
      base_path="/v1",
      upstream_timeout_seconds=upstream_timeout_seconds,
      capacity_identity_factory=lambda: identity,
      expected_api_key=client_token,
      upstream_api_key=api_key,
  )
  server = _VllmCapacityProxyServer(
      (host, port), handler, request_timeout_seconds=upstream_timeout_seconds
  )
  return server


__all__ = [
    "DEFAULT_PROXY_REQUEST_TIMEOUT_SECONDS",
    "OPENROUTER_BASE_PATH",
    "OPENROUTER_MODELS_PATH",
    "OPENROUTER_CHAT_COMPLETIONS_PATH",
    "OPENROUTER_ORIGIN",
    "create_openrouter_capacity_proxy",
    "create_vllm_capacity_proxy",
]
