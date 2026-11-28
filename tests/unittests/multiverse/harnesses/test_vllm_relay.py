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

"""A model relay may listen only on the runner's exact trusted bridge."""

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import socket
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from multiverse.credentials.views import DEFAULT_LOCAL_VLLM_API_BASE
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.openclaw import vllm_relay
from multiverse.providers.provider_proxy import create_vllm_capacity_proxy


def _network(**changes):
  network = {
      "Id": "owned-network",
      "Driver": "bridge",
      "Internal": False,
      "IPAM": {
          "Config": [{"Subnet": "172.20.0.0/16", "Gateway": "172.20.0.1"}]
      },
  }
  network.update(changes)
  return network


@pytest.mark.parametrize(
    "network",
    [
        _network(Id="somebody-elses-network"),
        _network(Driver="host"),
        _network(Internal=True),
        _network(
            IPAM={"Config": [{"Subnet": "8.8.8.0/24", "Gateway": "8.8.8.1"}]}
        ),
        _network(IPAM={"Config": []}),
        _network(
            IPAM={
                "Config": [{"Subnet": "172.20.0.0/16", "Gateway": "127.0.0.1"}]
            }
        ),
        _network(
            IPAM={
                "Config": [{"Subnet": "172.20.0.0/16", "Gateway": "172.21.0.1"}]
            }
        ),
    ],
)
def test_relay_rejects_untrusted_network_before_opening_a_listener(
    monkeypatch, network
):
  monkeypatch.setattr(
      vllm_relay,
      "run_docker",
      lambda *a, **k: SimpleNamespace(stdout=json.dumps([network])),
  )
  create = Mock()
  monkeypatch.setattr(vllm_relay, "create_vllm_capacity_proxy", create)
  with pytest.raises(RuntimeError):
    vllm_relay.start_vllm_bridge_relay(
        isolation=SimpleNamespace(trusted_network_id="owned-network"),
        route=None,
        port=7104,
    )
  create.assert_not_called()


@pytest.mark.parametrize(
    "api_base,profile",
    [
        ("http://10.0.0.5:8777/v1", "local"),
        ("https://api.example.com/v1", "hosted"),
        ("http://127.0.0.1:8777/v1", "staging"),
    ],
)
def test_relay_rejects_an_unvalidated_vllm_route_before_opening_a_listener(
    monkeypatch, api_base, profile
):
  monkeypatch.setattr(
      vllm_relay,
      "run_docker",
      lambda *a, **k: SimpleNamespace(stdout=json.dumps([_network()])),
  )
  create = Mock()
  monkeypatch.setattr(vllm_relay, "create_vllm_capacity_proxy", create)
  route = SimpleNamespace(
      api_base=api_base,
      api_key="selected-key",
      model=SimpleNamespace(vllm_profile=profile),
      credential_pool_id="frozen-pool",
  )
  with pytest.raises(ValueError):
    vllm_relay.start_vllm_bridge_relay(
        isolation=SimpleNamespace(trusted_network_id="owned-network"),
        route=route,
        port=7104,
    )
  create.assert_not_called()


@pytest.mark.parametrize(
    "subnet,gateway",
    [("172.20.0.0/16", "172.20.0.1"), ("100.64.0.0/24", "100.64.0.1")],
)
def test_relay_binds_owned_gateway_and_closes_its_thread_and_listener(
    monkeypatch,
    subnet,
    gateway,
):
  inspect = Mock(
      return_value=SimpleNamespace(
          stdout=json.dumps([
              _network(
                  IPAM={"Config": [{"Subnet": subnet, "Gateway": gateway}]}
              )
          ])
      )
  )
  monkeypatch.setattr(vllm_relay, "run_docker", inspect)
  server = ThreadingHTTPServer(("127.0.0.1", 0), lambda *args: None)
  server.close_active_requests = lambda timeout_seconds: None
  create = Mock(return_value=server)
  monkeypatch.setattr(vllm_relay, "create_vllm_capacity_proxy", create)
  route = SimpleNamespace(
      api_base="http://127.0.0.1:8777/v1",
      api_key="selected-key",
      model=SimpleNamespace(vllm_profile="local"),
      credential_pool_id="frozen-pool",
  )
  relay = vllm_relay.start_vllm_bridge_relay(
      isolation=SimpleNamespace(trusted_network_id="owned-network"),
      route=route,
      port=7104,
  )
  try:
    inspect.assert_called_once_with(
        ["network", "inspect", "owned-network"],
        check=True,
        capture_output=True,
        text=True,
    )
    assert create.call_args.kwargs["host"] == gateway
    assert create.call_args.kwargs["api_base"] == route.api_base
    assert create.call_args.kwargs["api_key"] == route.api_key
    # The gateway gets a fresh per-relay token, never the upstream key.
    assert create.call_args.kwargs["client_token"] == relay.client_key
    assert len(relay.client_key) >= 32
    assert relay.client_key != route.api_key
    assert relay.client_key not in repr(relay)
    assert relay.api_base == f"http://{gateway}:{server.server_port}/v1"
  finally:
    relay.close()
  assert not relay._thread.is_alive()
  assert server.socket.fileno() == -1


