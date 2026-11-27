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

"""Tests for multiverse.harnesses.openclaw.isolation."""

from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import MagicMock
from unittest.mock import patch

from multiverse_cli.release import APPROVED_TOOL_VERSION
from multiverse_cli.runtime import resolve_api_runtime_root

from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.openclaw import isolation as openclaw_isolation
from multiverse.harnesses.openclaw.isolation import MultiVerseManifestMismatch
from multiverse.harnesses.openclaw.isolation import MultiVerseManifestUnavailable
from multiverse.harnesses.openclaw.isolation import OpenClawIsolation
from multiverse.harnesses.openclaw.isolation import OpenClawTerminalSecurityError

_BOUNDARY_ID = "sha256:" + "a" * 64
_SANDBOX_ID = "sha256:" + "b" * 64


class OpenClawIsolationCapacityTest(unittest.TestCase):

  def test_only_lost_docker_create_outcomes_are_quarantined(self):
    timeout = subprocess.CalledProcessError(
        124, ["docker", "network", "create"], stderr="timed out"
    )
    transport = subprocess.CalledProcessError(
        1,
        ["docker", "network", "create"],
        stderr="Cannot connect to the Docker daemon",
    )
    deterministic = subprocess.CalledProcessError(
        125,
        ["docker", "network", "create"],
        stderr="network with name already exists",
    )

    self.assertTrue(
        openclaw_isolation.docker_create_may_complete_after_error(timeout)
    )
    self.assertTrue(
        openclaw_isolation.docker_create_may_complete_after_error(transport)
    )
    self.assertFalse(
        openclaw_isolation.docker_create_may_complete_after_error(deterministic)
    )
    self.assertTrue(
        openclaw_isolation.docker_create_may_complete_after_error(
            subprocess.CalledProcessError(
                1,
                ["docker", "network", "create"],
                stderr=(
                    "connection reset after daemon said network with name "
                    "already exists"
                ),
            )
        )
    )
    for diagnostic in (
        "context canceled",
        "write unix /var/run/docker.sock: broken pipe",
        "use of closed network connection",
    ):
      with self.subTest(diagnostic=diagnostic):
        self.assertTrue(
            openclaw_isolation.docker_create_may_complete_after_error(
                subprocess.CalledProcessError(
                    1,
                    ["docker", "network", "create"],
                    stderr=diagnostic,
                )
            )
        )
    self.assertTrue(
        openclaw_isolation.docker_create_may_complete_after_error(
            subprocess.CalledProcessError(-9, ["docker", "network", "create"])
        )
    )
    self.assertTrue(
        openclaw_isolation.docker_create_may_complete_after_error(
            subprocess.CalledProcessError(
                1,
                ["docker", "network", "create"],
                stderr="previously unseen daemon/client failure",
            )
        )
    )
    self.assertFalse(
        openclaw_isolation.docker_create_may_complete_after_error(
            subprocess.CalledProcessError(
                1,
                ["docker", "network", "create"],
                stderr="all predefined address pools have been fully subnetted",
            )
        )
    )

  @patch.object(OpenClawIsolation, "_generate_material")
  @patch.object(OpenClawIsolation, "_create_networks")
  def test_address_pool_exhaustion_is_typed_transient(
      self, create_networks, _generate_material
  ):
    create_networks.side_effect = subprocess.CalledProcessError(
        1,
        ["docker", "network", "create"],
        stderr=(
            "Error response from daemon: all predefined address pools have "
            "been fully subnetted"
        ),
    )
    lifecycle_state = {}
    with self.assertRaises(TransientInfrastructureError) as raised:
      OpenClawIsolation.create(
          sample_id="sample",
          worker_id=0,
          run_pid="123",
          run_label="multiverse-run-pid",
          boundary_image=_BOUNDARY_ID,
          sandbox_image=_SANDBOX_ID,
          check_images=False,
          lifecycle_state=lifecycle_state,
      )

    self.assertEqual(raised.exception.error_kind, "openclaw_network_capacity")
    self.assertEqual(raised.exception.phase, "harness_setup")
    self.assertTrue(lifecycle_state["resource_creation_started"])
    self.assertIsInstance(
        lifecycle_state["openclaw_isolation"], OpenClawIsolation
    )

  @patch.object(OpenClawIsolation, "_generate_material")
  @patch.object(OpenClawIsolation, "_create_networks")
  def test_key_modified_conflict_is_typed_transient(
      self, create_networks, _generate_material
  ):
    create_networks.side_effect = subprocess.CalledProcessError(
        1,
        ["docker", "network", "create"],
        stderr=(
            "Error response from daemon: unable to create network: key modified"
        ),
    )
    with self.assertRaises(TransientInfrastructureError) as raised:
      OpenClawIsolation.create(
          sample_id="sample",
          worker_id=0,
          run_pid="123",
          run_label="multiverse-run-pid",
          boundary_image=_BOUNDARY_ID,
          sandbox_image=_SANDBOX_ID,
          check_images=False,
          lifecycle_state={},
      )

    self.assertEqual(
        raised.exception.error_kind, "openclaw_docker_key_conflict"
    )
    self.assertEqual(raised.exception.phase, "harness_setup")

  @patch.object(OpenClawIsolation, "_generate_material")
  @patch.object(OpenClawIsolation, "_create_networks")
  def test_operation_in_progress_conflict_is_typed_transient(
      self, create_networks, _generate_material
  ):
    create_networks.side_effect = subprocess.CalledProcessError(
        1,
        ["docker", "network", "create"],
        stderr=(
            "Error response from daemon: operation already in progress "
            "for network"
        ),
    )
    with self.assertRaises(TransientInfrastructureError) as raised:
      OpenClawIsolation.create(
          sample_id="sample",
          worker_id=0,
          run_pid="123",
          run_label="multiverse-run-pid",
          boundary_image=_BOUNDARY_ID,
          sandbox_image=_SANDBOX_ID,
          check_images=False,
          lifecycle_state={},
      )

    self.assertEqual(
        raised.exception.error_kind, "openclaw_docker_operation_in_progress"
    )
    self.assertEqual(raised.exception.phase, "harness_setup")


