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

"""Docker and filesystem lifecycle for external evaluation harnesses."""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import uuid

from multiverse_cli.release import get_api_version
from tqdm import tqdm

from multiverse.benchmark.docker import docker_inspect_proves_absent
from multiverse.benchmark.docker import run_docker
from multiverse.config import AGENT_TURN_DEADLINE_SECONDS
from multiverse.config import container_eval_env_args
from multiverse.credentials.environment import VertexRoutingUnsupportedError
from multiverse.credentials.views import CredentialSnapshot
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import SetupInfrastructureError
from multiverse.exceptions import TransientInfrastructureError
from multiverse.execution.prompt_composition import action_system_prompt_digest
from multiverse.execution.prompt_composition import build_action_system_prompt_from_sample
from multiverse.execution.prompt_composition import developer_instruction_in_system
from multiverse.harnesses.common.docker_cleanup_quarantine import begin_cleanup_quarantine
from multiverse.harnesses.common.docker_cleanup_quarantine import cleanup_quarantine_is_published
from multiverse.harnesses.common.docker_cleanup_quarantine import complete_cleanup_quarantine
from multiverse.harnesses.common.docker_create_intent import begin_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import bind_create_intent_port_block
from multiverse.harnesses.common.docker_create_intent import complete_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import configure_create_intent_state
from multiverse.harnesses.common.docker_create_intent import durable_create_quarantine_is_published
from multiverse.harnesses.common.docker_create_intent import observe_docker_create_intent
from multiverse.harnesses.common.docker_create_intent import protected_pending_create_resources
from multiverse.harnesses.common.ports import allocate_port_block
from multiverse.harnesses.common.ports import PORT_BLOCK_SIZE
from multiverse.harnesses.common.ports import release_port_block
from multiverse.harnesses.common.ports import relinquish_port_block_cleanup_guard
from multiverse.harnesses.common.registry import get_harness_definition
from multiverse.harnesses.common.startup_admission import acquire_openclaw_active_lease
from multiverse.harnesses.common.startup_admission import harness_startup_admission
from multiverse.harnesses.common.startup_admission import openclaw_active_admission_directory
from multiverse.harnesses.common.startup_admission import openclaw_reconciliation_admission
from multiverse.harnesses.common.vllm_route import resolve_vllm_harness_route
from multiverse.harnesses.common.workspace_ownership import create_managed_workspace
from multiverse.harnesses.common.workspace_ownership import managed_workspace_kind
from multiverse.harnesses.common.workspace_ownership import managed_workspace_root
from multiverse.harnesses.common.workspace_ownership import reconcile_managed_workspaces
from multiverse.harnesses.common.workspace_ownership import remove_managed_workspace
from multiverse.harnesses.common.workspace_ownership import SecretWorkspaceCleanupError
from multiverse.harnesses.common.workspace_ownership import WorkspaceOwnershipError
from multiverse.harnesses.hermes.backend import start_hermes_backend as _start_hermes
from multiverse.harnesses.openclaw.backend import _openclaw_discovery_mode
from multiverse.harnesses.openclaw.backend import start_openclaw_backend as _start_openclaw
from multiverse.harnesses.opencode.backend import start_opencode_backend as _start_opencode
from multiverse.harnesses.openhands.backend import build_openhands_eval_environment
from multiverse.harnesses.openhands.backend import start_openhands_workspace as _start_openhands
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import get_provider_for_model_ref
from multiverse.model_registry.model_config import validate_vertex_disabled_for_model
from multiverse.providers.provider_capacity import capacity_policy_environment
from multiverse.providers.provider_capacity import CONTAINER_CAPACITY_DIRECTORY
from multiverse.providers.provider_capacity import ensure_capacity_directory
from multiverse.providers.provider_capacity import resolve_capacity_directory
from multiverse.schema.task_schema import normalize_task
from multiverse.tool_server.simulation_time import extract_simulation_local_datetime

logger = logging.getLogger(__name__)


def _proc_process_identity(pid: str | int) -> tuple[str, str] | None:
  """Return ``(state, starttime)`` for one Linux process.

  ``None`` means the process does not exist.  An unreadable or malformed
  record returns an explicit unknown state instead: cleanup must not turn a
  transient ``/proc`` failure into permission to delete somebody else's
  Docker resources.
  """
  try:
    raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
  except (FileNotFoundError, ProcessLookupError):
    return None
  except OSError:
    return ("?", "")
  # The comm field is parenthesized and may itself contain spaces or closing
  # parentheses.  The final ')' is the only stable boundary before state.
  _head, separator, tail = raw.rpartition(")")
  fields = tail.split() if separator else []
  if len(fields) <= 19 or not re.fullmatch(r"[A-Z]", fields[0]):
    return ("?", "")
  starttime = fields[19]
  if not re.fullmatch(r"[0-9]+", starttime):
    return ("?", "")
  return fields[0], starttime


# --- Orphan container detection ---
# Every container we start gets a `multiverse-run-pid=<pid>` label so we can
# tell which benchmark-runner process owns it. At startup we sweep prefixed
# containers and remove only the ones whose owning pid is dead — leaves
# containers from live concurrent eval runs untouched.
MULTIVERSE_RUN_PID = str(os.getpid())
MULTIVERSE_RUN_LABEL = "multiverse-run-pid"
MULTIVERSE_RUN_OWNER_VERSION_LABEL = "multiverse-run-owner-version"
MULTIVERSE_RUN_STARTTIME_LABEL = "multiverse-run-starttime"
MULTIVERSE_RUN_NONCE_LABEL = "multiverse-run-nonce"
MULTIVERSE_RUN_OWNER_VERSION = "1"
_CURRENT_PROCESS_IDENTITY = _proc_process_identity(MULTIVERSE_RUN_PID)
MULTIVERSE_RUN_STARTTIME = (
    _CURRENT_PROCESS_IDENTITY[1]
    if _CURRENT_PROCESS_IDENTITY is not None
    and _CURRENT_PROCESS_IDENTITY[0] != "?"
    else ""
)
MULTIVERSE_RUN_NONCE = uuid.uuid4().hex
_OPENCLAW_RUNTIME_IMAGES = None
_OPENCODE_RUNTIME_IMAGE = None
_HERMES_RUNTIME_IMAGE = None
# If Docker cannot prove that an OpenClaw stack's resources are gone, retain
# its active lease until this worker process exits. Releasing the slot would
# allow a replacement stack to grow the same exhausted resource inventory.
# The OS releases every flock if the worker dies; the next runner's dead-owner
# sweep then reclaims the labeled resources before admitting new work.
_RETAINED_OPENCLAW_ACTIVE_LEASES = []
_OPENCLAW_CLEANUP_DEADLINE_SECONDS = 300.0
MULTIVERSE_CONTAINER_PREFIXES = (
    "harness-",
    "opencode-",
    "openclaw-",
    "openhands-",
    "hermes-",
    "eval_s",
)


def _resolve_openclaw_runtime_images() -> dict:
  """Resolve/build the three OpenClaw images once for this experiment."""
  from multiverse.harnesses.openclaw.backend import _resolve_openclaw_image_id
  from multiverse.harnesses.openclaw.backend import OPENCLAW_IMAGE
  from multiverse.harnesses.openclaw.backend import OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT
  from multiverse.harnesses.openclaw.isolation import _DEFAULT_OPENCLAW_BOUNDARY_IMAGE
  from multiverse.harnesses.openclaw.isolation import _DEFAULT_OPENCLAW_SANDBOX_IMAGE
  from multiverse.harnesses.openclaw.isolation import _resolve_local_image_id
  from multiverse.harnesses.openclaw.isolation import OPENCLAW_BOUNDARY_IMAGE
  from multiverse.harnesses.openclaw.isolation import OPENCLAW_SANDBOX_IMAGE

  return {
      "gateway": {
          "reference": OPENCLAW_IMAGE,
          "configuration_source": (
              "repository_default"
              if OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT
              else "environment_override"
          ),
          "image_id": _resolve_openclaw_image_id(
              OPENCLAW_IMAGE,
              repository_owned_default=OPENCLAW_IMAGE_IS_REPOSITORY_DEFAULT,
          ),
      },
      "boundary": {
          "reference": OPENCLAW_BOUNDARY_IMAGE,
          "configuration_source": (
              "repository_default"
              if OPENCLAW_BOUNDARY_IMAGE == _DEFAULT_OPENCLAW_BOUNDARY_IMAGE
              else "environment_override"
          ),
          "image_id": _resolve_local_image_id(
              OPENCLAW_BOUNDARY_IMAGE,
              "docker/openclaw-boundary.Dockerfile",
          ),
      },
      "sandbox": {
          "reference": OPENCLAW_SANDBOX_IMAGE,
          "configuration_source": (
              "repository_default"
              if OPENCLAW_SANDBOX_IMAGE == _DEFAULT_OPENCLAW_SANDBOX_IMAGE
              else "environment_override"
          ),
          "image_id": _resolve_local_image_id(
              OPENCLAW_SANDBOX_IMAGE,
              "docker/openclaw-sandbox.Dockerfile",
          ),
      },
  }


def _resolve_opencode_runtime_image() -> dict:
  """Resolve the OpenCode reference once for every worker in this run."""
  from multiverse.harnesses.opencode.backend import _resolve_opencode_image_id
  from multiverse.harnesses.opencode.backend import OPENCODE_IMAGE
  from multiverse.harnesses.opencode.backend import OPENCODE_IMAGE_CALLER_OWNED

  return {
      "reference": OPENCODE_IMAGE,
      "image_id": _resolve_opencode_image_id(
          OPENCODE_IMAGE,
          repository_owned_default=not OPENCODE_IMAGE_CALLER_OWNED,
      ),
  }


def _dead_runner_pid_label(value: object) -> bool:
  """Return true for a PID-only owner label that is dead or a zombie."""
  label = str(value or "").strip()
  if not re.fullmatch(r"[1-9][0-9]*", label):
    return False
  identity = _proc_process_identity(label)
  return identity is None or identity[0] == "Z"


def _current_run_label_args() -> list[str]:
  """Return the complete owner identity attached to new OpenClaw objects."""
  if not MULTIVERSE_RUN_STARTTIME:
    raise SetupInfrastructureError(
        error_kind="runner_process_identity_unavailable",
        phase="harness_setup",
        detail="could not read the runner process birth identity from /proc",
    )
  return [
      "--label",
      f"{MULTIVERSE_RUN_LABEL}={MULTIVERSE_RUN_PID}",
      "--label",
      f"{MULTIVERSE_RUN_OWNER_VERSION_LABEL}={MULTIVERSE_RUN_OWNER_VERSION}",
      "--label",
      f"{MULTIVERSE_RUN_STARTTIME_LABEL}={MULTIVERSE_RUN_STARTTIME}",
      "--label",
      f"{MULTIVERSE_RUN_NONCE_LABEL}={MULTIVERSE_RUN_NONCE}",
  ]