def test_relay_forwards_to_the_default_local_endpoint_when_none_is_set(
    monkeypatch,
):
  monkeypatch.setenv("MULTIVERSE_VLLM_PROFILE", "local")
  monkeypatch.setattr(
      vllm_relay,
      "run_docker",
      lambda *a, **k: SimpleNamespace(stdout=json.dumps([_network()])),
  )
  server = ThreadingHTTPServer(("127.0.0.1", 0), lambda *args: None)
  server.close_active_requests = lambda timeout_seconds: None
  create = Mock(return_value=server)
  monkeypatch.setattr(vllm_relay, "create_vllm_capacity_proxy", create)
  # The frozen environment of a run that left LOCAL_VLLM_API_BASE unset.
  route = resolve_vllm_harness_route(
      "vllm/qwen3-1.7b-e2e", provider_environment={}
  )
  relay = vllm_relay.start_vllm_bridge_relay(
      isolation=SimpleNamespace(trusted_network_id="owned-network"),
      route=route,
      port=7104,
  )
  try:
    assert create.call_args.kwargs["api_base"] == DEFAULT_LOCAL_VLLM_API_BASE
  finally:
    relay.close()


def test_relay_close_cancels_accepted_incomplete_requests():
  received = []

  # A real listener and client exercise the handler thread that listener
  # shutdown alone does not stop. No model provider is needed.
  class Catalog(BaseHTTPRequestHandler):

    def log_message(self, *args):
      pass

    def do_GET(self):
      received.append(self.path)
      self.send_response(200)
      self.send_header("Content-Length", "0")
      self.end_headers()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Catalog)
  upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
  upstream_thread.start()
  server = create_vllm_capacity_proxy(
      host="127.0.0.1",
      port=0,
      api_base=f"http://127.0.0.1:{upstream.server_port}/v1",
      api_key="selected-key",
      client_token="client-token",
      credential_pool_id="pool-id",
  )
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  client = socket.create_connection(("127.0.0.1", server.server_port), 5)
  client.settimeout(2)
  try:
    client.sendall(b"GET /v1/models HTTP/1.1\r\nHost: localhost\r\n")
    deadline = time.monotonic() + 2
    while not server._active_connections and time.monotonic() < deadline:
      time.sleep(0.01)
    assert server._active_connections
    vllm_relay.VllmBridgeRelay("unused", "client-token", server, thread).close()
    try:
      client.sendall(b"Authorization: Bearer client-token\r\n\r\n")
      response = client.recv(4096)
    except (BrokenPipeError, ConnectionResetError):
      response = b""
    assert response == b""
    assert received == []
  finally:
    client.close()
    if thread.is_alive():
      server.shutdown()
      server.server_close()
      thread.join(5)
    upstream.shutdown()
    upstream.server_close()
    upstream_thread.join(5)


def test_relay_close_cancels_an_active_upstream_request():
  upstream_started = threading.Event()
  upstream_release = threading.Event()

  class Catalog(BaseHTTPRequestHandler):

    def log_message(self, *args):
      pass

    def do_GET(self):
      upstream_started.set()
      upstream_release.wait(5)
      try:
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()
      except (BrokenPipeError, ConnectionResetError):
        pass

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Catalog)
  upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
  upstream_thread.start()
  server = create_vllm_capacity_proxy(
      host="127.0.0.1",
      port=0,
      api_base=f"http://127.0.0.1:{upstream.server_port}/v1",
      api_key="selected-key",
      client_token="client-token",
      credential_pool_id="pool-id",
  )
  thread = threading.Thread(target=server.serve_forever, daemon=True)
  thread.start()
  client = socket.create_connection(("127.0.0.1", server.server_port), 5)
  try:
    client.sendall(
        b"GET /v1/models HTTP/1.1\r\nHost: localhost\r\n"
        b"Authorization: Bearer client-token\r\n\r\n"
    )
    assert upstream_started.wait(2)
    vllm_relay.VllmBridgeRelay("unused", "client-token", server, thread).close()
    assert not server._active_threads
    assert not server._active_connections
  finally:
    upstream_release.set()
    client.close()
    if thread.is_alive():
      server.shutdown()
      server.server_close()
      thread.join(5)
    upstream.shutdown()
    upstream.server_close()
    upstream_thread.join(5)
