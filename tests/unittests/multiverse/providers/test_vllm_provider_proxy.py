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

"""The isolated gateway's relay admits only its selected inference route."""

from contextlib import nullcontext
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import threading

import requests

from multiverse.providers.provider_proxy import create_vllm_capacity_proxy


def test_vllm_relay_streams_and_rejects_other_paths_and_credentials(
    tmp_path, monkeypatch
):
  observed = []

  class Upstream(BaseHTTPRequestHandler):

    def log_message(self, *args):
      pass

    def do_POST(self):
      observed.append((self.path, self.headers["Authorization"]))
      self.rfile.read(int(self.headers["Content-Length"]))
      payload = b'data: {"choices":[]}\n\ndata: [DONE]\n\n'
      self.send_response(200)
      self.send_header("Content-Type", "text/event-stream")
      self.send_header("Content-Length", str(len(payload)))
      self.end_headers()
      self.wfile.write(payload)

  monkeypatch.setenv("MULTIVERSE_PROVIDER_CAPACITY_DIR", str(tmp_path))
  # This test checks HTTP routing; Linux /proc-based capacity admission is
  # exercised by provider_capacity's own tests and the VM integration run.
  monkeypatch.setattr(
      "multiverse.providers.provider_proxy.provider_capacity",
      lambda *args, **kwargs: nullcontext(),
  )
  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
  upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
  upstream_thread.start()
  proxy = create_vllm_capacity_proxy(
      host="127.0.0.1",
      port=0,
      api_base=f"http://127.0.0.1:{upstream.server_port}/v1",
      api_key="selected-key",
      client_token="client-token",
      credential_pool_id="pool-id",
  )
  proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
  proxy_thread.start()
  base = f"http://127.0.0.1:{proxy.server_port}"
  try:
    response = requests.post(
        base + "/v1/chat/completions",
        json={},
        headers={"Authorization": "Bearer client-token"},
        timeout=5,
    )
    assert response.status_code == 200
    assert response.content.endswith(b"data: [DONE]\n\n")
    assert (
        requests.post(
            base + "/v1/chat/completions", json={}, timeout=5
        ).status_code
        == 401
    )
    # The upstream key is not a client credential: a keyless local server's
    # placeholder is public, and the bridge is reachable from other containers.
    assert (
        requests.post(
            base + "/v1/chat/completions",
            json={},
            headers={"Authorization": "Bearer selected-key"},
            timeout=5,
        ).status_code
        == 401
    )
    assert (
        requests.post(base + "/v1/admin", json={}, timeout=5).status_code == 404
    )
    assert observed == [("/v1/chat/completions", "Bearer selected-key")]
  finally:
    proxy.shutdown()
    proxy.server_close()
    proxy_thread.join(5)
    upstream.shutdown()
    upstream.server_close()
    upstream_thread.join(5)


def test_vllm_relay_rejects_duplicate_authorization_headers():
  observed = []

  class Upstream(BaseHTTPRequestHandler):

    def log_message(self, *args):
      pass

    def do_GET(self):
      observed.append(self.headers.get("Authorization"))
      self.send_response(200)
      self.send_header("Content-Length", "0")
      self.end_headers()

  upstream = ThreadingHTTPServer(("127.0.0.1", 0), Upstream)
  upstream_thread = threading.Thread(target=upstream.serve_forever, daemon=True)
  upstream_thread.start()
  proxy = create_vllm_capacity_proxy(
      host="127.0.0.1",
      port=0,
      api_base=f"http://127.0.0.1:{upstream.server_port}/v1",
      api_key="selected-key",
      client_token="client-token",
      credential_pool_id="pool-id",
  )
  proxy_thread = threading.Thread(target=proxy.serve_forever, daemon=True)
  proxy_thread.start()
  try:
    client = HTTPConnection("127.0.0.1", proxy.server_port, timeout=5)
    client.putrequest("GET", "/v1/models")
    client.putheader("Authorization", "Bearer client-token")
    client.putheader("authorization", "Bearer other-key")
    client.endheaders()
    response = client.getresponse()
    assert response.status == 401
    response.read()
    client.close()
    assert observed == []
  finally:
    proxy.shutdown()
    proxy.server_close()
    proxy_thread.join(5)
    upstream.shutdown()
    upstream.server_close()
    upstream_thread.join(5)