def _current_run_owner_labels() -> dict[str, str]:
  """Return the same complete owner identity as ``_current_run_label_args``."""
  _current_run_label_args()
  return {
      MULTIVERSE_RUN_LABEL: MULTIVERSE_RUN_PID,
      MULTIVERSE_RUN_OWNER_VERSION_LABEL: MULTIVERSE_RUN_OWNER_VERSION,
      MULTIVERSE_RUN_STARTTIME_LABEL: MULTIVERSE_RUN_STARTTIME,
      MULTIVERSE_RUN_NONCE_LABEL: MULTIVERSE_RUN_NONCE,
  }


def current_run_label_args() -> list[str]:
  """Public owner-label arguments for every runner-owned Docker object."""
  return _current_run_label_args()


def _resource_owner_label(resource_type: str, target: str) -> str:
  return _resource_label(resource_type, target, MULTIVERSE_RUN_LABEL)


def _resource_label(resource_type: str, target: str, label_name: str) -> str:
  command = [] if resource_type == "container" else [resource_type]
  labels_field = ".Config.Labels" if resource_type == "container" else ".Labels"
  inspected = run_docker(
      [
          *command,
          "inspect",
          "--format",
          f'{{{{ index {labels_field} "{label_name}" }}}}',
          target,
      ],
      capture_output=True,
      text=True,
  )
  if inspected.returncode == 0:
    value = inspected.stdout.strip()
    # Docker's Go template renders a missing map key this way rather than as
    # an empty string.  Normalize it so a resource that carries only the PID
    # label reads as having no value for the other owner labels.
    return "" if value == "<no value>" else value
  if docker_inspect_proves_absent(inspected, resource_type=resource_type):
    return ""
  raise TransientInfrastructureError(
      error_kind="orphan_resource_inventory_unavailable",
      phase="harness_setup",
      detail=f"Docker could not inspect one MultiVerse {resource_type}",
  )


def _dead_resource_owner(resource_type: str, target: str) -> bool:
  """Classify a labeled Docker owner without trusting PID existence alone."""
  pid = _resource_owner_label(resource_type, target)
  if not re.fullmatch(r"[1-9][0-9]*", pid):
    return False
  version = _resource_label(
      resource_type, target, MULTIVERSE_RUN_OWNER_VERSION_LABEL
  )
  if version != MULTIVERSE_RUN_OWNER_VERSION:
    # An object without the versioned owner labels carries only a PID.  Dead
    # and zombie owners are detectable, but a live PID is deliberately
    # preserved because a PID-only label has no birth identity with which to
    # detect PID reuse.
    return _dead_runner_pid_label(pid)
  starttime = _resource_label(
      resource_type, target, MULTIVERSE_RUN_STARTTIME_LABEL
  )
  nonce = _resource_label(resource_type, target, MULTIVERSE_RUN_NONCE_LABEL)
  if not re.fullmatch(r"[0-9]+", starttime) or not re.fullmatch(
      r"[0-9a-f]{32}", nonce
  ):
    return False
  identity = _proc_process_identity(pid)
  if identity is None or identity[0] == "Z":
    return True
  if identity[0] == "?":
    return False
  # A live process with the same numeric PID but a different kernel birth
  # time is a recycled PID, not the owner that created this resource.
  return identity[1] != starttime


# Docker listing columns for the owner labels _listed_owner_is_live reads.
_OWNER_LABELS_FORMAT = "\t".join(
    f'{{{{.Label "{label}"}}}}'
    for label in (
        MULTIVERSE_RUN_LABEL,
        MULTIVERSE_RUN_OWNER_VERSION_LABEL,
        MULTIVERSE_RUN_STARTTIME_LABEL,
    )
)


def _listed_owner_is_live(pid: str, version: str, starttime: str) -> bool:
  """Whether labels from a Docker listing prove the exact owner still runs.

  Only a positive proof skips the per-object checks; anything else falls back
  to them, so they classify a dead, recycled or PID-only owner.
  """
  if (
      version != MULTIVERSE_RUN_OWNER_VERSION
      or not re.fullmatch(r"[1-9][0-9]*", pid)
      or not re.fullmatch(r"[0-9]+", starttime)
  ):
    return False
  identity = _proc_process_identity(pid)
  return (
      identity is not None
      and identity[0] not in {"Z", "?"}
      and (identity[1] == starttime)
  )


def _resource_owned_by_current_runner(resource_type: str, target: str) -> bool:
  """Prove that an exact rediscovered object belongs to this runner."""
  if _resource_owner_label(resource_type, target) != MULTIVERSE_RUN_PID:
    return False
  version = _resource_label(
      resource_type, target, MULTIVERSE_RUN_OWNER_VERSION_LABEL
  )
  return (
      version == MULTIVERSE_RUN_OWNER_VERSION
      and bool(MULTIVERSE_RUN_STARTTIME)
      and _resource_label(resource_type, target, MULTIVERSE_RUN_STARTTIME_LABEL)
      == MULTIVERSE_RUN_STARTTIME
      and _resource_label(resource_type, target, MULTIVERSE_RUN_NONCE_LABEL)
      == MULTIVERSE_RUN_NONCE
  )


def _verify_resource_absent(resource_type: str, target: str) -> bool:
  command = [] if resource_type == "container" else [resource_type]
  inspected = run_docker(
      [*command, "inspect", target], capture_output=True, text=True
  )
  return docker_inspect_proves_absent(inspected, resource_type=resource_type)


def _cleanup_failed_openclaw_startup(startup_state: dict) -> bool:
  """Retry exact startup cleanup without ever replacing the startup error."""
  runtime_sample_dir = startup_state.get("runtime_sample_dir") or ""
  cleanup_proven = _remove_harness_runtime_bootstrap(runtime_sample_dir)
  relay = startup_state.get("vllm_bridge_relay")
  if relay is not None:
    try:
      relay.close()
    except BaseException:
      logger.exception("vLLM bridge relay cleanup failed")
      cleanup_proven = False
  if not startup_state.get("resource_creation_started"):
    return cleanup_proven

  gateway_absence_proven = True
  for key in ("agent_container", "harness_container"):
    target = startup_state.get(key) or ""
    if not target:
      continue
    try:
      if _verify_resource_absent("container", target):
        continue
      pending_create = (
          startup_state.get("openclaw_pending_create_resource_type")
          == "container"
          and startup_state.get("openclaw_pending_create_resource_name")
          == target
      )
      removal_target = None
      if pending_create:
        # Persist the immutable object ID before removal. A process death after
        # Docker rm can then be completed idempotently by the next reconciler.
        removal_target = observe_docker_create_intent(
            startup_state, "container", target
        )
        if removal_target is None:
          if _verify_resource_absent("container", target):
            continue
          owned = False
        else:
          owned = True
      else:
        owned = _resource_owned_by_current_runner("container", target)
        # Each owner label is read by its own Docker call. A container that
        # is removed between two of those calls shows no ownership, and an
        # absent container needs no removal.
        if not owned and _verify_resource_absent("container", target):
          continue
    except BaseException as error:  # cleanup evidence must be non-throwing
      logger.error(
          "OpenClaw startup cleanup could not inspect container %s: %s",
          target,
          error,
      )
      cleanup_proven = False
      if key == "agent_container":
        gateway_absence_proven = False
      continue
    if not owned:
      cleanup_proven = False
      if key == "agent_container":
        gateway_absence_proven = False
      continue
    try:
      run_docker(
          ["rm", "-f", removal_target or target],
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
      )
      if not _verify_resource_absent("container", target):
        cleanup_proven = False
        if key == "agent_container":
          gateway_absence_proven = False
    except BaseException as error:  # cleanup evidence must be non-throwing
      logger.error(
          "OpenClaw startup cleanup could not remove container %s: %s",
          target,
          error,
      )
      cleanup_proven = False
      if key == "agent_container":
        gateway_absence_proven = False

  isolation = startup_state.get("openclaw_isolation")
  if isolation is None:
    return False
  try:
    isolation.cleanup(allow_durable_pending_create=True)
  except BaseException as error:  # caller retains admission on uncertainty
    logger.error("OpenClaw isolation cleanup failed after startup: %s", error)
    cleanup_proven = False

  for resource_type, attributes in (
      (
          "container",
          (
              "rest_gate_container",
              "ssh_forwarder_container",
              "cleanup_forwarder_container",
              "sandbox_container",
          ),
      ),
      ("network", ("trusted_network", "sandbox_network")),
      ("volume", ("agent_file_volume",)),
  ):
    for attribute in attributes:
      target = getattr(isolation, attribute, "")
      if not target:
        continue
      try:
        absent = _verify_resource_absent(resource_type, target)
      except BaseException as error:
        logger.error(
            "OpenClaw startup cleanup could not prove %s %s absent: %s",
            resource_type,
            target,
            error,
        )
        absent = False
      if not absent:
        cleanup_proven = False

  workspace = startup_state.get("openclaw_workspace") or ""
  if workspace and os.path.lexists(workspace):
    if not gateway_absence_proven:
      cleanup_proven = False
    else:
      try:
        _normalize_openclaw_workspace_ownership(
            workspace,
            image_id=(startup_state.get("openclaw_workspace_image_id") or ""),
        )
        _remove_captured_harness_workspace(
            workspace,
            expected_prefix=_HARNESS_WORKSPACE_PREFIXES["openclaw_workspace"],
        )
      except BaseException as error:
        logger.error(
            "OpenClaw failed-start workspace cleanup failed for %s: %s",
            workspace,
            error,
        )
        cleanup_proven = False
      try:
        workspace_absent = not os.path.lexists(workspace)
      except BaseException as error:
        logger.error(
            "OpenClaw failed-start workspace absence could not be proven for"
            " %s: %s",
            workspace,
            error,
        )
        workspace_absent = False
      if not workspace_absent:
        cleanup_proven = False
      startup_state["openclaw_workspace_cleanup_proven"] = workspace_absent
  try:
    runtime_dir_exists = os.path.lexists(getattr(isolation, "runtime_dir", ""))
  except BaseException as error:
    logger.error("OpenClaw runtime-dir cleanup proof failed: %s", error)
    runtime_dir_exists = True
  if runtime_dir_exists:
    cleanup_proven = False
  if (
      cleanup_proven
      and startup_state.get("creation_outcome_uncertain")
      and startup_state.get("openclaw_pending_create_observed")
  ):
    try:
      complete_docker_create_intent(
          startup_state,
          startup_state.get("openclaw_pending_create_intent_id"),
      )
      startup_state["creation_outcome_uncertain"] = False
      startup_state.pop("openclaw_pending_create_observed", None)
    except BaseException as error:
      logger.error(
          "OpenClaw observed-create intent could not be cleared: %s", error
      )
      cleanup_proven = False
  startup_state["openclaw_cleanup_without_pending_uncertainty_proven"] = (
      cleanup_proven
  )
  if startup_state.get("creation_outcome_uncertain") or getattr(
      isolation, "creation_outcome_uncertain", False
  ):
    cleanup_proven = False
  return cleanup_proven


