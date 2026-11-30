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

"""Per-sample Docker isolation for OpenClaw's model-controlled shell."""

from __future__ import annotations

import codecs
from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from urllib.error import HTTPError
from urllib.error import URLError
from urllib.request import build_opener
from urllib.request import ProxyHandler
from urllib.request import Request

from multiverse_cli.release import get_api_version

from multiverse.benchmark.docker import classify_docker_mutation_contention
from multiverse.benchmark.docker import docker_inspect_proves_absent
from multiverse.benchmark.docker import run_docker
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.harnesses.common.docker_build_lock import exclusive_docker_build_lock
from multiverse.harnesses.common.docker_create_intent import begin_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import complete_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import observe_docker_create_intent
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.openclaw.policy import build_gate_policy
from multiverse.harnesses.openclaw.policy import openclaw_string_units
from multiverse.harnesses.openclaw.policy import OPENCLAW_TOOL_RESULT_MAX_CHARS
from multiverse.harnesses.openclaw.policy import reject_nonstandard_json_constant
from multiverse.harnesses.openclaw.rest_gate import DEFAULT_REQUEST_READ_TIMEOUT_SECONDS
from multiverse.harnesses.openclaw.rest_gate import DEFAULT_UPSTREAM_TIMEOUT_SECONDS

logger = logging.getLogger(__name__)

_DEFAULT_OPENCLAW_BOUNDARY_IMAGE = "multiverse-openclaw-boundary:dev"
_DEFAULT_OPENCLAW_SANDBOX_IMAGE = "multiverse-openclaw-sandbox:dev"
OPENCLAW_BOUNDARY_IMAGE = os.environ.get(
    "MULTIVERSE_OPENCLAW_BOUNDARY_IMAGE", _DEFAULT_OPENCLAW_BOUNDARY_IMAGE
)
OPENCLAW_SANDBOX_IMAGE = os.environ.get(
    "MULTIVERSE_OPENCLAW_SANDBOX_IMAGE", _DEFAULT_OPENCLAW_SANDBOX_IMAGE
)

REST_GATE_ALIAS = "multiverse-rest-gate"
REST_GATE_PORT = 8080
SSH_FORWARDER_ALIAS = "openclaw-ssh-forwarder"
SSH_FORWARDER_PORT = 2222
SSH_SANDBOX_ALIAS = "openclaw-exec-sandbox"
SSH_SANDBOX_PORT = 2222
CLEANUP_FORWARDER_ALIAS = "openclaw-cleanup-forwarder"
CLEANUP_FORWARDER_PORT = 8082
CLEANUP_SANDBOX_PORT = 2223
SSH_SANDBOX_USER = "sandbox"
GATEWAY_SECURITY_DIR = "/run/openclaw-isolation"
EVALUATOR_SECURITY_DIR = "/run/openclaw-terminal"
AGENT_FILE_ROOT = "/tmp/multiverse-agent-files"
AGENT_FILE_VOLUME_SIZE = "80m"
OPENCLAW_GATEWAY_UID = 1000
OPENCLAW_GATEWAY_GID = 1000
GATE_DRAIN_GRACE_SECONDS = 5.0
GATE_DRAIN_DEADLINE_SECONDS = (
    DEFAULT_REQUEST_READ_TIMEOUT_SECONDS
    + DEFAULT_UPSTREAM_TIMEOUT_SECONDS
    + GATE_DRAIN_GRACE_SECONDS
)
_TERMINAL_SWEEP_ID = "0" * 32
_MAX_TOOLSET_DISCOVERY_RESPONSE_CHARS = 2_000_000
_ISOLATION_LABEL = "multiverse-openclaw-isolation"
_OWNER_VERSION_LABEL = "multiverse-run-owner-version"
_OWNER_STARTTIME_LABEL = "multiverse-run-starttime"
_OWNER_NONCE_LABEL = "multiverse-run-nonce"
_OWNER_VERSION = "1"

_UNCERTAIN_DOCKER_CREATE_DIAGNOSTICS = (
    "context deadline exceeded",
    "context canceled",
    "request canceled",
    "broken pipe",
    "use of closed network connection",
    "connection reset",
    "unexpected eof",
    "cannot connect to the docker daemon",
    "error during connect",
    "client.timeout exceeded",
    "tls handshake timeout",
)
_DETERMINISTIC_DOCKER_CREATE_REJECTIONS = (
    "is already in use by container",
    "network with name already exists",
    "volume name is too short",
    "invalid reference format",
    "no such image",
    "pull access denied",
    "invalid mount config",
    "all predefined address pools have been fully subnetted",
)

_SAFE_DISCOVERY_NAME = re.compile(r"^[A-Za-z0-9_.-]+$")
_DOCKER_IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
_DOCKER_OBJECT_ID = re.compile(r"^[0-9a-f]{64}$")
_GATE_INSTANCE_ID = re.compile(r"^[0-9a-f]{32}$")
_CONTROL_CLIENT = r"""
import json, sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen
path, body = sys.argv[1], sys.argv[2].encode()
secret = open('/run/multiverse-gate/control.key', 'rb').read().hex()
request = Request(
    'http://127.0.0.1:8080' + path,
    data=body,
    headers={
        'Content-Type': 'application/json',
        'X-MultiVerse-Gate-Control-Secret': secret,
    },
    method='POST',
)
try:
  response = urlopen(request, timeout=10)
except HTTPError as error:
  response = error
raw = response.read()
print(json.dumps({'status': response.status, 'body': json.loads(raw)}))
"""


def _shell_fail_if_succeeds(command: str, exit_code: int) -> str:
  """Build a POSIX-shell guard that fails when a forbidden probe succeeds."""
  return f"if {command}; then exit {exit_code}; fi;"


_CLEANUP_CLIENT = r"""
import json, os, sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen
body = sys.argv[1].encode()
request = Request(
    'http://openclaw-cleanup-forwarder:8082/_control/processes/sweep',
    data=body,
    headers={
        'Content-Type': 'application/json',
        'X-MultiVerse-Sandbox-Cleanup-Secret': os.environ['MULTIVERSE_SANDBOX_CLEANUP_SECRET'],
    },
    method='POST',
)
try:
  response = urlopen(request, timeout=10)
except HTTPError as error:
  response = error
raw = response.read()
print(json.dumps({'status': response.status, 'body': json.loads(raw)}))
"""


class MultiVerseManifestUnavailable(EvaluationDispositionError):
  """Live discovery could not be fetched after bounded retries."""

  def __init__(self, detail: str):
    super().__init__(
        detail,
        disposition="transient_infra",
        error_kind="tool_surface_manifest_unavailable",
        phase="tool_surface_discovery",
    )


class MultiVerseManifestMismatch(EvaluationDispositionError):
  """Live discovery does not match the code-owned approved manifest."""

  def __init__(self, detail: str):
    super().__init__(
        detail,
        disposition="security_failure",
        error_kind="tool_surface_manifest_mismatch",
        phase="tool_surface_discovery",
    )


class OpenClawTerminalSecurityError(RuntimeError):
  """The OpenClaw boundary could not prove its terminal security state."""


@dataclass(frozen=True)
class _RecoveryOutcome:
  recovered: bool
  recovery_error: BaseException | None = None
  observation_error: BaseException | None = None


def docker_create_may_complete_after_error(error: BaseException) -> bool:
  """Return whether a failed Docker CLI lost the daemon's final outcome."""
  if not isinstance(error, Exception) or isinstance(
      error, subprocess.TimeoutExpired
  ):
    return True
  if not isinstance(error, subprocess.CalledProcessError):
    return False
  if error.returncode == 124 or error.returncode < 0:
    return True
  diagnostic = error.stderr or error.output or ""
  if isinstance(diagnostic, bytes):
    diagnostic = diagnostic.decode("utf-8", "replace")
  normalized = str(diagnostic).lower()
  if any(
      marker in normalized for marker in _UNCERTAIN_DOCKER_CREATE_DIAGNOSTICS
  ):
    return True
  if any(
      marker in normalized for marker in _DETERMINISTIC_DOCKER_CREATE_REJECTIONS
  ):
    return False
  # A non-zero Docker CLI status is not proof that the daemon rejected the
  # request before mutation. Known transport markers are documented above,
  # but unknown/new daemon-client failures must also fail closed. Only the
  # explicit pre-create rejection set may clear a durable intent immediately.
  return True


def _resource_suffix(sample_id: str, worker_id: int, run_pid: str) -> str:
  nonce = secrets.token_hex(12)
  digest = hashlib.sha256(
      f"{sample_id}\0{worker_id}\0{run_pid}\0{nonce}".encode()
  ).hexdigest()[:12]
  return f"{worker_id}-{digest}"


def _require_docker_image_id(value: str, *, source: str) -> str:
  image_id = (value or "").strip()
  if not _DOCKER_IMAGE_ID.fullmatch(image_id):
    raise RuntimeError(
        f"Docker did not provide an immutable image ID for {source}"
    )
  return image_id


def _resolve_local_image_id(image: str, build_hint: str) -> str:
  repository_owned_defaults = {
      _DEFAULT_OPENCLAW_BOUNDARY_IMAGE: "docker/openclaw-boundary.Dockerfile",
      _DEFAULT_OPENCLAW_SANDBOX_IMAGE: "docker/openclaw-sandbox.Dockerfile",
  }
  if repository_owned_defaults.get(image) == build_hint:
    # Default support images are repository-owned build outputs. Always run
    # the content build (normally cache-only) so an unrelated mutable :dev tag
    # can never choose the runtime. The resulting iid is what gets launched.
    project_root = Path(__file__).resolve().parents[3]
    dockerfile = project_root / build_hint
    if not dockerfile.is_file():
      raise RuntimeError(
          f"required OpenClaw build file is missing: {build_hint}"
      )
    with exclusive_docker_build_lock():
      with tempfile.TemporaryDirectory(prefix="openclaw-support-build-") as tmp:
        iidfile = os.path.join(tmp, "image.iid")
        build = run_docker(
            [
                "build",
                "--iidfile",
                iidfile,
                "-t",
                image,
                "-f",
                str(dockerfile),
                str(project_root),
            ],
            capture_output=True,
            text=True,
        )
        if build.returncode:
          detail = (build.stderr or build.stdout or "")[-1000:]
          raise RuntimeError(
              f"failed to build required OpenClaw image from {build_hint}:"
              f" {detail}"
          )
        try:
          built_id = Path(iidfile).read_text(encoding="utf-8")
        except OSError as error:
          raise RuntimeError(
              f"Docker did not record the image built from {build_hint}"
          ) from error
        return _require_docker_image_id(built_id, source=f"build {build_hint}")

  inspect = run_docker(
      ["image", "inspect", "--format", "{{.Id}}", image],
      capture_output=True,
      text=True,
  )
  if inspect.returncode:
    raise RuntimeError(
        f"required OpenClaw image {image!r} is unavailable; build {build_hint}"
    )
  return _require_docker_image_id(inspect.stdout, source=f"image {image!r}")


