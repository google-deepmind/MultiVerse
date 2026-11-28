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

"""Runner-owned bridge listener for an isolated gateway's loopback model."""

from dataclasses import dataclass
from dataclasses import field
from http.server import ThreadingHTTPServer
import ipaddress
import json
import secrets
import threading

from multiverse.benchmark.docker import run_docker
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.credentials.views import validate_vllm_base
from multiverse.harnesses.common.vllm_route import VllmHarnessRoute
from multiverse.providers.provider_proxy import create_vllm_capacity_proxy


@dataclass
class VllmBridgeRelay:
  api_base: str
  # The gateway's credential for this relay only; never the upstream key.
  client_key: str = field(repr=False)
  _server: ThreadingHTTPServer = field(repr=False)
  _thread: threading.Thread = field(repr=False)

  def close(self) -> None:
    self._server.shutdown()
    self._server.server_close()
    cancel_requests = getattr(self._server, "close_active_requests", None)
    if cancel_requests is None:
      raise RuntimeError("vLLM bridge relay cannot confirm request cleanup")
    cancel_requests(timeout_seconds=5)
    self._thread.join(5)
    if self._thread.is_alive():
      raise RuntimeError("vLLM bridge relay did not stop")


def start_vllm_bridge_relay(
    *, isolation, route: VllmHarnessRoute, port: int
) -> VllmBridgeRelay:
  """Bind only the gateway's owned bridge address, keeping upstream loopback.

  The runner and Docker daemon must share a Linux network namespace. Docker
  Desktop users need to run the runner inside that namespace, rather than
  exposing the model publicly or changing the gateway to host networking.
  """
  result = run_docker(
      ["network", "inspect", isolation.trusted_network_id],
      check=True,
      capture_output=True,
      text=True,
  )
  networks = json.loads(result.stdout)
  if (
      len(networks) != 1
      or networks[0]["Id"] != isolation.trusted_network_id
      or networks[0]["Driver"] != "bridge"
      or networks[0]["Internal"]
  ):
    raise RuntimeError("vLLM relay requires the exact owned trusted bridge")
  gateways = [
      entry for entry in networks[0]["IPAM"]["Config"] if entry.get("Gateway")
  ]
  if len(gateways) != 1:
    raise RuntimeError("vLLM relay requires one explicit bridge gateway")
  entry = gateways[0]
  address = ipaddress.ip_address(entry["Gateway"])
  if (
      address.version != 4
      # Docker can allocate its bridges from shared address space (RFC 6598),
      # which ipaddress deliberately excludes from is_private.
      or not (
          address.is_private or address in ipaddress.ip_network("100.64.0.0/10")
      )
      or address.is_loopback
      or address.is_unspecified
      or address not in ipaddress.ip_network(entry["Subnet"])
  ):
    raise RuntimeError("vLLM relay bridge address is invalid")
  # Host-side only: reject any endpoint other than the selected profile's
  # loopback vLLM base before a relay is bound to the gateway bridge.
  validate_vllm_base(route.api_base, route.model.vllm_profile)
  client_key = secrets.token_urlsafe(32)
  server = create_vllm_capacity_proxy(
      host=str(address),
      port=port,
      api_base=route.api_base,
      api_key=route.api_key,
      client_token=client_key,
      credential_pool_id=route.credential_pool_id,
      upstream_timeout_seconds=LLM_CALL_TIMEOUT_SECONDS,
  )
  thread = threading.Thread(
      target=server.serve_forever,
      daemon=True,
      name="multiverse-vllm-bridge-relay",
  )
  try:
    thread.start()
  except BaseException:
    server.server_close()
    raise
  return VllmBridgeRelay(
      f"http://{address}:{server.server_port}/v1", client_key, server, thread
  )