def cleanup_orphan_containers():
  """Serialize and remove exact resources whose owning process is dead."""
  current_identity = _proc_process_identity(MULTIVERSE_RUN_PID)
  if (
      current_identity is None
      or current_identity[0] in {"?", "Z"}
      or not MULTIVERSE_RUN_STARTTIME
      or current_identity[1] != MULTIVERSE_RUN_STARTTIME
  ):
    raise TransientInfrastructureError(
        error_kind="runner_process_identity_unavailable",
        phase="harness_setup",
        detail="cannot establish current runner identity before orphan cleanup",
    )
  with openclaw_reconciliation_admission():
    _cleanup_orphan_containers_locked()


def _cleanup_orphan_containers_locked():
  """Remove exact MultiVerse resources whose owning benchmark process is gone.

  We only sweep containers that carry our `multiverse-run-pid` label AND
  whose labelled pid is dead. Unlabeled containers (e.g. started by
  dev/run_opencode.sh for debugging) are LEFT ALONE so we don't accidentally
  kill someone's interactive work. Live concurrent runs are skipped because
  their pid resolves in /proc. OpenClaw networks and volumes additionally
  require the dedicated isolation label and are removed only after containers.
  """
  # Listings carry the owner labels. Under load, inspecting every live object
  # one by one held the host-wide reconciliation lock for minutes.
  listed_containers = run_docker(
      ["ps", "-a", "--format", "{{.Names}}\t" + _OWNER_LABELS_FORMAT],
      capture_output=True,
      text=True,
  )
  if listed_containers.returncode != 0:
    raise TransientInfrastructureError(
        error_kind="orphan_resource_inventory_unavailable",
        phase="harness_setup",
        detail="Docker could not list MultiVerse containers",
    )
  out = listed_containers.stdout
  try:
    protected_resources = protected_pending_create_resources(
        openclaw_active_admission_directory()
    )
    pending_inventory_complete = True
  except (SetupInfrastructureError, TransientInfrastructureError) as error:
    # A corrupt intent cannot identify its exact delayed resource. Preserve
    # every resource class OpenClaw can create, but continue reclaiming
    # unrelated harness orphans so one quarantined slot does not brick the
    # whole host.
    logger.warning(
        "OpenClaw pending-create inventory is incomplete; preserving all "
        "potential OpenClaw resources during orphan cleanup: %s",
        error,
    )
    protected_resources = frozenset()
    pending_inventory_complete = False
  listed = {}
  for line in out.splitlines():
    name, *owner_labels = line.strip().split("\t")
    if name and any(name.startswith(p) for p in MULTIVERSE_CONTAINER_PREFIXES):
      listed[name] = owner_labels
  orphans = []
  for name, owner_labels in listed.items():
    if ("container", name) in protected_resources or (
        not pending_inventory_complete
        and name.startswith(("harness-", "openclaw-"))
    ):
      continue
    if len(owner_labels) == 3 and _listed_owner_is_live(*owner_labels):
      continue
    label = _resource_owner_label("container", name)
    # Skip unlabeled (debugger containers, pre-labeling artifacts) and
    # skip labeled containers whose pid is still alive (concurrent run).
    if label and _dead_resource_owner("container", name):
      orphans.append(name)
  if orphans:
    logger.info(
        f"[orphan-cleanup] removing {len(orphans)} container(s) from dead"
        f" runs: {orphans}"
    )
    remaining = []
    for name in orphans:
      # A second actor may have removed the object after inventory.  Removal
      # errors are therefore evidence-neutral; the authoritative check is the
      # exact post-remove inspect.
      run_docker(
          ["rm", "-f", name],
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
      )
      if not _verify_resource_absent("container", name):
        remaining.append(name)
    if remaining:
      raise TransientInfrastructureError(
          error_kind="orphan_container_cleanup",
          phase="harness_setup",
          detail=f"Docker retained {len(remaining)} dead-run container(s)",
      )

  for resource_type in ("network", "volume"):
    list_args = [resource_type, "ls"]
    if resource_type == "network":
      list_args.extend([
          "--no-trunc",
          "--format",
          "{{.ID}}\t{{.Name}}\t" + _OWNER_LABELS_FORMAT,
      ])
    else:
      list_args.extend(["--format", "{{.Name}}\t" + _OWNER_LABELS_FORMAT])
    list_args.extend([
        "--filter",
        "label=multiverse-openclaw-isolation=true",
    ])
    inventory = run_docker(list_args, capture_output=True, text=True)
    if inventory.returncode != 0:
      raise TransientInfrastructureError(
          error_kind="orphan_resource_inventory_unavailable",
          phase="harness_setup",
          detail=f"Docker could not list OpenClaw {resource_type}s",
      )
    listed = inventory.stdout
    try:
      # Refresh after each Docker inventory. A live runner publishes its intent
      # before invoking Docker, so every object that could have entered this
      # inventory concurrently is protected before the first removal.
      protected_resources = protected_pending_create_resources(
          openclaw_active_admission_directory()
      )
      pending_inventory_complete = True
    except (SetupInfrastructureError, TransientInfrastructureError) as error:
      logger.warning(
          "OpenClaw pending-create inventory is incomplete; preserving all "
          "%s resources during orphan cleanup: %s",
          resource_type,
          error,
      )
      protected_resources = frozenset()
      pending_inventory_complete = False
    targets = []
    for raw_target in listed.splitlines():
      fields = raw_target.strip().split("\t")
      target = fields[0] if fields else ""
      names = 2 if resource_type == "network" else 1
      resource_name = fields[1] if names == 2 and len(fields) > 1 else target
      owner_labels = fields[names:]
      if not target:
        continue
      if resource_type == "network":
        if (
            len(fields) < 2
            or not re.fullmatch(r"[0-9a-f]{64}", target)
            or not re.fullmatch(
                r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", resource_name
            )
        ):
          continue
      elif not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,254}", target):
        continue
      if (
          not pending_inventory_complete
          or (
              resource_type,
              resource_name,
          )
          in protected_resources
      ):
        continue
      if len(owner_labels) == 3 and _listed_owner_is_live(*owner_labels):
        continue
      if _dead_resource_owner(resource_type, target):
        targets.append(target)
    if not targets:
      continue
    logger.info(
        "[orphan-cleanup] removing %d OpenClaw %s(s) from dead runs: %s",
        len(targets),
        resource_type,
        targets,
    )
    for target in targets:
      # Under heavy sample churn the first rm races other teardowns (an
      # endpoint detaching, a sibling cleanup removing the same resource).
      # Retry briefly; only a resource that survives every attempt is
      # genuine retention worth failing the run for.
      removed = False
      for _ in range(3):
        run_docker(
            [resource_type, "rm", target],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if _verify_resource_absent(resource_type, target):
          removed = True
          break
        time.sleep(2)
      if not removed:
        raise TransientInfrastructureError(
            error_kind=f"orphan_{resource_type}_cleanup",
            phase="harness_setup",
            detail=f"Docker retained one dead-run OpenClaw {resource_type}",
        )

  try:
    reconcile_managed_workspaces(
        prepare_delete=_prepare_orphan_workspace_deletion
    )
  except SecretWorkspaceCleanupError as error:
    # The OpenClaw isolation directory contains private keys and launch
    # capabilities.  Continuing after its owner died without proving removal
    # would reuse a host whose security boundary is in an unknown state.
    raise HarnessSecurityError(
        "orphan_secret_workspace_cleanup_unproven"
    ) from error
  except WorkspaceOwnershipError as error:
    raise TransientInfrastructureError(
        error_kind="orphan_workspace_cleanup",
        phase="harness_setup",
        detail="dead-run harness workspace cleanup could not be proven",
    ) from error


def configure_runtime_images(
    harness_type: str | None, *, hermes_self_improving: bool = False
) -> None:
  """Resolve each immutable external image once before workers start."""
  global _OPENCLAW_RUNTIME_IMAGES
  global _OPENCODE_RUNTIME_IMAGE
  global _HERMES_RUNTIME_IMAGE

  _OPENCLAW_RUNTIME_IMAGES = None
  _OPENCODE_RUNTIME_IMAGE = None
  _HERMES_RUNTIME_IMAGE = None
  if harness_type == "openclaw":
    _OPENCLAW_RUNTIME_IMAGES = _resolve_openclaw_runtime_images()
  elif harness_type == "opencode":
    _OPENCODE_RUNTIME_IMAGE = _resolve_opencode_runtime_image()
  elif harness_type == "hermes":
    from multiverse.harnesses.hermes.backend import attest_hermes_image_lockdown
    from multiverse.harnesses.hermes.backend import HERMES_IMAGE

    _HERMES_RUNTIME_IMAGE = {
        "reference": HERMES_IMAGE,
        "image_id": attest_hermes_image_lockdown(
            image_ref=HERMES_IMAGE,
            self_improving=hermes_self_improving,
        ),
    }


def runtime_image_metadata() -> dict:
  """Return resolved image provenance for the run metadata snapshot."""
  metadata = {}
  if _OPENCLAW_RUNTIME_IMAGES is not None:
    metadata["openclaw_runtime_images"] = _OPENCLAW_RUNTIME_IMAGES
  if _OPENCODE_RUNTIME_IMAGE is not None:
    metadata["opencode_runtime_image"] = _OPENCODE_RUNTIME_IMAGE
  if _HERMES_RUNTIME_IMAGE is not None:
    metadata["hermes_runtime_image"] = _HERMES_RUNTIME_IMAGE
  return metadata


def _write_harness_runtime_sample(sample_file_path: str) -> tuple[str, str]:
  """Write the minimum one-time MultiVerse bootstrap payload.

  The canonical sample also contains gold trajectories, verification rules,
  and prior evaluation data. None of those belong in the model-reachable
  MultiVerse container. The server needs only the connector declarations and
  initialization code; it deletes this bootstrap file immediately after
  parsing it, before any harness agent is started.
  """
  with open(sample_file_path, encoding="utf-8") as file:
    sample = normalize_task(json.load(file))
  environment = sample.get("environment_config")
  if not isinstance(environment, dict):
    raise RuntimeError("sample environment_config must be an object")
  tools = environment.get("available_services", [])
  initialization = environment.get("initialization", {})
  if not isinstance(tools, list) or not isinstance(initialization, dict):
    raise RuntimeError("sample runtime environment has an invalid shape")

  simulation_local_datetime = extract_simulation_local_datetime(
      sample.get("user_simulation_metadata", {}).get("global_context_variables")
  )

  payload = {
      "runtime_payload_version": 2,
      # Carry only the validated scalar Clock needs. The surrounding context,
      # gold trajectories, verification rules, and prior results must not
      # cross into the model-reachable MultiVerse container.
      "simulation_local_datetime": simulation_local_datetime,
      "environment_config": {
          "available_services": tools,
          "initialization": initialization,
      },
  }
  runtime_dir = create_managed_workspace("runtime_sample")
  runtime_path = os.path.join(runtime_dir, "sample.json")
  descriptor = os.open(
      runtime_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
  )
  try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
      json.dump(payload, file, sort_keys=True, separators=(",", ":"))
      file.write("\n")
  except BaseException:
    try:
      remove_managed_workspace(runtime_dir, expected_kind="runtime_sample")
    except BaseException:
      # Preserve the write failure.  The owner record lets startup
      # reconciliation retry without ever globbing for credential payloads.
      pass
    raise
  return runtime_dir, runtime_path


def _write_harness_bootstrap_secret(
    runtime_dir: str, filename: str, value: str
) -> str:
  """Write a launch-only secret that MultiVerse must consume and unlink."""
  if not value or not isinstance(value, str):
    raise RuntimeError(f"missing MultiVerse bootstrap secret: {filename}")
  path = os.path.join(runtime_dir, filename)
  descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
  try:
    with os.fdopen(descriptor, "w", encoding="utf-8") as file:
      file.write(value)
  except BaseException:
    try:
      os.unlink(path)
    except OSError:
      pass
    raise
  return path


def _remove_harness_runtime_bootstrap(runtime_dir: str) -> bool:
  """Remove and prove absence of one captured bootstrap directory.

  The directory can contain the one-time control token, so
  callers must not treat ``shutil.rmtree(..., ignore_errors=True)`` as proof
  that cleanup succeeded.  This helper is deliberately non-throwing so a
  cleanup failure cannot replace the causal startup exception.
  """
  if not runtime_dir:
    return True
  try:
    if not remove_managed_workspace(
        runtime_dir, expected_kind="runtime_sample"
    ):
      shutil.rmtree(runtime_dir)
  except FileNotFoundError:
    pass
  except BaseException as error:  # preserve the original startup exception
    logger.error(
        "Harness runtime bootstrap cleanup failed for %s: %s",
        runtime_dir,
        error,
    )
    return False
  try:
    return not os.path.lexists(runtime_dir)
  except BaseException as error:  # absence itself must be proven
    logger.error(
        "Harness runtime bootstrap absence could not be proven for %s: %s",
        runtime_dir,
        error,
    )
    return False


def _prepare_harness_system_prompt(
    sample_file_path: str, harness_type: str, harness_model: str
) -> tuple[str, str]:
  """Compose and hash the complete worker-written system-prompt suffix."""
  if (
      get_harness_definition(harness_type).developer_instruction_channel
      != "setup_file"
  ):
    # OpenClaw and OpenHands compose their suffix in the evaluator instead.
    return "", ""
  try:
    with open(sample_file_path) as sample_file:
      sample = json.load(sample_file)
    suffix = build_action_system_prompt_from_sample(
        sample,
        model_name=harness_model,
        include_developer_instruction=developer_instruction_in_system(),
    )
  except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
    raise SetupInfrastructureError(
        error_kind="harness_system_prompt_sample_unreadable",
        phase="harness_setup",
        detail=f"could not compose harness system prompt: {error}",
    ) from error
  return suffix, action_system_prompt_digest(suffix)


def _start_harness_containers_impl(
    sample_file_path: str,
    sample_id: str,
    harness_type: str,
    harness_model: str,
    base_port: int,
    worker_id: int = 0,
    hermes_self_improving: bool = False,
    hermes_persistent_skills: str = None,
    credential_snapshot: CredentialSnapshot | None = None,
    startup_state: dict | None = None,
) -> dict:
  """Start harness server and external agent containers for a sample.

  Returns a dict with container names, ports, and token for cleanup.
  """
  import secrets
  import time as _time

  validate_vertex_disabled_for_model(harness_model)

  harness_definition = get_harness_definition(harness_type)
  system_prompt_suffix, harness_system_prompt_digest_value = (
      _prepare_harness_system_prompt(
          sample_file_path, harness_type, harness_model
      )
  )

  # Guard: a `docker run -v <src>:...` with a missing <src> makes the daemon
  # silently create <src> as a root-owned directory, which later surfaces as
  # an opaque IsADirectoryError inside the container. Fail loudly, up front,
  # before we allocate any resources.
  abs_sample = os.path.abspath(sample_file_path)
  if not os.path.isfile(abs_sample):
    raise RuntimeError(
        f"Sample file missing (not mounting, would become a dir): {abs_sample}"
    )

  # Port allocation: 10-port blocks, but 7100 + worker_id*10 is only a *seed*.
  # allocate_port_block searches upward from there for a block whose ports are
  # actually free, so a preoccupied port (from another run, a leftover process,
  # or a kernel lag releasing the previous sample's port) does not make the
  # experiment fail: the allocator lands on the next open block instead.
  # OpenRouter harness calls use base+4 for the trusted per-attempt provider
  # proxy; OpenClaw uses base+5/+6 for gate/cleanup control. The allocator
  # probes all seven consumed offsets. Ten-port spacing leaves three ports of
  # headroom between blocks.
  #
  # Seed worker 0 consumes 7100..7106; worker 1 consumes 7110..7116.
  # The outer lifecycle owns and releases this reservation if any setup step
  # fails. Successful setup transfers it to stop_harness_containers.
  rest_port = base_port
  mcp_port = base_port + 1
  agent_port = base_port + 2
  control_port = base_port + 3  # eval control plane (split from REST)
  provider_proxy_port = base_port + 4
  gate_control_port = base_port + 5
  cleanup_control_port = base_port + 6
  provider_proxy_enabled = (
      get_provider_for_model_ref(harness_model) == "openrouter"
  )
  provider_proxy_base_url = (
      (
          f"http://multiverse-harness:{provider_proxy_port}/api/v1"
          if harness_definition.requires_isolated_network
          else f"http://127.0.0.1:{provider_proxy_port}/api/v1"
      )
      if provider_proxy_enabled
      else ""
  )
  # Per-sample shared secret for the control plane: the agent shares the
  # host network, so the control port alone is reachable from inside the
  # harness; the token is what actually gates it. Passed to the harness
  # container (server side) and the eval container (client side) but never
  # surfaced to the agent.
  control_token = uuid.uuid4().hex

  sid = sample_id[:12].replace("-", "")
  resource_nonce = secrets.token_hex(6)
  # Names carry the run pid so two concurrent runs over the SAME samples don't
  # collide: without it, both would generate `harness-<sid>-w<id>` and the
  # per-sample `docker rm -f` below would tear down the other run's live
  # container. (Model isn't enough — it's not in these names.) The orphan sweep
  # still reaps dead-run leftovers via the pid label.
  harness_container = (
      f"harness-{sid}-w{worker_id}-p{MULTIVERSE_RUN_PID}-{resource_nonce}"
  )
  agent_container = f"{harness_type}-{sid}-w{worker_id}-p{MULTIVERSE_RUN_PID}-{resource_nonce}"
  if startup_state is not None:
    startup_state.update({
        "harness_container": harness_container,
        "agent_container": agent_container,
    })
  token = secrets.token_hex(16)

  tqdm.write(f"[Harness] Starting harness server on :{rest_port}/:{mcp_port}")

  openclaw_isolation = None
  vllm_bridge_relay = None
  if harness_definition.requires_isolated_network:
    from multiverse.harnesses.openclaw.isolation import OpenClawIsolation

    try:
      openclaw_model_info = get_model_configuration(harness_model)
      openclaw_model = (
          f"{openclaw_model_info.provider}/{openclaw_model_info.name}"
      )
    except VertexRoutingUnsupportedError:
      raise
    except Exception:
      openclaw_model_info = None
      openclaw_model = harness_model
    openclaw_discovery_mode = _openclaw_discovery_mode(
        openclaw_model, openclaw_model_info
    )

    create_kwargs = {}
    if _OPENCLAW_RUNTIME_IMAGES is not None:
      create_kwargs = {
          "boundary_image": _OPENCLAW_RUNTIME_IMAGES["boundary"]["image_id"],
          "sandbox_image": _OPENCLAW_RUNTIME_IMAGES["sandbox"]["image_id"],
          "check_images": False,
      }
    openclaw_isolation = OpenClawIsolation.create(
        sample_id=sample_id,
        worker_id=worker_id,
        run_pid=MULTIVERSE_RUN_PID,
        run_label=MULTIVERSE_RUN_LABEL,
        run_starttime=MULTIVERSE_RUN_STARTTIME,
        run_nonce=MULTIVERSE_RUN_NONCE,
        discovery_mode=openclaw_discovery_mode,
        lifecycle_state=startup_state,
        **create_kwargs,
    )
    if startup_state is not None:
      startup_state["resource_creation_started"] = True
      startup_state["openclaw_isolation"] = openclaw_isolation

    vllm_route = resolve_vllm_harness_route(
        harness_model,
        model_info=openclaw_model_info,
        credential_snapshot=credential_snapshot,
    )
    if vllm_route is not None:
      from multiverse.harnesses.openclaw.vllm_relay import start_vllm_bridge_relay

      vllm_bridge_relay = start_vllm_bridge_relay(
          isolation=openclaw_isolation,
          route=vllm_route,
          port=provider_proxy_port,
      )
      if startup_state is not None:
        startup_state["vllm_bridge_relay"] = vllm_bridge_relay

  # Start harness server container.
  # With --network host, the container binds directly to host ports
  # so we pass the allocated ports to the harness-server entrypoint.
  # NOTE: deliberately NOT using --rm. When startup fails we need to
  # call `docker logs` to capture the failure reason; --rm wipes the
  # container the instant it exits, leaving "No such container" as the
  # only postmortem. We clean up explicitly via `docker rm -f` in the
  # finally/cleanup path of the worker.

  runtime_sample_dir = ""
  runtime_sample_path = ""
  runtime_control_key_path = ""
  try:
    runtime_sample_dir, runtime_sample_path = _write_harness_runtime_sample(
        sample_file_path
    )
    if startup_state is not None:
      startup_state["runtime_sample_dir"] = runtime_sample_dir
    runtime_control_key_path = _write_harness_bootstrap_secret(
        runtime_sample_dir, "control.key", control_token
    )
    network_args = (
        openclaw_isolation.harness_network_args
        if openclaw_isolation is not None
        else ["--network", "host"]
    )
    publish_args = (
        openclaw_isolation.harness_publish_args(
            rest_port=rest_port,
            mcp_port=mcp_port,
            control_port=control_port,
        )
        if openclaw_isolation is not None
        else []
    )
    agent_file_mount_args = (
        openclaw_isolation.harness_file_mount_args
        if openclaw_isolation is not None
        else []
    )
    provider_capacity_dir = ensure_capacity_directory(
        resolve_capacity_directory()
    )
    # Direct harness launches have no CLI settings file.
    settings_env_args = container_eval_env_args() or [
        argument
        for name, value in capacity_policy_environment().items()
        for argument in ("-e", f"{name}={value}")
    ]
    harness_image = os.environ.get(
        "MULTIVERSE_HARNESS_IMAGE", "multiverse-harness"
    )
    harness_create_intent = (
        begin_docker_create_intent(
            startup_state,
            {
                "resource_type": "container",
                "name": harness_container,
                "labels": _current_run_owner_labels(),
                **(
                    {"image_id": harness_image}
                    if re.fullmatch(r"sha256:[0-9a-f]{64}", harness_image)
                    else {}
                ),
            },
        )
        if openclaw_isolation is not None
        else None
    )
    try:
      run_docker(
          [
              "run",
              "-d",
              "--name",
              harness_container,
              *_current_run_label_args(),
              *network_args,
              *publish_args,
              *agent_file_mount_args,
              "--tmpfs",
              "/tmp:rw,nosuid,nodev,noexec,size=256m,mode=1777",
              *settings_env_args,
              "-e",
              "MULTIVERSE_AGENT_FILE_ROOT=/tmp/multiverse-agent-files",
              "-e",
              f"MULTIVERSE_API_VERSION={get_api_version()}",
              "-e",
              f"MULTIVERSE_PROVIDER_CAPACITY_DIR={CONTAINER_CAPACITY_DIRECTORY}",
              "-v",
              f"{provider_capacity_dir}:{CONTAINER_CAPACITY_DIRECTORY}",
          ]
          + [
              "-v",
              f"{runtime_sample_dir}:/run/multiverse-bootstrap:rw",
              # serve_harness picks the MCP schema dialect from the ACTION
              # model: Gemini's function-declaration proto rejects the
              # `type: ["null", X]` unions used by other providers, so Gemini
              # requires its own nullable-field representation.
              "-e",
              f"MULTIVERSE_ACTION_MODEL={harness_model or ''}",
              # Select harness-specific trusted surfaces and admission rules.
              "-e",
              f"MULTIVERSE_HARNESS_TYPE={harness_type or ''}",
              harness_image,
              "--api-root",
              "/content/APIs",
              "--sample",
              "/run/multiverse-bootstrap/sample.json",
              "--delete-sample-after-load",
              "--control-token-file",
              "/run/multiverse-bootstrap/control.key",
              "--port",
              str(rest_port),
              "--mcp-port",
              str(mcp_port),
              "--control-port",
              str(control_port),
              *(
                  [
                      "--provider-proxy-port",
                      str(provider_proxy_port),
                      "--provider-proxy-host",
                      (
                          "0.0.0.0"
                          if openclaw_isolation is not None
                          else "127.0.0.1"
                      ),
                  ]
                  if provider_proxy_enabled
                  else []
              ),
          ],
          check=True,
          capture_output=True,
          timeout=300,
      )
    except BaseException as error:
      if harness_create_intent is not None:
        from multiverse.harnesses.openclaw.isolation import docker_create_may_complete_after_error

        if docker_create_may_complete_after_error(error):
          startup_state["creation_outcome_uncertain"] = True
        else:
          try:
            complete_docker_create_intent(startup_state, harness_create_intent)
          except BaseException:
            # Preserve the Docker startup cause and retain the active slot.
            startup_state["creation_outcome_uncertain"] = True
      raise
    else:
      if harness_create_intent is not None:
        startup_state["openclaw_pending_create_observed"] = True
      try:
        complete_docker_create_intent(startup_state, harness_create_intent)
      except BaseException:
        startup_state["creation_outcome_uncertain"] = True
        raise
  except BaseException as error:
    _remove_harness_runtime_bootstrap(runtime_sample_dir)
    # OpenClaw cleanup is centralized in start_harness_containers(), where
    # every exact identity is retried and absence is proven without replacing
    # this original startup exception.
    raise

  def _capture_and_fail(reason: str):
    """Grab the container's log tail (works because we didn't --rm),
    remove the dead container, then raise. We do the rm here because the
    worker's finally-block only calls stop_harness_containers when
    start_harness_containers returned successfully — if we raise, the
    container would otherwise leak."""
    container_logs = run_docker(
        ["logs", harness_container],
        capture_output=True,
        text=True,
    )
    log_tail = (container_logs.stdout + container_logs.stderr)[-2000:]
    tqdm.write(
        f"[Harness] {reason} on :{rest_port}; container log tail:\n{log_tail}"
    )
    if openclaw_isolation is None:
      run_docker(
          ["rm", "-f", harness_container],
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
      )
    _remove_harness_runtime_bootstrap(runtime_sample_dir)
    if "MULTIVERSE_SURFACE_SECURITY: manifest_mismatch" in log_tail:
      raise HarnessSecurityError("tool_surface_manifest_mismatch")
    raise SetupInfrastructureError(
        error_kind="harness_server_startup",
        phase="harness_setup",
        detail=f"Harness server failed to start on :{rest_port}",
    )

  # Wait for harness health. Budget = iterations * sleep = 360s. Some samples
  # have ~1MB inline JSON loaded across 5+ modules via roundtrip pydantic
  # validation; that init blocks uvicorn from binding until it finishes.
  for i in range(120):
    # Fast-fail if the container exited (e.g. unhandled exception during
    # startup). Without this we'd wait the full 360s budget on a corpse.
    inspect = run_docker(
        ["inspect", "-f", "{{.State.Status}}", harness_container],
        capture_output=True,
        text=True,
    )
    status = inspect.stdout.strip()
    if status and status != "running":
      _capture_and_fail(f"container exited with status {status!r}")
    try:
      r = subprocess.run(
          [
              "curl",
              "-sf",
              f"http://localhost:{control_port}/_control/health",
          ],
          capture_output=True,
          timeout=3,
      )
      if r.returncode == 0:
        if not harness_definition.requires_isolated_network:
          break
        # The control plane starts in a background thread before uvicorn binds
        # the agent-facing REST app.  A control-health success therefore does
        # not prove that /discover is reachable yet.  The OpenClaw boundary
        # fetches /discover immediately after this loop, so require that exact
        # surface here instead of racing it with the main uvicorn startup.
        discovery = subprocess.run(
            ["curl", "-sf", f"http://localhost:{rest_port}/discover"],
            capture_output=True,
            timeout=3,
        )
        if discovery.returncode == 0:
          break
    except Exception:
      pass
    _time.sleep(3)
  else:
    _capture_and_fail("failed health")

  tqdm.write(f"[Harness] Server ready on :{rest_port}")

  # The bootstrap directory is mounted read-write solely so serve_harness can
  # delete the payload after parsing. Refuse to start the model while any
  # bootstrap file remains reachable inside MultiVerse.
  remaining_bootstrap = [
      path
      for path in (
          runtime_sample_path,
          runtime_control_key_path,
      )
      if path and os.path.exists(path)
  ]
  if remaining_bootstrap:
    _capture_and_fail("did not consume and delete all runtime bootstrap files")
  if not _remove_harness_runtime_bootstrap(runtime_sample_dir):
    _capture_and_fail("could not remove consumed runtime bootstrap directory")

  if openclaw_isolation is not None:
    try:
      openclaw_isolation.start_boundaries(
          rest_port=rest_port,
          gate_control_host_port=gate_control_port,
          cleanup_host_port=cleanup_control_port,
      )
    except BaseException:
      raise

  # Start external agent. On failure, tear down the harness container (so its
  # ports are actually freed) and release the reserved block before re-raising.
  runtime_info = {
      "agent_container": agent_container,
      "opencode_workspace": "",
      "openhands_workspace": "",
      "openclaw_workspace": "",
      "openclaw_logs_dir": "",
      "hermes_profile_dir": "",
      "openclaw_image_id": "",
      "openclaw_log_follower": None,
      "agent_container_id": None,
      "openclaw_session_binding": None,
  }

  def start_opencode_runtime() -> dict:
    return {
        "harness_system_prompt_digest": harness_system_prompt_digest_value,
        "opencode_workspace": _start_opencode(
            system_prompt_suffix=system_prompt_suffix,
            container_name=agent_container,
            port=agent_port,
            mcp_port=mcp_port,
            action_model=harness_model,
            sample_file_path=sample_file_path,
            credential_snapshot=credential_snapshot,
            **(
                {"openrouter_base_url": provider_proxy_base_url}
                if provider_proxy_base_url
                else {}
            ),
            resolved_image_id=(
                _OPENCODE_RUNTIME_IMAGE["image_id"]
                if _OPENCODE_RUNTIME_IMAGE is not None
                else None
            ),
        ),
    }

  def start_openclaw_runtime() -> dict:
    info = _start_openclaw(
        container_name=agent_container,
        port=agent_port,
        rest_port=rest_port,
        action_model=harness_model,
        token=token,
        turn_deadline_seconds=AGENT_TURN_DEADLINE_SECONDS,
        isolation=openclaw_isolation,
        sample_id=sample_id,
        run_id=f"runner-{MULTIVERSE_RUN_PID}",
        credential_snapshot=credential_snapshot,
        **(
            {
                "vllm_base_url": vllm_bridge_relay.api_base,
                "vllm_api_key": vllm_bridge_relay.client_key,
            }
            if vllm_bridge_relay is not None
            else {}
        ),
        **(
            {"openrouter_base_url": provider_proxy_base_url}
            if provider_proxy_base_url
            else {}
        ),
        resolved_image_id=(
            _OPENCLAW_RUNTIME_IMAGES["gateway"]["image_id"]
            if _OPENCLAW_RUNTIME_IMAGES is not None
            else None
        ),
        lifecycle_state=startup_state,
    )
    return {
        "openclaw_workspace": info["workspace"],
        "openclaw_logs_dir": info["logs_dir"],
        "openclaw_log_follower": info.get("log_follower"),
        "openclaw_image_id": info["image_id"],
        "agent_container_id": info["container_id"],
        "openclaw_session_binding": {
            "session_key": info["session_key"],
            "session_id": info["session_id"],
            "transcript_filename": info["transcript_filename"],
        },
    }

  def start_openhands_runtime() -> dict:
    workspace = _start_openhands(mcp_port=mcp_port)
    # OpenHands runs inside the per-sample eval container; unlike the other
    # harnesses, there is no separately-started agent container to capture
    # or remove during harness teardown.
    return {"agent_container": "", "openhands_workspace": workspace}

  def start_hermes_runtime() -> dict:
    return {
        "harness_system_prompt_digest": harness_system_prompt_digest_value,
        "hermes_profile_dir": _start_hermes(
            system_prompt_suffix=system_prompt_suffix,
            container_name=agent_container,
            port=agent_port,
            mcp_port=mcp_port,
            action_model=harness_model,
            self_improving=hermes_self_improving,
            persistent_skills_dir=hermes_persistent_skills,
            sample_file_path=sample_file_path,
            credential_snapshot=credential_snapshot,
            **(
                {"openrouter_base_url": provider_proxy_base_url}
                if provider_proxy_base_url
                else {}
            ),
            resolved_image_id=(
                _HERMES_RUNTIME_IMAGE["image_id"]
                if _HERMES_RUNTIME_IMAGE is not None
                else None
            ),
        ),
    }

  runtime_starters = {
      "opencode": start_opencode_runtime,
      "openclaw": start_openclaw_runtime,
      "openhands": start_openhands_runtime,
      "hermes": start_hermes_runtime,
  }
  try:
    runtime_info.update(runtime_starters[harness_type]())
  except BaseException:
    if openclaw_isolation is None:
      for name in [agent_container, harness_container]:
        run_docker(
            ["rm", "-f", name],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    raise

  return {
      "harness_container": harness_container,
      "harness_type": harness_type,
      "base_port": base_port,
      "rest_port": rest_port,
      "mcp_port": mcp_port,
      "agent_port": agent_port,
      "control_port": control_port,
      "control_token": control_token,
      "token": token,
      "provider_proxy_base_url": provider_proxy_base_url,
      "vllm_bridge_relay": vllm_bridge_relay,
      "openclaw_isolation": openclaw_isolation,
      **runtime_info,
  }


def start_harness_containers(
    sample_file_path: str,
    sample_id: str,
    harness_type: str,
    harness_model: str,
    worker_id: int = 0,
    hermes_self_improving: bool = False,
    hermes_persistent_skills: str = None,
    credential_snapshot: CredentialSnapshot | None = None,
    shutdown_event=None,
) -> dict:
  """Start one harness stack under startup and lifetime resource admission."""
  # This is also called directly by integrations outside the benchmark
  # runner. Vertex AI routing is not supported: reject such routes before
  # acquiring a slot or creating any Docker/filesystem resource.
  validate_vertex_disabled_for_model(harness_model)

  active_lease = None
  base_port = None
  startup_state = {"resource_creation_started": False}
  if harness_type == "openclaw":
    # Do not create a resource that cannot carry a recyclable-PID-safe owner.
    _current_run_label_args()
    # Wait outside the startup pool: queued active stacks must not prevent
    # unrelated harnesses from using the short-lived Docker startup slots.
    active_lease = acquire_openclaw_active_lease(cancel_event=shutdown_event)
    try:
      if shutdown_event is not None and shutdown_event.is_set():
        raise InterruptedError(
            "harness startup cancelled after active admission"
        )
      configure_create_intent_state(
          startup_state,
          active_lease,
          owner_pid=MULTIVERSE_RUN_PID,
          owner_starttime=MULTIVERSE_RUN_STARTTIME,
      )
    except BaseException:
      try:
        active_lease.release()
      except BaseException as release_error:
        logger.error(
            "OpenClaw active admission release failed after reconciliation: %s",
            release_error,
        )
        _RETAINED_OPENCLAW_ACTIVE_LEASES.append(active_lease)
      raise
  try:
    with harness_startup_admission(cancel_event=shutdown_event):
      if shutdown_event is not None and shutdown_event.is_set():
        raise InterruptedError(
            "harness startup cancelled before port allocation"
        )
      base_port = allocate_port_block(7100 + worker_id * PORT_BLOCK_SIZE)
      if harness_type == "openclaw":
        bind_create_intent_port_block(startup_state, base_port)
      info = _start_harness_containers_impl(
          sample_file_path=sample_file_path,
          sample_id=sample_id,
          harness_type=harness_type,
          harness_model=harness_model,
          worker_id=worker_id,
          hermes_self_improving=hermes_self_improving,
          hermes_persistent_skills=hermes_persistent_skills,
          credential_snapshot=credential_snapshot,
          base_port=base_port,
          startup_state=startup_state,
      )
    if active_lease is not None:
      # Winning the lease race is not evidence OpenClaw actually started --
      # _start_harness_containers_impl returning without raising is the real
      # readiness signal the dynamic capacity policy needs (see
      # openclaw_capacity.py).
      try:
        active_lease.mark_ready()
      except (OSError, SetupInfrastructureError) as feedback_error:
        # The active flock is the authoritative safety boundary. Persisted
        # readiness/capacity feedback only permits later growth, so losing it
        # is conservative and must not tear down a stack that already started
        # successfully. Keep this intentionally narrow: programming errors
        # and process-control exceptions still take the normal failure path.
        logger.exception(
            "OpenClaw readiness capacity feedback failed: %s",
            feedback_error,
        )
      info["openclaw_active_lease"] = active_lease
      info["openclaw_active_slot"] = active_lease.slot_index
      info["openclaw_active_wait_seconds"] = active_lease.waited_seconds
    return info
  except BaseException as startup_error:
    cleanup_proven = True
    if harness_type == "openclaw":
      if active_lease is not None:
        # Only a classified error_kind is meaningful capacity evidence (see
        # BACKOFF_ERROR_KINDS) -- an ordinary bug or a bad model name is not
        # a host-capacity signal, and report_startup_failure() ignores
        # anything not in that set.
        error_kind = getattr(startup_error, "error_kind", None)
        if isinstance(error_kind, str):
          try:
            active_lease.report_startup_failure(error_kind)
          except BaseException as feedback_error:
            # Capacity feedback is advisory bookkeeping. A disk/state error
            # here must neither replace the causal startup exception nor jump
            # over the exact resource-cleanup, port, and lease disposition
            # below.
            logger.exception(
                "OpenClaw capacity feedback failed after startup error: %s",
                feedback_error,
            )
      try:
        cleanup_proven = _cleanup_failed_openclaw_startup(startup_state)
      except BaseException as cleanup_error:
        # Last-resort containment: even a bug in the non-throwing proof helper
        # may not replace the causal startup exception or release admission.
        logger.exception(
            "Unexpected OpenClaw startup cleanup proof failure: %s",
            cleanup_error,
        )
        cleanup_proven = False
    if base_port is not None and cleanup_proven:
      try:
        release_port_block(base_port)
      except BaseException as release_error:
        # Preserve the startup exception.  A failed release intentionally
        # leaves the owner-token reservation in place until process exit or
        # dead-owner reconciliation.
        logger.error(
            "Port reservation release failed after harness startup: %s",
            release_error,
        )
    if active_lease is not None:
      durable_quarantine_proven = bool(
          not cleanup_proven
          and startup_state.get(
              "openclaw_cleanup_without_pending_uncertainty_proven"
          )
          and durable_create_quarantine_is_published(startup_state)
      )
      if durable_quarantine_proven:
        logger.warning(
            "OpenClaw ambiguous create is protected by a durable slot and "
            "port quarantine; releasing the active flock for reconciliation"
        )
      if cleanup_proven or durable_quarantine_proven:
        try:
          active_lease.release()
        except BaseException as release_error:
          logger.error(
              "OpenClaw active admission release failed after startup: %s",
              release_error,
          )
          _RETAINED_OPENCLAW_ACTIVE_LEASES.append(active_lease)
      else:
        logger.error(
            "OpenClaw startup cleanup was not proven; retaining active slot "
            "and port reservation until this runner exits"
        )
        _RETAINED_OPENCLAW_ACTIVE_LEASES.append(active_lease)
      if not cleanup_proven:
        # Preserve the causal startup/cancellation exception, but attach one
        # explicit runner-facing cleanup record. During cooperative shutdown
        # the worker copies this into the durable interrupted gate instead of
        # claiming cleanup was complete merely because the original exception
        # was re-raised.
        startup_error.shutdown_cleanup_failure = (
            "openclaw_startup_cleanup",
            RuntimeError(
                "OpenClaw startup resource absence was not proven"
                + (
                    "; durable slot/port quarantine was published"
                    if durable_quarantine_proven
                    else "; active slot and port reservation were retained"
                )
            ),
        )
    raise


def build_harness_eval_runtime(
    harness_info: dict,
    *,
    action_model: str,
    sample_id: str,
    hermes_self_improving: bool,
    credential_snapshot: CredentialSnapshot | None,
    worker_id: int | None = None,
) -> tuple[dict[str, str], list[str] | None]:
  """Build the evaluator-side environment and mounts for one harness.

  ``worker_id`` spreads evaluator-side action-model lanes (OpenHands) across
  the frozen key pool; harnesses that call the model through the host proxy
  keep rotating in-process and ignore it.
  """
  harness_type = harness_info["harness_type"]
  definition = get_harness_definition(harness_type)
  environment = {
      "HARNESS_TYPE": harness_type,
      "MULTIVERSE_API_VERSION": get_api_version(),
      "HARNESS_REST_URL": f"http://localhost:{harness_info['rest_port']}",
      "HARNESS_CONTROL_URL": f"http://localhost:{harness_info['control_port']}",
      "CONTROL_TOKEN": harness_info["control_token"],
      "HARNESS_TOKEN": harness_info["token"],
      "MULTIVERSE_DEVELOPER_INSTRUCTION_CHANNEL": (
          definition.developer_instruction_channel
      ),
  }
  # EndUserHarnessAgent recomputes this digest and fails closed on a mismatch, or on
  # its absence, which is the silent-drop case.
  harness_system_prompt_digest_value = str(
      harness_info.get("harness_system_prompt_digest") or ""
  )
  if harness_system_prompt_digest_value:
    if (
        re.fullmatch(r"[0-9a-f]{64}", harness_system_prompt_digest_value)
        is None
    ):
      raise RuntimeError("harness system prompt digest is malformed")
    environment["MULTIVERSE_HARNESS_SYSTEM_PROMPT_DIGEST"] = (
        harness_system_prompt_digest_value
    )
  provider_proxy_base_url = harness_info.get("provider_proxy_base_url") or ""
  if definition.action_runs_in_evaluator:
    environment.update(
        build_openhands_eval_environment(
            action_model=action_model,
            mcp_port=harness_info["mcp_port"],
            credential_snapshot=credential_snapshot,
            key_index=worker_id,
            **(
                {"openrouter_base_url": provider_proxy_base_url}
                if provider_proxy_base_url
                else {}
            ),
        )
    )
  else:
    environment["HARNESS_URL"] = (
        f"http://localhost:{harness_info['agent_port']}"
    )
    environment["HARNESS_CONTAINER"] = harness_info["agent_container"]
    if definition.supports_self_improving:
      environment["HERMES_SELF_IMPROVING"] = (
          "true" if hermes_self_improving else "false"
      )

  if not definition.requires_isolated_network:
    return environment, None

  isolation = harness_info.get("openclaw_isolation")
  if isolation is None:
    raise RuntimeError("OpenClaw isolation was not initialized")
  environment.update(isolation.evaluator_security_environment())
  side_effect_digest = isolation.side_effect_policy_digest
  if re.fullmatch(r"[0-9a-f]{64}", str(side_effect_digest or "")) is None:
    raise RuntimeError("OpenClaw side-effect policy identity is unavailable")
  environment.update({
      "OPENCLAW_SIDE_EFFECT_POLICY_DIGEST": side_effect_digest,
  })
  session_binding = harness_info.get("openclaw_session_binding")
  if not isinstance(session_binding, dict) or set(session_binding) != {
      "session_key",
      "session_id",
      "transcript_filename",
  }:
    raise RuntimeError("OpenClaw session binding was not initialized")
  environment.update({
      "OPENCLAW_SESSION_KEY": session_binding["session_key"],
      "OPENCLAW_SESSION_ID": session_binding["session_id"],
      "OPENCLAW_TRANSCRIPT_FILENAME": session_binding["transcript_filename"],
      "OPENCLAW_RUN_ID": f"runner-{MULTIVERSE_RUN_PID}",
      "OPENCLAW_SAMPLE_ID": sample_id,
  })
  volumes = [isolation.evaluator_key_mount]

  # Mount only the transcript and gateway-log directories. OpenClaw chmods
  # its config root to 0700, so mounting the root would make these paths
  # unreadable to the evaluator's distinct uid.
  openclaw_workspace = harness_info.get("openclaw_workspace") or ""
  if openclaw_workspace:
    host_config_dir = os.path.join(openclaw_workspace, "config")
    host_logs_dir = harness_info.get("openclaw_logs_dir") or ""
    if not host_logs_dir:
      raise RuntimeError("OpenClaw runner-owned logs directory is missing")
    volumes.extend([
        (
            f"{os.path.join(host_config_dir, 'agents', 'main', 'sessions')}"
            ":/openclaw-sessions:ro"
        ),
        f"{host_logs_dir}:/openclaw-logs:ro",
    ])
    environment["OPENCLAW_SESSIONS_DIR"] = "/openclaw-sessions"
    environment["OPENCLAW_LOGS_DIR"] = "/openclaw-logs"
  return environment, volumes


_HARNESS_WORKSPACE_PREFIXES = {
    "opencode_workspace": "opencode-harness-",
    "openclaw_workspace": "openclaw-harness-",
    "openhands_workspace": "openhands-harness-",
    "hermes_profile_dir": "hermes-harness-",
}

_HARNESS_WORKSPACE_KINDS = {
    "opencode_workspace": "opencode_workspace",
    "openclaw_workspace": "openclaw_workspace",
    "openhands_workspace": "openhands_workspace",
    "hermes_profile_dir": "hermes_profile",
}


def _prepare_orphan_workspace_deletion(record: dict, workspace: Path) -> None:
  """Restore host ownership; runs only after orphan container removal."""
  image_id = record.get("cleanup_image_id") or ""
  if record.get("kind") in {"hermes_profile", "hermes_curator_profile"}:
    if image_id:
      _normalize_hermes_profile_ownership(
          str(workspace), image_id=image_id, managed_record_verified=True
      )
  elif record.get("kind") == "openclaw_workspace" and image_id:
    _normalize_openclaw_workspace_ownership(
        str(workspace), image_id=image_id, managed_record_verified=True
    )


def _remove_captured_harness_workspace(
    workspace: str, *, expected_prefix: str
) -> None:
  """Remove one runner-created harness tempdir, never an arbitrary path."""
  if not workspace:
    return
  expected_kind = next(
      (
          _HARNESS_WORKSPACE_KINDS[key]
          for key, prefix in _HARNESS_WORKSPACE_PREFIXES.items()
          if prefix == expected_prefix
      ),
      None,
  )
  if expected_kind is None:
    raise RuntimeError("unknown harness workspace cleanup prefix")
  if remove_managed_workspace(workspace, expected_kind=expected_kind):
    return
  if not os.path.lexists(workspace):
    return
  target = Path(workspace)
  temp_root = Path(tempfile.gettempdir()).resolve()
  if (
      target.is_symlink()
      or target.parent.resolve() != temp_root
      or not target.name.startswith(expected_prefix)
  ):
    raise RuntimeError("refusing to remove an unowned harness workspace")
  shutil.rmtree(target)


def _normalize_hermes_profile_ownership(
    workspace: str, *, image_id: str, managed_record_verified: bool = False
) -> None:
  """Make one disposable Hermes profile removable by the host user.

  Hermes runs as root and creates private 0700 subdirectories.  The original
  container is removed before this helper runs, so a nested persistent skills
  bind mount is absent: only the captured per-sample profile is mounted
  here.  Reuse the agent container's immutable image ID, disable its
  network, and expose no other host path.
  """
  if not workspace or not os.path.lexists(workspace):
    return
  target = Path(workspace)
  temp_root = Path(tempfile.gettempdir()).resolve()
  managed_kind = (
      "hermes_profile"
      if managed_record_verified
      else managed_workspace_kind(workspace)
  )
  if managed_kind not in {"hermes_profile", "hermes_curator_profile"} and (
      target.is_symlink()
      or target.parent.resolve() != temp_root
      or not target.name.startswith(
          _HARNESS_WORKSPACE_PREFIXES["hermes_profile_dir"]
      )
  ):
    raise RuntimeError("refusing to normalize an unowned Hermes profile")
  if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id or ""):
    raise RuntimeError("Hermes cleanup image is not an immutable image ID")
  run_docker(
      [
          "run",
          "--rm",
          "--network",
          "none",
          "--user",
          "0:0",
          "--mount",
          f"type=bind,src={target},dst=/multiverse-hermes-cleanup",
          "--entrypoint",
          "/bin/chown",
          image_id,
          "-R",
          f"{os.getuid()}:{os.getgid()}",
          "/multiverse-hermes-cleanup",
      ],
      check=True,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=120,
  )


def _normalize_openclaw_workspace_ownership(
    workspace: str, *, image_id: str, managed_record_verified: bool = False
) -> None:
  """Make one disposable OpenClaw workspace removable by the host user.

  The gateway runs as uid 1000 and can make its config tree private. The
  gateway container is removed before this helper runs, so bind only the
  exact captured per-sample workspace into its immutable image, with no
  network, and restore ownership to the runner uid/gid before deletion.
  """
  if not workspace or not os.path.lexists(workspace):
    return
  target = Path(workspace)
  temp_root = Path(tempfile.gettempdir()).resolve()
  managed_kind = (
      "openclaw_workspace"
      if managed_record_verified
      else managed_workspace_kind(workspace)
  )
  if managed_kind != "openclaw_workspace" and (
      target.is_symlink()
      or target.parent.resolve() != temp_root
      or not target.name.startswith(
          _HARNESS_WORKSPACE_PREFIXES["openclaw_workspace"]
      )
  ):
    raise RuntimeError("refusing to normalize an unowned OpenClaw workspace")
  if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id or ""):
    raise RuntimeError("OpenClaw cleanup image is not an immutable image ID")
  run_docker(
      [
          "run",
          "--rm",
          "--network",
          "none",
          "--user",
          "0:0",
          "--mount",
          f"type=bind,src={target},dst=/multiverse-openclaw-cleanup",
          "--entrypoint",
          "/bin/chown",
          image_id,
          "-R",
          f"{os.getuid()}:{os.getgid()}",
          "/multiverse-openclaw-cleanup",
      ],
      check=True,
      stdout=subprocess.DEVNULL,
      stderr=subprocess.DEVNULL,
      timeout=120,
  )