def _require_docker_object_id(value: str, *, source: str) -> str:
  object_id = (value or "").strip()
  if not _DOCKER_OBJECT_ID.fullmatch(object_id):
    raise RuntimeError(f"Docker did not provide a full object ID for {source}")
  return object_id


def _checked_container_ip(container: str, network: str) -> str:
  result = run_docker(
      [
          "inspect",
          "--format",
          f'{{{{(index .NetworkSettings.Networks "{network}").IPAddress}}}}',
          container,
      ],
      check=True,
      capture_output=True,
      text=True,
  )
  try:
    return str(ipaddress.IPv4Address(result.stdout.strip()))
  except ipaddress.AddressValueError as error:
    raise RuntimeError(
        f"container {container!r} has no canonical IPv4 on {network!r}"
    ) from error


def _read_bounded_discovery_document(
    response, *, max_chars: int
) -> tuple[object, str]:
  """Read one UTF-8 JSON response without retaining text beyond its cap."""
  if (
      not isinstance(max_chars, int)
      or isinstance(max_chars, bool)
      or max_chars <= 0
  ):
    raise ValueError("discovery response character cap must be positive")
  # A valid UTF-8 scalar needs at most three bytes per JavaScript UTF-16 code
  # unit (a four-byte astral scalar occupies two UTF-16 units).  This is a
  # second, encoded-body bound rather than a replacement for the exact
  # JavaScript String.length check below.
  max_bytes = max_chars * 3
  raw_lengths = response.headers.get_all("Content-Length") or []
  content_length = None
  if raw_lengths:
    try:
      content_length = int(raw_lengths[0]) if len(raw_lengths) == 1 else -1
    except ValueError:
      content_length = -1
    if content_length < 0 or content_length > max_bytes:
      raise MultiVerseManifestMismatch(
          "MultiVerse discovery response length is invalid or oversized"
      )

  decoder = codecs.getincrementaldecoder("utf-8")("strict")
  parts = []
  observed_bytes = 0
  observed_chars = 0
  while True:
    # Near either limit, ask for only the remaining allowance plus one.  Thus
    # an unframed oversized response is detected after at most one encoded
    # byte or one decoded JS unit beyond the configured bound, rather than
    # being accumulated into an unbounded response.read().
    chunk_limit = min(
        4096,
        max_bytes - observed_bytes + 1,
        max_chars - observed_chars + 1,
    )
    chunk = response.read(max(1, chunk_limit))
    if not chunk:
      break
    observed_bytes += len(chunk)
    if observed_bytes > max_bytes:
      raise MultiVerseManifestMismatch(
          "MultiVerse discovery response exceeds its byte bound"
      )
    decoded = decoder.decode(chunk)
    observed_chars += openclaw_string_units(decoded)
    if observed_chars > max_chars:
      raise MultiVerseManifestMismatch(
          "MultiVerse discovery response exceeds the OpenClaw character cap"
      )
    parts.append(decoded)
  final = decoder.decode(b"", final=True)
  observed_chars += openclaw_string_units(final)
  if observed_chars > max_chars:
    raise MultiVerseManifestMismatch(
        "MultiVerse discovery response exceeds the OpenClaw character cap"
    )
  parts.append(final)
  if content_length is not None and observed_bytes != content_length:
    raise MultiVerseManifestMismatch(
        "MultiVerse discovery response length does not match its framing"
    )
  text = "".join(parts)
  return json.loads(text, parse_constant=reject_nonstandard_json_constant), text


def _fetch_json_document_once(
    url: str, *, max_chars: int = _MAX_TOOLSET_DISCOVERY_RESPONSE_CHARS
) -> tuple[object, str]:
  opener = build_opener(ProxyHandler({}))
  request = Request(url, headers={"Accept": "application/json"})
  with opener.open(request, timeout=5) as response:
    if response.status != 200:
      raise OSError(f"unexpected HTTP status {response.status}")
    return _read_bounded_discovery_document(response, max_chars=max_chars)


def _fetch_json_document_with_retry(
    url: str,
    attempts: int = 3,
    *,
    max_chars: int = _MAX_TOOLSET_DISCOVERY_RESPONSE_CHARS,
) -> tuple[object, str]:
  last_error = None
  for attempt in range(attempts):
    try:
      return _fetch_json_document_once(url, max_chars=max_chars)
    except (
        OSError,
        HTTPError,
        URLError,
        TimeoutError,
        json.JSONDecodeError,
        UnicodeDecodeError,
    ) as error:
      last_error = error
      if attempt + 1 < attempts:
        time.sleep(0.2 * (attempt + 1))
  raise MultiVerseManifestUnavailable(
      f"MultiVerse discovery unavailable after {attempts} attempts: {url}; "
      f"last error: {type(last_error).__name__}: {str(last_error)[-200:]}"
  ) from last_error


def fetch_multiverse_gate_policy(
    rest_port: int, *, discovery_mode: str = "exact-tool"
) -> dict:
  """Fetch one stable discovery snapshot and validate it against code."""
  if discovery_mode not in {"exact-tool", "whole-toolset"}:
    raise ValueError(f"unsupported OpenClaw discovery mode: {discovery_mode}")
  include_whole_toolset = discovery_mode == "whole-toolset"
  base_url = f"http://127.0.0.1:{rest_port}"
  discovery, _discovery_text = _fetch_json_document_with_retry(
      f"{base_url}/discover", max_chars=OPENCLAW_TOOL_RESULT_MAX_CHARS
  )
  try:
    apis = discovery["apis"] if isinstance(discovery, dict) else None
    if not isinstance(apis, list):
      raise ValueError("MultiVerse discovery has no apis array")
    toolsets = []
    for item in apis:
      name = item.get("name") if isinstance(item, dict) else None
      if not isinstance(name, str) or not _SAFE_DISCOVERY_NAME.fullmatch(name):
        raise ValueError("MultiVerse discovery contains an unsafe toolset name")
      toolsets.append(name)
    if len(set(toolsets)) != len(toolsets):
      raise ValueError("MultiVerse discovery contains duplicate toolsets")
  except (KeyError, TypeError, ValueError) as error:
    raise MultiVerseManifestMismatch(str(error)) from error

  details = {
      toolset: _fetch_json_document_with_retry(
          f"{base_url}/discover/{toolset}",
          max_chars=(
              OPENCLAW_TOOL_RESULT_MAX_CHARS
              if include_whole_toolset
              else _MAX_TOOLSET_DISCOVERY_RESPONSE_CHARS
          ),
      )[0]
      for toolset in toolsets
  }
  try:
    policy = build_gate_policy(
        discovery,
        details,
        include_whole_toolset=include_whole_toolset,
        max_exact_discovery_chars=OPENCLAW_TOOL_RESULT_MAX_CHARS,
    )
  except ValueError as error:
    raise MultiVerseManifestMismatch(str(error)) from error

  # The trusted server computes its maximum from the same immutable payloads
  # used by the parameterized exact route. Probe that one maximum live: this
  # proves the route exists and its actual serialized response fits OpenClaw's
  # configured result cap without issuing one startup request per tool.
  exact_manifest = discovery["exact_tool_discovery"]
  exact_path = exact_manifest["max_response_path"]
  segments = exact_path.split("/")
  toolset, tool_name = segments[2], segments[3]
  detail_tools = details[toolset]["tools"]
  detail_tool = next(tool for tool in detail_tools if tool["name"] == tool_name)
  expected_exact = {
      "toolset": toolset,
      "tool": {
          "name": tool_name,
          "full_name": f"{toolset}_{tool_name}",
          "description": detail_tool.get("description", ""),
          "endpoint": f"POST /{toolset}/{tool_name}",
          "parameters": detail_tool["parameters"],
      },
  }
  exact_payload, exact_text = _fetch_json_document_with_retry(
      f"{base_url}{exact_path}",
      max_chars=OPENCLAW_TOOL_RESULT_MAX_CHARS,
  )
  if (
      exact_payload != expected_exact
      or openclaw_string_units(exact_text)
      != exact_manifest["max_response_chars"]
  ):
    raise MultiVerseManifestMismatch(
        "MultiVerse live exact discovery response does not match its bounded"
        " manifest"
    )
  return policy