class MultiVerseManifestDispositionTest(unittest.TestCase):

  def test_fetch_failure_is_retryable_infrastructure(self):
    error = MultiVerseManifestUnavailable("network blip after retries")
    self.assertEqual(
        error.disposition_record(),
        {
            "disposition": "transient_infra",
            "error_kind": "tool_surface_manifest_unavailable",
            "phase": "tool_surface_discovery",
        },
    )

  def test_validated_mismatch_is_security_failure(self):
    error = MultiVerseManifestMismatch("digest changed")
    self.assertEqual(
        error.disposition_record(),
        {
            "disposition": "security_failure",
            "error_kind": "tool_surface_manifest_mismatch",
            "phase": "tool_surface_discovery",
        },
    )

  @patch.object(openclaw_isolation.time, "sleep")
  @patch.object(openclaw_isolation, "_fetch_json_document_once")
  def test_nonstandard_json_retries_then_becomes_typed_unavailable(
      self, fetch, _sleep
  ):
    fetch.side_effect = json.JSONDecodeError(
        "non-standard JSON constant: NaN", "NaN", 0
    )

    with self.assertRaises(MultiVerseManifestUnavailable) as raised:
      openclaw_isolation._fetch_json_document_with_retry(
          "http://example.invalid/discover"
      )

    self.assertEqual(fetch.call_count, 3)
    self.assertIn("last error: JSONDecodeError", str(raised.exception))

  def test_repeated_live_discovery_produces_identical_policy(self):
    repo_root = Path(__file__).resolve().parents[4]
    tools = json.loads(
        (Path(resolve_api_runtime_root()) / "Schemas/contacts.json").read_text(
            encoding="utf-8"
        )
    )
    names = [tool["name"] for tool in tools]
    discovery = {
        "apis": [{
            "name": "contacts",
            "tools_count": len(names),
            "tools": names,
        }],
        "total_toolsets": 1,
        "total_tools": len(names),
    }
    detail = {
        "toolset": "contacts",
        "count": len(tools),
        "tools": [
            {
                "name": tool["name"],
                "full_name": f"contacts_{tool['name']}",
                "description": tool.get("description", ""),
                "endpoint": f"POST /contacts/{tool['name']}",
                "parameters": tool.get("parameters", {}),
            }
            for tool in tools
        ],
    }
    exact_payloads = {
        f"/discover/contacts/{tool['name']}": {
            "toolset": "contacts",
            "tool": tool,
        }
        for tool in detail["tools"]
    }
    exact_sizes = {
        path: openclaw_isolation.openclaw_string_units(
            json.dumps(
                payload,
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            )
        )
        for path, payload in exact_payloads.items()
    }
    max_path = max(exact_sizes, key=lambda path: (exact_sizes[path], path))
    discovery["exact_tool_discovery"] = {
        "version": 1,
        "max_response_path": max_path,
        "max_response_chars": exact_sizes[max_path],
    }
    requested_paths = []

    class Handler(BaseHTTPRequestHandler):

      def do_GET(self):  # noqa: N802
        requested_paths.append(self.path)
        if self.path == "/discover":
          payload = discovery
        elif self.path == "/discover/contacts":
          payload = detail
        else:
          payload = exact_payloads[self.path]
        body = json.dumps(
            payload,
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

      def log_message(self, *_args):
        pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      port = server.server_address[1]
      first = openclaw_isolation.fetch_multiverse_gate_policy(port)
      second = openclaw_isolation.fetch_multiverse_gate_policy(port)
    finally:
      server.shutdown()
      server.server_close()
      thread.join(timeout=2)
    self.assertEqual(first, second)
    self.assertEqual(requested_paths.count(max_path), 2)

  def test_live_exact_discovery_body_over_cap_is_rejected(self):
    detail_tool = {
        "name": "search",
        "full_name": "demo_search",
        "description": "small",
        "endpoint": "POST /demo/search",
        "parameters": {"type": "object", "properties": {}},
    }
    exact_path = "/discover/demo/search"
    exact_payload = {"toolset": "demo", "tool": detail_tool}
    exact_text = json.dumps(
        exact_payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    )
    exact_size = openclaw_isolation.openclaw_string_units(exact_text)
    discovery = {
        "apis": [{
            "name": "demo",
            "tools_count": 1,
            "tools": ["search"],
        }],
        "total_toolsets": 1,
        "total_tools": 1,
        "exact_tool_discovery": {
            "version": 1,
            "max_response_path": exact_path,
            "max_response_chars": exact_size,
        },
    }
    detail = {"toolset": "demo", "count": 1, "tools": [detail_tool]}
    oversized_units = openclaw_isolation.OPENCLAW_TOOL_RESULT_MAX_CHARS + 158
    padding = " " * (oversized_units - exact_size)

    class Handler(BaseHTTPRequestHandler):

      def do_GET(self):  # noqa: N802
        if self.path == "/discover":
          text = json.dumps(discovery, separators=(",", ":"))
        elif self.path == "/discover/demo":
          text = json.dumps(detail, separators=(",", ":"))
        else:
          # JSON permits surrounding whitespace. The parsed value is the
          # declared record, but the actual model-visible response exceeds the
          # configured JS-unit cap and must be rejected by the live probe.
          text = exact_text + padding
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

      def log_message(self, *_args):
        pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      with self.assertRaisesRegex(MultiVerseManifestMismatch, "character cap"):
        openclaw_isolation.fetch_multiverse_gate_policy(
            server.server_address[1]
        )
    finally:
      server.shutdown()
      server.server_close()
      thread.join(timeout=2)

  def test_oversized_whole_toolset_falls_back_to_exact_mode(self):
    detail_tool = {
        "name": "search",
        "full_name": "demo_search",
        "description": "small",
        "endpoint": "POST /demo/search",
        "parameters": {"type": "object", "properties": {}},
    }
    exact_path = "/discover/demo/search"
    exact_payload = {"toolset": "demo", "tool": detail_tool}
    exact_text = json.dumps(exact_payload, separators=(",", ":"))
    discovery = {
        "apis": [{
            "name": "demo",
            "tools_count": 1,
            "tools": ["search"],
        }],
        "total_toolsets": 1,
        "total_tools": 1,
        "exact_tool_discovery": {
            "version": 1,
            "max_response_path": exact_path,
            "max_response_chars": openclaw_isolation.openclaw_string_units(
                exact_text
            ),
        },
    }
    detail = {"toolset": "demo", "count": 1, "tools": [detail_tool]}
    detail_text = json.dumps(detail, separators=(",", ":"))
    padding = " " * (
        openclaw_isolation.OPENCLAW_TOOL_RESULT_MAX_CHARS
        + 1
        - openclaw_isolation.openclaw_string_units(detail_text)
    )

    class Handler(BaseHTTPRequestHandler):

      def do_GET(self):  # noqa: N802
        if self.path == "/discover":
          text = json.dumps(discovery, separators=(",", ":"))
        elif self.path == "/discover/demo":
          text = detail_text + padding
        else:
          text = exact_text
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

      def log_message(self, *_args):
        pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
      policy = openclaw_isolation.fetch_multiverse_gate_policy(
          server.server_address[1], discovery_mode="exact-tool"
      )
      self.assertNotIn("/discover/demo", policy["get"])
      self.assertIn("/discover/demo/search", policy["get"])

      with self.assertRaisesRegex(MultiVerseManifestMismatch, "character cap"):
        openclaw_isolation.fetch_multiverse_gate_policy(
            server.server_address[1], discovery_mode="whole-toolset"
        )
    finally:
      server.shutdown()
      server.server_close()
      thread.join(timeout=2)

  def test_bounded_reader_counts_javascript_units_and_checks_framing(self):
    class Headers:

      def __init__(self, length):
        self.length = length

      def get_all(self, _name):
        return [str(self.length)]

    class Response:

      def __init__(self, body, declared_length=None):
        self.body = body
        self.offset = 0
        self.headers = Headers(
            len(body) if declared_length is None else declared_length
        )

      def read(self, size):
        chunk = self.body[self.offset : self.offset + size]
        self.offset += len(chunk)
        return chunk

    astral = '"\U0001f600"'.encode("utf-8")
    with self.assertRaisesRegex(MultiVerseManifestMismatch, "character cap"):
      openclaw_isolation._read_bounded_discovery_document(
          Response(astral), max_chars=3
      )
    with self.assertRaisesRegex(MultiVerseManifestMismatch, "does not match"):
      openclaw_isolation._read_bounded_discovery_document(
          Response(b"{}", declared_length=3), max_chars=10
      )

    for constant in ("NaN", "Infinity", "-Infinity"):
      body = f'{{"ignored":{constant}}}'.encode()
      with (
          self.subTest(constant=constant),
          self.assertRaisesRegex(ValueError, "non-standard JSON constant"),
      ):
        openclaw_isolation._read_bounded_discovery_document(
            Response(body), max_chars=100
        )

  @patch.object(openclaw_isolation, "_fetch_json_document_with_retry")
  def test_empty_registry_is_a_typed_manifest_mismatch(self, fetch):
    fetch.return_value = (
        {
            "apis": [],
            "total_toolsets": 0,
            "total_tools": 0,
            "exact_tool_discovery": {
                "version": 1,
                "max_response_path": None,
                "max_response_chars": 0,
            },
        },
        "{}",
    )

    with self.assertRaisesRegex(
        MultiVerseManifestMismatch, "no callable tools"
    ):
      openclaw_isolation.fetch_multiverse_gate_policy(1)


def _isolation(runtime_dir: str) -> OpenClawIsolation:
  gateway = os.path.join(runtime_dir, "gateway")
  server = os.path.join(runtime_dir, "server")
  gate = os.path.join(runtime_dir, "gate")
  for directory in (gateway, server, gate):
    os.makedirs(directory, exist_ok=True)
  return OpenClawIsolation(
      suffix="1-test",
      runtime_dir=runtime_dir,
      gateway_keys_dir=gateway,
      server_keys_dir=server,
      gate_config_dir=gate,
      trusted_network="trusted-name",
      sandbox_network="sandbox-name",
      rest_gate_container="gate-name",
      ssh_forwarder_container="ssh-relay-name",
      cleanup_forwarder_container="cleanup-relay-name",
      sandbox_container="sandbox-container-name",
      client_identity_file=os.path.join(gateway, "id_ed25519"),
      client_public_key_file=os.path.join(server, "authorized_keys"),
      known_hosts_file=os.path.join(gateway, "known_hosts"),
      gate_control_key_file=os.path.join(gateway, "gate-control.key"),
      cleanup_key_file=os.path.join(gateway, "cleanup.key"),
      allowlist_file=os.path.join(gate, "allowlist.json"),
      agent_file_volume="multiverse-oc-files-1-test",
      agent_file_volume_owner="f" * 32,
      cleanup_secret=b"s" * 32,
      run_label="multiverse-run-pid",
      run_pid="123",
      boundary_image_id=_BOUNDARY_ID,
      sandbox_image_id=_SANDBOX_ID,
  )


class OpenClawImageIdentityTest(unittest.TestCase):

  @patch.object(openclaw_isolation, "run_docker")
  def test_default_support_image_is_built_and_captured_by_iid(self, docker):
    def run(arguments, **_kwargs):
      self.assertEqual(arguments[0], "build")
      iidfile = arguments[arguments.index("--iidfile") + 1]
      Path(iidfile).write_text(_BOUNDARY_ID, encoding="utf-8")
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = run
    resolved = openclaw_isolation._resolve_local_image_id(
        openclaw_isolation.OPENCLAW_BOUNDARY_IMAGE,
        "docker/openclaw-boundary.Dockerfile",
    )

    self.assertEqual(resolved, _BOUNDARY_ID)
    arguments = docker.call_args.args[0]
    self.assertEqual(arguments[0], "build")
    self.assertIn("docker/openclaw-boundary.Dockerfile", arguments[-2])
    self.assertIn("-t", arguments)

  @patch.object(openclaw_isolation, "run_docker")
  def test_resolves_mutable_reference_to_one_immutable_id(self, docker):
    docker.return_value = MagicMock(returncode=0, stdout=_BOUNDARY_ID + "\n")

    resolved = openclaw_isolation._resolve_local_image_id(
        "boundary:dev", "docker/openclaw-boundary.Dockerfile"
    )

    self.assertEqual(resolved, _BOUNDARY_ID)
    self.assertEqual(
        docker.call_args.args[0],
        ["image", "inspect", "--format", "{{.Id}}", "boundary:dev"],
    )

  @patch.object(openclaw_isolation, "run_docker")
  def test_environment_override_is_inspected_instead_of_rebuilt(self, docker):
    docker.return_value = MagicMock(returncode=0, stdout=_BOUNDARY_ID + "\n")

    with patch.object(
        openclaw_isolation, "OPENCLAW_BOUNDARY_IMAGE", _BOUNDARY_ID
    ):
      resolved = openclaw_isolation._resolve_local_image_id(
          openclaw_isolation.OPENCLAW_BOUNDARY_IMAGE,
          "docker/openclaw-boundary.Dockerfile",
      )

    self.assertEqual(resolved, _BOUNDARY_ID)
    self.assertEqual(
        docker.call_args.args[0],
        ["image", "inspect", "--format", "{{.Id}}", _BOUNDARY_ID],
    )

  @patch.object(openclaw_isolation, "run_docker")
  def test_rejects_mutable_or_malformed_inspect_result(self, docker):
    docker.return_value = MagicMock(returncode=0, stdout="boundary:dev\n")

    with self.assertRaisesRegex(RuntimeError, "immutable image ID"):
      openclaw_isolation._resolve_local_image_id(
          "boundary:dev", "docker/openclaw-boundary.Dockerfile"
      )

  def test_resource_names_are_unique_even_for_same_sample(self):
    with patch.object(
        openclaw_isolation.secrets,
        "token_hex",
        side_effect=["1" * 24, "2" * 24],
    ):
      first = openclaw_isolation._resource_suffix("sample", 1, "123")
      second = openclaw_isolation._resource_suffix("sample", 1, "123")

    self.assertNotEqual(first, second)


class OpenClawResourceOwnershipTest(unittest.TestCase):

  def setUp(self):
    self.runtime_dir = tempfile.mkdtemp(prefix="openclaw-isolation-test-")
    self.isolation = _isolation(self.runtime_dir)

  def tearDown(self):
    shutil.rmtree(self.runtime_dir, ignore_errors=True)

  @patch.object(openclaw_isolation, "run_docker")
  def test_agent_file_volume_is_bounded_and_ownership_checked(self, docker):
    record = {
        "Name": self.isolation.agent_file_volume,
        "Driver": "local",
        "Labels": {
            "multiverse-openclaw-isolation": "true",
            "multiverse-run-pid": "123",
            "io.multiverse.openclaw.file-volume-owner": (
                self.isolation.agent_file_volume_owner
            ),
        },
        "Options": {
            "type": "tmpfs",
            "device": "tmpfs",
            "o": "size=80m,uid=10001,gid=10001,mode=0700",
        },
    }
    docker.side_effect = [
        MagicMock(returncode=1, stdout="", stderr="not found"),
        MagicMock(
            returncode=0,
            stdout=self.isolation.agent_file_volume + "\n",
            stderr="",
        ),
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]

    self.isolation._create_agent_file_volume()

    self.assertTrue(self.isolation.agent_file_volume_owned)
    create = docker.call_args_list[1].args[0]
    self.assertIn("type=tmpfs", create)
    self.assertIn("device=tmpfs", create)
    self.assertIn("o=size=80m,uid=10001,gid=10001,mode=0700", create)
    self.assertEqual(
        self.isolation.harness_file_mount_args,
        [
            "--mount",
            "type=volume,src=multiverse-oc-files-1-test,dst=/tmp/multiverse-agent-files",
        ],
    )

  @patch.object(openclaw_isolation, "run_docker")
  def test_agent_file_volume_collision_is_not_claimed_or_removed(self, docker):
    docker.return_value = MagicMock(returncode=0, stdout="[]", stderr="")

    with self.assertRaisesRegex(RuntimeError, "name collided"):
      self.isolation._create_agent_file_volume()

    self.assertFalse(self.isolation.agent_file_volume_owned)
    self.assertEqual(
        [call.args[0] for call in docker.call_args_list],
        [["volume", "inspect", self.isolation.agent_file_volume]],
    )

  @patch.object(openclaw_isolation, "run_docker")
  def test_agent_file_volume_is_removed_only_after_identity_is_owned(
      self, docker
  ):
    self.isolation.agent_file_volume_owned = True

    def docker_result(arguments, **_kwargs):
      if arguments[:2] == ["volume", "inspect"]:
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such volume: {self.isolation.agent_file_volume}",
        )
      if arguments[0] == "inspect":
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such object: {arguments[-1]}",
        )
      if arguments[:2] == ["network", "inspect"]:
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such network: {arguments[-1]}",
        )
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result

    self.isolation.cleanup(remove_runtime_dir=False)

    self.assertFalse(self.isolation.agent_file_volume_owned)
    commands = [call.args[0] for call in docker.call_args_list]
    self.assertIn(["volume", "rm", self.isolation.agent_file_volume], commands)

  def test_sandbox_and_harness_use_the_same_agent_file_mount(self):
    self.isolation.agent_file_volume_owned = True
    self.isolation.sandbox_network_id = "1" * 64

    def capture_container(*, id_attribute, arguments, env=None):
      del env
      setattr(self.isolation, id_attribute, "c" * 64)
      captured.extend(arguments)

    captured = []
    self.isolation._run_tracked_container = MagicMock(
        side_effect=capture_container
    )

    self.isolation._start_sandbox("172.18.0.2")

    mount = "type=volume,src=multiverse-oc-files-1-test,dst=/tmp/multiverse-agent-files"
    self.assertEqual(captured.count(mount), 1)
    self.assertEqual(self.isolation.harness_file_mount_args[1], mount)

  @patch.object(openclaw_isolation, "run_docker")
  def test_container_id_is_captured_from_cidfile(self, docker):
    container_id = "c" * 64

    def start(arguments, **_kwargs):
      cidfile = arguments[arguments.index("--cidfile") + 1]
      Path(cidfile).write_text(container_id + "\n", encoding="utf-8")
      return subprocess.CompletedProcess(arguments, 0, "", "")

    docker.side_effect = start

    self.isolation._run_tracked_container(
        id_attribute="rest_gate_container_id",
        arguments=["--name", "gate-name", _BOUNDARY_ID],
    )

    self.assertEqual(self.isolation.rest_gate_container_id, container_id)
    self.assertEqual(
        docker.call_args.args[0][:4],
        [
            "run",
            "-d",
            "--cidfile",
            os.path.join(self.runtime_dir, "rest_gate_container_id.cid"),
        ],
    )
    self.assertIn(_BOUNDARY_ID, docker.call_args.args[0])

  @patch.object(openclaw_isolation, "run_docker")
  def test_lost_cidfile_recovers_only_exact_owned_container(self, docker):
    container_id = "c" * 64
    record = {
        "Id": container_id,
        "Name": "/gate-name",
        "Image": _BOUNDARY_ID,
        "Config": {
            "Labels": {
                "multiverse-openclaw-isolation": "true",
                "multiverse-run-pid": "123",
            }
        },
    }
    docker.side_effect = [
        subprocess.TimeoutExpired(["docker", "run"], 10),
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]

    with self.assertRaises(subprocess.TimeoutExpired):
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=[
              "--name",
              "gate-name",
              *self.isolation.resource_label_args,
              _BOUNDARY_ID,
          ],
      )

    self.assertEqual(self.isolation.rest_gate_container_id, container_id)

  @patch.object(openclaw_isolation, "run_docker")
  def test_cidfile_recovery_error_does_not_replace_docker_cause(self, docker):
    primary = subprocess.TimeoutExpired(["docker", "run"], 10)
    docker.side_effect = primary
    self.isolation._capture_container_id_from_cidfile = MagicMock(
        side_effect=KeyboardInterrupt("cidfile interrupted")
    )
    self.isolation._recover_container_id_by_name = MagicMock(
        return_value=openclaw_isolation._RecoveryOutcome(False)
    )

    with self.assertRaises(subprocess.TimeoutExpired) as raised:
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", "gate-name", _BOUNDARY_ID],
      )

    self.assertIs(raised.exception, primary)
    self.assertTrue(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_durable_observation_error_does_not_replace_docker_cause(
      self, docker
  ):
    primary = subprocess.TimeoutExpired(["docker", "run"], 10)
    container_id = "c" * 64
    record = {
        "Id": container_id,
        "Name": "/gate-name",
        "Image": _BOUNDARY_ID,
        "Config": {
            "Labels": {
                "multiverse-openclaw-isolation": "true",
                "multiverse-run-pid": "123",
            }
        },
    }
    docker.side_effect = [
        primary,
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]
    self.isolation._mark_pending_create_observed = MagicMock(
        side_effect=RuntimeError("durable observation failed")
    )

    with self.assertRaises(subprocess.TimeoutExpired) as raised:
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", "gate-name", _BOUNDARY_ID],
      )

    self.assertIs(raised.exception, primary)
    self.assertEqual(self.isolation.rest_gate_container_id, container_id)
    self.assertTrue(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_success_path_recovery_preserves_control_exception(self, docker):
    control = KeyboardInterrupt("inspect interrupted")
    docker.side_effect = [
        MagicMock(returncode=0, stdout="", stderr=""),
        control,
    ]

    with self.assertRaises(KeyboardInterrupt) as raised:
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", "gate-name", _BOUNDARY_ID],
      )

    self.assertIs(raised.exception, control)
    self.assertTrue(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_success_path_cidfile_control_keeps_create_uncertain(self, docker):
    control = KeyboardInterrupt("cidfile interrupted")
    docker.return_value = MagicMock(returncode=0, stdout="", stderr="")
    self.isolation._capture_container_id_from_cidfile = MagicMock(
        side_effect=control
    )
    self.isolation._recover_container_id_by_name = MagicMock(
        return_value=openclaw_isolation._RecoveryOutcome(False)
    )

    with self.assertRaises(KeyboardInterrupt) as raised:
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", "gate-name", _BOUNDARY_ID],
      )

    self.assertIs(raised.exception, control)
    self.assertTrue(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_lost_cidfile_does_not_claim_foreign_container(self, docker):
    record = {
        "Id": "c" * 64,
        "Name": "/gate-name",
        "Image": _BOUNDARY_ID,
        "Config": {
            "Labels": {
                "multiverse-openclaw-isolation": "true",
                "multiverse-run-pid": "999",
            }
        },
    }
    docker.side_effect = [
        subprocess.TimeoutExpired(["docker", "run"], 10),
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]

    with self.assertRaises(subprocess.TimeoutExpired):
      self.isolation._run_tracked_container(
          id_attribute="rest_gate_container_id",
          arguments=["--name", "gate-name", _BOUNDARY_ID],
      )

    self.assertIsNone(self.isolation.rest_gate_container_id)
    self.assertTrue(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_lost_network_create_response_recovers_exact_id(self, docker):
    network_id = "d" * 64
    record = {
        "Id": network_id,
        "Name": self.isolation.trusted_network,
        "Driver": "bridge",
        "Internal": False,
        "Labels": {
            "multiverse-openclaw-isolation": "true",
            "multiverse-run-pid": "123",
        },
    }
    docker.side_effect = [
        subprocess.TimeoutExpired(["docker", "network", "create"], 10),
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]

    with self.assertRaises(subprocess.TimeoutExpired):
      self.isolation._create_networks()

    self.assertEqual(self.isolation.trusted_network_id, network_id)
    self.assertFalse(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_lost_volume_create_response_recovers_safe_owned_volume(self, docker):
    record = {
        "Name": self.isolation.agent_file_volume,
        "Driver": "local",
        "Labels": {
            "multiverse-openclaw-isolation": "true",
            "multiverse-run-pid": "123",
            "io.multiverse.openclaw.file-volume-owner": (
                self.isolation.agent_file_volume_owner
            ),
        },
        "Options": {
            "type": "tmpfs",
            "device": "tmpfs",
            "o": "size=80m,uid=10001,gid=10001,mode=0700",
        },
    }
    docker.side_effect = [
        MagicMock(returncode=1, stdout="", stderr="not found"),
        subprocess.TimeoutExpired(["docker", "volume", "create"], 10),
        MagicMock(returncode=0, stdout=json.dumps([record]), stderr=""),
    ]

    with self.assertRaises(subprocess.TimeoutExpired):
      self.isolation._create_agent_file_volume()

    self.assertTrue(self.isolation.agent_file_volume_owned)
    self.assertFalse(self.isolation.creation_outcome_uncertain)

  @patch.object(openclaw_isolation, "run_docker")
  def test_uncertain_absent_create_retains_admission_for_late_daemon_work(
      self, docker
  ):
    self.isolation.creation_outcome_uncertain = True

    def absent(arguments, **_kwargs):
      resource_type = (
          arguments[0] if arguments[0] in {"network", "volume"} else "container"
      )
      return MagicMock(
          returncode=1,
          stdout="",
          stderr=f"Error: No such {resource_type}: {arguments[-1]}",
      )

    docker.side_effect = absent

    with self.assertRaisesRegex(RuntimeError, "outcome remains uncertain"):
      self.isolation.cleanup()

    self.assertTrue(os.path.lexists(self.runtime_dir))

  @patch.object(openclaw_isolation, "run_docker")
  def test_sandbox_readiness_proves_model_user_cannot_execute_python(
      self, docker
  ):
    self.isolation.trusted_network_id = "1" * 64
    self.isolation._wait_for_file = MagicMock()
    docker.return_value = MagicMock(
        returncode=0, stdout="authenticated", stderr=""
    )

    self.isolation._wait_for_sandbox(
        ssh_forwarder_ip="172.18.0.3",
        cleanup_forwarder_ip="172.18.0.4",
    )

    remote_command = docker.call_args.args[0][-1]
    self.assertIn(
        "if command -v python >/dev/null 2>&1; then exit 70; fi;",
        remote_command,
    )
    self.assertIn(
        "if command -v python3 >/dev/null 2>&1; then exit 71; fi;",
        remote_command,
    )
    self.assertIn(
        "if command -v node >/dev/null 2>&1; then exit 72; fi;",
        remote_command,
    )
    self.assertIn(
        "if test -r /usr/bin/python3; then exit 73; fi;", remote_command
    )
    self.assertIn(
        "if test -x /usr/bin/python3; then exit 74; fi;", remote_command
    )
    self.assertIn(
        "if /usr/bin/python3 -V >/dev/null 2>&1; then exit 75; fi;",
        remote_command,
    )
    self.assertIn(
        "if /proc/1/exe -V >/dev/null 2>&1; then exit 76; fi;",
        remote_command,
    )
    self.assertNotIn("; ! command", remote_command)
    self.assertNotIn("; ! nc", remote_command)

  def test_shell_fail_if_succeeds_is_behaviorally_fail_closed(self):
    rejected = subprocess.run(
        [
            "/bin/sh",
            "-c",
            openclaw_isolation._shell_fail_if_succeeds("true", 71) + "exit 0",
        ],
        check=False,
    )
    admitted = subprocess.run(
        [
            "/bin/sh",
            "-c",
            openclaw_isolation._shell_fail_if_succeeds("false", 71) + "exit 0",
        ],
        check=False,
    )

    self.assertEqual(rejected.returncode, 71)
    self.assertEqual(admitted.returncode, 0)

  @patch.object(openclaw_isolation, "run_docker")
  def test_cleanup_removes_only_captured_ids(self, docker):
    container_ids = [character * 64 for character in "cdef"]
    network_ids = ["1" * 64, "2" * 64]
    (
        self.isolation.sandbox_container_id,
        self.isolation.cleanup_forwarder_container_id,
        self.isolation.ssh_forwarder_container_id,
        self.isolation.rest_gate_container_id,
    ) = container_ids
    (
        self.isolation.sandbox_network_id,
        self.isolation.trusted_network_id,
    ) = network_ids

    def docker_result(arguments, **_kwargs):
      if (
          arguments[0] == "inspect"
          or arguments[:2] == ["network", "inspect"]
          or arguments[:2] == ["volume", "inspect"]
      ):
        resource_type = "object" if arguments[0] == "inspect" else arguments[0]
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such {resource_type}: {arguments[-1]}",
        )
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result

    self.isolation.cleanup(remove_runtime_dir=False)

    commands = [call.args[0] for call in docker.call_args_list]
    removed_containers = [
        command[2] for command in commands if command[:2] == ["rm", "-f"]
    ]
    removed_networks = [
        command[2] for command in commands if command[:2] == ["network", "rm"]
    ]
    self.assertEqual(removed_containers, container_ids)
    self.assertEqual(removed_networks, network_ids)
    for unsafe_name in (
        "gate-name",
        "ssh-relay-name",
        "cleanup-relay-name",
        "sandbox-container-name",
        "trusted-name",
        "sandbox-name",
    ):
      self.assertNotIn(unsafe_name, str(commands))

  @patch.object(openclaw_isolation, "run_docker")
  def test_failed_removal_keeps_identity_and_runtime_evidence(self, docker):
    container_id = "c" * 64
    self.isolation.rest_gate_container_id = container_id
    docker.return_value = MagicMock(returncode=0, stdout="", stderr="")

    with self.assertRaisesRegex(RuntimeError, "still exists"):
      self.isolation.cleanup()

    self.assertEqual(self.isolation.rest_gate_container_id, container_id)
    self.assertTrue(os.path.isdir(self.runtime_dir))

  @patch.object(openclaw_isolation, "run_docker")
  def test_cleanup_records_control_error_and_attempts_every_resource(
      self, docker
  ):
    container_ids = [character * 64 for character in "cdef"]
    network_ids = ["1" * 64, "2" * 64]
    (
        self.isolation.sandbox_container_id,
        self.isolation.cleanup_forwarder_container_id,
        self.isolation.ssh_forwarder_container_id,
        self.isolation.rest_gate_container_id,
    ) = container_ids
    (
        self.isolation.sandbox_network_id,
        self.isolation.trusted_network_id,
    ) = network_ids
    self.isolation.agent_file_volume_owned = True
    control = KeyboardInterrupt("first observation interrupted")
    self.isolation._mark_pending_create_observed = MagicMock(
        side_effect=[control, None, None, None, None, None, None]
    )

    def docker_result(arguments, **_kwargs):
      if (
          arguments[0] == "inspect"
          or arguments[:2] == ["network", "inspect"]
          or arguments[:2] == ["volume", "inspect"]
      ):
        return MagicMock(
            returncode=1,
            stdout="",
            stderr=f"Error: No such object: {arguments[-1]}",
        )
      return MagicMock(returncode=0, stdout="", stderr="")

    docker.side_effect = docker_result

    with self.assertRaises(KeyboardInterrupt) as raised:
      self.isolation.cleanup(remove_runtime_dir=False)

    self.assertIs(raised.exception, control)
    commands = [call.args[0] for call in docker.call_args_list]
    # The first container is intentionally retained because its durable
    # identity observation failed. Every later owned resource is still tried.
    for container_id in container_ids[1:]:
      self.assertIn(["rm", "-f", container_id], commands)
    for network_id in network_ids:
      self.assertIn(["network", "rm", network_id], commands)
    self.assertIn(["volume", "rm", self.isolation.agent_file_volume], commands)

  def test_cleanup_removes_runtime_dir_with_mixed_diagnostics_before_control(
      self,
  ):
    control = KeyboardInterrupt("recovery interrupted")
    self.isolation._recover_container_id_by_name = MagicMock(
        side_effect=[
            openclaw_isolation._RecoveryOutcome(False, recovery_error=control),
            openclaw_isolation._RecoveryOutcome(
                False, recovery_error=RuntimeError("inspect blip")
            ),
            openclaw_isolation._RecoveryOutcome(False),
            openclaw_isolation._RecoveryOutcome(False),
        ]
    )
    self.isolation._recover_network_id_by_name = MagicMock(
        return_value=openclaw_isolation._RecoveryOutcome(False)
    )
    self.isolation._recover_agent_file_volume_by_name = MagicMock(
        return_value=openclaw_isolation._RecoveryOutcome(False)
    )
    self.isolation._named_resource_absence = MagicMock(
        return_value=openclaw_isolation._RecoveryOutcome(True)
    )

    with self.assertRaises(KeyboardInterrupt) as raised:
      self.isolation.cleanup()

    self.assertIs(raised.exception, control)
    self.assertFalse(os.path.lexists(self.runtime_dir))


class OpenClawTerminalSealTest(unittest.TestCase):

  def setUp(self):
    self.runtime_dir = tempfile.mkdtemp(prefix="openclaw-terminal-test-")
    self.isolation = _isolation(self.runtime_dir)
    self.instance_id = "9" * 32

  def tearDown(self):
    shutil.rmtree(self.runtime_dir, ignore_errors=True)

  def _state(self, state, **extra):
    return {
        "state": state,
        "gate_instance_id": self.instance_id,
        **extra,
    }

  def test_idle_gate_still_sweeps_descendants_before_sealing(self):
    self.isolation._gate_control = MagicMock(
        side_effect=[
            (200, self._state("idle")),
            (200, self._state("sealed")),
        ]
    )
    self.isolation._sweep_via_cleanup_relay = MagicMock(
        return_value={"status": "clean", "remaining_user_processes": 0}
    )

    result = self.isolation.quiesce_and_seal()

    self.assertEqual(result["state"], "sealed")
    self.isolation._sweep_via_cleanup_relay.assert_called_once_with("0" * 32)
    self.assertEqual(self.isolation.gate_instance_id, self.instance_id)

  def test_descendant_sweep_requires_the_exact_clean_envelope(self):
    invalid = (
        {"status": "dirty", "remaining_user_processes": 0},
        {"status": "unknown", "remaining_user_processes": 0},
        {"status": "clean", "remaining_user_processes": 1},
        {"status": "clean", "remaining_user_processes": False},
        {"status": "clean", "remaining_user_processes": 0.0},
        {"status": "clean"},
        {"remaining_user_processes": 0},
        {
            "status": "clean",
            "remaining_user_processes": 0,
            "unexpected": True,
        },
        {},
        [],
        None,
    )
    for payload in invalid:
      with self.subTest(payload=payload):
        self.isolation._gate_control = MagicMock(
            return_value=(200, self._state("idle"))
        )
        self.isolation._sweep_via_cleanup_relay = MagicMock(
            return_value=payload
        )
        with self.assertRaisesRegex(
            OpenClawTerminalSecurityError, "did not prove clean"
        ):
          self.isolation.quiesce_and_seal()
        self.assertEqual(self.isolation._gate_control.call_count, 1)

  @patch.object(openclaw_isolation, "run_docker")
  def test_cleanup_relay_rejects_a_non_success_status(self, docker):
    self.isolation.rest_gate_container_id = "c" * 64
    docker.return_value = MagicMock(
        stdout=json.dumps({
            "status": 503,
            "body": {
                "status": "clean",
                "remaining_user_processes": 0,
            },
        })
    )

    with self.assertRaisesRegex(RuntimeError, "descendant sweep failed"):
      self.isolation._sweep_via_cleanup_relay("0" * 32)

  def test_cleanup_waits_for_in_flight_request_then_seals(self):
    lease_id = "a" * 32
    self.isolation._gate_control = MagicMock(
        side_effect=[
            (200, self._state("cleanup_pending", lease_id=lease_id)),
            (
                409,
                self._state("cleanup_pending", lease_id=lease_id, in_flight=1),
            ),
            (200, self._state("idle")),
            (200, self._state("sealed")),
        ]
    )
    self.isolation._sweep_via_cleanup_relay = MagicMock(
        return_value={"status": "clean", "remaining_user_processes": 0}
    )

    result = self.isolation.quiesce_and_seal()

    self.assertEqual(result["state"], "sealed")
    self.isolation._sweep_via_cleanup_relay.assert_called_once_with(lease_id)

  def test_gate_restart_during_terminal_transition_fails_closed(self):
    self.isolation._gate_control = MagicMock(
        side_effect=[
            (200, self._state("idle")),
            (
                200,
                {
                    "state": "sealed",
                    "gate_instance_id": "8" * 32,
                },
            ),
        ]
    )
    self.isolation._sweep_via_cleanup_relay = MagicMock(
        return_value={"status": "clean", "remaining_user_processes": 0}
    )

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "instance changed"
    ):
      self.isolation.quiesce_and_seal()

  @patch.object(openclaw_isolation.time, "sleep")
  @patch.object(openclaw_isolation.time, "monotonic", side_effect=[0.0, 371.0])
  def test_drain_deadline_fails_closed(self, _monotonic, sleep):
    lease_id = "a" * 32
    self.isolation._gate_control = MagicMock(
        side_effect=[
            (200, self._state("cleanup_pending", lease_id=lease_id)),
            (
                409,
                self._state("cleanup_pending", lease_id=lease_id, in_flight=1),
            ),
        ]
    )
    self.isolation._sweep_via_cleanup_relay = MagicMock(
        return_value={"status": "clean", "remaining_user_processes": 0}
    )

    with self.assertRaisesRegex(
        OpenClawTerminalSecurityError, "370s terminal deadline"
    ):
      self.isolation.quiesce_and_seal()

    sleep.assert_not_called()


if __name__ == "__main__":
  unittest.main()