def _openclaw_cleanup_resources(harness_info: dict) -> list[dict]:
  """Return exact names and captured IDs for durable normal teardown."""
  resources = []
  seen = set()

  def add(resource_type, name, labels, identity=None):
    if (
        not isinstance(name, str)
        or not name
        or not isinstance(labels, dict)
        or not labels
        or (resource_type, name) in seen
    ):
      return
    item = {
        "resource_type": resource_type,
        "name": name,
        "labels": labels,
    }
    if (
        resource_type in {"container", "network"}
        and isinstance(identity, str)
        and re.fullmatch(r"[0-9a-f]{64}", identity)
    ):
      item["identity"] = identity
    resources.append(item)
    seen.add((resource_type, name))

  owner_labels = _current_run_owner_labels()
  add(
      "container",
      harness_info.get("harness_container"),
      owner_labels,
      harness_info.get("harness_container_id"),
  )
  add(
      "container",
      harness_info.get("agent_container"),
      owner_labels,
      harness_info.get("agent_container_id"),
  )
  isolation = harness_info.get("openclaw_isolation")
  if isolation is not None:
    labels = getattr(isolation, "expected_owner_labels", None)
    if isinstance(labels, dict):
      for name_attribute, id_attribute in (
          ("rest_gate_container", "rest_gate_container_id"),
          ("ssh_forwarder_container", "ssh_forwarder_container_id"),
          ("cleanup_forwarder_container", "cleanup_forwarder_container_id"),
          ("sandbox_container", "sandbox_container_id"),
      ):
        add(
            "container",
            getattr(isolation, name_attribute, None),
            labels,
            getattr(isolation, id_attribute, None),
        )
      for name_attribute, id_attribute in (
          ("trusted_network", "trusted_network_id"),
          ("sandbox_network", "sandbox_network_id"),
      ):
        add(
            "network",
            getattr(isolation, name_attribute, None),
            labels,
            getattr(isolation, id_attribute, None),
        )
      volume_labels = dict(labels)
      volume_owner = getattr(isolation, "agent_file_volume_owner", None)
      if isinstance(volume_owner, str) and volume_owner:
        volume_labels["io.multiverse.openclaw.file-volume-owner"] = volume_owner
      add(
          "volume",
          getattr(isolation, "agent_file_volume", None),
          volume_labels,
      )
  return resources