@dataclass
class OpenClawIsolation:
  suffix: str
  runtime_dir: str
  gateway_keys_dir: str
  server_keys_dir: str
  gate_config_dir: str
  trusted_network: str
  sandbox_network: str
  rest_gate_container: str
  ssh_forwarder_container: str
  cleanup_forwarder_container: str
  sandbox_container: str
  client_identity_file: str
  client_public_key_file: str
  known_hosts_file: str
  gate_control_key_file: str
  cleanup_key_file: str
  allowlist_file: str
  agent_file_volume: str
  agent_file_volume_owner: str
  cleanup_secret: bytes
  run_label: str | None
  run_pid: str | None
  boundary_image_id: str
  sandbox_image_id: str
  discovery_mode: str = "exact-tool"
  run_starttime: str | None = None
  run_nonce: str | None = None
  trusted_network_id: str | None = None
  sandbox_network_id: str | None = None
  rest_gate_container_id: str | None = None
  ssh_forwarder_container_id: str | None = None
  cleanup_forwarder_container_id: str | None = None
  sandbox_container_id: str | None = None
  agent_file_volume_owned: bool = False
  gate_instance_id: str | None = None
  gate_control_host_port: int | None = None
  cleanup_control_host_port: int | None = None
  boundaries_started: bool = False
  creation_outcome_uncertain: bool = False
  lifecycle_state: dict | None = None
  side_effect_policy_digest: str | None = None

  @classmethod
  def create(
      cls,
      *,
      sample_id: str,
      worker_id: int,
      run_pid: str,
      run_label: str,
      run_starttime: str | None = None,
      run_nonce: str | None = None,
      boundary_image: str = OPENCLAW_BOUNDARY_IMAGE,
      sandbox_image: str = OPENCLAW_SANDBOX_IMAGE,
      check_images: bool = True,
      discovery_mode: str = "exact-tool",
      lifecycle_state: dict | None = None,
  ) -> "OpenClawIsolation":
    if discovery_mode not in {"exact-tool", "whole-toolset"}:
      raise ValueError(f"unsupported OpenClaw discovery mode: {discovery_mode}")
    if check_images:
      boundary_image_id = _resolve_local_image_id(
          boundary_image, "docker/openclaw-boundary.Dockerfile"
      )
      sandbox_image_id = _resolve_local_image_id(
          sandbox_image, "docker/openclaw-sandbox.Dockerfile"
      )
    else:
      boundary_image_id = boundary_image
      sandbox_image_id = sandbox_image
    suffix = _resource_suffix(sample_id, worker_id, run_pid)
    runtime_dir = create_managed_workspace("openclaw_isolation")
    try:
      os.chmod(runtime_dir, 0o700)
      gateway_keys_dir = os.path.join(runtime_dir, "gateway")
      server_keys_dir = os.path.join(runtime_dir, "server")
      gate_config_dir = os.path.join(runtime_dir, "gate")
      for directory in (gateway_keys_dir, server_keys_dir, gate_config_dir):
        os.makedirs(directory, mode=0o700)
      cleanup_secret = secrets.token_bytes(32)
      agent_file_volume_owner = secrets.token_hex(16)
      isolation = cls(
          suffix=suffix,
          runtime_dir=runtime_dir,
          gateway_keys_dir=gateway_keys_dir,
          server_keys_dir=server_keys_dir,
          gate_config_dir=gate_config_dir,
          trusted_network=f"multiverse-oc-trusted-{suffix}",
          sandbox_network=f"multiverse-oc-sandbox-{suffix}",
          rest_gate_container=f"openclaw-gate-{suffix}",
          ssh_forwarder_container=f"openclaw-ssh-forwarder-{suffix}",
          cleanup_forwarder_container=f"openclaw-cleanup-forwarder-{suffix}",
          sandbox_container=f"openclaw-sandbox-{suffix}",
          client_identity_file=os.path.join(gateway_keys_dir, "id_ed25519"),
          client_public_key_file=os.path.join(
              server_keys_dir, "authorized_keys"
          ),
          known_hosts_file=os.path.join(gateway_keys_dir, "known_hosts"),
          gate_control_key_file=os.path.join(
              gateway_keys_dir, "gate-control.key"
          ),
          cleanup_key_file=os.path.join(gateway_keys_dir, "cleanup.key"),
          allowlist_file=os.path.join(gate_config_dir, "allowlist.json"),
          agent_file_volume=f"multiverse-oc-files-{suffix}",
          agent_file_volume_owner=agent_file_volume_owner,
          cleanup_secret=cleanup_secret,
          run_label=run_label,
          run_pid=run_pid,
          boundary_image_id=boundary_image_id,
          sandbox_image_id=sandbox_image_id,
          discovery_mode=discovery_mode,
          run_starttime=run_starttime,
          run_nonce=run_nonce,
          lifecycle_state=lifecycle_state,
      )
    except BaseException:
      try:
        remove_managed_workspace(
            runtime_dir, expected_kind="openclaw_isolation"
        )
      except BaseException:
        # The directory can already contain private key material.  Retain the
        # durable claim for fail-closed startup reconciliation without
        # replacing the causal allocation failure.
        pass
      raise
    if lifecycle_state is not None:
      # Publish the exact randomized identities before the first Docker
      # mutation. The outer lifecycle can then retry cleanup and prove
      # absence even if creation raises partway through.
      lifecycle_state["resource_creation_started"] = True
      lifecycle_state["openclaw_isolation"] = isolation
    try:
      isolation._generate_material()
      isolation._create_networks()
      isolation._create_agent_file_volume()
      return isolation
    except BaseException as error:
      try:
        isolation.cleanup()
      except BaseException as cleanup_error:
        # The outer lifecycle retries every captured/randomized identity and
        # retains admission on uncertainty.  Never replace the causal Docker
        # creation error with a secondary cleanup/inspection failure.
        logger.error(
            "OpenClaw isolation cleanup failed after creation error: %s",
            cleanup_error,
        )
      stderr = getattr(error, "stderr", "")
      if isinstance(stderr, bytes):
        stderr = stderr.decode("utf-8", "replace")
      stderr_lower = str(stderr or "").lower()
      if (
          "all predefined address pools have been fully subnetted"
          in stderr_lower
      ):
        raise TransientInfrastructureError(
            error_kind="openclaw_network_capacity",
            phase="harness_setup",
            detail="Docker could not allocate an OpenClaw bridge subnet",
        ) from error
      # Docker daemon mutation-serialization contention, not a resource
      # exhaustion: two concurrent `docker network create`/`docker run`
      # calls raced on the daemon's internal object store. Distinct
      # error_kinds so the dynamic OpenClaw capacity policy
      # (openclaw_capacity.py) can treat them as real startup contention
      # evidence rather than an unclassified error it must ignore. Uses the
      # shared, typed classifier (verifies the failing command is really
      # `docker ...`, not just prose matching) rather than re-implementing
      # the substring check locally; kept as OpenClaw's own error_kinds so
      # existing callers/tests are unaffected.
      contention = classify_docker_mutation_contention(error)
      if contention == "docker_key_conflict":
        raise TransientInfrastructureError(
            error_kind="openclaw_docker_key_conflict",
            phase="harness_setup",
            detail="Docker daemon reported a concurrent object-store conflict",
        ) from error
      if contention == "docker_operation_in_progress":
        raise TransientInfrastructureError(
            error_kind="openclaw_docker_operation_in_progress",
            phase="harness_setup",
            detail="Docker daemon reported a conflicting in-progress operation",
        ) from error
      raise

  @property
  def label_args(self) -> list[str]:
    if self.run_label and self.run_pid:
      labels = ["--label", f"{self.run_label}={self.run_pid}"]
      if self.run_starttime and self.run_nonce:
        labels.extend([
            "--label",
            f"{_OWNER_VERSION_LABEL}={_OWNER_VERSION}",
            "--label",
            f"{_OWNER_STARTTIME_LABEL}={self.run_starttime}",
            "--label",
            f"{_OWNER_NONCE_LABEL}={self.run_nonce}",
        ])
      return labels
    return []

  @property
  def resource_label_args(self) -> list[str]:
    return ["--label", f"{_ISOLATION_LABEL}=true", *self.label_args]

  @property
  def expected_owner_labels(self) -> dict[str, str]:
    labels = {_ISOLATION_LABEL: "true"}
    if self.run_label and self.run_pid:
      labels[self.run_label] = self.run_pid
    if self.run_starttime and self.run_nonce:
      labels.update({
          _OWNER_VERSION_LABEL: _OWNER_VERSION,
          _OWNER_STARTTIME_LABEL: self.run_starttime,
          _OWNER_NONCE_LABEL: self.run_nonce,
      })
    return labels

  def _record_has_expected_labels(self, record: dict) -> bool:
    labels = record.get("Labels")
    return isinstance(labels, dict) and all(
        labels.get(name) == value
        for name, value in self.expected_owner_labels.items()
    )

  @property
  def harness_network_args(self) -> list[str]:
    if self.trusted_network_id is None:
      raise RuntimeError("OpenClaw trusted network has not been created")
    return [
        "--network",
        self.trusted_network_id,
        "--network-alias",
        "multiverse-harness",
    ]

  def harness_publish_args(
      self, *, rest_port: int, mcp_port: int, control_port: int
  ) -> list[str]:
    return [
        "-p",
        f"127.0.0.1:{rest_port}:{rest_port}",
        "-p",
        f"127.0.0.1:{mcp_port}:{mcp_port}",
        "-p",
        f"127.0.0.1:{control_port}:{control_port}",
    ]

  @property
  def harness_file_mount_args(self) -> list[str]:
    if not self.agent_file_volume_owned:
      raise RuntimeError("OpenClaw agent-file volume has not been created")
    return [
        "--mount",
        f"type=volume,src={self.agent_file_volume},dst={AGENT_FILE_ROOT}",
    ]

  @property
  def multiverse_base_url(self) -> str:
    return f"http://{REST_GATE_ALIAS}:{REST_GATE_PORT}"

  @property
  def gate_control_url(self) -> str:
    return f"http://{REST_GATE_ALIAS}:{REST_GATE_PORT}/_control"

  @property
  def cleanup_control_url(self) -> str:
    return f"http://{CLEANUP_FORWARDER_ALIAS}:{CLEANUP_FORWARDER_PORT}/_control"

  @property
  def ssh_target(self) -> str:
    return f"{SSH_SANDBOX_USER}@{SSH_FORWARDER_ALIAS}:{SSH_FORWARDER_PORT}"

  @property
  def gateway_key_mount(self) -> str:
    return f"{self.gateway_keys_dir}:{GATEWAY_SECURITY_DIR}:ro"

  def gateway_security_environment(
      self, *, run_id: str, sample_id: str
  ) -> dict[str, str]:
    return {
        "OPENCLAW_EXEC_FORCE_SANDBOX": "1",
        "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_URL": self.gate_control_url,
        "OPENCLAW_EXEC_MULTIVERSE_GATE_CONTROL_KEY_FILE": (
            f"{GATEWAY_SECURITY_DIR}/gate-control.key"
        ),
        "OPENCLAW_EXEC_SANDBOX_CLEANUP_URL": self.cleanup_control_url,
        "OPENCLAW_EXEC_SANDBOX_CLEANUP_KEY_FILE": (
            f"{GATEWAY_SECURITY_DIR}/cleanup.key"
        ),
        "OPENCLAW_EXEC_MULTIVERSE_RUN_ID": run_id,
        "OPENCLAW_EXEC_MULTIVERSE_SAMPLE_ID": sample_id,
    }

  def evaluator_security_environment(self) -> dict[str, str]:
    if (
        self.gate_control_host_port is None
        or self.cleanup_control_host_port is None
    ):
      raise RuntimeError("OpenClaw terminal control ports are not active")
    return {
        "OPENCLAW_GATE_CONTROL_URL": (
            f"http://127.0.0.1:{self.gate_control_host_port}/_control"
        ),
        "OPENCLAW_GATE_CONTROL_KEY_FILE": (
            f"{EVALUATOR_SECURITY_DIR}/gate-control.key"
        ),
        "OPENCLAW_CLEANUP_CONTROL_URL": (
            f"http://127.0.0.1:{self.cleanup_control_host_port}/_control"
        ),
        "OPENCLAW_CLEANUP_CONTROL_KEY_FILE": (
            f"{EVALUATOR_SECURITY_DIR}/cleanup.key"
        ),
    }

  @property
  def evaluator_key_mount(self) -> str:
    return f"{self.gateway_keys_dir}:{EVALUATOR_SECURITY_DIR}:ro"

  def _begin_create_intent(self, descriptor: dict) -> str | None:
    return begin_docker_create_intent(self.lifecycle_state, descriptor)

  def _mark_create_uncertain(self) -> None:
    self.creation_outcome_uncertain = True
    if self.lifecycle_state is not None:
      self.lifecycle_state["creation_outcome_uncertain"] = True

  def _mark_pending_create_observed(
      self, resource_type: str, name: str, observed_identity: str
  ) -> None:
    if self.lifecycle_state is None:
      return
    if (
        self.lifecycle_state.get("openclaw_pending_create_resource_type")
        == resource_type
        and self.lifecycle_state.get("openclaw_pending_create_resource_name")
        == name
    ):
      durable_identity = observe_docker_create_intent(
          self.lifecycle_state, resource_type, name
      )
      if durable_identity != observed_identity:
        raise RuntimeError(
            f"pending {resource_type} changed during durable recovery"
        )

  def _recovery_outcome(
      self, resource_type: str, name: str, observed_identity: str
  ) -> _RecoveryOutcome:
    """Separate recovered identity from its durable-observation result."""
    try:
      self._mark_pending_create_observed(resource_type, name, observed_identity)
    except BaseException as error:
      self._mark_create_uncertain()
      return _RecoveryOutcome(True, observation_error=error)
    return _RecoveryOutcome(True)

  def _resolve_create_error_intent(
      self,
      intent_id: str | None,
      error: BaseException,
      *,
      recovered: bool,
      create_returned: bool = False,
  ) -> None:
    """Resolve one intent without replacing the causal Docker exception."""
    if recovered or (
        not create_returned
        and not docker_create_may_complete_after_error(error)
    ):
      if (
          recovered
          and intent_id is not None
          and self.lifecycle_state is not None
      ):
        self.lifecycle_state["openclaw_pending_create_observed"] = True
      try:
        complete_docker_create_intent(self.lifecycle_state, intent_id)
        return
      except BaseException as completion_error:
        logger.error(
            "OpenClaw could not resolve a Docker create intent while"
            " preserving the causal %s: %s",
            type(error).__name__,
            completion_error,
        )
    self._mark_create_uncertain()

  def _complete_observed_create_intent(self, intent_id: str | None) -> None:
    if intent_id is not None and self.lifecycle_state is not None:
      self.lifecycle_state["openclaw_pending_create_observed"] = True
    try:
      complete_docker_create_intent(self.lifecycle_state, intent_id)
    except BaseException:
      self._mark_create_uncertain()
      raise

  def _run_tracked_container(
      self,
      *,
      id_attribute: str,
      arguments: list[str],
      env: dict[str, str] | None = None,
  ) -> None:
    """Start a detached container and capture its immutable ID via cidfile."""
    if getattr(self, id_attribute) is not None:
      raise RuntimeError(f"OpenClaw resource {id_attribute} already exists")
    names_and_images = {
        "rest_gate_container_id": (
            self.rest_gate_container,
            self.boundary_image_id,
        ),
        "ssh_forwarder_container_id": (
            self.ssh_forwarder_container,
            self.boundary_image_id,
        ),
        "cleanup_forwarder_container_id": (
            self.cleanup_forwarder_container,
            self.boundary_image_id,
        ),
        "sandbox_container_id": (
            self.sandbox_container,
            self.sandbox_image_id,
        ),
    }
    try:
      expected_name, expected_image = names_and_images[id_attribute]
    except KeyError as error:
      raise RuntimeError("unknown tracked OpenClaw container") from error
    intent_id = self._begin_create_intent({
        "resource_type": "container",
        "name": expected_name,
        "labels": self.expected_owner_labels,
        "image_id": expected_image,
    })
    cidfile = os.path.join(self.runtime_dir, f"{id_attribute}.cid")
    try:
      run_docker(
          ["run", "-d", "--cidfile", cidfile, *arguments],
          check=True,
          capture_output=True,
          text=True,
          env=env,
      )
    except BaseException as error:
      capture_error = None
      try:
        self._capture_container_id_from_cidfile(id_attribute, cidfile)
      except BaseException as secondary_error:
        capture_error = secondary_error
        logger.error(
            "OpenClaw could not inspect the %s cidfile after a failed Docker"
            " create: %s",
            id_attribute,
            secondary_error,
        )
      recovery = _RecoveryOutcome(False)
      if getattr(self, id_attribute) is None:
        recovery = self._recover_container_id_by_name(id_attribute)
      if recovery.recovery_error is not None:
        logger.error(
            "OpenClaw could not inspect recovered %s: %s",
            id_attribute,
            recovery.recovery_error,
        )
      if recovery.observation_error is not None:
        logger.error(
            "OpenClaw recovered %s but could not durably observe it: %s",
            id_attribute,
            recovery.observation_error,
        )
      recovered = (
          getattr(self, id_attribute) is not None
          and recovery.recovery_error is None
          and recovery.observation_error is None
      )
      if (
          capture_error is not None
          or recovery.recovery_error is not None
          or recovery.observation_error is not None
      ) and not recovered:
        # The Docker exception remains causal, but a control/unexpected error
        # while reading its cidfile means the daemon outcome is not proven.
        # Keep the durable intent for later reconciliation.
        self._mark_create_uncertain()
      else:
        self._resolve_create_error_intent(
            intent_id,
            error,
            recovered=recovered,
        )
      raise
    capture_error = None
    try:
      self._capture_container_id_from_cidfile(id_attribute, cidfile)
    except BaseException as error:
      capture_error = error
    recovery = _RecoveryOutcome(False)
    if getattr(self, id_attribute) is None:
      recovery = self._recover_container_id_by_name(id_attribute)
    if capture_error is not None:
      if recovery.recovery_error is not None:
        logger.error(
            "OpenClaw %s name recovery failed while preserving cidfile %s: %s",
            id_attribute,
            type(capture_error).__name__,
            recovery.recovery_error,
        )
      if recovery.observation_error is not None:
        logger.error(
            "OpenClaw %s durable observation failed while preserving cidfile"
            " %s: %s",
            id_attribute,
            type(capture_error).__name__,
            recovery.observation_error,
        )
      recovered = (
          getattr(self, id_attribute) is not None
          and recovery.recovery_error is None
          and recovery.observation_error is None
      )
      if recovered:
        try:
          self._complete_observed_create_intent(intent_id)
        except BaseException as completion_error:
          logger.error(
              "OpenClaw %s intent completion failed while preserving cidfile"
              " %s: %s",
              id_attribute,
              type(capture_error).__name__,
              completion_error,
          )
      else:
        self._mark_create_uncertain()
      raise capture_error
    if recovery.recovery_error is not None:
      self._mark_create_uncertain()
      raise recovery.recovery_error
    if recovery.observation_error is not None:
      self._mark_create_uncertain()
      raise recovery.observation_error
    if getattr(self, id_attribute) is None:
      # The CLI returned success but neither its cidfile nor the exact owned
      # name supplied an immutable ID. Keep the durable intent for a later
      # reconciler rather than pretending no daemon-side object can appear.
      self._mark_create_uncertain()
      raise RuntimeError("Docker did not expose the created container ID")
    self._complete_observed_create_intent(intent_id)

  def _capture_container_id_from_cidfile(
      self, id_attribute: str, cidfile: str
  ) -> bool:
    """Capture a cidfile without allowing its corruption to mask startup."""
    try:
      raw_id = Path(cidfile).read_text(encoding="utf-8")
      container_id = _require_docker_object_id(raw_id, source=id_attribute)
    except (OSError, RuntimeError, UnicodeError):
      return False
    setattr(self, id_attribute, container_id)
    return True

  def _recover_container_id_by_name(
      self, id_attribute: str
  ) -> _RecoveryOutcome:
    """Recover a lost cidfile only for the exact owned, expected container."""
    targets = {
        "rest_gate_container_id": (
            self.rest_gate_container,
            self.boundary_image_id,
        ),
        "ssh_forwarder_container_id": (
            self.ssh_forwarder_container,
            self.boundary_image_id,
        ),
        "cleanup_forwarder_container_id": (
            self.cleanup_forwarder_container,
            self.boundary_image_id,
        ),
        "sandbox_container_id": (
            self.sandbox_container,
            self.sandbox_image_id,
        ),
    }
    target = targets.get(id_attribute)
    if target is None:
      return _RecoveryOutcome(False)
    name, expected_image = target
    try:
      inspected = run_docker(["inspect", name], capture_output=True, text=True)
      if inspected.returncode != 0:
        return _RecoveryOutcome(False)
      records = json.loads(inspected.stdout)
      record = (
          records[0]
          if isinstance(records, list) and len(records) == 1
          else None
      )
      container_id = record.get("Id") if isinstance(record, dict) else None
      if (
          not isinstance(record, dict)
          or record.get("Name") != f"/{name}"
          or record.get("Image") != expected_image
          or not self._record_has_expected_labels(
              {"Labels": (record.get("Config") or {}).get("Labels")}
          )
          or not _DOCKER_OBJECT_ID.fullmatch(str(container_id or ""))
      ):
        return _RecoveryOutcome(False)
    except BaseException as error:
      return _RecoveryOutcome(False, recovery_error=error)
    setattr(self, id_attribute, container_id)
    return self._recovery_outcome("container", name, container_id)

  def _recover_network_id_by_name(
      self, *, name: str, id_attribute: str, internal: bool
  ) -> _RecoveryOutcome:
    """Recover a network ID only after exact owner and shape validation."""
    try:
      inspected = run_docker(
          ["network", "inspect", name], capture_output=True, text=True
      )
      if inspected.returncode != 0:
        return _RecoveryOutcome(False)
      records = json.loads(inspected.stdout)
      record = (
          records[0]
          if isinstance(records, list) and len(records) == 1
          else None
      )
      network_id = record.get("Id") if isinstance(record, dict) else None
      if (
          not isinstance(record, dict)
          or record.get("Name") != name
          or record.get("Driver") != "bridge"
          or record.get("Internal") is not internal
          or not self._record_has_expected_labels(record)
          or not _DOCKER_OBJECT_ID.fullmatch(str(network_id or ""))
      ):
        return _RecoveryOutcome(False)
    except BaseException as error:
      return _RecoveryOutcome(False, recovery_error=error)
    setattr(self, id_attribute, network_id)
    return self._recovery_outcome("network", name, network_id)

  def _generate_material(self) -> None:
    ssh_keygen = shutil.which("ssh-keygen")
    if not ssh_keygen:
      raise RuntimeError("ssh-keygen is required for OpenClaw isolation")
    subprocess.run(
        [
            ssh_keygen,
            "-q",
            "-t",
            "ed25519",
            "-N",
            "",
            "-C",
            "",
            "-f",
            self.client_identity_file,
        ],
        check=True,
        capture_output=True,
        timeout=30,
    )
    os.chmod(self.client_identity_file, 0o600)
    os.chmod(f"{self.client_identity_file}.pub", 0o644)
    shutil.copyfile(
        f"{self.client_identity_file}.pub", self.client_public_key_file
    )
    os.chmod(self.client_public_key_file, 0o644)
    for path, value in (
        (self.gate_control_key_file, secrets.token_bytes(32)),
        (self.cleanup_key_file, self.cleanup_secret),
    ):
      with open(path, "xb") as file:
        file.write(value)
      os.chmod(path, 0o444)

  def _create_networks(self) -> None:
    labels = self.resource_label_args
    trusted_intent = self._begin_create_intent({
        "resource_type": "network",
        "name": self.trusted_network,
        "labels": self.expected_owner_labels,
        "driver": "bridge",
        "internal": False,
    })
    trusted_create_returned = False
    try:
      trusted = run_docker(
          [
              "network",
              "create",
              "--driver",
              "bridge",
              *labels,
              self.trusted_network,
          ],
          check=True,
          capture_output=True,
          text=True,
      )
      trusted_create_returned = True
      self.trusted_network_id = _require_docker_object_id(
          trusted.stdout, source="OpenClaw trusted network"
      )
    except BaseException as error:
      recovery = self._recover_network_id_by_name(
          name=self.trusted_network,
          id_attribute="trusted_network_id",
          internal=False,
      )
      if recovery.recovery_error is not None:
        logger.error(
            "OpenClaw could not inspect recovered trusted network: %s",
            recovery.recovery_error,
        )
      if recovery.observation_error is not None:
        logger.error(
            "OpenClaw recovered trusted network but could not durably observe"
            " it: %s",
            recovery.observation_error,
        )
      if (
          recovery.recovery_error is not None
          or recovery.observation_error is not None
      ):
        self._mark_create_uncertain()
      else:
        self._resolve_create_error_intent(
            trusted_intent,
            error,
            recovered=recovery.recovered,
            create_returned=trusted_create_returned,
        )
      raise
    self._complete_observed_create_intent(trusted_intent)
    sandbox_intent = self._begin_create_intent({
        "resource_type": "network",
        "name": self.sandbox_network,
        "labels": self.expected_owner_labels,
        "driver": "bridge",
        "internal": True,
    })
    sandbox_create_returned = False
    try:
      sandbox = run_docker(
          [
              "network",
              "create",
              "--driver",
              "bridge",
              "--internal",
              *labels,
              self.sandbox_network,
          ],
          check=True,
          capture_output=True,
          text=True,
      )
      sandbox_create_returned = True
      self.sandbox_network_id = _require_docker_object_id(
          sandbox.stdout, source="OpenClaw sandbox network"
      )
    except BaseException as error:
      recovery = self._recover_network_id_by_name(
          name=self.sandbox_network,
          id_attribute="sandbox_network_id",
          internal=True,
      )
      if recovery.recovery_error is not None:
        logger.error(
            "OpenClaw could not inspect recovered sandbox network: %s",
            recovery.recovery_error,
        )
      if recovery.observation_error is not None:
        logger.error(
            "OpenClaw recovered sandbox network but could not durably observe"
            " it: %s",
            recovery.observation_error,
        )
      if (
          recovery.recovery_error is not None
          or recovery.observation_error is not None
      ):
        self._mark_create_uncertain()
      else:
        self._resolve_create_error_intent(
            sandbox_intent,
            error,
            recovered=recovery.recovered,
            create_returned=sandbox_create_returned,
        )
      raise
    self._complete_observed_create_intent(sandbox_intent)

  def _create_agent_file_volume(self) -> None:
    """Create one bounded scratch filesystem shared only by this sample."""
    if self.agent_file_volume_owned:
      raise RuntimeError("OpenClaw agent-file volume already exists")
    existing = run_docker(
        ["volume", "inspect", self.agent_file_volume],
        capture_output=True,
        text=True,
    )
    if existing.returncode == 0:
      raise RuntimeError("OpenClaw agent-file volume name collided")
    labels = [
        *self.resource_label_args,
        "--label",
        (
            "io.multiverse.openclaw.file-volume-owner="
            f"{self.agent_file_volume_owner}"
        ),
    ]
    volume_labels = {
        **self.expected_owner_labels,
        "io.multiverse.openclaw.file-volume-owner": (
            self.agent_file_volume_owner
        ),
    }
    volume_options = {
        "type": "tmpfs",
        "device": "tmpfs",
        "o": f"size={AGENT_FILE_VOLUME_SIZE},uid=10001,gid=10001,mode=0700",
    }
    volume_intent = self._begin_create_intent({
        "resource_type": "volume",
        "name": self.agent_file_volume,
        "labels": volume_labels,
        "driver": "local",
        "options": volume_options,
    })
    volume_create_returned = False
    try:
      created = run_docker(
          [
              "volume",
              "create",
              "--driver",
              "local",
              *labels,
              "--opt",
              "type=tmpfs",
              "--opt",
              "device=tmpfs",
              "--opt",
              f"o=size={AGENT_FILE_VOLUME_SIZE},uid=10001,gid=10001,mode=0700",
              self.agent_file_volume,
          ],
          check=True,
          capture_output=True,
          text=True,
      )
      volume_create_returned = True
      if created.stdout.strip() != self.agent_file_volume:
        raise RuntimeError("Docker returned the wrong agent-file volume name")
    except BaseException as error:
      recovery = self._recover_agent_file_volume_by_name()
      if recovery.recovery_error is not None:
        logger.error(
            "OpenClaw could not inspect recovered agent-file volume: %s",
            recovery.recovery_error,
        )
      if recovery.observation_error is not None:
        logger.error(
            "OpenClaw recovered agent-file volume but could not durably observe"
            " it: %s",
            recovery.observation_error,
        )
      if (
          recovery.recovery_error is not None
          or recovery.observation_error is not None
      ):
        self._mark_create_uncertain()
      else:
        self._resolve_create_error_intent(
            volume_intent,
            error,
            recovered=recovery.recovered,
            create_returned=volume_create_returned,
        )
      raise
    self._complete_observed_create_intent(volume_intent)
    inspected = run_docker(
        ["volume", "inspect", self.agent_file_volume],
        check=True,
        capture_output=True,
        text=True,
    )
    try:
      records = json.loads(inspected.stdout)
      record = (
          records[0]
          if isinstance(records, list) and len(records) == 1
          else None
      )
      labels = record.get("Labels") if isinstance(record, dict) else None
      options = record.get("Options") if isinstance(record, dict) else None
    except (AttributeError, json.JSONDecodeError, TypeError):
      record = None
      labels = None
      options = None
    if (
        not isinstance(record, dict)
        or record.get("Name") != self.agent_file_volume
        or not isinstance(labels, dict)
        or not self._record_has_expected_labels(record)
        or labels.get("io.multiverse.openclaw.file-volume-owner")
        != self.agent_file_volume_owner
    ):
      # Do not delete an object whose ownership label does not match. The
      # randomized name makes a collision negligible, but cleanup must still
      # fail safe if Docker returned a pre-existing resource.
      raise RuntimeError("Docker did not prove agent-file volume ownership")
    self.agent_file_volume_owned = True
    if (
        record.get("Driver") != "local"
        or not isinstance(options, dict)
        or options.get("type") != "tmpfs"
        or options.get("device") != "tmpfs"
        or options.get("o")
        != f"size={AGENT_FILE_VOLUME_SIZE},uid=10001,gid=10001,mode=0700"
    ):
      raise RuntimeError("Docker created an unsafe agent-file volume")

  def _recover_agent_file_volume_by_name(self) -> _RecoveryOutcome:
    """Claim a lost create response only for the exact safe scratch volume."""
    try:
      inspected = run_docker(
          ["volume", "inspect", self.agent_file_volume],
          capture_output=True,
          text=True,
      )
      if inspected.returncode != 0:
        return _RecoveryOutcome(False)
      records = json.loads(inspected.stdout)
      record = (
          records[0]
          if isinstance(records, list) and len(records) == 1
          else None
      )
      labels = record.get("Labels") if isinstance(record, dict) else None
      options = record.get("Options") if isinstance(record, dict) else None
      if (
          not isinstance(record, dict)
          or record.get("Name") != self.agent_file_volume
          or record.get("Driver") != "local"
          or not self._record_has_expected_labels(record)
          or not isinstance(labels, dict)
          or labels.get("io.multiverse.openclaw.file-volume-owner")
          != self.agent_file_volume_owner
          or not isinstance(options, dict)
          or options.get("type") != "tmpfs"
          or options.get("device") != "tmpfs"
          or options.get("o")
          != f"size={AGENT_FILE_VOLUME_SIZE},uid=10001,gid=10001,mode=0700"
      ):
        return _RecoveryOutcome(False)
    except BaseException as error:
      return _RecoveryOutcome(False, recovery_error=error)
    self.agent_file_volume_owned = True
    return self._recovery_outcome(
        "volume", self.agent_file_volume, self.agent_file_volume
    )

  def _write_gate_policy(self, rest_port: int) -> None:
    policy = fetch_multiverse_gate_policy(
        rest_port, discovery_mode=self.discovery_mode
    )
    side_effect_policy = policy.get("side_effect_policy")
    side_effect_digest = (
        side_effect_policy.get("digest")
        if isinstance(side_effect_policy, dict)
        else None
    )
    if (
        not isinstance(side_effect_digest, str)
        or re.fullmatch(r"[0-9a-f]{64}", side_effect_digest) is None
    ):
      raise RuntimeError("OpenClaw side-effect policy identity is invalid")
    with open(self.allowlist_file, "w", encoding="utf-8") as file:
      json.dump(policy, file, sort_keys=True, separators=(",", ":"))
      file.write("\n")
    os.chmod(self.allowlist_file, 0o444)
    self.side_effect_policy_digest = side_effect_digest

  def _start_rest_gate(
      self, rest_port: int, gate_control_host_port: int
  ) -> None:
    if self.trusted_network_id is None or self.sandbox_network_id is None:
      raise RuntimeError("OpenClaw networks must exist before the REST gate")
    self._run_tracked_container(
        id_attribute="rest_gate_container_id",
        arguments=[
            "--name",
            self.rest_gate_container,
            *self.resource_label_args,
            "--network",
            self.trusted_network_id,
            "--network-alias",
            REST_GATE_ALIAS,
            "-p",
            f"127.0.0.1:{gate_control_host_port}:{REST_GATE_PORT}",
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=8m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            "64",
            "--memory",
            "128m",
            "--memory-swap",
            "128m",
            "--cpus",
            "0.5",
            "-v",
            f"{self.allowlist_file}:/run/multiverse-gate/allowlist.json:ro",
            "-v",
            f"{self.gate_control_key_file}:/run/multiverse-gate/control.key:ro",
            "-e",
            "MULTIVERSE_GATE_UPSTREAM_HOST=multiverse-harness",
            "-e",
            f"MULTIVERSE_API_VERSION={get_api_version()}",
            "-e",
            f"MULTIVERSE_GATE_UPSTREAM_PORT={rest_port}",
            self.boundary_image_id,
        ],
    )
    if self.rest_gate_container_id is None:
      raise RuntimeError("Docker did not record the OpenClaw REST gate ID")
    run_docker(
        [
            "network",
            "connect",
            "--alias",
            REST_GATE_ALIAS,
            self.sandbox_network_id,
            self.rest_gate_container_id,
        ],
        check=True,
        capture_output=True,
    )

  def _start_relay(
      self,
      *,
      container: str,
      trusted_alias: str,
      listen_port: int,
      target_alias: str,
      target_port: int,
      id_attribute: str,
      host_port: int | None = None,
  ) -> None:
    if self.sandbox_network_id is None or self.trusted_network_id is None:
      raise RuntimeError("OpenClaw networks must exist before relays")
    self._run_tracked_container(
        id_attribute=id_attribute,
        arguments=[
            "--name",
            container,
            *self.resource_label_args,
            "--network",
            self.sandbox_network_id,
            *(
                ["-p", f"127.0.0.1:{host_port}:{listen_port}"]
                if host_port is not None
                else []
            ),
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=4m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            "32",
            "--memory",
            "32m",
            "--memory-swap",
            "32m",
            "--entrypoint",
            "/usr/bin/socat",
            self.boundary_image_id,
            f"TCP-LISTEN:{listen_port},reuseaddr,fork,keepalive",
            f"TCP:{target_alias}:{target_port},connect-timeout=5",
        ],
    )
    container_id = getattr(self, id_attribute)
    if container_id is None:
      raise RuntimeError(
          f"Docker did not record the OpenClaw relay {container}"
      )
    run_docker(
        [
            "network",
            "connect",
            "--alias",
            trusted_alias,
            self.trusted_network_id,
            container_id,
        ],
        check=True,
        capture_output=True,
    )

  def _start_sandbox(self, gate_ip: str) -> None:
    if self.sandbox_network_id is None:
      raise RuntimeError("OpenClaw sandbox network has not been created")
    subprocess_environment = os.environ.copy()
    subprocess_environment["MULTIVERSE_SANDBOX_CLEANUP_SECRET"] = (
        self.cleanup_secret.hex()
    )
    self._run_tracked_container(
        id_attribute="sandbox_container_id",
        arguments=[
            "--name",
            self.sandbox_container,
            *self.resource_label_args,
            "--hostname",
            SSH_SANDBOX_ALIAS,
            "--network",
            self.sandbox_network_id,
            "--network-alias",
            SSH_SANDBOX_ALIAS,
            "--add-host",
            f"{REST_GATE_ALIAS}:{gate_ip}",
            "--dns",
            "127.0.0.1",
            "--read-only",
            "--tmpfs",
            "/run:rw,nosuid,nodev,noexec,size=16m,mode=0700",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CHOWN",
            "--cap-add",
            "KILL",
            "--cap-add",
            "SETGID",
            "--cap-add",
            "SETUID",
            "--security-opt",
            "no-new-privileges:true",
            "--pids-limit",
            "128",
            "--memory",
            "512m",
            "--memory-swap",
            "512m",
            "--cpus",
            "1.0",
            "-v",
            f"{self.client_public_key_file}:/opt/openclaw-sandbox/input/authorized_key:ro",
            *self.harness_file_mount_args,
            "-e",
            "MULTIVERSE_SANDBOX_CLEANUP_SECRET",
            self.sandbox_image_id,
        ],
        env=subprocess_environment,
    )
    if self.sandbox_container_id is None:
      raise RuntimeError("Docker did not record the OpenClaw sandbox ID")

  def _install_sandbox_firewall(
      self,
      *,
      gate_ip: str,
      ssh_forwarder_ip: str,
      cleanup_forwarder_ip: str,
  ) -> None:
    if self.sandbox_container_id is None:
      raise RuntimeError("OpenClaw sandbox has not been started")
    run_docker(
        [
            "run",
            "--rm",
            "--network",
            f"container:{self.sandbox_container_id}",
            "--user",
            "0",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "NET_ADMIN",
            "--security-opt",
            "no-new-privileges:true",
            "--entrypoint",
            "/usr/local/bin/openclaw-sandbox-firewall",
            self.sandbox_image_id,
            gate_ip,
            str(REST_GATE_PORT),
            ssh_forwarder_ip,
            str(SSH_SANDBOX_PORT),
            cleanup_forwarder_ip,
            str(CLEANUP_SANDBOX_PORT),
        ],
        check=True,
        capture_output=True,
    )
    run_docker(
        [
            "exec",
            self.sandbox_container_id,
            "touch",
            "/run/openclaw/firewall-ready",
        ],
        check=True,
        capture_output=True,
    )

  def _wait_for_file(
      self, path: str, *, attempts: int = 80, delay_s: float = 0.25
  ) -> None:
    if self.sandbox_container_id is None:
      raise RuntimeError("OpenClaw sandbox has not been started")
    for _ in range(attempts):
      ready = run_docker(
          ["exec", self.sandbox_container_id, "test", "-s", path],
          capture_output=True,
      )
      if ready.returncode == 0:
        return
      time.sleep(delay_s)
    logs = run_docker(
        ["logs", self.sandbox_container_id], capture_output=True, text=True
    )
    raise RuntimeError(
        f"OpenClaw sandbox did not create {path}: "
        f"{(logs.stdout + logs.stderr)[-800:]}"
    )

  def _write_known_hosts_from_sandbox(self) -> None:
    if self.sandbox_container_id is None:
      raise RuntimeError("OpenClaw sandbox has not been started")
    output = (
        run_docker(
            [
                "exec",
                self.sandbox_container_id,
                "cat",
                "/run/openclaw/ssh_host_ed25519_key.pub",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        .stdout.strip()
        .split()
    )
    if len(output) < 2 or output[0] != "ssh-ed25519":
      raise RuntimeError("sandbox produced an invalid SSH host public key")
    Path(self.known_hosts_file).write_text(
        f"[{SSH_FORWARDER_ALIAS}]:{SSH_FORWARDER_PORT} {output[0]}"
        f" {output[1]}\n",
        encoding="utf-8",
    )
    os.chmod(self.known_hosts_file, 0o600)

  def _prepare_gateway_key_permissions(self) -> None:
    os.chmod(self.gateway_keys_dir, 0o711)
    if all(
        os.stat(path).st_uid == OPENCLAW_GATEWAY_UID
        for path in (self.client_identity_file, self.known_hosts_file)
    ):
      return
    run_docker(
        [
            "run",
            "--rm",
            "--network",
            "none",
            "--user",
            "0",
            "--read-only",
            "--cap-drop",
            "ALL",
            "--cap-add",
            "CHOWN",
            "-v",
            f"{self.gateway_keys_dir}:/keys",
            "--entrypoint",
            "/bin/chown",
            self.sandbox_image_id,
            f"{OPENCLAW_GATEWAY_UID}:{OPENCLAW_GATEWAY_GID}",
            "/keys/id_ed25519",
            "/keys/known_hosts",
        ],
        check=True,
        capture_output=True,
    )

  def _wait_for_sandbox(
      self, *, ssh_forwarder_ip: str, cleanup_forwarder_ip: str
  ) -> None:
    if self.trusted_network_id is None:
      raise RuntimeError("OpenClaw trusted network has not been created")
    self._wait_for_file("/run/openclaw/sshd-ready")
    remote_command = (
        'set -eu; test "$(id -u)" = 10001; test "$(awk \'/CapEff/'
        " {print $2}' /proc/self/status)\" = 0000000000000000; test"
        " ! -r /proc/1/environ; test -z"
        ' "${MULTIVERSE_SANDBOX_CLEANUP_SECRET:-}";'
        + _shell_fail_if_succeeds("command -v python >/dev/null 2>&1", 70)
        + _shell_fail_if_succeeds("command -v python3 >/dev/null 2>&1", 71)
        + _shell_fail_if_succeeds("command -v node >/dev/null 2>&1", 72)
        + _shell_fail_if_succeeds("test -r /usr/bin/python3", 73)
        + _shell_fail_if_succeeds("test -x /usr/bin/python3", 74)
        + _shell_fail_if_succeeds("/usr/bin/python3 -V >/dev/null 2>&1", 75)
        + _shell_fail_if_succeeds("/proc/1/exe -V >/dev/null 2>&1", 76)
        + " /usr/libexec/multiverse/curl-real -fsS --max-time 3"
        + f" {self.multiverse_base_url}/healthz >/dev/null;"
        + _shell_fail_if_succeeds(
            f"nc -z -w 2 {ssh_forwarder_ip} {SSH_FORWARDER_PORT}", 77
        )
        + _shell_fail_if_succeeds(
            f"nc -z -w 2 {cleanup_forwarder_ip} {CLEANUP_FORWARDER_PORT}",
            78,
        )
        + "printf authenticated"
    )
    probe = run_docker(
        [
            "run",
            "--rm",
            "--user",
            f"{OPENCLAW_GATEWAY_UID}:{OPENCLAW_GATEWAY_GID}",
            "--network",
            self.trusted_network_id,
            "--read-only",
            "--tmpfs",
            "/tmp:rw,nosuid,nodev,noexec,size=8m",
            "--cap-drop",
            "ALL",
            "--security-opt",
            "no-new-privileges:true",
            "-e",
            "HOME=/tmp",
            "--mount",
            f"type=bind,src={self.gateway_keys_dir},dst=/keys,readonly",
            "--entrypoint",
            "/usr/bin/ssh",
            self.boundary_image_id,
            "-p",
            str(SSH_FORWARDER_PORT),
            "-i",
            "/keys/id_ed25519",
            "-o",
            "BatchMode=yes",
            "-o",
            "ConnectTimeout=5",
            "-o",
            "IdentitiesOnly=yes",
            "-o",
            "StrictHostKeyChecking=yes",
            "-o",
            "UpdateHostKeys=no",
            "-o",
            "UserKnownHostsFile=/keys/known_hosts",
            f"{SSH_SANDBOX_USER}@{SSH_FORWARDER_ALIAS}",
            remote_command,
        ],
        capture_output=True,
        text=True,
        timeout=25,
    )
    if probe.returncode or probe.stdout != "authenticated":
      raise RuntimeError(
          "OpenClaw sandbox readiness probe failed with exit"
          f" {probe.returncode}: {(probe.stdout + probe.stderr)[-800:]}"
      )

  def start_boundaries(
      self,
      *,
      rest_port: int,
      gate_control_host_port: int,
      cleanup_host_port: int,
  ) -> None:
    if self.boundaries_started:
      raise RuntimeError("OpenClaw isolation boundaries already started")
    try:
      self._write_gate_policy(rest_port)
      self._start_rest_gate(rest_port, gate_control_host_port)
      self._start_relay(
          container=self.ssh_forwarder_container,
          trusted_alias=SSH_FORWARDER_ALIAS,
          listen_port=SSH_FORWARDER_PORT,
          target_alias=SSH_SANDBOX_ALIAS,
          target_port=SSH_SANDBOX_PORT,
          id_attribute="ssh_forwarder_container_id",
      )
      self._start_relay(
          container=self.cleanup_forwarder_container,
          trusted_alias=CLEANUP_FORWARDER_ALIAS,
          listen_port=CLEANUP_FORWARDER_PORT,
          target_alias=SSH_SANDBOX_ALIAS,
          target_port=CLEANUP_SANDBOX_PORT,
          id_attribute="cleanup_forwarder_container_id",
          host_port=cleanup_host_port,
      )
      if (
          self.rest_gate_container_id is None
          or self.ssh_forwarder_container_id is None
          or self.cleanup_forwarder_container_id is None
      ):
        raise RuntimeError("OpenClaw boundary container identity is incomplete")
      gate_ip = _checked_container_ip(
          self.rest_gate_container_id, self.sandbox_network
      )
      ssh_forwarder_ip = _checked_container_ip(
          self.ssh_forwarder_container_id, self.sandbox_network
      )
      cleanup_forwarder_ip = _checked_container_ip(
          self.cleanup_forwarder_container_id, self.sandbox_network
      )
      self._start_sandbox(gate_ip)
      self._wait_for_file("/run/openclaw/waiting-for-firewall")
      self._wait_for_file("/run/openclaw/ssh_host_ed25519_key.pub")
      self._write_known_hosts_from_sandbox()
      self._prepare_gateway_key_permissions()
      self._install_sandbox_firewall(
          gate_ip=gate_ip,
          ssh_forwarder_ip=ssh_forwarder_ip,
          cleanup_forwarder_ip=cleanup_forwarder_ip,
      )
      self._wait_for_sandbox(
          ssh_forwarder_ip=ssh_forwarder_ip,
          cleanup_forwarder_ip=cleanup_forwarder_ip,
      )
      self.boundaries_started = True
      self.gate_control_host_port = gate_control_host_port
      self.cleanup_control_host_port = cleanup_host_port
    except Exception:
      self._remove_boundary_containers()
      raise

  def _gate_control(self, path: str, body: dict) -> tuple[int, dict]:
    if self.rest_gate_container_id is None:
      raise RuntimeError("OpenClaw REST gate has not been started")
    result = run_docker(
        [
            "exec",
            self.rest_gate_container_id,
            "python",
            "-c",
            _CONTROL_CLIENT,
            path,
            json.dumps(body, separators=(",", ":")),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
    )
    payload = json.loads(result.stdout)
    return int(payload["status"]), payload["body"]

  def _sweep_via_cleanup_relay(self, lease_id: str) -> dict:
    if self.rest_gate_container_id is None:
      raise RuntimeError("OpenClaw REST gate has not been started")
    subprocess_environment = os.environ.copy()
    subprocess_environment["MULTIVERSE_SANDBOX_CLEANUP_SECRET"] = (
        self.cleanup_secret.hex()
    )
    result = run_docker(
        [
            "exec",
            "-e",
            "MULTIVERSE_SANDBOX_CLEANUP_SECRET",
            self.rest_gate_container_id,
            "python",
            "-c",
            _CLEANUP_CLIENT,
            json.dumps({"lease_id": lease_id}, separators=(",", ":")),
        ],
        check=True,
        capture_output=True,
        text=True,
        timeout=20,
        env=subprocess_environment,
    )
    payload = json.loads(result.stdout)
    if payload.get("status") != 200:
      raise RuntimeError("OpenClaw descendant sweep failed")
    return payload["body"]

  def _pin_gate_instance(self, state: dict) -> None:
    instance_id = state.get("gate_instance_id")
    if not isinstance(instance_id, str) or not _GATE_INSTANCE_ID.fullmatch(
        instance_id
    ):
      raise OpenClawTerminalSecurityError(
          "OpenClaw gate returned an invalid instance identity"
      )
    if self.gate_instance_id is None:
      self.gate_instance_id = instance_id
    elif not hmac.compare_digest(self.gate_instance_id, instance_id):
      raise OpenClawTerminalSecurityError(
          "OpenClaw gate instance changed before terminal sealing"
      )

  def quiesce_and_seal(self) -> dict:
    """Terminally revoke, clean, drain, and seal the per-sample REST gate."""
    status, state = self._gate_control("/_control/lease/revoke-active", {})
    if status != 200:
      raise OpenClawTerminalSecurityError("OpenClaw gate revocation failed")
    self._pin_gate_instance(state)
    if state.get("state") == "cleanup_pending":
      lease_id = state.get("lease_id")
      if not isinstance(lease_id, str):
        raise OpenClawTerminalSecurityError(
            "OpenClaw gate lost its pending lease identity"
        )
      sweep_id = lease_id
    elif state.get("state") in {"idle", "sealed"}:
      # An empty gate does not itself prove the model left no detached process.
      sweep_id = _TERMINAL_SWEEP_ID
    else:
      raise OpenClawTerminalSecurityError(
          f"OpenClaw gate cannot be sealed from {state!r}"
      )
    cleanup = self._sweep_via_cleanup_relay(sweep_id)
    if (
        not isinstance(cleanup, dict)
        or cleanup != {"status": "clean", "remaining_user_processes": 0}
        # bool and 0.0 compare equal to integer zero in Python. Cleanup
        # evidence is type-exact JSON, so neither may prove the process count.
        or type(cleanup["remaining_user_processes"]) is not int
    ):
      raise OpenClawTerminalSecurityError(
          "OpenClaw descendant sweep did not prove clean"
      )
    if state.get("state") == "cleanup_pending":
      deadline = time.monotonic() + GATE_DRAIN_DEADLINE_SECONDS
      while True:
        status, state = self._gate_control(
            "/_control/lease/cleanup-complete", {"lease_id": lease_id}
        )
        self._pin_gate_instance(state)
        if status == 200 and state.get("state") == "idle":
          break
        if status != 409 or time.monotonic() >= deadline:
          raise OpenClawTerminalSecurityError(
              "OpenClaw gate did not drain accepted requests before the "
              f"{GATE_DRAIN_DEADLINE_SECONDS:g}s terminal deadline"
          )
        time.sleep(0.05)
    elif state.get("state") == "sealed":
      return state
    status, state = self._gate_control("/_control/seal", {})
    self._pin_gate_instance(state)
    if status != 200 or state.get("state") != "sealed":
      raise OpenClawTerminalSecurityError("OpenClaw gate terminal seal failed")
    return state

  def _remove_boundary_containers(
      self,
  ) -> list[tuple[str, BaseException]]:
    failures: list[tuple[str, BaseException]] = []
    container_names = {
        "sandbox_container_id": self.sandbox_container,
        "cleanup_forwarder_container_id": self.cleanup_forwarder_container,
        "ssh_forwarder_container_id": self.ssh_forwarder_container,
        "rest_gate_container_id": self.rest_gate_container,
    }
    for attribute, container_name in container_names.items():
      container_id = getattr(self, attribute)
      if container_id is None:
        continue
      try:
        self._mark_pending_create_observed(
            "container", container_name, container_id
        )
      except BaseException as error:
        failures.append((f"container {container_id} observation", error))
        continue
      try:
        run_docker(["rm", "-f", container_id], capture_output=True, text=True)
        inspect = run_docker(
            ["inspect", container_id], capture_output=True, text=True
        )
        if not docker_inspect_proves_absent(inspect, resource_type="container"):
          failures.append((
              f"container {container_id} removal",
              RuntimeError("resource still exists"),
          ))
        else:
          setattr(self, attribute, None)
      except BaseException as error:
        failures.append((f"container {container_id} removal", error))
    self.boundaries_started = any(
        getattr(self, attribute) is not None
        for attribute in (
            "sandbox_container_id",
            "cleanup_forwarder_container_id",
            "ssh_forwarder_container_id",
            "rest_gate_container_id",
        )
    )
    return failures

  def cleanup(
      self,
      *,
      remove_runtime_dir: bool = True,
      allow_durable_pending_create: bool = False,
  ) -> None:
    errors = []
    control_error: BaseException | None = None
    runtime_evidence_required = False

    def record_failure(context: str, error: BaseException) -> None:
      nonlocal control_error
      if control_error is None and not isinstance(error, Exception):
        control_error = error
      errors.append(f"{context}: {type(error).__name__}: {error}")

    def record_unproven_resource(detail: str) -> None:
      nonlocal runtime_evidence_required
      runtime_evidence_required = True
      errors.append(detail)

    def named_resource_absent(resource_type: str, target: str) -> bool:
      absence = self._named_resource_absence(resource_type, target)
      if absence.recovery_error is not None:
        record_failure(
            f"{resource_type} absence check {target}",
            absence.recovery_error,
        )
      return absence.recovered

    # Docker can create an object and then lose the HTTP response/cidfile.
    # Rediscover only our exact randomized name, full owner labels, and
    # expected resource shape before capturing the immutable removal target.
    for id_attribute in (
        "rest_gate_container_id",
        "ssh_forwarder_container_id",
        "cleanup_forwarder_container_id",
        "sandbox_container_id",
    ):
      if getattr(self, id_attribute) is None:
        recovery = self._recover_container_id_by_name(id_attribute)
        if recovery.recovery_error is not None:
          record_failure(
              f"container recovery {id_attribute}", recovery.recovery_error
          )
        if recovery.observation_error is not None:
          record_failure(
              f"container recovery {id_attribute}",
              recovery.observation_error,
          )
        if not recovery.recovered:
          name = {
              "rest_gate_container_id": self.rest_gate_container,
              "ssh_forwarder_container_id": self.ssh_forwarder_container,
              "cleanup_forwarder_container_id": (
                  self.cleanup_forwarder_container
              ),
              "sandbox_container_id": self.sandbox_container,
          }[id_attribute]
          if not named_resource_absent("container", name):
            record_unproven_resource(
                f"container {name} exists but ownership/shape is unproven"
            )
    if self.trusted_network_id is None:
      recovery = self._recover_network_id_by_name(
          name=self.trusted_network,
          id_attribute="trusted_network_id",
          internal=False,
      )
      if recovery.recovery_error is not None:
        record_failure("trusted network recovery", recovery.recovery_error)
      if recovery.observation_error is not None:
        record_failure("trusted network recovery", recovery.observation_error)
      if not recovery.recovered and not named_resource_absent(
          "network", self.trusted_network
      ):
        record_unproven_resource(
            f"network {self.trusted_network} exists but ownership/shape is"
            " unproven"
        )
    if self.sandbox_network_id is None:
      recovery = self._recover_network_id_by_name(
          name=self.sandbox_network,
          id_attribute="sandbox_network_id",
          internal=True,
      )
      if recovery.recovery_error is not None:
        record_failure("sandbox network recovery", recovery.recovery_error)
      if recovery.observation_error is not None:
        record_failure("sandbox network recovery", recovery.observation_error)
      if not recovery.recovered and not named_resource_absent(
          "network", self.sandbox_network
      ):
        record_unproven_resource(
            f"network {self.sandbox_network} exists but ownership/shape is"
            " unproven"
        )
    if not self.agent_file_volume_owned:
      recovery = self._recover_agent_file_volume_by_name()
      if recovery.recovery_error is not None:
        record_failure("agent-file volume recovery", recovery.recovery_error)
      if recovery.observation_error is not None:
        record_failure("agent-file volume recovery", recovery.observation_error)
      if not recovery.recovered and not named_resource_absent(
          "volume", self.agent_file_volume
      ):
        record_unproven_resource(
            f"volume {self.agent_file_volume} exists but ownership/shape is"
            " unproven"
        )
    for context, error in self._remove_boundary_containers():
      record_failure(context, error)
    for attribute in ("sandbox_network_id", "trusted_network_id"):
      network_id = getattr(self, attribute)
      if network_id is None:
        continue
      network_name = (
          self.sandbox_network
          if attribute == "sandbox_network_id"
          else self.trusted_network
      )
      try:
        self._mark_pending_create_observed("network", network_name, network_id)
      except BaseException as error:
        record_failure(f"network {network_id} observation", error)
        continue
      try:
        run_docker(
            ["network", "rm", network_id], capture_output=True, text=True
        )
        inspect = run_docker(
            ["network", "inspect", network_id],
            capture_output=True,
            text=True,
        )
        if not docker_inspect_proves_absent(inspect, resource_type="network"):
          record_failure(
              f"network {network_id} removal",
              RuntimeError("resource still exists"),
          )
        else:
          setattr(self, attribute, None)
      except BaseException as error:
        record_failure(f"network {network_id} removal", error)
    if self.agent_file_volume_owned:
      try:
        self._mark_pending_create_observed(
            "volume", self.agent_file_volume, self.agent_file_volume
        )
      except BaseException as error:
        record_failure(
            f"agent-file volume {self.agent_file_volume} observation", error
        )
      else:
        try:
          run_docker(
              ["volume", "rm", self.agent_file_volume],
              capture_output=True,
              text=True,
          )
          inspect = run_docker(
              ["volume", "inspect", self.agent_file_volume],
              capture_output=True,
              text=True,
          )
          if not docker_inspect_proves_absent(inspect, resource_type="volume"):
            record_failure(
                f"agent-file volume {self.agent_file_volume} removal",
                RuntimeError("resource still exists"),
            )
          else:
            self.agent_file_volume_owned = False
        except BaseException as error:
          record_failure(
              f"agent-file volume {self.agent_file_volume} removal", error
          )
    pending_observed = bool(
        self.lifecycle_state is not None
        and self.lifecycle_state.get("openclaw_pending_create_observed")
    )
    if self.creation_outcome_uncertain and pending_observed and not errors:
      intent_id = self.lifecycle_state.get("openclaw_pending_create_intent_id")
      try:
        complete_docker_create_intent(self.lifecycle_state, intent_id)
        self.creation_outcome_uncertain = False
        self.lifecycle_state["creation_outcome_uncertain"] = False
        self.lifecycle_state.pop("openclaw_pending_create_observed", None)
      except BaseException as error:
        record_failure("could not clear observed Docker create intent", error)
    if self.creation_outcome_uncertain and not allow_durable_pending_create:
      runtime_evidence_required = True
      errors.append(
          "a Docker create outcome remains uncertain; its active slot stays "
          "blocked by a durable reconciliation intent"
      )
    resources_retained = (
        any(
            getattr(self, attribute) is not None
            for attribute in (
                "sandbox_container_id",
                "cleanup_forwarder_container_id",
                "ssh_forwarder_container_id",
                "rest_gate_container_id",
                "sandbox_network_id",
                "trusted_network_id",
            )
        )
        or self.agent_file_volume_owned
    )
    if (
        remove_runtime_dir
        and not resources_retained
        and not runtime_evidence_required
    ):
      try:
        if not remove_managed_workspace(
            self.runtime_dir, expected_kind="openclaw_isolation"
        ) and os.path.lexists(self.runtime_dir):
          shutil.rmtree(self.runtime_dir)
      except BaseException as error:
        record_failure("runtime directory removal", error)
    if control_error is not None:
      raise control_error
    if errors:
      raise RuntimeError("; ".join(errors))

  @staticmethod
  def _named_resource_absence(
      resource_type: str, target: str
  ) -> _RecoveryOutcome:
    """Keep an absence verdict separate from an inspect/control failure."""
    command = [] if resource_type == "container" else [resource_type]
    try:
      inspected = run_docker(
          [*command, "inspect", target], capture_output=True, text=True
      )
    except BaseException as error:
      return _RecoveryOutcome(False, recovery_error=error)
    return _RecoveryOutcome(
        docker_inspect_proves_absent(inspected, resource_type=resource_type)
    )