def stop_harness_containers(
    harness_info: dict,
    log_dir: str = "",
    sample_id: str = "",
):
  """Stop harness server and external agent containers.

  Before removing each container, capture its full stdout+stderr via
  `docker logs` and write it under `<log_dir>/<sample_id>__<container>.log`.
  This makes per-sample postmortem possible without re-running — the
  hermes internal trace (tool_search loop, Gemini API call latencies)
  is otherwise lost the moment we `docker rm -f`.
  """
  harness_type = harness_info.get("harness_type")
  harness_definition = (
      get_harness_definition(harness_type) if harness_type else None
  )
  # Stop the OpenClaw gateway-log follower first (it self-exits when the
  # --rm container is removed below, but terminate explicitly to be tidy).
  follower = harness_info.get("openclaw_log_follower")
  cleanup_error: Exception | None = None
  cleanup_control_error: BaseException | None = None

  def capture_cleanup_error(error: BaseException) -> None:
    """Keep first ordinary and first control failures on separate tracks."""
    nonlocal cleanup_error, cleanup_control_error
    if isinstance(error, Exception):
      if cleanup_error is None:
        cleanup_error = error
    elif cleanup_control_error is None:
      cleanup_control_error = error

  openclaw_isolation = harness_info.get("openclaw_isolation")
  active_lease = harness_info.get("openclaw_active_lease")
  base_port = harness_info.get("base_port")
  openclaw_runtime = bool(
      harness_type == "openclaw"
      or openclaw_isolation is not None
      or active_lease is not None
  )
  cleanup_quarantine: dict = {}
  cleanup_deadline = time.monotonic() + _OPENCLAW_CLEANUP_DEADLINE_SECONDS
  if follower is not None:
    try:
      follower.terminate()
      follower.wait(timeout=5)
    except subprocess.TimeoutExpired:
      try:
        follower.kill()
        follower.wait(timeout=5)
      except BaseException as exc:
        capture_cleanup_error(exc)
    except BaseException as exc:
      capture_cleanup_error(exc)
  lease_directory = getattr(active_lease, "directory", None)
  lease_slot = getattr(active_lease, "slot_index", None)
  if (
      openclaw_runtime
      and isinstance(base_port, int)
      and not isinstance(base_port, bool)
      and isinstance(lease_directory, str)
      and isinstance(lease_slot, int)
      and not isinstance(lease_slot, bool)
  ):
    try:
      begin_cleanup_quarantine(
          cleanup_quarantine,
          directory=lease_directory,
          slot_index=lease_slot,
          base_port=base_port,
          resources=_openclaw_cleanup_resources(harness_info),
          deadline=cleanup_deadline,
      )
    except BaseException as exc:
      # Continue every captured removal. If the guard landed but its record did
      # not, the port remains fail-closed for explicit operator recovery.
      capture_cleanup_error(exc)
  openclaw_resources_removed = True
  relay = harness_info.get("vllm_bridge_relay")
  if relay is not None:
    try:
      relay.close()
    except BaseException as exc:
      capture_cleanup_error(exc)
      openclaw_resources_removed = False
  openclaw_container_targets: list[str] = []
  hermes_cleanup_image = ""
  for key in ["agent_container", "harness_container"]:
    name = harness_info.get(key)
    if not name:
      continue
    target = (
        harness_info.get("agent_container_id")
        if key == "agent_container"
        else None
    ) or name
    if harness_type == "openclaw" or openclaw_isolation is not None:
      openclaw_container_targets.append(target)
    if (
        key == "agent_container"
        and harness_definition is not None
        and harness_definition.supports_self_improving
        and harness_info.get("hermes_profile_dir")
    ):
      try:
        inspected = run_docker(
            ["inspect", "-f", "{{.Image}}", target],
            check=True,
            capture_output=True,
            text=True,
            timeout=30,
        )
        hermes_cleanup_image = inspected.stdout.strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", hermes_cleanup_image):
          raise RuntimeError("container reported a non-immutable image ID")
      except BaseException as exc:  # still remove captured resources
        capture_cleanup_error(exc)
    if log_dir and sample_id:
      try:
        out_path = os.path.join(log_dir, f"{sample_id}__{name}.log")
        with open(out_path, "wb") as fh:
          run_docker(
              ["logs", target],
              stdout=fh,
              stderr=subprocess.STDOUT,
          )
      except BaseException as exc:
        # Ordinary diagnostics remain best-effort, but never swallow a control
        # exception such as Ctrl-C; report it after exhaustive cleanup.
        if not isinstance(exc, Exception):
          capture_cleanup_error(exc)
      # OpenClaw is the one harness whose gateway zeroes usage in the
      # chat-completions bridge, so per-message usage (incl. thinking) is
      # only recorded in its internal session store. Copy it out before the
      # container is removed.
      is_openclaw_agent = (
          harness_definition.requires_isolated_network
          if harness_definition is not None
          else "openclaw" in name
      )
      if key == "agent_container" and is_openclaw_agent:
        try:
          # Stream the opaque archive into a runner-owned file. A privileged
          # Docker CLI extracting directly into the private stage creates
          # foreign-owned directories and breaks its ownership-checked cleanup.
          # Keeping the archive intact also avoids extracting model-controlled
          # paths or links on the host. Named per container like the logs
          # above: one run executes every model for a sample, so a
          # sample-only name was overwritten by whichever model finished last.
          archive_path = os.path.join(
              log_dir, f"{sample_id}__{name}__openclaw_sessions.tar"
          )
          with open(archive_path, "wb") as archive:
            run_docker(
                ["cp", f"{target}:/home/node/.openclaw/agents", "-"],
                stdout=archive,
                stderr=subprocess.DEVNULL,
                check=True,
            )
        except BaseException as exc:
          if not isinstance(exc, Exception):
            capture_cleanup_error(exc)
    try:
      run_docker(
          ["rm", "-f", target],
          check=True,
          stdout=subprocess.DEVNULL,
          stderr=subprocess.DEVNULL,
      )
    except BaseException as exc:  # finish captured-resource cleanup
      if harness_type == "openclaw" or openclaw_isolation is not None:
        openclaw_resources_removed = False
      capture_cleanup_error(exc)
    if key == "agent_container" and openclaw_isolation is not None:
      # With the credentialed gateway gone, no new SSH command can start.
      # Revoke/sweep/seal again as a teardown backstop for setup failures and
      # interrupted evaluator processes; successful inference already sealed
      # through the evaluator-side terminal barrier.
      try:
        openclaw_isolation.quiesce_and_seal()
      except BaseException as exc:  # cleanup must remain exhaustive
        capture_cleanup_error(exc)
  if openclaw_isolation is not None:
    try:
      openclaw_isolation.cleanup()
    except BaseException as exc:  # still release the port block
      openclaw_resources_removed = False
      capture_cleanup_error(exc)
  # A successful `docker rm` response is not itself an absence proof.  Inspect
  # every exact captured OpenClaw container after all removal attempts before
  # allowing its host-wide active slot to become reusable.
  for target in openclaw_container_targets:
    try:
      absent = _verify_resource_absent("container", target)
    except BaseException as exc:
      absent = False
      capture_cleanup_error(exc)
    if not absent:
      openclaw_resources_removed = False
      capture_cleanup_error(
          RuntimeError(f"OpenClaw container absence is unproven: {target}")
      )
  hermes_profile = harness_info.get("hermes_profile_dir") or ""
  if (
      hermes_profile
      and hermes_cleanup_image
      and os.path.lexists(hermes_profile)
  ):
    try:
      _normalize_hermes_profile_ownership(
          hermes_profile, image_id=hermes_cleanup_image
      )
    except BaseException as exc:  # still attempt path removal below
      capture_cleanup_error(exc)
  openclaw_workspace = harness_info.get("openclaw_workspace") or ""
  openclaw_cleanup_image = harness_info.get("openclaw_image_id") or ""
  if (
      openclaw_workspace
      and openclaw_cleanup_image
      and os.path.lexists(openclaw_workspace)
  ):
    try:
      _normalize_openclaw_workspace_ownership(
          openclaw_workspace, image_id=openclaw_cleanup_image
      )
    except BaseException as exc:  # still attempt path removal below
      capture_cleanup_error(exc)
  # Model-controlled host workspaces are retained only long enough to copy
  # the required container/session logs above. Remove each exact path that
  # this runner captured; never rediscover cleanup targets with a glob.
  for key, expected_prefix in _HARNESS_WORKSPACE_PREFIXES.items():
    workspace = harness_info.get(key) or ""
    try:
      _remove_captured_harness_workspace(
          workspace, expected_prefix=expected_prefix
      )
    except BaseException as exc:  # finish remaining cleanup first
      capture_cleanup_error(exc)
  cleanup_quarantine_retired = False
  if openclaw_resources_removed and (
      cleanup_quarantine.get("record_published")
      or cleanup_quarantine.get("guard_published")
  ):
    try:
      complete_cleanup_quarantine(cleanup_quarantine, deadline=cleanup_deadline)
      cleanup_quarantine_retired = True
    except BaseException as exc:
      capture_cleanup_error(exc)
  durable_cleanup_transfer = False
  if not openclaw_resources_removed:
    try:
      durable_cleanup_transfer = cleanup_quarantine_is_published(
          cleanup_quarantine, deadline=cleanup_deadline
      )
    except BaseException as exc:
      # Continue through lease retention, then prefer the first recorded
      # control exception over any ordinary cleanup failure.
      capture_cleanup_error(exc)
  if durable_cleanup_transfer:
    try:
      relinquish_port_block_cleanup_guard(
          cleanup_quarantine["base_port"],
          cleanup_quarantine["slot_index"],
          cleanup_quarantine["quarantine_id"],
          deadline=cleanup_deadline,
      )
    except BaseException as exc:
      # Keep the active lease when the process cannot prove it transferred its
      # local port ownership to the exact durable guard.
      durable_cleanup_transfer = False
      capture_cleanup_error(exc)
  # Reuse an OpenClaw block only after both resource absence and durable-guard
  # retirement are proven. Other harnesses preserve their existing behavior.
  port_can_release = bool(
      base_port is not None
      and (
          not openclaw_runtime
          or (
              openclaw_resources_removed
              and not cleanup_quarantine_retired
              and not cleanup_quarantine.get("guard_published")
          )
      )
  )
  if port_can_release:
    try:
      release_port_block(base_port)
    except BaseException as exc:  # report after all attempts finish
      capture_cleanup_error(exc)
  if active_lease is not None:
    if openclaw_resources_removed or durable_cleanup_transfer:
      try:
        active_lease.release()
      except BaseException as exc:  # report after all cleanup attempts
        if active_lease not in _RETAINED_OPENCLAW_ACTIVE_LEASES:
          _RETAINED_OPENCLAW_ACTIVE_LEASES.append(active_lease)
        capture_cleanup_error(exc)
    else:
      if active_lease not in _RETAINED_OPENCLAW_ACTIVE_LEASES:
        _RETAINED_OPENCLAW_ACTIVE_LEASES.append(active_lease)
  if cleanup_control_error is not None:
    raise cleanup_control_error
  if cleanup_error is not None:
    raise RuntimeError(
        "one or more captured harness resources failed to clean up"
    ) from cleanup_error
  tqdm.write(f"[Harness] Containers stopped")


__all__ = [
    "MULTIVERSE_RUN_LABEL",
    "MULTIVERSE_RUN_PID",
    "build_harness_eval_runtime",
    "cleanup_orphan_containers",
    "configure_runtime_images",
    "current_run_label_args",
    "runtime_image_metadata",
    "start_harness_containers",
    "stop_harness_containers",
]
