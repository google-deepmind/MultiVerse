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

"""Evaluation runner: schedules tasks, runs workers, publishes results."""

import argparse
from dataclasses import fields
from dataclasses import replace
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
from queue import Queue
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import uuid

from multiverse_cli.release import DEFAULT_USER_SIMULATOR_MODEL
from multiverse_cli.release import DEFAULT_VERIFIER_MODEL
from multiverse_cli.release import get_api_version
from multiverse_cli.release import normalize_api_version
from multiverse_cli.release import validate_image_api_identity
from multiverse_cli.runtime import eval_name_part
from multiverse_cli.runtime import generated_eval_name
from multiverse_cli.runtime import resolve_docker_image_id as _resolve_docker_image_id
from tqdm import tqdm

from multiverse.benchmark import tasks as sample_extraction
from multiverse.benchmark.docker import run_docker
from multiverse.benchmark.endpoint_watch import endpoint_unreachable_message
from multiverse.benchmark.endpoint_watch import MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE
from multiverse.benchmark.endpoint_watch import ModelEndpointWatch
from multiverse.benchmark.eval_lock import acquire_eval_run_lock
from multiverse.benchmark.eval_lock import EvalAlreadyRunningError
from multiverse.benchmark.eval_lock import release_eval_run_lock
from multiverse.benchmark.progress_events import ProgressEvents
from multiverse.benchmark.run_plan import RunPlan
from multiverse.benchmark.scheduler import build_schedule
from multiverse.benchmark.worker import run_task_worker
from multiverse.benchmark.worker import WorkerOutcome
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import LOGS_DIR
from multiverse.config import MAX_MODEL_CALLS_ALLOWED
from multiverse.config import OUTPUT_DIR
from multiverse.config import PROJECT_ROOT
from multiverse.config import RESULTS_DIR
from multiverse.config import RUN_TIMESTAMP
from multiverse.config import SAMPLES_DIR
from multiverse.credentials.environment import EnvConfig
from multiverse.credentials.views import create_credential_snapshot
from multiverse.credentials.views import credential_snapshot_scope
from multiverse.credentials.views import CredentialSnapshot
from multiverse.credentials.views import install_credential_snapshot
from multiverse.credentials.views import local_vllm_api_base
from multiverse.exceptions import SetupInfrastructureError
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_PLACEMENT_USER
from multiverse.harnesses.common.lifecycle import cleanup_orphan_containers
from multiverse.harnesses.common.lifecycle import configure_runtime_images
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_LABEL
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_NONCE
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_OWNER_VERSION
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_PID
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_STARTTIME
from multiverse.harnesses.common.lifecycle import runtime_image_metadata
from multiverse.harnesses.common.registry import END_USER_HARNESS_NAMES
from multiverse.harnesses.common.startup_admission import admission_policy_metadata
from multiverse.model_registry.model_config import canonical_model_name
from multiverse.model_registry.model_config import capture_model_catalog_snapshot
from multiverse.model_registry.model_config import get_model_api_key
from multiverse.model_registry.model_config import get_model_configuration
from multiverse.model_registry.model_config import MODEL_CATALOG_SNAPSHOT_ENV
from multiverse.model_registry.model_config import ModelInfo
from multiverse.model_registry.model_config import validate_vllm_selection
from multiverse.model_registry.model_config import VLLM_PROFILE_ENV
from multiverse.results.accounting import finalize_outcome_accounting as _finalize_outcome_accounting
from multiverse.results.accounting import scheduled_case_outcome as _scheduled_case_outcome
from multiverse.results.accounting import write_interrupted_outcome_accounting as _write_interrupted_outcome_accounting
from multiverse.results.accounting import write_outcome_accounting as _write_outcome_accounting
from multiverse.results.accounting import write_pending_outcome_accounting as _write_pending_outcome_accounting
from multiverse.results.csv_report import generate_csv_for_pending_gate as _generate_csv_for_pending_gate
from multiverse.results.inference_identity import get_scoring_identity
from multiverse.results.inference_identity import INFERENCE_IDENTITY_SCHEMA_VERSION
from multiverse.results.inference_identity import read_inference_identity
from multiverse.results.inference_identity import read_scoring_identity
from multiverse.results.inference_identity import sample_input_digests
from multiverse.results.inference_identity import SCORING_IDENTITY_SCHEMA_VERSION
from multiverse.results.metadata import git_head_info as _git_head_info
from multiverse.results.metadata import load_run_snapshots as _load_run_snapshots
from multiverse.results.metadata import run_snapshot_path as _run_snapshot_path
from multiverse.results.metadata import update_run_snapshot as _update_run_snapshot
from multiverse.results.paths import clean_sample_id
from multiverse.results.paths import latest_results_in_dir
from multiverse.results.publication import finalize_staged_tasks as _finalize_staged_tasks
from multiverse.results.run_layout import check_evaluation_model
from multiverse.results.run_layout import check_run_folder_is_free
from multiverse.results.run_layout import run_model
from multiverse.results.run_layout import RunFolderConflictError
from multiverse.results.scoring_failure import PUBLISHED_INFERENCE_ONLY_STATUS
from multiverse.results.skip_report import write_skip_report
from multiverse.results.summary import summarize_results_from_csv
from multiverse.utils.model_utils import make_openrouter_provider_routing
from multiverse.utils.secure_output import redact_credential_text
from multiverse.utils.utc_time import utc_now
from multiverse.utils.utc_time import utc_timestamp
from multiverse.verification.scoring import scoring_semantics_identity
from multiverse.verification.scoring import validate_scoring_stamp
from multiverse.vllm_deployment.benchmark_preflight import DEPLOYMENT_REPORT_ENV
from multiverse.vllm_deployment.benchmark_preflight import preflight_selected_vllm
from multiverse.vllm_deployment.report import DeploymentReport

env_path = Path(os.environ.get("MULTIVERSE_ENV_FILE") or PROJECT_ROOT / ".env")
EnvConfig.load(env_path)

# Tasks that run at once unless `--max_concurrency` says otherwise.
DEFAULT_MAX_CONCURRENCY = 4
_DOCKER_IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_MAX_CURATOR_GATE_REASON_BYTES = 2048
_MAX_SHUTDOWN_CLEANUP_REASON_BYTES = 2048
_MISSING_TQDM_WRITE_DESCRIPTOR = object()
_ACTIVE_INTERRUPT_FINISHER = None
_EVAL_RUN_LOCK_FD = None
_TERMINATION_LATCHED = False
_TERMINATION_SIGNAL = None
_LAUNCHER_WATCHDOG_FD_ENV = "MULTIVERSE_LAUNCHER_WATCHDOG_FD"
_RUNTIME_BUILD_ATTESTATION_FD_ENV = "MULTIVERSE_RUNTIME_BUILD_ATTESTATION_FD"
_MAX_RUNTIME_BUILD_ATTESTATION_BYTES = 4096


def _install_latched_termination_handlers() -> None:
  """Turn the first forwarded termination into cooperative cancellation."""
  global _TERMINATION_LATCHED, _TERMINATION_SIGNAL
  _TERMINATION_LATCHED = False
  _TERMINATION_SIGNAL = None

  def handle_termination(signum, _frame):
    global _TERMINATION_LATCHED, _TERMINATION_SIGNAL
    if _TERMINATION_LATCHED:
      return
    _TERMINATION_LATCHED = True
    _TERMINATION_SIGNAL = signum
    raise KeyboardInterrupt

  for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
    signal.signal(signum, handle_termination)


def _termination_exit_code() -> int:
  """Return the conventional status for the initiating termination signal."""
  return 128 + (_TERMINATION_SIGNAL or signal.SIGINT)


def _start_launcher_watchdog_from_environment() -> threading.Thread | None:
  """Interrupt this runner if its detached CLI launcher disappears."""
  raw_descriptor = os.environ.pop(_LAUNCHER_WATCHDOG_FD_ENV, None)
  if raw_descriptor is None:
    return None
  try:
    descriptor = int(raw_descriptor)
    if descriptor < 0:
      raise ValueError
    os.fstat(descriptor)
  except (OSError, TypeError, ValueError) as error:
    raise RuntimeError("invalid launcher watchdog descriptor") from error

  def watch_launcher() -> None:
    try:
      while os.read(descriptor, 1):
        pass
    except OSError:
      pass
    finally:
      try:
        os.close(descriptor)
      except OSError:
        pass
    os.kill(os.getpid(), signal.SIGINT)

  thread = threading.Thread(
      target=watch_launcher,
      name="multiverse-launcher-watchdog",
      daemon=True,
  )
  thread.start()
  return thread


def _consume_runtime_build_attestation_from_environment() -> (
    tuple[dict | None, str]
):
  """Consume the CLI's same-invocation build record from an anonymous pipe.

  A Docker label is inherited by derived images and therefore cannot prove who
  built the final image. ``multiverse eval`` already owns the builds and their exact
  ``--iidfile`` results, so it hands those IDs to this child through a private
  close-on-exec descriptor. The pipe is audit evidence rather than a run gate.
  Direct-runner and prebuilt-image workflows remain fully runnable when it is
  absent; their strict release-provenance field is simply left unattested.
  """
  raw_descriptor = os.environ.pop(_RUNTIME_BUILD_ATTESTATION_FD_ENV, None)
  if raw_descriptor is None:
    return None, "same_invocation_build_record_missing"
  descriptor = -1
  try:
    descriptor = int(raw_descriptor)
    if descriptor < 0:
      raise ValueError
    descriptor_stat = os.fstat(descriptor)
    if not stat.S_ISFIFO(descriptor_stat.st_mode):
      return None, "same_invocation_build_record_not_pipe"
    chunks = []
    total = 0
    while True:
      chunk = os.read(
          descriptor, _MAX_RUNTIME_BUILD_ATTESTATION_BYTES + 1 - total
      )
      if not chunk:
        break
      chunks.append(chunk)
      total += len(chunk)
      if total > _MAX_RUNTIME_BUILD_ATTESTATION_BYTES:
        return None, "same_invocation_build_record_too_large"
    payload = json.loads(b"".join(chunks).decode("ascii"))
  except (
      OSError,
      TypeError,
      ValueError,
      UnicodeDecodeError,
      json.JSONDecodeError,
  ):
    return None, "same_invocation_build_record_invalid"
  finally:
    if descriptor >= 0:
      try:
        os.close(descriptor)
      except OSError:
        pass
  if not isinstance(payload, dict) or set(payload) != {
      "schema_version",
      "evaluation_runtime_image_id",
      "harness_server_runtime_image_id",
      "cli_built_runtime_image_ids",
  }:
    return None, "same_invocation_build_record_invalid"
  if payload.get("schema_version") != 1 or not _DOCKER_IMAGE_ID_RE.fullmatch(
      str(payload.get("evaluation_runtime_image_id") or "")
  ):
    return None, "same_invocation_build_record_invalid"
  harness_image_id = payload.get("harness_server_runtime_image_id")
  if harness_image_id is not None and not _DOCKER_IMAGE_ID_RE.fullmatch(
      str(harness_image_id)
  ):
    return None, "same_invocation_build_record_invalid"
  cli_built_runtime_images = payload.get("cli_built_runtime_image_ids")
  if not isinstance(cli_built_runtime_images, dict) or not set(
      cli_built_runtime_images
  ).issubset({"opencode", "hermes"}):
    return None, "same_invocation_build_record_invalid"
  if any(
      not _DOCKER_IMAGE_ID_RE.fullmatch(str(image_id or ""))
      for image_id in cli_built_runtime_images.values()
  ):
    return None, "same_invocation_build_record_invalid"
  return payload, ""


def _runtime_build_attestation_evidence(
    build_record: dict | None,
    build_record_error: str,
    primary_runtime_images: dict,
    *,
    harness: str | None,
    harness_runtime_images: dict,
) -> dict:
  """Record whether image IDs came from this CLI invocation."""
  reason = build_record_error
  evaluation_image = primary_runtime_images.get("evaluation_runtime_image")
  harness_image = primary_runtime_images.get("harness_server_runtime_image")
  expected_evaluation = (
      evaluation_image.get("image_id")
      if isinstance(evaluation_image, dict)
      else None
  )
  expected_harness = (
      harness_image.get("image_id") if isinstance(harness_image, dict) else None
  )
  auxiliary_runtime_image_ids = {}
  auxiliary_reason = ""
  if harness == "openclaw":
    openclaw_images = harness_runtime_images.get("openclaw_runtime_images")
    if not isinstance(openclaw_images, dict):
      auxiliary_reason = "openclaw_runtime_images_unavailable"
    else:
      for role in ("gateway", "boundary", "sandbox"):
        image = openclaw_images.get(role)
        if not isinstance(image, dict) or not _DOCKER_IMAGE_ID_RE.fullmatch(
            str(image.get("image_id") or "")
        ):
          auxiliary_reason = f"openclaw_{role}_image_unavailable"
          break
        if image.get("configuration_source") != "repository_default":
          auxiliary_reason = f"openclaw_{role}_image_not_same_invocation_build"
          break
        auxiliary_runtime_image_ids[role] = image["image_id"]
  elif harness in {"opencode", "hermes"}:
    metadata_key = f"{harness}_runtime_image"
    runtime_image = harness_runtime_images.get(metadata_key)
    expected_auxiliary = (
        runtime_image.get("image_id")
        if isinstance(runtime_image, dict)
        else None
    )
    cli_built = (
        build_record.get("cli_built_runtime_image_ids", {})
        if isinstance(build_record, dict)
        else {}
    )
    if not _DOCKER_IMAGE_ID_RE.fullmatch(str(expected_auxiliary or "")):
      auxiliary_reason = f"{harness}_runtime_image_unavailable"
    elif cli_built.get(harness) != expected_auxiliary:
      auxiliary_reason = f"{harness}_image_not_same_invocation_build"
    else:
      auxiliary_runtime_image_ids[harness] = expected_auxiliary
  if build_record is not None:
    if not isinstance(evaluation_image, dict):
      reason = "evaluation_image_unavailable"
    elif harness is not None and not isinstance(harness_image, dict):
      reason = "harness_image_unavailable"
    elif build_record.get("evaluation_runtime_image_id") != expected_evaluation:
      reason = "evaluation_image_not_same_invocation_build"
    elif harness is not None and (
        build_record.get("harness_server_runtime_image_id") != expected_harness
    ):
      reason = "harness_image_not_same_invocation_build"
    elif harness is None and (
        build_record.get("harness_server_runtime_image_id") is not None
    ):
      reason = "unexpected_harness_build_record"
    elif set(build_record.get("cli_built_runtime_image_ids", {})) - {harness}:
      reason = "unexpected_auxiliary_build_record"
    elif auxiliary_reason:
      reason = auxiliary_reason
    else:
      reason = ""
  attested = not reason
  evidence = {
      "schema_version": 1,
      "attested": attested,
      "source": "same_invocation_multiverse_eval_build",
  }
  if attested:
    evidence["evaluation_runtime_image_id"] = expected_evaluation
    evidence["harness_server_runtime_image_id"] = expected_harness
    evidence["auxiliary_runtime_image_ids"] = auxiliary_runtime_image_ids
  else:
    evidence["reason"] = reason or "same_invocation_build_record_missing"
  return evidence


def _runtime_build_attested(metadata: dict) -> bool:
  evidence = metadata.get("runtime_build_attestation")
  return isinstance(evidence, dict) and evidence.get("attested") is True


def _metadata_auxiliary_runtime_image_ids(metadata: dict) -> dict:
  """Project immutable IDs of harness-specific agent runtime images."""
  harness = metadata.get("harness")
  if harness == "openclaw":
    images = metadata.get("openclaw_runtime_images")
    if not isinstance(images, dict):
      return {}
    return {
        role: image.get("image_id")
        for role in ("gateway", "boundary", "sandbox")
        if isinstance((image := images.get(role)), dict)
    }
  if harness in {"opencode", "hermes"}:
    image = metadata.get(f"{harness}_runtime_image")
    return {harness: image.get("image_id")} if isinstance(image, dict) else {}
  return {}


def _runtime_build_attestation_record_valid(metadata: dict) -> bool:
  """Validate evidence shape without requiring a release-attested build."""
  evidence = metadata.get("runtime_build_attestation")
  if not isinstance(evidence, dict) or evidence.get("schema_version") != 1:
    return False
  if evidence.get(
      "source"
  ) != "same_invocation_multiverse_eval_build" or not isinstance(
      evidence.get("attested"), bool
  ):
    return False
  if evidence["attested"] is False:
    return (
        set(evidence) == {"schema_version", "attested", "source", "reason"}
        and isinstance(evidence.get("reason"), str)
        and bool(evidence["reason"])
    )
  evaluation = metadata.get("evaluation_runtime_image")
  harness = metadata.get("harness_server_runtime_image")
  openclaw_sources_attested = True
  if metadata.get("harness") == "openclaw":
    openclaw_images = metadata.get("openclaw_runtime_images")
    openclaw_sources_attested = isinstance(openclaw_images, dict) and all(
        isinstance(openclaw_images.get(role), dict)
        and openclaw_images[role].get("configuration_source")
        == "repository_default"
        for role in ("gateway", "boundary", "sandbox")
    )
  return (
      set(evidence)
      == {
          "schema_version",
          "attested",
          "source",
          "evaluation_runtime_image_id",
          "harness_server_runtime_image_id",
          "auxiliary_runtime_image_ids",
      }
      and isinstance(evaluation, dict)
      and evidence.get("evaluation_runtime_image_id")
      == evaluation.get("image_id")
      and evidence.get("harness_server_runtime_image_id")
      == (harness.get("image_id") if isinstance(harness, dict) else None)
      and evidence.get("auxiliary_runtime_image_ids")
      == _metadata_auxiliary_runtime_image_ids(metadata)
      and openclaw_sources_attested
  )


def _effective_worker_count(
    total_tasks: int,
    max_concurrency: int,
    *,
    harness: str | None,
    hermes_self_improving: bool,
    persistent_skills_dir: str | None,
) -> int:
  """Choose worker concurrency without racing one shared Hermes skill pool.

  OpenClaw workers are not capped here: the host-wide active-lease admission
  (startup_admission.py / openclaw_capacity.py) is the actual concurrency
  gate, and it adapts over a run's lifetime. Sizing the pool to a snapshot
  of capacity would permanently strand threads if capacity later grows --
  every requested worker exists so it can claim capacity whenever it
  becomes available, and threads waiting on a lease are cheap.
  """
  count = min(max_concurrency, total_tasks)
  if (
      count > 1
      and harness == "hermes"
      and hermes_self_improving
      and persistent_skills_dir
  ):
    return 1
  return count


def _wait_for_interrupted_workers(
    threads: list[threading.Thread], shutdown_event: threading.Event
) -> None:
  """Request cooperative cancellation and wait for per-sample teardown.

  The worker threads are daemons so an unhandled ``KeyboardInterrupt`` in the
  main thread would otherwise terminate Python while Docker resources are
  still owned by those workers. Repeated Ctrl-C presses during cleanup do not
  replace the original signal or bypass teardown; a hard process kill remains
  recoverable by the existing durable-intent/orphan reconciliation path.
  """
  shutdown_event.set()
  for thread in threads:
    while thread.is_alive():
      try:
        thread.join(timeout=1)
      except (KeyboardInterrupt, SystemExit):
        continue


def _make_private_stage_directories_accessible(stage_run_root: str) -> None:
  """Restore owner traversal on real directories without following symlinks."""
  root = os.path.abspath(stage_run_root)
  metadata = os.lstat(root)
  if (
      not stat.S_ISDIR(metadata.st_mode)
      or stat.S_ISLNK(metadata.st_mode)
      or metadata.st_uid != os.getuid()
  ):
    raise RuntimeError("private stage root is not an owned real directory")

  os.chmod(root, stat.S_IMODE(metadata.st_mode) | stat.S_IRWXU)
  open_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
  if hasattr(os, "O_NOFOLLOW"):
    open_flags |= os.O_NOFOLLOW

  def restore_tree(directory_fd: int) -> None:
    with os.scandir(directory_fd) as entries:
      for entry in entries:
        child_metadata = entry.stat(follow_symlinks=False)
        if not stat.S_ISDIR(child_metadata.st_mode):
          continue
        if child_metadata.st_uid != os.getuid():
          raise PermissionError(
              f"private stage directory is not owned by this user: {entry.name}"
          )
        os.chmod(
            entry.name,
            stat.S_IMODE(child_metadata.st_mode) | stat.S_IRWXU,
            dir_fd=directory_fd,
            follow_symlinks=False,
        )
        child_fd = os.open(entry.name, open_flags, dir_fd=directory_fd)
        try:
          if not os.path.samestat(child_metadata, os.fstat(child_fd)):
            raise RuntimeError(
                "private stage directory changed during cleanup: " + entry.name
            )
          restore_tree(child_fd)
        finally:
          os.close(child_fd)

  root_fd = os.open(root, open_flags)
  try:
    if not os.path.samestat(metadata, os.fstat(root_fd)):
      raise RuntimeError("private stage root changed during cleanup")
    restore_tree(root_fd)
  finally:
    os.close(root_fd)


def _remove_private_stage_tree(stage_run_root: str) -> None:
  """Remove one exact private stage symlink-safely and prove it is absent."""
  if not os.path.lexists(stage_run_root):
    return
  if not shutil.rmtree.avoids_symlink_attacks:
    raise RuntimeError("platform rmtree cannot provide symlink-safe deletion")
  _make_private_stage_directories_accessible(stage_run_root)
  shutil.rmtree(stage_run_root)
  if os.path.lexists(stage_run_root):
    raise RuntimeError("private stage cleanup did not prove root absence")


def _drain_shutdown_cleanup_failures(failures: Queue) -> list[dict]:
  drained = []
  while True:
    try:
      candidate = failures.get_nowait()
    except queue.Empty:
      return drained
    if isinstance(candidate, dict):
      drained.append(candidate)
    else:
      drained.append({"phase": "unknown", "reason": str(candidate)})


def _attached_shutdown_cleanup_failure(
    error: BaseException | None,
) -> dict | None:
  """Return one trusted lifecycle cleanup failure attached to an interrupt."""
  if error is None:
    return None
  failure = getattr(error, "shutdown_cleanup_failure", None)
  if (
      not isinstance(failure, tuple)
      or len(failure) != 2
      or not isinstance(failure[0], str)
      or not isinstance(failure[1], BaseException)
  ):
    return None
  phase, cleanup_error = failure
  return {
      "phase": phase,
      "reason": f"{type(cleanup_error).__name__}: {cleanup_error}",
  }


def _bounded_shutdown_cleanup_reason(
    failures: list[dict], credential_values: tuple[str, ...]
) -> str:
  rendered = "; ".join(
      f"{str(item.get('phase') or 'unknown')}: "
      f"{str(item.get('reason') or 'cleanup failed')}"
      for item in failures
  )
  safe = redact_credential_text(rendered, credential_values)
  encoded = safe.encode("utf-8", errors="replace")[
      :_MAX_SHUTDOWN_CLEANUP_REASON_BYTES
  ]
  return encoded.decode("utf-8", errors="ignore")


def _reconcile_interrupted_publication_accounting(
    results_dir: str,
    eval_name: str,
    run_timestamp: str,
    pending_outcome: dict,
    scheduled_tasks: list[dict],
    *,
    curator_finalization: dict | None = None,
) -> str:
  """Write observed partial publication only while the gate is still pending."""
  with open(pending_outcome["path"], encoding="utf-8") as gate_file:
    persisted_gate = json.load(gate_file)
  persisted_state = str(persisted_gate.get("publication_gate_state") or "")
  if persisted_state in {
      "pending",
      "interrupted",
      "interrupted_cleanup_failed",
  }:
    _write_outcome_accounting(
        results_dir,
        eval_name,
        run_timestamp,
        scheduled_tasks,
        curator_finalization=curator_finalization,
        declared_cases=persisted_gate.get("declared_cases"),
    )
  return persisted_state


def _cleanup_interrupted_worker_pool(
    threads: list[threading.Thread],
    shutdown_event: threading.Event,
    stage_run_root: str,
    cleanup_failures: Queue,
) -> list[dict]:
  """Join worker checkpoints, remove remaining staging, and report failures."""
  _wait_for_interrupted_workers(threads, shutdown_event)
  failures = _drain_shutdown_cleanup_failures(cleanup_failures)
  while os.path.lexists(stage_run_root):
    try:
      _remove_private_stage_tree(stage_run_root)
    except (KeyboardInterrupt, SystemExit):
      # Repeated operator signals do not bypass cleanup. Retry from the exact
      # root; the descriptor-based preparation and rmtree are idempotent over
      # a partially removed private tree.
      shutdown_event.set()
      continue
    except BaseException as error:  # evidence is persisted by the caller
      failures.append({
          "phase": "private_stage_cleanup",
          "reason": f"{type(error).__name__}: {error}",
      })
      break
  return failures


def _retry_through_interrupts(
    step,
    shutdown_event: threading.Event,
    failures: list[dict],
    phase: str,
    *,
    catch: type[BaseException] = BaseException,
) -> None:
  """Run one cleanup step; operator signals re-run it instead of skipping it."""
  while True:
    try:
      step()
      return
    except (KeyboardInterrupt, SystemExit):
      shutdown_event.set()
    except catch as error:  # evidence is persisted by the caller
      failures.append({
          "phase": phase,
          "reason": f"{type(error).__name__}: {error}",
      })
      return


def _checkpoint_completed_tasks(
    scheduled_tasks: list[dict],
    *,
    final_log_dir: str,
    credential_snapshot: CredentialSnapshot | None = None,
) -> dict:
  """Publish terminal worker outcomes once, using the normal safety checks."""
  completed = [
      task
      for task in scheduled_tasks
      if task.get("worker_status") in {"success", "error"}
      and not task.get("publication_status")
  ]
  if not completed:
    return {"published": 0, "failed": 0}
  return _finalize_staged_tasks(
      completed,
      final_log_dir=final_log_dir,
      credential_snapshot=credential_snapshot,
  )


def _checkpoint_worker_result(
    result: WorkerOutcome,
    scheduled_by_identity: dict,
    *,
    final_log_dir: str,
    credential_snapshot: CredentialSnapshot,
) -> None:
  """Record and publish one result after its worker finishes cleanup."""
  task = scheduled_by_identity[(result.sample_id, result.action_model)]
  try:
    task["worker_status"] = result.status
    task["log_path"] = result.log_path
    task["error_message"] = result.error_message
    if result.scorer_failure is not None:
      safe_failure = json.loads(
          redact_credential_text(
              json.dumps(result.scorer_failure, default=str),
              credential_snapshot.credential_values,
          )
      )
      safe_failure.setdefault(
          "provider", task.get("verifier_provider", "unknown")
      )
      task["scorer_failure"] = safe_failure
    _checkpoint_completed_tasks(
        [task],
        final_log_dir=final_log_dir,
        credential_snapshot=credential_snapshot,
    )
  except Exception as error:
    # Do not strand the worker or retry a partial commit.
    task["publication_status"] = "publication_failed"
    task["error_message"] = redact_credential_text(
        f"Completed task checkpoint failed: {type(error).__name__}: {error}",
        credential_snapshot.credential_values,
    )
    logger.error("%s", task["error_message"])


def _validate_hermes_si_causal_preflight(
    plan: RunPlan,
    *,
    hermes_self_improving: bool,
    selected_cases: list[dict] | None = None,
) -> None:
  """Reject shared-pool configurations that cannot preserve causal order."""
  if plan.harness != "hermes" or not hermes_self_improving:
    return
  if selected_cases is None:
    return

  saw_new_inference = False
  for case in selected_cases:
    if bool(case.get("do_inference")):
      saw_new_inference = True
      continue
    if saw_new_inference:
      raise ValueError(
          "Hermes self-improving resume is not a contiguous inference suffix:"
          " a reused result appears after a newly scheduled inference case."
          " That would let an earlier task consume persistent skills learned"
          " from a later task. Use a fresh eval name and fresh skills pool, or"
          " restore a verified pre-gap pool snapshot and rerun the complete"
          " suffix. Deleting result files with --force alone does not repair"
          " an already contaminated pool."
      )


def _cleanup_rejected_preworker_schedule(
    stage_run_root: str,
    runner_log_file,
    original_tqdm_write_descriptor,
) -> None:
  """Undo resources installed before a post-schedule preflight rejects."""
  if original_tqdm_write_descriptor is _MISSING_TQDM_WRITE_DESCRIPTOR:
    try:
      delattr(tqdm, "write")
    except AttributeError:
      pass
  else:
    tqdm.write = original_tqdm_write_descriptor
  try:
    runner_log_file.close()
  finally:
    _remove_private_stage_tree(stage_run_root)


def _bounded_curator_gate_reason(
    error: BaseException, credential_values: tuple[str, ...]
) -> str:
  safe = redact_credential_text(
      f"{type(error).__name__}: {error}", credential_values
  )
  advisory = (
      "; persistent skills may be partially modified; inspect or restore the"
      " newest .curator_backups snapshot before rerun"
  )
  advisory_bytes = advisory.encode("utf-8")
  safe_bytes = safe.encode("utf-8", errors="replace")[
      : _MAX_CURATOR_GATE_REASON_BYTES - len(advisory_bytes)
  ]
  return safe_bytes.decode("utf-8", errors="ignore") + advisory


_CURATOR_USAGE_FIELDS = (
    "input_tokens",
    "output_tokens",
    "reasoning_tokens",
    "cache_read_tokens",
    "cache_write_tokens",
    "uncached_input_tokens",
    "api_call_count",
    "tool_call_count",
    "message_count",
    "total_tokens",
    "model_calls",
)


def _drain_curator_usage_events(events_queue: Queue) -> list[dict]:
  events = []
  while True:
    try:
      candidate = events_queue.get_nowait()
    except queue.Empty:
      return events
    if isinstance(candidate, dict):
      events.append(candidate)


def _curator_usage_accounting(events: list[dict], *, applicable: bool) -> dict:
  """Build bounded eval-level usage totals from trusted curator envelopes."""
  totals = {field: 0 for field in _CURATOR_USAGE_FIELDS}
  normalized_events = []
  unavailable = 0
  for event in events:
    usage = event.get("usage")
    metadata = {
        key: event[key]
        for key in (
            "schema_version",
            "cadence",
            "selection_ordinal",
            "sample_id",
            "action_model",
            "outcome",
        )
        if key in event
    }
    if not isinstance(usage, dict) or usage.get("status") not in {
        "reported",
        "unavailable",
    }:
      normalized_usage = {
          "schema_version": 1,
          "status": "unavailable",
          "source": "hermes_state_db_profile_delta",
          "reason": "curator_usage_evidence_missing",
      }
    else:
      normalized_usage = dict(usage)
    if normalized_usage["status"] == "reported":
      valid = True
      for field in _CURATOR_USAGE_FIELDS:
        number = normalized_usage.get(field)
        if (
            isinstance(number, bool)
            or not isinstance(number, int)
            or number < 0
        ):
          valid = False
          break
      if valid:
        for field in _CURATOR_USAGE_FIELDS:
          totals[field] += normalized_usage[field]
      else:
        normalized_usage = {
            "schema_version": 1,
            "status": "unavailable",
            "source": "hermes_state_db_profile_delta",
            "reason": "curator_usage_evidence_invalid",
        }
    if normalized_usage["status"] == "unavailable":
      unavailable += 1
    normalized_events.append({**metadata, "usage": normalized_usage})
  if not applicable:
    status = "not_required"
  elif unavailable:
    status = "partial"
  else:
    status = "complete"
  return {
      "schema_version": 1,
      "scope": "hermes_self_improving_curator_calls",
      "status": status,
      "event_count": len(normalized_events),
      "reported_event_count": len(normalized_events) - unavailable,
      "totals": totals,
      "events": normalized_events,
  }


def _snapshot_hermes_skill_files(pool_dir: str) -> tuple[str, ...]:
  """Return non-metadata SKILL.md paths relative to one SI pool.

  The snapshot is taken before any worker starts. A later provenance check
  therefore distinguishes skills created by this invocation from manual or
  pre-seeded skills which must not silently become curator-owned.
  """
  pool = Path(pool_dir).resolve(strict=True)
  if not pool.is_dir():
    raise RuntimeError("Hermes SI skills pool is not a directory")

  def _raise_walk_error(error: OSError) -> None:
    raise error

  skill_files = []
  for root, directories, filenames in os.walk(
      pool, followlinks=False, onerror=_raise_walk_error
  ):
    # Hermes metadata/archive directories are not active skill candidates.
    kept_directories = []
    for directory in sorted(directories):
      candidate = Path(root) / directory
      if candidate.is_symlink():
        continue
      if directory.startswith(".") or directory in {
          "__pycache__",
          "node_modules",
          "venv",
      }:
        continue
      kept_directories.append(directory)
    directories[:] = kept_directories
    if "SKILL.md" not in filenames:
      continue
    skill_path = Path(root) / "SKILL.md"
    relative = skill_path.relative_to(pool)
    skill_files.append(relative.as_posix())
  return tuple(sorted(skill_files))


def _read_hermes_skill_frontmatter_name(skill_path: Path) -> str | None:
  """Mirror the pinned curator candidate enumerator's name parser exactly."""
  text = skill_path.read_text(encoding="utf-8", errors="replace")[:4000]
  in_frontmatter = False
  for line in text.split("\n"):
    stripped = line.strip()
    if stripped == "---":
      if in_frontmatter:
        break
      in_frontmatter = True
      continue
    if in_frontmatter and stripped.startswith("name:"):
      value = stripped.split(":", 1)[1].strip().strip("\"'")
      return value or None
  return None


def _attest_new_hermes_skill_provenance(
    pool_dir: str,
    baseline_skill_files: tuple[str, ...],
) -> dict:
  """Attest that every skill created by this invocation is curator-visible.

  Existing manual/pre-seeded skills are deliberately outside this check. New
  skills must retain the same name in their directory, frontmatter, and
  `.usage.json` ownership record; that is the exact join Hermes's curator uses.
  """
  current = _snapshot_hermes_skill_files(pool_dir)
  baseline = set(baseline_skill_files)
  new_files = sorted(set(current) - baseline)
  report = {
      "scope": "new_skill_files_created_by_current_invocation",
      "status": "succeeded",
      "baseline_skill_count": len(baseline),
      "visible_skill_count": len(current),
      "new_skill_count": len(new_files),
      "managed_new_skill_count": 0,
  }
  pool = Path(pool_dir).resolve(strict=True)
  usage_path = pool / ".usage.json"
  usage = {}
  if usage_path.exists() or usage_path.is_symlink():
    if usage_path.is_symlink() or not usage_path.is_file():
      return {
          **report,
          "status": "failed",
          "reason": ".usage.json exists but is non-regular",
      }
    try:
      usage = json.loads(usage_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
      return {
          **report,
          "status": "failed",
          "reason": ".usage.json is unreadable",
      }
    if not isinstance(usage, dict):
      return {
          **report,
          "status": "failed",
          "reason": ".usage.json is not a mapping",
      }
  elif new_files:
    return {
        **report,
        "status": "failed",
        "reason": "new skills exist but .usage.json is missing",
    }
  if not new_files:
    return report

  mismatches = []
  managed_count = 0
  for relative in new_files:
    skill_path = pool / relative
    if (
        len(Path(relative).parts) < 2
        or skill_path.is_symlink()
        or not skill_path.is_file()
    ):
      mismatches.append(f"{relative}:non_regular_skill_file")
      continue
    directory_name = skill_path.parent.name
    frontmatter_name = _read_hermes_skill_frontmatter_name(skill_path)
    record = usage.get(directory_name)
    owned = isinstance(record, dict) and (
        record.get("created_by") == "agent"
        or record.get("agent_created") is True
    )
    if frontmatter_name != directory_name:
      mismatches.append(f"{relative}:frontmatter_name_mismatch")
      continue
    if not owned:
      mismatches.append(f"{relative}:missing_agent_provenance")
      continue
    managed_count += 1

  report["managed_new_skill_count"] = managed_count
  if mismatches:
    report.update({
        "status": "failed",
        "reason": "new skills are not all registered as curator candidates",
        "mismatches": mismatches[:20],
    })
  return report


def _hand_back_hermes_skills_pool(pool_dir: str) -> None:
  """Return root-written persistent pool artifacts to the invoking user."""
  try:
    run_docker(
        [
            "run",
            "--rm",
            "-v",
            f"{os.path.abspath(pool_dir)}:/pool",
            "alpine",
            "chown",
            "-R",
            f"{os.getuid()}:{os.getgid()}",
            "/pool",
        ],
        check=True,
        capture_output=True,
        timeout=120,
    )
  except Exception as error:  # noqa: BLE001
    raise RuntimeError(
        "Hermes SI skills-pool ownership hand-back failed: "
        f"{type(error).__name__}: {error}"
    ) from error


def setup_logging():
  logging.basicConfig(level=logging.INFO)
  return logging.getLogger("runner")


logger = setup_logging()


def _attach_runner_log_to_unlogged_failures(
    scheduled_tasks: list[dict], runner_log_path: str
) -> None:
  """Give setup failures a retained diagnostic without copying raw logs.

  Failures before the evaluator container starts have no per-sample log. The
  runner log already contains the redacted harness startup diagnostics and is
  retained outside task staging, so use it only as a reporting fallback after
  publication has finished validating staged paths.
  """
  if not os.path.isfile(runner_log_path):
    return
  for task in scheduled_tasks:
    if task.get("worker_status") == "success" or task.get("log_path"):
      continue
    task["log_path"] = runner_log_path
    task.setdefault("diagnostic_log_path", runner_log_path)


def load_dataset_tasks(input_path=None):
  """Read the tasks of the dataset reference; exit when it cannot be read."""
  reference = sample_extraction.resolve_input_reference(
      input_path, PROJECT_ROOT
  )
  logger.info(f"Loading tasks from {reference}")
  try:
    return sample_extraction.parse_samples(reference)
  except (
      FileNotFoundError,
      sample_extraction.DatasetUnavailableError,
  ) as error:
    logger.error(f"Cannot load the dataset {reference}: {error}")
    sys.exit(1)


def _validate_runtime_api_image(image_id: str, api_version: str) -> dict:
  """Bind an immutable runtime image to the selected public API release."""
  raw = subprocess.check_output(
      [
          "docker",
          "image",
          "inspect",
          image_id,
          "--format",
          "{{json .Config.Env}}",
      ],
      text=True,
  )
  entries = json.loads(raw)
  if not isinstance(entries, list) or any(
      not isinstance(item, str) for item in entries
  ):
    raise ValueError("runtime image environment must be a string list")
  environment = dict(item.split("=", 1) for item in entries if "=" in item)
  return validate_image_api_identity(api_version, image_environment=environment)


def _freeze_primary_runtime_images(args) -> dict:
  """Resolve mutable direct-runner image references exactly once.

  ``multiverse eval`` supplies immutable IDs. The direct runner also accepts
  tags, so resolve each tag here and use only the resulting IDs for metadata
  and execution.
  """

  def resolve(reference: str, *, role: str) -> dict[str, object]:
    reference = str(reference or "").strip()
    if _DOCKER_IMAGE_ID_RE.fullmatch(reference):
      image_id = reference
    else:
      try:
        image_id = _resolve_docker_image_id(reference)
      except (OSError, RuntimeError, subprocess.CalledProcessError) as error:
        raise SetupInfrastructureError(
            error_kind="runtime_image_resolution",
            phase="run_preflight",
            detail=f"could not resolve {role} image {reference!r}",
        ) from error
    try:
      _validate_runtime_api_image(
          image_id, get_api_version(getattr(args, "api_version", None))
      )
    except (
        OSError,
        ValueError,
        RuntimeError,
        subprocess.CalledProcessError,
    ) as error:
      raise SetupInfrastructureError(
          error_kind="runtime_api_identity",
          phase="run_preflight",
          detail=f"{role} image does not match selected API release: {error}",
      ) from error
    return {"reference": reference, "image_id": image_id}

  evaluation_reference = str(args.image_name or "").strip()
  evaluation_image = resolve(evaluation_reference, role="evaluation runtime")
  args.image_name = evaluation_image["image_id"]
  frozen = {
      "evaluation_runtime_image": evaluation_image,
  }
  if getattr(args, "harness", None):
    harness_reference = os.environ.get(
        "MULTIVERSE_HARNESS_IMAGE", "multiverse-harness"
    )
    harness_image = resolve(harness_reference, role="harness server")
    os.environ["MULTIVERSE_HARNESS_IMAGE"] = harness_image["image_id"]
    frozen["harness_server_runtime_image"] = harness_image
  return frozen


def filter_samples(samples, sample_type: str | None) -> list:
  """
  Select the samples that ``--samples`` names, or every sample without it.

  Thin wrapper over the shared, side-effect-free
  ``sample_extraction.resolve_sample_selection`` so the Click preflight and
  the runner enforce identical selection semantics (zero OR partial match
  is an error). Raises ``ValueError`` (``SampleSelectionError``) on failure.

  Args:
      samples: List of sample dictionaries
      sample_type: None for every sample, or comma-separated task ids
  """
  selected = sample_extraction.resolve_sample_selection(samples, sample_type)
  logger.info(
      f"Selected {len(selected)} sample(s) for: {sample_type or 'all tasks'}"
  )
  return selected


def _materialize_selected_samples(
    plan: RunPlan, dataset_sha256: str, *, limit: int | None
) -> list[str]:
  """Write selected inputs, retaining only their paths during execution.

  Assign IDs before filtering or limiting so every sample keeps its position
  in the full dataset. Validate the complete selector even for a limited run.
  Content-addressed files are atomically refreshed to repair stale entries.
  """
  samples = load_dataset_tasks(plan.input_path)
  logger.info(f"Found {len(samples)} tool use samples")
  sample_extraction.assign_sample_ids(samples)
  selected = filter_samples(samples, plan.sample_selector)
  if limit is not None:
    selected = selected[: max(0, limit)]
  dataset_sample_dir = sample_extraction.dataset_dir(
      SAMPLES_DIR, plan.input_path, digest=dataset_sha256
  )
  os.makedirs(dataset_sample_dir, exist_ok=True)
  _record_dataset_sample_dir(plan.eval_name, dataset_sample_dir)
  sample_files = [
      sample_extraction.write_sample(dataset_sample_dir, sample, overwrite=True)
      for sample in selected
  ]
  logger.info(
      f"Processed {len(sample_files)} samples into {dataset_sample_dir}"
  )
  return sample_files


def _preflight_sample_selection(args) -> None:
  """Fail fast (exit 1) when ``--samples`` matches nothing or only part of
  what it names. Runs before any side effect; see the call site in main()."""
  sample_type = args.samples or None
  try:
    if sample_type is None:
      load_dataset_tasks(getattr(args, "input", None))
    else:
      reference = sample_extraction.resolve_input_reference(
          getattr(args, "input", None), PROJECT_ROOT
      )
      sample_extraction.preflight_exact_sample_selection(reference, sample_type)
  except sample_extraction.SampleSelectionError as e:
    logger.error(f"--samples preflight failed: {e}")
    sys.exit(1)
  except (
      FileNotFoundError,
      sample_extraction.DatasetUnavailableError,
  ) as e:
    logger.error(f"Cannot load the dataset: {e}")
    sys.exit(1)


def _print_api_key_for_model(
    role: str, model_name: str, *, vllm_profile: str | None = None
) -> None:
  """Resolve and report whether this model's host credential is configured."""
  try:
    info = get_model_configuration(model_name, vllm_profile=vllm_profile)
  except Exception as e:
    print(f"[api_key:{role}] {model_name}: could not resolve config ({e})")
    return

  try:
    key = get_model_api_key(model_name, vllm_profile=vllm_profile)
  except Exception as e:
    print(f"[api_key:{role}] {model_name}: could not resolve key ({e})")
    return

  env_var = info.api_key_env or ""
  if not env_var or env_var == "not_needed":
    print(f"[api_key:{role}] {model_name}: no API key required")
    return
  if not key:
    if info.provider.lower() == "vllm" and info.vllm_profile == "local":
      print(
          f"[api_key:{role}] {model_name}: optional {env_var} is not set;"
          " calling the vLLM server without a key"
      )
      return
    print(
        f"[api_key:{role}] {model_name}: env_var={env_var} → MISSING (env not"
        " set)"
    )
    return
  print(f"[api_key:{role}] {model_name}: env_var={env_var} → configured")


def _sanitize_eval_part(s):
  """Make a string safe for an eval_name segment (alnum, dot, dash, underscore)."""
  return eval_name_part(s)


def generate_eval_name(args):
  """Build a default eval_name when --eval_name is not supplied.

  `multiverse eval` always supplies one, so this names a run of the runner
  that was started by hand. The format is the one of the command,
  `multiverse_cli.runtime.generated_eval_name`, with the short name of the
  --input dataset.
  """
  input_path = sample_extraction.resolve_input_reference(
      getattr(args, "input", None)
  )
  return generated_eval_name(
      args.action_model,
      getattr(args, "harness", None),
      dataset=sample_extraction.dataset_name(input_path),
      vllm_profile=getattr(args, "vllm_profile", None),
      instructions_in_user_turn=(
          developer_instruction_placement()
          == DEVELOPER_INSTRUCTION_PLACEMENT_USER
      ),
      today=utc_now().date(),
  )


def _model_route_fingerprints(
    credential_snapshot, model_names: tuple[str, ...]
) -> dict[str, str | None]:
  """Hash effective non-secret model routing without persisting its values."""
  fingerprints = {}
  resolve_fingerprint = getattr(
      credential_snapshot, "route_fingerprint_for_model", None
  )
  resolve_api_base = getattr(credential_snapshot, "api_base_for_model", None)
  for model_name in model_names:
    fingerprint = (
        resolve_fingerprint(model_name)
        if callable(resolve_fingerprint)
        else NotImplemented
    )
    if fingerprint is None or (
        isinstance(fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    ):
      fingerprints[model_name] = fingerprint
      continue

    # Narrow test doubles and third-party snapshot-like callers that do not
    # implement route_fingerprint_for_model take this path. Production
    # snapshots always use the canonical implementation above.
    api_base = (
        resolve_api_base(model_name) if callable(resolve_api_base) else ""
    )
    if not isinstance(api_base, str) or not api_base:
      fingerprints[model_name] = None
      continue
    canonical_route = json.dumps(
        {"api_base": api_base.rstrip("/")},
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    fingerprints[model_name] = hashlib.sha256(canonical_route).hexdigest()
  return fingerprints


def _model_scoring_route_fingerprints(
    credential_snapshot, model_names: tuple[str, ...]
) -> dict[str, str | None]:
  """Hash verifier routes after only explicit equivalence normalization."""
  resolve_fingerprint = getattr(
      credential_snapshot, "scoring_route_fingerprint_for_model", None
  )
  fingerprints = {}
  for model_name in model_names:
    fingerprint = (
        resolve_fingerprint(model_name)
        if callable(resolve_fingerprint)
        else NotImplemented
    )
    if fingerprint is None or (
        isinstance(fingerprint, str)
        and re.fullmatch(r"[0-9a-f]{64}", fingerprint)
    ):
      fingerprints[model_name] = fingerprint
      continue
    # Compatibility for narrow snapshot-like test doubles. Production
    # CredentialSnapshot instances own the explicit normalization method.
    fingerprints[model_name] = _model_route_fingerprints(
        credential_snapshot, (model_name,)
    ).get(model_name)
  return fingerprints


def _effective_hermes_reasoning_effort(environment=None) -> str:
  """Fingerprint the override, or the selected model's declared default."""
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort

  environment = os.environ if environment is None else environment
  if "MULTIVERSE_REASONING_EFFORT" not in environment:
    return "model_default"
  return normalize_hermes_reasoning_effort(
      environment.get("MULTIVERSE_REASONING_EFFORT", "high")
  )


def _validate_reasoning_effort_override(plan, environment=None) -> None:
  """Refuse, before any side effect, an effort override not every run honors.

  MULTIVERSE_REASONING_EFFORT is a Hermes run setting. Other harnesses take
  their effort only from the selected registration, so an override there would
  be silently ignored; select a registry variant instead. For Hermes, each
  action model checks the override against its declared effort ladder here,
  rather than when its first sample launches.
  """
  environment = os.environ if environment is None else environment
  if "MULTIVERSE_REASONING_EFFORT" not in environment:
    return
  value = environment["MULTIVERSE_REASONING_EFFORT"]
  if plan.harness != "hermes":
    raise ValueError(
        f"MULTIVERSE_REASONING_EFFORT={value!r} is honored only by the Hermes"
        f" harness, not {plan.harness or 'the bare harness'!r}; unset it and"
        " select the effort with a model variant (generation.thinking_level)"
    )
  from multiverse.harnesses.hermes.backend import normalize_hermes_reasoning_effort
  from multiverse.harnesses.hermes.backend import resolve_hermes_model_selection
  from multiverse.model_registry.model_config import reject_effort_without_effort_contract

  for action_model in plan.action_models:
    _, model_info = resolve_hermes_model_selection(action_model)
    effort = normalize_hermes_reasoning_effort(value, model_info)
    if model_info is not None and effort not in {"passthrough", "disabled"}:
      # A manual-budget Claude thinks by its budget and would ignore it.
      reject_effort_without_effort_contract(
          model_info.name,
          model_info.thinking_contract,
          model_info.thinking_effort_with_manual_budget,
          effort,
      )


# Every ModelInfo field is behavior identity except these: credential and
# endpoint routing are fingerprinted separately (model_route_fingerprints),
# catalog pricing changes cost reports, not requests, and the effort ladder
# only decides which efforts are accepted; the effort sent is thinking_level.
_MODEL_NON_BEHAVIOR_FIELDS = frozenset(
    {"api_key_env", "api_base_env", "catalog_cost", "thinking_efforts"}
)
_MODEL_BEHAVIOR_IDENTITY_FIELDS = tuple(
    field.name
    for field in fields(ModelInfo)
    if field.name not in _MODEL_NON_BEHAVIOR_FIELDS
)


# Version of the effective request policy. Results stamped with a different
# version do not resume: they are rerun under the current policy.
_MODEL_BEHAVIOR_POLICY_VERSION = 5


def _model_behavior_identity(
    model_name: str, *, vllm_profile: str | None
) -> dict:
  """Return non-secret model settings that change inference behavior."""
  info = get_model_configuration(model_name, vllm_profile=vllm_profile)
  identity = {}
  identity["effective_policy_version"] = _MODEL_BEHAVIOR_POLICY_VERSION
  for field in _MODEL_BEHAVIOR_IDENTITY_FIELDS:
    value = getattr(info, field)
    identity[field] = list(value) if isinstance(value, tuple) else value
  identity["openrouter_provider_routing"] = (
      make_openrouter_provider_routing(info.name, model_info=info)
      if info.provider == "openrouter"
      else None
  )
  return identity


def _model_behavior_identities(plan: RunPlan) -> dict[str, dict]:
  # Action, framework, and verifier references are public MultiVerse model
  # aliases and are resolved through the same model catalog.
  models = tuple(
      dict.fromkeys((
          *plan.action_models,
          plan.user_simulator_model,
          plan.verifier_model or plan.user_simulator_model,
      ))
  )
  return {
      model: _model_behavior_identity(
          model,
          vllm_profile=plan.vllm_profile,
      )
      for model in models
  }


def _run_metadata_record(
    plan: RunPlan,
    vllm_routing: dict | None = None,
    primary_runtime_images: dict | None = None,
    runtime_build_attestation: dict | None = None,
    harness_execution: dict | None = None,
    model_route_fingerprints: dict | None = None,
    model_scoring_route_fingerprints: dict | None = None,
    resource_admission: dict | None = None,
) -> dict:
  """Describe this launch, without writing anything.

  `command` is the user-facing `multiverse eval ...` form when launched
  through the CLI (via the MULTIVERSE_EVAL_COMMAND env var), falling back to
  the raw module invocation.
  """
  runner_command = shlex.join([sys.executable] + sys.argv)
  command = os.environ.get("MULTIVERSE_EVAL_COMMAND") or runner_command
  dataset_sha256 = None
  try:
    dataset_sha256 = sample_extraction.dataset_digest(plan.input_path)
  except (OSError, sample_extraction.DatasetUnavailableError):
    pass
  metadata = {
      "run_ts": RUN_TIMESTAMP,
      "timestamp": utc_timestamp(),
      "command": command,
      "runner_command": runner_command,
      **plan.metadata_identity(),
      **_git_head_info(PROJECT_ROOT),
      "evidence_schema_version": 1,
      "dataset_sha256": dataset_sha256,
      "evaluation_runtime_image": (
          (primary_runtime_images or {}).get(
              "evaluation_runtime_image",
              {
                  "reference": plan.image_name,
                  "image_id": (
                      plan.image_name
                      if _DOCKER_IMAGE_ID_RE.fullmatch(plan.image_name)
                      else None
                  ),
              },
          )
      ),
      "runtime_build_attestation": runtime_build_attestation,
      "harness_execution": harness_execution,
      "model_behavior_identities": _model_behavior_identities(plan),
      "max_model_calls_allowed": MAX_MODEL_CALLS_ALLOWED,
      "model_call_timeout_seconds": LLM_CALL_TIMEOUT_SECONDS,
      "model_route_fingerprints": model_route_fingerprints or {},
      "model_scoring_route_fingerprints": (
          model_scoring_route_fingerprints or {}
      ),
      # Operational provenance only. This deliberately does not participate
      # in resume identity: an operator may resume the same experiment on a
      # host with different safe concurrency limits.
      "resource_admission": resource_admission or {},
  }
  if plan.harness is not None:
    harness_image = os.environ.get(
        "MULTIVERSE_HARNESS_IMAGE", "multiverse-harness"
    )
    metadata["harness_server_runtime_image"] = (
        primary_runtime_images or {}
    ).get(
        "harness_server_runtime_image",
        {
            "reference": harness_image,
            "image_id": (
                harness_image
                if _DOCKER_IMAGE_ID_RE.fullmatch(harness_image)
                else None
            ),
        },
    )
  if plan.harness == "openhands":
    metadata["openhands_runtime_image"] = {
        "execution_location": "evaluation_runtime_image",
        "image_id": metadata["evaluation_runtime_image"]["image_id"],
    }
  metadata.update(runtime_image_metadata())
  if vllm_routing is not None:
    metadata["vllm_routing"] = vllm_routing
  return metadata


def _write_run_metadata(plan: RunPlan, *record_inputs, **named_record_inputs):
  """Record this launch as an immutable per-run snapshot.

  Writes run_metadata.<run_ts>.json (this run, stamped with RUN_TIMESTAMP)
  and rebuilds the run_metadata.json index. The arguments are those of
  `_run_metadata_record`, which builds the record.
  """
  metadata = _run_metadata_record(plan, *record_inputs, **named_record_inputs)
  _update_run_snapshot(RESULTS_DIR, plan.eval_name, RUN_TIMESTAMP, metadata)
  return metadata


def _run_input_evidence_complete(metadata: dict, plan: RunPlan) -> bool:
  """True only when the current input bytes and runtime images are exact."""

  def exact_image(record: object) -> bool:
    return isinstance(record, dict) and bool(
        _DOCKER_IMAGE_ID_RE.fullmatch(str(record.get("image_id") or ""))
    )

  if (
      re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("dataset_sha256") or ""))
      is None
  ):
    return False
  if not _runtime_build_attestation_record_valid(metadata):
    return False
  evaluation_image = metadata.get("evaluation_runtime_image")
  if not exact_image(evaluation_image):
    return False
  if plan.vllm_profile is not None:
    routing = metadata.get("vllm_routing")
    if not (
        isinstance(routing, dict)
        and routing.get("provider") == "vllm"
        and routing.get("profile") == plan.vllm_profile
        and re.fullmatch(r"[0-9a-f]{64}", str(routing.get("fingerprint") or ""))
    ):
      return False
  if plan.harness is None:
    return True
  harness_image = metadata.get("harness_server_runtime_image")
  if not exact_image(harness_image):
    return False
  if plan.harness == "openclaw":
    images = metadata.get("openclaw_runtime_images")
    return isinstance(images, dict) and all(
        exact_image(images.get(name))
        for name in ("gateway", "boundary", "sandbox")
    )
  if plan.harness == "opencode":
    return exact_image(metadata.get("opencode_runtime_image"))
  if plan.harness == "hermes":
    return exact_image(metadata.get("hermes_runtime_image"))
  if plan.harness == "openhands":
    return exact_image(metadata.get("openhands_runtime_image"))
  return False


def _model_deployment_provenance_attested(
    metadata: dict, plan: RunPlan
) -> bool:
  """Whether every selected vLLM route has release-grade provenance.

  Local vLLM remains a supported execution and resume profile, but its
  readiness probe proves only that a user-managed endpoint serves the named
  model. Hosted preflight additionally validates an owner-only deployment
  report against the approved profile and binds the live endpoint headers to
  that report. A future local profile may qualify only by producing the same
  strict evidence; the current ``user_managed_unattested`` record cannot.
  """
  if plan.vllm_profile is None:
    return True
  routing = metadata.get("vllm_routing")
  if not (
      isinstance(routing, dict)
      and routing.get("provider") == "vllm"
      and routing.get("profile") == plan.vllm_profile
      and plan.vllm_profile in {"local", "hosted"}
      and routing.get("trust") == "smoke_certified_attested"
      and re.fullmatch(r"[0-9a-f]{64}", str(routing.get("fingerprint") or ""))
  ):
    return False
  deployment = routing.get("deployment")
  configured_models = routing.get("configured_models")
  if type(deployment) is not dict or type(configured_models) is not list:
    return False
  try:
    report = DeploymentReport.model_validate({
        **deployment,
        # The stable provenance intentionally omits the ephemeral live ID.
        # Supplying a known-valid placeholder lets the strict report schema
        # validate every retained field without weakening that omission.
        "deployment_id": "0" * 32,
    })
  except (TypeError, ValueError):
    return False
  return report.provenance() == deployment and configured_models == [
      report.served_model_name
  ]


def _run_input_evidence_projection(metadata: dict, plan: RunPlan) -> dict:
  """Return the immutable evidence that must match this invocation exactly."""
  projection = {
      "run_identity": {
          key: metadata.get(key) for key in plan.metadata_identity()
      },
      "dataset_sha256": metadata.get("dataset_sha256"),
      "evaluation_runtime_image": metadata.get("evaluation_runtime_image"),
      "runtime_build_attestation": metadata.get("runtime_build_attestation"),
      "host_checkout_observation": {
          "git_commit": metadata.get("git_commit"),
          "git_dirty": metadata.get("git_dirty"),
      },
      "harness_execution": metadata.get("harness_execution"),
      "model_behavior_identities": metadata.get("model_behavior_identities"),
      "max_model_calls_allowed": metadata.get("max_model_calls_allowed"),
      "model_route_fingerprints": metadata.get("model_route_fingerprints"),
      "model_scoring_route_fingerprints": metadata.get(
          "model_scoring_route_fingerprints"
      ),
      "vllm_routing": metadata.get("vllm_routing"),
  }
  if plan.harness is not None:
    projection["harness_server_runtime_image"] = metadata.get(
        "harness_server_runtime_image"
    )
  harness_key = {
      "openclaw": "openclaw_runtime_images",
      "opencode": "opencode_runtime_image",
      "hermes": "hermes_runtime_image",
      "openhands": "openhands_runtime_image",
  }.get(plan.harness)
  if harness_key is not None:
    projection[harness_key] = metadata.get(harness_key)
  return projection


def _runtime_image_identity(record: object) -> str | None:
  """Return only the immutable Docker ID from one runtime-image record."""
  if not isinstance(record, dict):
    return None
  image_id = str(record.get("image_id") or "")
  return image_id if _DOCKER_IMAGE_ID_RE.fullmatch(image_id) else None


def _resume_inference_identity_projection(
    metadata: dict,
    plan: RunPlan,
    action_model: str,
    resolved_model_name: str,
    *,
    sample_inference_sha256: str | None = None,
) -> dict:
  """Project only facts that can change one cell's inference trajectory.

  Run-scope fields such as ``sample_selector`` and the complete action-model
  list are deliberately excluded: a run that selects one cell of a larger
  matrix must be able to resume that cell. Verifier identity is also excluded
  because a changed verifier can re-rate the same independently attested
  inference.
  """
  runtime_images: dict[str, object] = {
      "evaluation": _runtime_image_identity(
          metadata.get("evaluation_runtime_image")
      ),
  }
  if plan.harness is not None:
    runtime_images["harness_server"] = _runtime_image_identity(
        metadata.get("harness_server_runtime_image")
    )
  if plan.harness == "openclaw":
    openclaw_images = metadata.get("openclaw_runtime_images")
    runtime_images["openclaw"] = {
        name: _runtime_image_identity(
            openclaw_images.get(name)
            if isinstance(openclaw_images, dict)
            else None
        )
        for name in ("gateway", "boundary", "sandbox")
    }
  elif plan.harness == "opencode":
    runtime_images["opencode"] = _runtime_image_identity(
        metadata.get("opencode_runtime_image")
    )
  elif plan.harness == "hermes":
    runtime_images["hermes"] = _runtime_image_identity(
        metadata.get("hermes_runtime_image")
    )
  elif plan.harness == "openhands":
    runtime_images["openhands"] = _runtime_image_identity(
        metadata.get("openhands_runtime_image")
    )

  routing = metadata.get("vllm_routing")
  routing_identity = None
  if isinstance(routing, dict):
    routing_identity = {
        "provider": routing.get("provider"),
        "profile": routing.get("profile"),
        "fingerprint": routing.get("fingerprint"),
    }
  action_models = metadata.get("action_models")
  model_behavior_identities = metadata.get("model_behavior_identities")
  if not isinstance(model_behavior_identities, dict):
    model_behavior_identities = {}
  identity = {
      "schema_version": INFERENCE_IDENTITY_SCHEMA_VERSION,
      "dataset_sha256": metadata.get("dataset_sha256"),
      "tool_version": metadata.get("tool_version"),
      "harness": metadata.get("harness"),
      "agent": metadata.get("agent"),
      "action_model": (
          action_model
          if isinstance(action_models, list) and action_model in action_models
          else None
      ),
      "resolved_model_name": resolved_model_name,
      "user_simulator_model": metadata.get("user_simulator_model"),
      "action_model_behavior": model_behavior_identities.get(action_model),
      "user_simulator_model_behavior": model_behavior_identities.get(
          metadata.get("user_simulator_model")
      ),
      "action_model_route": (
          (metadata.get("model_route_fingerprints") or {}).get(action_model)
      ),
      "user_simulator_model_route": (
          (metadata.get("model_route_fingerprints") or {}).get(
              metadata.get("user_simulator_model")
          )
      ),
      "max_model_calls_allowed": metadata.get("max_model_calls_allowed"),
      "harness_execution": metadata.get("harness_execution"),
      "vllm_routing": routing_identity,
      "runtime_images": runtime_images,
  }
  if sample_inference_sha256 is not None:
    identity["sample_inference_sha256"] = sample_inference_sha256
  return identity


def _scoring_identity_projection(
    metadata: dict,
    plan: RunPlan,
    action_model: str,
    resolved_model_name: str,
    *,
    sample_scoring_sha256: str | None = None,
) -> dict:
  """Project the task and rater inputs that define one persisted score."""
  verifier_model = plan.verifier_model or plan.user_simulator_model
  model_behavior_identities = metadata.get("model_behavior_identities")
  if not isinstance(model_behavior_identities, dict):
    model_behavior_identities = {}
  identity = {
      "schema_version": SCORING_IDENTITY_SCHEMA_VERSION,
      "agent": metadata.get("agent"),
      "harness": metadata.get("harness"),
      "action_model": action_model,
      "resolved_model_name": resolved_model_name,
      "verifier_model": verifier_model,
      "verifier_model_behavior": model_behavior_identities.get(verifier_model),
      "scoring_semantics": scoring_semantics_identity(),
  }
  verifier_behavior = model_behavior_identities.get(verifier_model)
  verifier_uses_vllm = str(verifier_model).startswith("vllm/") or (
      isinstance(verifier_behavior, dict)
      and (
          str(verifier_behavior.get("provider") or "").lower() == "vllm"
          or str(verifier_behavior.get("transport") or "").lower() == "vllm"
      )
  )
  if verifier_uses_vllm:
    routing = metadata.get("vllm_routing")
    if not (
        isinstance(routing, dict)
        and routing.get("provider") == "vllm"
        and routing.get("profile") in {"local", "hosted"}
        and re.fullmatch(r"[0-9a-f]{64}", str(routing.get("fingerprint") or ""))
    ):
      raise RuntimeError("vLLM verifier deployment identity is unavailable")
    if _model_deployment_provenance_attested(metadata, plan):
      deployment = routing.get("deployment")
      configured_models = routing.get("configured_models")
      # DeploymentReport.provenance() deliberately excludes both endpoint and
      # ephemeral deployment_id. The same attested model/image/profile remains
      # score-compatible when reached through a different regional gateway.
      verifier_vllm_identity = {
          "schema_version": 1,
          "profile": routing["profile"],
          "trust": routing.get("trust"),
          "configured_models": list(configured_models),
          "deployment": json.loads(
              json.dumps(
                  deployment,
                  ensure_ascii=True,
                  separators=(",", ":"),
                  sort_keys=True,
              )
          ),
      }
    elif routing["profile"] == "local":
      # A user-managed local endpoint has no deployment attestation, and its
      # address is not part of its route: the model-specific route fingerprint
      # says that the verifier is a model of the user's own server.
      # Do not use the run-global vLLM fingerprint here: it also changes when an
      # unrelated action/user simulator endpoint is added to the same invocation.
      verifier_route = (metadata.get("model_route_fingerprints") or {}).get(
          verifier_model
      )
      if re.fullmatch(r"[0-9a-f]{64}", str(verifier_route or "")) is None:
        raise RuntimeError("local vLLM verifier route identity is unavailable")
      verifier_vllm_identity = {
          "schema_version": 1,
          "profile": "local",
          "trust": routing.get("trust"),
          "verifier_model_behavior": json.loads(
              json.dumps(
                  verifier_behavior,
                  ensure_ascii=True,
                  separators=(",", ":"),
                  sort_keys=True,
              )
          ),
          "unattested_route_fingerprint": verifier_route,
      }
    else:
      raise RuntimeError("hosted vLLM verifier attestation is unavailable")
    identity["verifier_vllm_deployment"] = verifier_vllm_identity
  elif isinstance(verifier_behavior, dict):
    # Native endpoints do not carry a deployment attestation that proves two
    # arbitrary bases or transports are score-equivalent.
    # Bind the frozen scoring-route fingerprint. CredentialSnapshot normalizes
    # only its explicit official-region allowlist; hosted vLLM above instead
    # proves equivalence by tying the live gateway to a validated deployment.
    route_fingerprints = metadata.get("model_scoring_route_fingerprints")
    if not (
        isinstance(route_fingerprints, dict)
        and verifier_model in route_fingerprints
    ):
      raise RuntimeError("native verifier route identity is unavailable")
    verifier_route = route_fingerprints[verifier_model]
    if (
        verifier_route is not None
        and re.fullmatch(r"[0-9a-f]{64}", str(verifier_route)) is None
    ):
      raise RuntimeError("native verifier route identity is invalid")
    identity["verifier_route"] = verifier_route
  if sample_scoring_sha256 is not None:
    identity["sample_scoring_sha256"] = sample_scoring_sha256
  return identity


# Public API releases define different task environments. Even score-only reuse
# must retain the release that produced the trajectory and assertion state.
_FORCE_SCORE_IDENTITY_COMPATIBILITY_FIELDS = frozenset({
    "tool_version",
    "schema_version",
    "harness",
    "agent",
    "action_model",
    "resolved_model_name",
})


# A normal resume must preserve the experiment choices that define the cell's
# model, behavior, tool surface, and harness mode. Whole-corpus bytes and
# physical provider endpoints remain embedded in the result for audit, but are
# deliberately not automatic rerun triggers: operators can target repaired
# tasks with ``--force`` and can resume the same model configuration from a
# different machine or region.
_RESUME_IDENTITY_COMPATIBILITY_FIELDS = frozenset({
    *_FORCE_SCORE_IDENTITY_COMPATIBILITY_FIELDS,
    "user_simulator_model",
    "action_model_behavior",
    "user_simulator_model_behavior",
    "max_model_calls_allowed",
    "harness_execution",
})

_OPENCLAW_SCORING_TRACE_FIELDS = frozenset({
    "execution_trace_format",
    "trace_projection_attestation_digest",
})


def _without_openclaw_scoring_trace_fields(identity: object) -> object:
  """Exclude OpenClaw trace attestation fields from scoring comparison.

  The host binds the trace format and the projection attestation digest into
  an OpenClaw result's scoring identity. They record how the trace was
  captured and do not define the scoring inputs.
  """
  if not isinstance(identity, dict):
    return identity
  normalized = dict(identity)
  for field in _OPENCLAW_SCORING_TRACE_FIELDS:
    normalized.pop(field, None)
  return normalized


def _read_validated_resume_source_identity(
    result_path: str,
    action_model: str,
    *,
    plan: RunPlan,
    current_metadata: dict,
    resolved_model_name: str,
    score_only: bool = False,
    sample_inference_sha256: str | None = None,
) -> tuple[bool, str, dict | None]:
  """Read and validate one prior result's host-stamped inference identity."""
  try:
    actual = read_inference_identity(result_path)
  except (OSError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
    return False, "result inference identity is unreadable", None
  if actual is None:
    return False, "result has no host-stamped inference identity", None
  source_identity = actual
  expected = _resume_inference_identity_projection(
      current_metadata,
      plan,
      action_model,
      resolved_model_name,
      sample_inference_sha256=sample_inference_sha256,
  )
  if not isinstance(actual, dict) or not isinstance(expected, dict):
    return False, "result inference identity is invalid", None
  # Keep the host-owned schema complete even though selected provenance values
  # are audit-only for resume. A missing or unknown field is not silently
  # treated as a valid identity.
  missing_fields = set(expected) - set(actual)
  # An identity without the per-sample digest cannot prove that the
  # same-named task still has the same executable inputs, so a resume that
  # requests a sample digest reruns that cell. Callers that do not request a
  # sample digest compare the remaining fields only. Unknown extra fields
  # also fail closed.
  shape_mismatches = missing_fields | (set(actual) - set(expected))
  compared_fields = (
      _FORCE_SCORE_IDENTITY_COMPATIBILITY_FIELDS
      if score_only
      else _RESUME_IDENTITY_COMPATIBILITY_FIELDS
  )
  mismatches = sorted(
      shape_mismatches
      | {key for key in compared_fields if actual.get(key) != expected.get(key)}
      | (
          {"sample_inference_sha256"}
          if "sample_inference_sha256" in actual
          and actual.get("sample_inference_sha256")
          != expected.get("sample_inference_sha256")
          else set()
      )
  )
  if mismatches:
    return (
        False,
        "inference identity differs in " + ", ".join(mismatches),
        None,
    )
  return True, "", source_identity


def _validate_resume_source_identity(
    result_path: str,
    action_model: str,
    *,
    plan: RunPlan,
    current_metadata: dict,
    resolved_model_name: str,
    score_only: bool = False,
    sample_inference_sha256: str | None = None,
) -> tuple[bool, str]:
  """Validate strict resume or explicit score-only source compatibility."""
  valid, reason, _ = _read_validated_resume_source_identity(
      result_path,
      action_model,
      plan=plan,
      current_metadata=current_metadata,
      resolved_model_name=resolved_model_name,
      score_only=score_only,
      sample_inference_sha256=sample_inference_sha256,
  )
  return valid, reason


def _resume_source_matches_exact_current_identity(
    result_path: str,
    action_model: str,
    *,
    plan: RunPlan,
    current_metadata: dict,
    resolved_model_name: str,
    sample_inference_sha256: str | None = None,
) -> bool:
  """Whether one reusable result has this invocation's exact provenance."""
  try:
    actual = read_inference_identity(result_path)
  except (OSError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
    return False
  if actual is None:
    return False
  expected = _resume_inference_identity_projection(
      current_metadata,
      plan,
      action_model,
      resolved_model_name,
      sample_inference_sha256=sample_inference_sha256,
  )
  return actual == expected


def _resume_source_semantic_input_attested(
    result_path: str,
    *,
    sample_inference_sha256: str,
) -> bool:
  """Whether a source is bound to the current task's inference projection."""
  try:
    actual = read_inference_identity(result_path)
  except (OSError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
    return False
  return (
      isinstance(actual, dict)
      and actual.get("sample_inference_sha256") == sample_inference_sha256
  )


def _read_validated_scoring_source_identity(
    result_path: str,
    *,
    expected: dict,
) -> tuple[bool, str, bool]:
  """Validate one score identity and distinguish absence from drift."""
  try:
    actual = read_scoring_identity(result_path)
    with open(result_path, encoding="utf-8") as result_file:
      payload = json.load(result_file)
  except (OSError, UnicodeDecodeError, json.JSONDecodeError, RuntimeError):
    return False, "result scoring identity is unreadable", True
  if not isinstance(payload, dict) or get_scoring_identity(payload) != actual:
    return False, "result scoring identity changed while reading", True
  if actual is None:
    return False, "result has no host-stamped scoring identity", False
  actual = _without_openclaw_scoring_trace_fields(actual)
  expected = _without_openclaw_scoring_trace_fields(expected)
  if not isinstance(actual, dict) or not isinstance(expected, dict):
    return False, "result scoring identity is invalid", True
  mismatches = sorted(
      (set(expected) ^ set(actual))
      | {
          key
          for key in set(expected) & set(actual)
          if actual[key] != expected[key]
      }
  )
  if mismatches:
    return False, "scoring identity differs in " + ", ".join(mismatches), True
  stamp_valid, stamp_error = validate_scoring_stamp(
      payload,
      expected_verifier_model=(
          str(expected["verifier_model"])
          if expected.get("verifier_model")
          else None
      ),
  )
  if not stamp_valid:
    return False, f"scoring stamp is invalid: {stamp_error}", True
  return True, "", True


def _persisted_run_input_evidence_complete(
    plan: RunPlan, expected_metadata: dict
) -> bool:
  try:
    with open(
        _run_snapshot_path(RESULTS_DIR, plan.eval_name, RUN_TIMESTAMP),
        encoding="utf-8",
    ) as snapshot_file:
      snapshot = json.load(snapshot_file)
  except (OSError, json.JSONDecodeError):
    return False
  return isinstance(snapshot, dict) and _run_input_evidence_projection(
      snapshot, plan
  ) == _run_input_evidence_projection(expected_metadata, plan)


def _persisted_run_certification_matches(
    plan: RunPlan,
    expected: dict,
    expected_metadata: dict,
    expected_selected_cases: list[dict],
) -> bool:
  try:
    with open(
        _run_snapshot_path(RESULTS_DIR, plan.eval_name, RUN_TIMESTAMP),
        encoding="utf-8",
    ) as snapshot_file:
      snapshot = json.load(snapshot_file)
  except (OSError, json.JSONDecodeError):
    return False
  return (
      isinstance(snapshot, dict)
      and snapshot.get("certification") == expected
      and _run_input_evidence_projection(snapshot, plan)
      == _run_input_evidence_projection(expected_metadata, plan)
      and snapshot.get("declared_case_count") == len(expected_selected_cases)
      and snapshot.get("declared_cases") == expected_selected_cases
  )


def _record_dataset_sample_dir(eval_name, sample_dir):
  """Record the content-addressed sample dir on this run's snapshot.

  Lets the viewer map this eval back to the per-sample JSON files (which carry
  gold trajectories and other task metadata the result JSONs omit). When the
  recorded dir is unavailable, the viewer infers the dir from the `--input`
  path in the recorded command. Best-effort: a write failure must never fail
  an otherwise-successful eval.
  """
  _update_run_snapshot(
      RESULTS_DIR,
      eval_name,
      RUN_TIMESTAMP,
      {"dataset_sample_dir": os.path.abspath(sample_dir)},
  )


def _declared_matrix_certification(
    selected_cases: list[dict],
    outcome_report: dict,
    *,
    runtime_build_attested: bool,
    model_deployment_attested: bool,
    resume_source_validator=None,
    semantic_source_validator=None,
    scoring_source_validator=None,
    exact_resume_source_validator=None,
) -> dict:
  """Combine current scores with compatible, provenance-visible reuse."""
  resumed_candidates = [
      case
      for case in selected_cases
      if not case["scheduled"] and case["state_at_start"] == "scored"
  ]
  resumed_scored = sum(
      _scheduled_case_outcome({
          **case,
          "expected_result_path": case.get("result_path_at_start"),
      }).get("category")
      == "ordinary_model_outcome"
      for case in resumed_candidates
  )
  resumed_invalid = len(resumed_candidates) - resumed_scored
  resumed_cases = sum(not case["scheduled"] for case in selected_cases)
  reused_inference_cases = sum(
      not bool(case.get("do_inference")) for case in selected_cases
  )
  reused_inference_identity_invalid = 0
  reused_inference_semantic_input_invalid = 0
  resumed_scoring_identity_invalid = 0
  reused_inference_provenance_mismatch = 0
  assertion_rechecked_cases = 0
  for case in selected_cases:
    if case.get("do_inference"):
      continue
    rechecked_assertion = bool(case.get("recheck_assertion"))
    if rechecked_assertion:
      assertion_rechecked_cases += 1
    # Re-running an assertion proves neither that the source result's
    # inference inputs equal the current task nor that their semantics are
    # compatible. Preserve those facts as explicitly unattested even when a
    # source identity was retained byte-for-byte for copy integrity.
    still_attested = (
        False
        if rechecked_assertion
        else bool(case.get("source_input_identity_attested"))
    )
    if still_attested and resume_source_validator is not None:
      source_path = case.get("result_path_at_start")
      action_model = case.get("action_model")
      sample_file = case.get("sample_file")
      if not all(
          isinstance(value, str)
          for value in (source_path, action_model, sample_file)
      ):
        still_attested = False
      else:
        validation = resume_source_validator(
            source_path, action_model, sample_file
        )
        still_attested = bool(validation[0])
    elif not rechecked_assertion and resume_source_validator is None:
      still_attested = False
    if not still_attested:
      reused_inference_identity_invalid += 1
    semantic_attested = (
        False
        if rechecked_assertion
        else bool(case.get("source_semantic_input_attested"))
    )
    if not rechecked_assertion and semantic_source_validator is not None:
      source_path = case.get("result_path_at_start")
      sample_file = case.get("sample_file")
      if isinstance(source_path, str) and isinstance(sample_file, str):
        semantic_attested = bool(
            semantic_source_validator(source_path, sample_file)
        )
      else:
        semantic_attested = False
    if not semantic_attested:
      reused_inference_semantic_input_invalid += 1
    if not case.get("scheduled") and case.get("state_at_start") == "scored":
      scoring_attested = bool(case.get("source_scoring_input_attested"))
      if scoring_source_validator is not None:
        source_path = case.get("result_path_at_start")
        action_model = case.get("action_model")
        sample_file = case.get("sample_file")
        if all(
            isinstance(value, str)
            for value in (source_path, action_model, sample_file)
        ):
          scoring_attested = bool(
              scoring_source_validator(source_path, action_model, sample_file)[
                  0
              ]
          )
        else:
          scoring_attested = False
      if not scoring_attested:
        resumed_scoring_identity_invalid += 1
    exact_current = False
    if not rechecked_assertion and exact_resume_source_validator is not None:
      source_path = case.get("result_path_at_start")
      action_model = case.get("action_model")
      sample_file = case.get("sample_file")
      if all(
          isinstance(value, str)
          for value in (source_path, action_model, sample_file)
      ):
        exact_current = bool(
            exact_resume_source_validator(
                source_path, action_model, sample_file
            )
        )
    if not exact_current:
      reused_inference_provenance_mismatch += 1
  current_scored = int(outcome_report.get("scored") or 0)
  scored = resumed_scored + current_scored
  fully_scored = bool(selected_cases) and scored == len(selected_cases)
  semantic_input_compatibility_attested = (
      reused_inference_identity_invalid == 0
      and reused_inference_semantic_input_invalid == 0
  )
  scoring_input_compatibility_attested = resumed_scoring_identity_invalid == 0
  exact_current_input_identity_attested = (
      reused_inference_provenance_mismatch == 0
  )
  ordinary_certified = (
      fully_scored
      and semantic_input_compatibility_attested
      and scoring_input_compatibility_attested
  )
  # `--force_score` deliberately creates a matrix of stored inference whose
  # current assertion and verifier outputs are complete. Such a matrix may
  # publish a descriptive aggregate only when every declared cell crossed that
  # explicit path. It is never ordinary-resume compatible or release certified.
  historical_recheck_publication_compatible = (
      fully_scored
      and bool(selected_cases)
      and assertion_rechecked_cases == len(selected_cases)
  )
  publication_compatible = (
      ordinary_certified or historical_recheck_publication_compatible
  )
  return {
      "scope": "current_selection_completeness",
      "declared_case_count": len(selected_cases),
      "scheduled_case_count": sum(
          bool(case["scheduled"]) for case in selected_cases
      ),
      "resumed_scored_case_count": resumed_scored,
      "resumed_invalid_case_count": resumed_invalid,
      "current_run_scored_case_count": current_scored,
      "scored_case_count": scored,
      "fully_scored": fully_scored,
      "resumed_case_count": resumed_cases,
      "reused_inference_case_count": reused_inference_cases,
      "assertion_rechecked_case_count": assertion_rechecked_cases,
      "reused_inference_identity_invalid_case_count": (
          reused_inference_identity_invalid
      ),
      "reused_inference_semantic_input_invalid_case_count": (
          reused_inference_semantic_input_invalid
      ),
      "resumed_scoring_identity_invalid_case_count": (
          resumed_scoring_identity_invalid
      ),
      "reused_inference_provenance_mismatch_case_count": (
          reused_inference_provenance_mismatch
      ),
      "semantic_input_compatibility_attested": (
          semantic_input_compatibility_attested
      ),
      "scoring_input_compatibility_attested": (
          scoring_input_compatibility_attested
      ),
      "exact_current_input_identity_attested": (
          exact_current_input_identity_attested
      ),
      "runtime_build_attested": bool(runtime_build_attested),
      "model_deployment_attested": bool(model_deployment_attested),
      "mixed_inference_provenance": (
          bool(assertion_rechecked_cases)
          or (
              semantic_input_compatibility_attested
              and not exact_current_input_identity_attested
          )
      ),
      "historical_recheck_publication_compatible": (
          historical_recheck_publication_compatible
      ),
      # Same value as ``exact_current_input_identity_attested``. "Current"
      # means exact current provenance here; semantic compatibility is
      # reported separately above.
      "current_input_identity_attested": exact_current_input_identity_attested,
      "resume_compatible": ordinary_certified,
      # Release publication is deliberately stricter than ordinary resume.
      # Compatible task-level reuse may continue across audit-only provenance
      # changes, but a mixed-provenance aggregate must not silently present
      # itself as a current, publishable result.
      "release_certified": (
          ordinary_certified
          and exact_current_input_identity_attested
          and runtime_build_attested
          and model_deployment_attested
      ),
      # Ordinary aggregate publication is about complete, compatible scores.
      # Runtime/deployment provenance remains available separately through
      # ``release_certified`` and must not make a valid prebuilt-image run
      # exit nonzero.
      "publication_compatible": publication_compatible,
      # ``certified`` is the strict identity/provenance claim. It is not the
      # ordinary publication or command-success gate; that gate is
      # ``publication_compatible``.
      "certified": (
          ordinary_certified
          and exact_current_input_identity_attested
          and runtime_build_attested
          and model_deployment_attested
      ),
  }


def _aggregate_publication_block_message(declared_matrix: dict) -> str:
  """Explain a closed aggregate gate without inventing missing cases."""
  if not declared_matrix.get("fully_scored"):
    return (
        "The selected sample/model matrix is not completely scored; aggregate"
        " score publication is blocked. Per-case results and the outcome"
        " report were preserved. Rerun security/infra/unresolved or missing"
        " cases, then inspect the outcome report and logs."
    )
  if not declared_matrix.get(
      "publication_compatible", declared_matrix.get("certified")
  ):
    return (
        "The selected sample/model matrix is fully scored but contains"
        " incompatible inference or scoring inputs, so aggregate score"
        " publication is blocked. Per-case results and the outcome report"
        " were preserved."
    )
  return (
      "The selected sample/model matrix is fully scored and compatible,"
      " but another aggregate publication gate did not pass. Per-case results"
      " and the outcome report were preserved; inspect the report's gate and"
      " curator-finalization fields before retrying."
  )


def _mixed_provenance_warning(declared_matrix: dict) -> str | None:
  """Console text for results reused from a different runtime provenance.

  Resuming across a rebuilt Docker image or a new commit is allowed, so the
  matrix still publishes, but the mix is otherwise visible only in the outcome
  report JSON. Say so in the run output where an operator will see it.
  """
  mismatched = declared_matrix.get(
      "reused_inference_provenance_mismatch_case_count"
  )
  if isinstance(mismatched, bool) or not isinstance(mismatched, int):
    return None
  if mismatched <= 0:
    return None
  declared = declared_matrix.get("declared_case_count")
  of_declared = (
      f" of {declared}"
      if isinstance(declared, int) and not isinstance(declared, bool)
      else ""
  )
  return (
      f"WARNING: {mismatched}{of_declared} declared case(s) reuse inference"
      " produced under a different runtime provenance (for example another"
      " Docker image or commit than this run). They are accepted as"
      " semantically compatible but not exactly identical, so this matrix is"
      " not release-certified. See declared_matrix_mixed_inference_provenance"
      " in the outcome report."
  )


def _host_checkout_clean_commit_recorded(metadata: dict) -> bool:
  """Whether metadata records a clean commit (not full runtime attestation)."""
  return (
      bool(re.fullmatch(r"[0-9a-f]{40}", str(metadata.get("git_commit") or "")))
      and metadata.get("git_dirty") is False
  )


def _aggregate_publication_allowed(
    scheduled_tasks: list[dict],
    outcome_report: dict,
    declared_matrix: dict,
    *,
    curator_finalization: dict | None = None,
) -> tuple[bool, bool]:
  """Return (publishable, current-outcomes-complete) for one invocation."""
  scheduled_count = len(scheduled_tasks)
  current_outcomes_complete = (
      bool(
          outcome_report.get(
              "scheduled_publication_gate_passed",
              outcome_report.get("publication_gate_passed"),
          )
      )
      and outcome_report.get("attempted") == scheduled_count
      and outcome_report.get("scored") == scheduled_count
  ) or (
      not scheduled_tasks
      and outcome_report.get("attempted") == 0
      and "error" not in outcome_report
  )
  curator_complete = curator_finalization is None or curator_finalization.get(
      "status"
  ) in {"not_required", "succeeded"}
  provenance = (
      curator_finalization.get("skill_provenance")
      if isinstance(curator_finalization, dict)
      else None
  )
  provenance_complete = not isinstance(provenance, dict) or provenance.get(
      "status"
  ) in {"not_required", "succeeded"}
  return (
      current_outcomes_complete
      and bool(
          declared_matrix.get(
              "publication_compatible", declared_matrix.get("certified")
          )
      )
      and curator_complete
      and provenance_complete,
      current_outcomes_complete,
  )


def _finalize_outcome_gate_after_certification(
    plan: RunPlan,
    certification: dict,
    run_metadata: dict,
    selected_cases: list[dict],
    outcome_report: dict,
    declared_matrix: dict,
    *,
    aggregate_publishable: bool,
    publication_gate_state: str = "final",
) -> dict:
  """Advance the CSV gate only after exact certification is durable."""
  if not _persisted_run_certification_matches(
      plan, certification, run_metadata, selected_cases
  ):
    raise SystemExit(
        "Run certification could not be persisted with its exact input"
        " evidence; aggregate publication is blocked. Per-case results and"
        " the provisional outcome report were preserved."
    )
  try:
    return _finalize_outcome_accounting(
        outcome_report,
        selected_cases,
        declared_matrix,
        publication_gate_passed=aggregate_publishable,
        publication_gate_state=publication_gate_state,
    )
  except (OSError, RuntimeError) as error:
    raise SystemExit(
        "Final declared-matrix outcome gate could not be persisted;"
        " aggregate publication is blocked."
    ) from error


def _record_run_timing(eval_name, started_at, ended_at, elapsed_minutes):
  """Record this run's timing on its snapshot once the eval finishes.

  Adds `started_at` / `ended_at` (ISO 8601, in UTC) and `elapsed_minutes`;
  the index rebuild mirrors them to the top level when this is the newest
  run. Best-effort: a timing-write failure must never fail an
  otherwise-successful eval.
  """
  _update_run_snapshot(
      RESULTS_DIR,
      eval_name,
      RUN_TIMESTAMP,
      {
          "started_at": utc_timestamp(started_at),
          "ended_at": utc_timestamp(ended_at),
          "elapsed_minutes": round(elapsed_minutes, 2),
      },
  )


def _resolved_model_names(plan: RunPlan, vllm_routing: dict | None) -> dict:
  """Return the name that every result of the run records as its model.

  The names are by action model. Runner, container, and host-side scorer all
  use the canonical helper.
  """
  fingerprint = vllm_routing.get("fingerprint") if vllm_routing else None
  return {
      action_model: canonical_model_name(
          action_model,
          vllm_profile=plan.vllm_profile,
          vllm_routing_fingerprint=fingerprint,
      )
      for action_model in plan.action_models
  }


def _resume_checks(
    plan: RunPlan, run_metadata: dict, resolved_model_names: dict
) -> dict:
  """Return what decides which stored results a run reuses.

  The result is the arguments of `build_schedule` that follow from the run
  metadata: the inference and scoring identities of the run, by action model,
  and the checks of a stored result against them.
  """
  inference_identities = {
      action_model: _resume_inference_identity_projection(
          run_metadata,
          plan,
          action_model,
          resolved_model_names[action_model],
      )
      for action_model in plan.action_models
  }
  scoring_identities = {
      action_model: _scoring_identity_projection(
          run_metadata,
          plan,
          action_model,
          resolved_model_names[action_model],
      )
      for action_model in plan.action_models
  }

  def resume_source_validator(
      result_path: str, action_model: str, sample_file: str
  ) -> tuple[bool, str, dict | None]:
    sample_inference_sha256, _ = sample_input_digests(sample_file)
    return _read_validated_resume_source_identity(
        result_path,
        action_model,
        plan=plan,
        current_metadata=run_metadata,
        resolved_model_name=resolved_model_names[action_model],
        sample_inference_sha256=sample_inference_sha256,
    )

  def semantic_source_validator(result_path: str, sample_file: str) -> bool:
    sample_inference_sha256, _ = sample_input_digests(sample_file)
    return _resume_source_semantic_input_attested(
        result_path,
        sample_inference_sha256=sample_inference_sha256,
    )

  def scoring_source_validator(
      result_path: str, action_model: str, sample_file: str
  ) -> tuple[bool, str, bool]:
    _, sample_scoring_sha256 = sample_input_digests(sample_file)
    expected = {
        **scoring_identities[action_model],
        "sample_scoring_sha256": sample_scoring_sha256,
    }
    return _read_validated_scoring_source_identity(
        result_path, expected=expected
    )

  return {
      "inference_identities": inference_identities,
      "scoring_identities": scoring_identities,
      "resume_source_validator": resume_source_validator,
      "semantic_source_validator": semantic_source_validator,
      "scoring_source_validator": scoring_source_validator,
  }


def _stored_vllm_routing(plan: RunPlan) -> dict | None:
  """Return the vLLM route that the results in the run folder were made with.

  The record is the one that a run of this evaluation wrote to its metadata
  after the server had answered. The stored results name its route in their
  model name, so the record of another route is never returned.

  None when the run uses no vLLM model, when the folder holds no result of a
  vLLM route, and when a model other than the evaluated one is served by
  vLLM: the user simulator or the verifier then needs the server too.
  """
  if plan.vllm_profile is None:
    return None
  for model in plan.credential_models:
    if model in plan.action_models:
      continue
    configuration = get_model_configuration(
        model, vllm_profile=plan.vllm_profile
    )
    if getattr(configuration, "transport", "native") == "vllm":
      return None
  held_model = run_model(os.path.join(RESULTS_DIR, plan.eval_name))
  if held_model is None:
    return None
  for snapshot in reversed(_load_run_snapshots(RESULTS_DIR, plan.eval_name)):
    routing = snapshot.get("vllm_routing")
    if not (
        isinstance(routing, dict)
        and routing.get("provider") == "vllm"
        and routing.get("profile") == plan.vllm_profile
        and re.fullmatch(r"[0-9a-f]{64}", str(routing.get("fingerprint") or ""))
    ):
      continue
    if set(_resolved_model_names(plan, routing).values()) == {held_model}:
      return routing
  return None


def _a_case_needs_the_model(
    plan: RunPlan, args, vllm_routing: dict, run_metadata_inputs: dict
) -> bool:
  """Return whether a run on a stored vLLM route has a case to run.

  Each case is scheduled as `_main_impl` schedules it, in a folder of its own
  and without printing, and none of it is kept: only whether the case is run
  with the model. The first case that is ends the search. The cases of a run
  that has none are scored or reused, which needs no server.

  Args:
    plan: The plan of the run.
    args: The arguments of the runner.
    vllm_routing: The route that the stored results were made with.
    run_metadata_inputs: What the run metadata records besides the plan and
      the route, as the arguments of `_run_metadata_record`.
  """
  if getattr(args, "force_score", False):
    # Scoring stored results again runs no case.
    return False
  run_metadata = _run_metadata_record(
      plan, vllm_routing=vllm_routing, **run_metadata_inputs
  )
  if not _run_input_evidence_complete(run_metadata, plan):
    # The run stops on this below, as it does when the server has answered.
    return True
  resolved_model_names = _resolved_model_names(plan, vllm_routing)
  sample_files = _materialize_selected_samples(
      plan, run_metadata["dataset_sha256"], limit=getattr(args, "limit", None)
  )
  resume_checks = _resume_checks(plan, run_metadata, resolved_model_names)
  newest_results = latest_results_in_dir(
      os.path.join(RESULTS_DIR, plan.eval_name)
  )

  def stored_result_size(sample_file: str) -> int:
    sample_id = os.path.splitext(os.path.basename(sample_file))[0]
    try:
      return os.path.getsize(newest_results[clean_sample_id(sample_id)])
    except (KeyError, OSError):
      return -1

  # A case without a result, and a case with a small one such as a skip, is
  # the likely one to need the model. Those are read first, so that a run
  # with cases left does not read the large results of its finished ones
  # here. The order changes how long the answer takes and not the answer.
  with tempfile.TemporaryDirectory(prefix="multiverse-schedule-") as stage_root:
    for sample_file in sorted(sample_files, key=stored_result_size):
      schedule = build_schedule(
          [sample_file],
          plan,
          resolved_model_names=resolved_model_names,
          results_dir=RESULTS_DIR,
          stage_run_root=stage_root,
          run_timestamp=RUN_TIMESTAMP,
          force=False,
          force_score=False,
          limit=None,
          output=lambda _line: None,
          **resume_checks,
      )
      if any(task.do_inference for task in schedule.tasks):
        return True
  return False


def _hold_eval_run_lock(eval_name: str) -> None:
  """Take this eval's run lock for the life of the process, or exit."""
  global _EVAL_RUN_LOCK_FD
  if _EVAL_RUN_LOCK_FD is not None:
    return
  try:
    _EVAL_RUN_LOCK_FD = acquire_eval_run_lock(
        os.path.join(RESULTS_DIR, eval_name)
    )
  except EvalAlreadyRunningError as error:
    raise SystemExit(str(error)) from error


def _main_impl(args):
  global _ACTIVE_INTERRUPT_FINISHER
  runtime_build_record, runtime_build_record_error = (
      _consume_runtime_build_attestation_from_environment()
  )
  # Reports to the progress display of `multiverse eval`; without one, every
  # call on it returns at once.
  progress = ProgressEvents.from_environment()
  if (
      getattr(args, "force", False) is True
      and getattr(args, "force_score", False) is True
  ):
    raise SystemExit("--force and --force_score are mutually exclusive")
  raw_api_version = getattr(args, "api_version", None)
  if not isinstance(raw_api_version, str):
    raw_api_version = None
  try:
    args.api_version = get_api_version(raw_api_version)
  except ValueError as error:
    raise SystemExit(str(error)) from error
  os.environ["MULTIVERSE_API_VERSION"] = args.api_version

  raw_vllm_profile = getattr(args, "vllm_profile", None)
  if not isinstance(raw_vllm_profile, str):
    raw_vllm_profile = None
  try:
    args.vllm_profile = validate_vllm_selection(
        (
            str(args.action_model),
            str(args.user_simulator_model),
            str(
                getattr(args, "verifier_model", None)
                or args.user_simulator_model
            ),
        ),
        raw_vllm_profile,
    )
  except ValueError as error:
    raise SystemExit(str(error)) from error
  if args.vllm_profile is None:
    os.environ.pop(VLLM_PROFILE_ENV, None)
  else:
    os.environ[VLLM_PROFILE_ENV] = args.vllm_profile

  input_path = sample_extraction.resolve_input_reference(
      getattr(args, "input", None), PROJECT_ROOT
  )

  # Wall-clock bracket for the whole eval. monotonic() drives the elapsed
  # figure (immune to clock adjustments); the datetime is for the human-
  # readable started_at/ended_at recorded in run_metadata.json.
  import time as _time

  _eval_t0 = _time.monotonic()
  _eval_started_at = utc_now()

  # Auto-generate a descriptive eval_name when none was provided.
  if not args.eval_name:
    args.eval_name = generate_eval_name(args)
    logger.info(f"No --eval_name given; using generated name: {args.eval_name}")

  # Preflight the --samples selector BEFORE any side effect (run metadata,
  # sample materialization, harness/worker reservation). A selector that
  # matches nothing or only part of its requested IDs must fail here, with
  # the same diagnostic the Click preflight prints.
  _preflight_sample_selection(args)

  # Resolve every role against one custom-catalog revision. Worker threads
  # inherit this value and evaluator containers receive the same snapshot.
  capture_model_catalog_snapshot()

  sample_type = args.samples or None

  plan = RunPlan.from_args(
      args,
      input_path=input_path,
      sample_selector=sample_type,
      tool_version=args.api_version,
  )
  # One invocation per eval at a time: the eval directory has a single outcome
  # gate, so a concurrent run of the same eval supersedes this one's gate.
  # Held until main() releases it, before any run metadata is written.
  _hold_eval_run_lock(plan.eval_name)
  # A folder under the results directory is one run or a group of runs. Stop
  # before anything is written when the folder of this run would be both.
  try:
    check_run_folder_is_free(RESULTS_DIR, plan.eval_name)
  except RunFolderConflictError as error:
    raise SystemExit(str(error)) from error
  _hermes_self = getattr(args, "hermes_self_improving", False) is True
  try:
    _validate_hermes_si_causal_preflight(
        plan, hermes_self_improving=_hermes_self
    )
  except ValueError as error:
    raise SystemExit(str(error)) from error
  try:
    _validate_reasoning_effort_override(plan)
  except ValueError as error:
    raise SystemExit(str(error)) from error

  # Normalize behavior-changing Hermes mode before recording run identity or
  # deciding whether a stored inference can be reused.
  from multiverse.harnesses.hermes.backend import parse_curator_cadence

  _cadence_raw = getattr(args, "hermes_curator_cadence", None)
  if _hermes_self and _cadence_raw is None:
    _cadence_raw = "per_eval"
  _cadence_kind, _cadence_interval = parse_curator_cadence(_cadence_raw)
  _hermes_persistent_skills = getattr(args, "hermes_persistent_skills", None)
  if _hermes_self and not _hermes_persistent_skills:
    _hermes_persistent_skills = os.path.join(
        RESULTS_DIR, plan.eval_name, "hermes_skills"
    )
  if _hermes_persistent_skills:
    _hermes_persistent_skills = os.path.abspath(_hermes_persistent_skills)
  if plan.harness == "hermes":
    harness_execution = {
        "self_improving": _hermes_self,
        "curator_cadence_kind": _cadence_kind,
        "curator_cadence_interval": _cadence_interval,
        "persistent_skills_dir": _hermes_persistent_skills,
        "reasoning_effort": _effective_hermes_reasoning_effort(),
    }
  else:
    harness_execution = None

  # Freeze every credential used by this invocation only after the complete
  # run identity and sample selector pass preflight. MULTIVERSE_ENV_FILE exists for
  # isolated worktrees and CI; normal runs continue to use this checkout's
  # .env. Later EnvConfig/key-rotator loads are bound to this snapshot and
  # cannot observe edits to either source.
  # The address of the user's own vLLM server comes from the command line and
  # from nowhere else.
  try:
    local_vllm_base = local_vllm_api_base(
        getattr(args, "vllm_host", None), getattr(args, "vllm_port", None)
    )
  except ValueError as error:
    raise SystemExit(f"Error: --vllm_host / --vllm_port: {error}") from error
  credential_snapshot = create_credential_snapshot(
      plan.credential_models,
      env_path=env_path,
      vllm_profile=plan.vllm_profile,
      local_vllm_base=local_vllm_base,
  )
  install_credential_snapshot(credential_snapshot)
  model_route_fingerprints = _model_route_fingerprints(
      credential_snapshot, plan.credential_models
  )
  model_scoring_route_fingerprints = _model_scoring_route_fingerprints(
      credential_snapshot, plan.credential_models
  )

  def check_vllm_server():
    return preflight_selected_vllm(
        plan.credential_models,
        credential_snapshot,
        vllm_profile=plan.vllm_profile,
        report_path=credential_snapshot.value(DEPLOYMENT_REPORT_ENV),
        harness=plan.harness,
        action_model_names=plan.action_models,
    )

  # A selected vLLM route is gated once at run level before any sample is
  # scheduled. The explicit profile chooses the endpoint/key view and trust
  # policy; the returned non-secret fingerprint becomes result identity.
  #
  # A folder that holds results names the route they were made with. The
  # server of such a run is asked further below, and only when a case has to
  # be run with the model. --force runs every case again, so it asks here.
  stored_vllm_routing = (
      None if getattr(args, "force", False) else _stored_vllm_routing(plan)
  )
  vllm_routing = stored_vllm_routing or check_vllm_server()

  # An evaluation is tied to one model. Stop before anything is written when
  # its folder holds results of another one.
  def stop_if_results_of_another_model_are_held():
    try:
      for resolved_model_name in resolved_model_names.values():
        check_evaluation_model(RESULTS_DIR, plan.eval_name, resolved_model_name)
    except RunFolderConflictError as error:
      raise SystemExit(str(error)) from error

  resolved_model_names = _resolved_model_names(plan, vllm_routing)
  stop_if_results_of_another_model_are_held()

  primary_runtime_images = _freeze_primary_runtime_images(args)
  # Do not rebuild every image a second time merely to attest it. The exact
  # IDs supplied by the launcher remain audit metadata.
  plan = replace(plan, image_name=args.image_name)

  # Sweep orphan containers from prior runs that died before they could
  # clean themselves up (Ctrl-C, OOM, daemon hiccup). Live concurrent runs
  # are left alone because their pid-label resolves in /proc.
  cleanup_orphan_containers()

  # Propagate our pid to harness setup modules so the containers they spawn
  # carry the same label as ours. Without this, agent containers would be
  # unlabeled and cleanup_orphan_containers would skip them.
  os.environ["MULTIVERSE_RUN_PID"] = MULTIVERSE_RUN_PID
  os.environ["MULTIVERSE_RUN_LABEL"] = MULTIVERSE_RUN_LABEL
  os.environ["MULTIVERSE_RUN_STARTTIME"] = MULTIVERSE_RUN_STARTTIME
  os.environ["MULTIVERSE_RUN_NONCE"] = MULTIVERSE_RUN_NONCE
  os.environ["MULTIVERSE_RUN_OWNER_VERSION"] = MULTIVERSE_RUN_OWNER_VERSION

  configure_runtime_images(
      plan.harness,
      hermes_self_improving=bool(getattr(args, "hermes_self_improving", False)),
  )
  runtime_build_attestation = _runtime_build_attestation_evidence(
      runtime_build_record,
      runtime_build_record_error,
      primary_runtime_images,
      harness=plan.harness,
      harness_runtime_images=runtime_image_metadata(),
  )

  # What the run metadata records besides the plan and the vLLM route.
  run_metadata_inputs = {
      "primary_runtime_images": primary_runtime_images,
      "runtime_build_attestation": runtime_build_attestation,
      "harness_execution": harness_execution,
      "model_route_fingerprints": model_route_fingerprints,
      "model_scoring_route_fingerprints": model_scoring_route_fingerprints,
      "resource_admission": admission_policy_metadata(
          include_openclaw=plan.harness == "openclaw"
      ),
  }

  # A run that has no case left to run with the model, because only scoring is
  # left or every case is scored, needs no server and makes no connection to
  # one: it keeps the route of its stored results. Any other run asks the
  # server now, and stops as above when the server is another route.
  if stored_vllm_routing is not None:
    if _a_case_needs_the_model(
        plan, args, stored_vllm_routing, run_metadata_inputs
    ):
      vllm_routing = check_vllm_server()
      resolved_model_names = _resolved_model_names(plan, vllm_routing)
      stop_if_results_of_another_model_are_held()
    else:
      print(
          "[Runner] No case of this run has to be run with the model: the"
          " vLLM server is not contacted."
      )

  # Persist how this run was invoked so the viewer can surface it later.
  run_metadata = _write_run_metadata(
      plan, vllm_routing=vllm_routing, **run_metadata_inputs
  )
  if not _persisted_run_input_evidence_complete(plan, run_metadata):
    raise SetupInfrastructureError(
        error_kind="run_metadata_persistence_failed",
        phase="run_metadata",
        detail=(
            "the current run metadata snapshot could not be persisted before"
            " evaluation"
        ),
    )

  print("=== API key resolution (host-side) ===")
  for m in plan.action_models:
    _print_api_key_for_model("action", m, vllm_profile=plan.vllm_profile)
  _print_api_key_for_model(
      "framework", plan.user_simulator_model, vllm_profile=plan.vllm_profile
  )
  if plan.verifier_model != plan.user_simulator_model:
    _print_api_key_for_model(
        "verifier", plan.verifier_model, vllm_profile=plan.vllm_profile
    )
  print("=" * 40)

  sample_files = _materialize_selected_samples(
      plan, run_metadata["dataset_sha256"], limit=args.limit
  )

  # Create queues
  task_queue = Queue()
  results_queue = Queue()
  curator_usage_queue = Queue()
  curator_usage_events: list[dict] = []

  resume_checks = _resume_checks(plan, run_metadata, resolved_model_names)
  _resume_source_validator = resume_checks["resume_source_validator"]
  _semantic_source_validator = resume_checks["semantic_source_validator"]
  _scoring_source_validator = resume_checks["scoring_source_validator"]

  def _exact_resume_source_validator(
      result_path: str, action_model: str, sample_file: str
  ) -> bool:
    sample_inference_sha256, _ = sample_input_digests(sample_file)
    return _resume_source_matches_exact_current_identity(
        result_path,
        action_model,
        plan=plan,
        current_metadata=run_metadata,
        resolved_model_name=resolved_model_names[action_model],
        sample_inference_sha256=sample_inference_sha256,
    )

  # Create a timestamped log directory for this run. Reuse the module-level
  # RUN_TIMESTAMP (subsecond-ordered with a collision nonce; see config.py)
  # so concurrent runners started in the same second get distinct paths.
  log_dir = f"{LOGS_DIR}/{plan.eval_name}_{RUN_TIMESTAMP}"
  stage_run_root = os.path.join(
      OUTPUT_DIR,
      ".staging",
      _sanitize_eval_part(plan.eval_name),
      f"{RUN_TIMESTAMP}-p{MULTIVERSE_RUN_PID}-{uuid.uuid4().hex[:12]}",
  )

  # Tee all tqdm.write output to log_dir/runner.log so harness-startup
  # failures, port collisions, container-log tails, etc. are captured for
  # post-mortem. Without this the only place those messages appear is the
  # terminal where `multiverse eval` was launched.
  runner_log_path = os.path.abspath(f"{log_dir}/runner.log")
  _runner_log_fp = None
  tqdm_tee_installed = False
  _orig_tqdm_write = tqdm.write
  _orig_tqdm_write_descriptor = vars(tqdm).get(
      "write", _MISSING_TQDM_WRITE_DESCRIPTOR
  )

  def _tqdm_write_tee(s, file=None, end="\n", nolock=False):
    safe_s = redact_credential_text(
        str(s), credential_snapshot.credential_values
    )
    try:
      _runner_log_fp.write(f"[{utc_timestamp()}] {safe_s}{end}")
    except Exception:
      pass
    return _orig_tqdm_write(safe_s, file=file, end=end, nolock=nolock)

  # Install an interrupt owner before the destructive scheduler can remove or
  # demote any targeted result. The exact pending report is written below; the
  # precomputed identity also lets an interrupt that lands after its atomic
  # replace but before the function returns annotate that durable gate.
  pending_outcome_for_interrupt = {
      "eval_name": plan.eval_name,
      "run_ts": RUN_TIMESTAMP,
      "path": os.path.join(
          RESULTS_DIR,
          plan.eval_name,
          f"outcome_report.{RUN_TIMESTAMP}.json",
      ),
  }
  preworker_shutdown_event = threading.Event()
  preworker_cleanup_failures = queue.Queue()

  def _persist_interrupt_and_exit(
      outcome_gate: dict | None,
      failures: list[dict],
      shutdown_event: threading.Event,
      failure_log_message: str,
  ) -> None:
    cleanup_failure_reason = (
        _bounded_shutdown_cleanup_reason(
            failures, credential_snapshot.credential_values
        )
        if failures
        else None
    )
    while True:
      try:
        _write_interrupted_outcome_accounting(
            outcome_gate,
            cleanup_failure_reason=cleanup_failure_reason,
        )
        break
      except (KeyboardInterrupt, SystemExit):
        shutdown_event.set()
        continue
      except Exception:  # noqa: BLE001
        logger.exception(failure_log_message)
        break
    raise SystemExit(_termination_exit_code()) from None

  def finish_preworker_interrupt(
      interrupt_error: BaseException | None = None,
  ) -> None:
    """Close the pre-worker gate and prove private setup is gone."""
    failures = []
    attached_failure = _attached_shutdown_cleanup_failure(interrupt_error)
    if attached_failure is not None:
      failures.append(attached_failure)

    def restore_tqdm_write():
      if not tqdm_tee_installed:
        return
      if _orig_tqdm_write_descriptor is _MISSING_TQDM_WRITE_DESCRIPTOR:
        try:
          delattr(tqdm, "write")
        except AttributeError:
          pass
      else:
        tqdm.write = _orig_tqdm_write_descriptor

    def close_runner_log():
      if _runner_log_fp is not None:
        _runner_log_fp.close()

    _retry_through_interrupts(
        restore_tqdm_write,
        preworker_shutdown_event,
        failures,
        "runner_log_restore",
    )
    _retry_through_interrupts(
        close_runner_log,
        preworker_shutdown_event,
        failures,
        "runner_log_close",
    )

    failures.extend(
        _cleanup_interrupted_worker_pool(
            [],
            preworker_shutdown_event,
            stage_run_root,
            preworker_cleanup_failures,
        )
    )
    _persist_interrupt_and_exit(
        pending_outcome_for_interrupt,
        failures,
        preworker_shutdown_event,
        "Could not persist pre-worker interrupt evidence",
    )

  _ACTIVE_INTERRUPT_FINISHER = finish_preworker_interrupt

  # Close the newest aggregate gate before build_schedule performs any
  # destructive --force deletion. The selection is
  # filled in after scheduling; this preliminary record exists solely so a
  # process crash cannot leave a partially mutated result tree with no gate.
  try:
    pending_outcome_for_interrupt = _write_pending_outcome_accounting(
        RESULTS_DIR,
        plan.eval_name,
        RUN_TIMESTAMP,
        [],
    )
    os.makedirs(log_dir, exist_ok=True)
    os.makedirs(stage_run_root, mode=0o700, exist_ok=False)
    os.chmod(stage_run_root, 0o700)
    _runner_log_fp = open(runner_log_path, "a", buffering=1)
    tqdm.write = staticmethod(_tqdm_write_tee)
    tqdm_tee_installed = True
    tqdm.write(f"[Runner] Logging tqdm output to {log_dir}/runner.log")
    schedule = build_schedule(
        sample_files,
        plan,
        resolved_model_names=resolved_model_names,
        results_dir=RESULTS_DIR,
        stage_run_root=stage_run_root,
        run_timestamp=RUN_TIMESTAMP,
        force=args.force,
        force_score=args.force_score,
        limit=args.limit,
        **resume_checks,
    )
  except KeyboardInterrupt as error:
    finish_preworker_interrupt(error)
  except BaseException:
    if _runner_log_fp is None:
      _remove_private_stage_tree(stage_run_root)
    else:
      _cleanup_rejected_preworker_schedule(
          stage_run_root, _runner_log_fp, _orig_tqdm_write_descriptor
      )
    raise
  # Every post-schedule preflight below rejects with SystemExit; undo the
  # runner log tee and private staging installed above before exiting.
  try:
    scheduled_tasks = list(schedule.cases)
    selected_cases = list(schedule.selected_cases)
    if args.force_score and not selected_cases:
      raise SystemExit(
          "--force_score found no scoreable results in the selected cells."
      )
    try:
      _validate_hermes_si_causal_preflight(
          plan,
          hermes_self_improving=_hermes_self,
          selected_cases=selected_cases,
      )
    except ValueError as error:
      raise SystemExit(str(error)) from error

    # Now that scheduling has resolved the exact selected matrix, replace the
    # crash-only preliminary gate before any remaining pre-worker setup. This
    # gives interrupts during snapshot updates, queue filling, or Hermes skill
    # baseline inspection exact unresolved-case accounting.
    try:
      pending_outcome = _write_pending_outcome_accounting(
          RESULTS_DIR,
          plan.eval_name,
          RUN_TIMESTAMP,
          selected_cases,
      )
      pending_outcome_for_interrupt = pending_outcome
      tqdm.write(
          "[Runner] Pending outcome gate persisted before worker start:"
          f" {pending_outcome['path']}"
      )
    except (OSError, RuntimeError) as error:
      raise SystemExit(
          "The pre-worker outcome gate could not be persisted; no task was run."
      ) from error

    _update_run_snapshot(
        RESULTS_DIR,
        plan.eval_name,
        RUN_TIMESTAMP,
        {
            "declared_case_count": len(selected_cases),
            "declared_cases": selected_cases,
            "scheduled_case_count": len(scheduled_tasks),
            "scheduled_cases": [
                {
                    "sample_id": task["sample_id"],
                    "selection_ordinal": task.get("selection_ordinal"),
                    "action_model": task["action_model"],
                    "harness": task.get("harness"),
                    "agent": task.get("agent"),
                    "do_inference": bool(task.get("do_inference")),
                }
                for task in scheduled_tasks
            ],
        },
    )
    for task in schedule.tasks:
      task_queue.put(task)
    total_tasks = len(schedule.tasks)

    print(f"🔍 Total Scheduled Tasks: {total_tasks}")
    if schedule.skipped_count > 0:
      print(
          "⏩ Total Skipped Tasks (results already exist):"
          f" {schedule.skipped_count}"
      )

    scheduled_by_identity = {
        (task["sample_id"], task["action_model"]): task
        for task in scheduled_tasks
    }

    # When self-improving but no explicit pool was given, the normalized path
    # above keeps the pool beside this eval's results. Create it only after the
    # schedule has passed its destructive/resume preflight.
    if _hermes_self and _hermes_persistent_skills:
      os.makedirs(_hermes_persistent_skills, exist_ok=True)
      if not getattr(args, "hermes_persistent_skills", None):
        logger.info(
            "[hermes] no --hermes_persistent_skills given; defaulting skills"
            f" pool to {_hermes_persistent_skills}"
        )

    _hermes_skill_baseline: tuple[str, ...] = ()
    if plan.harness == "hermes" and _hermes_self and _hermes_persistent_skills:
      try:
        os.makedirs(_hermes_persistent_skills, exist_ok=True)
        _hermes_skill_baseline = _snapshot_hermes_skill_files(
            _hermes_persistent_skills
        )
      except (OSError, RuntimeError) as error:
        raise SystemExit(
            "Hermes self-improving skills pool could not be safely snapshotted"
            " before workers started; no task was run."
        ) from error
  except SystemExit:
    _cleanup_rejected_preworker_schedule(
        stage_run_root, _runner_log_fp, _orig_tqdm_write_descriptor
    )
    raise

  requested_workers = min(args.max_concurrency, total_tasks)
  num_workers = _effective_worker_count(
      total_tasks,
      args.max_concurrency,
      harness=plan.harness,
      hermes_self_improving=_hermes_self,
      persistent_skills_dir=_hermes_persistent_skills,
  )
  resource_admission = {
      **admission_policy_metadata(include_openclaw=plan.harness == "openclaw"),
      "requested_worker_count": requested_workers,
      "effective_worker_count": num_workers,
      "scheduled_task_count": total_tasks,
  }
  run_metadata["resource_admission"] = resource_admission
  _update_run_snapshot(
      RESULTS_DIR,
      plan.eval_name,
      RUN_TIMESTAMP,
      {"resource_admission": resource_admission},
  )
  if num_workers < requested_workers:
    tqdm.write(
        "[hermes] limiting this self-improving run to one worker because"
        " its containers share one curator-managed skills pool"
    )
  progress.run_started(
      eval_name=plan.eval_name,
      action_models=plan.action_models,
      scheduled=total_tasks,
      reused=schedule.skipped_count,
      workers=num_workers,
  )

  # A run that uses a vLLM endpoint repeats the endpoint check of the start of
  # the run when a case ends as a transient vLLM skip. If the endpoint is gone,
  # the cases still waiting are not started: each would only use up its
  # retries and end as one more skip.
  endpoint_watch = None
  if vllm_routing is not None:
    endpoint_watch = ModelEndpointWatch(check_vllm_server)
  unstarted_after_endpoint_loss = None

  # Start worker threads
  threads = []
  worker_shutdown_event = threading.Event()
  # Keep the lifecycle-failure channel independent of the task/result queue
  # factory, which callers and tests may replace for scheduling policy.
  worker_shutdown_cleanup_failures = queue.Queue()
  active_interrupt_phase = "worker_execution"
  curator_finalization_for_interrupt = None

  def finish_interrupted_run(
      interrupt_error: BaseException | None = None,
  ) -> None:
    """Cancel workers, preserve cleanup evidence, and exit as SIGINT (130)."""
    failures = _cleanup_interrupted_worker_pool(
        threads,
        worker_shutdown_event,
        stage_run_root,
        worker_shutdown_cleanup_failures,
    )
    attached_failure = _attached_shutdown_cleanup_failure(interrupt_error)
    if attached_failure is not None:
      failures.append(attached_failure)

    def reconcile_interrupted_outcomes():
      interrupt_curator_evidence = curator_finalization_for_interrupt
      if active_interrupt_phase == "hermes_final_curator":
        interrupt_curator_evidence = {
            **(curator_finalization_for_interrupt or {}),
            "scope": "curator_process_and_llm_completion",
            "required": True,
            "status": "interrupted",
            "persistent_pool_state": "possibly_modified",
            "reason": "final curator interrupted by operator",
        }
      # Joining workers also waits for their per-task checkpoints. Account
      # for those saved results even when progress was not yet dequeued.
      # Never roll a newer provisional/summary/final gate backward.
      _reconcile_interrupted_publication_accounting(
          RESULTS_DIR,
          plan.eval_name,
          RUN_TIMESTAMP,
          pending_outcome,
          scheduled_tasks,
          curator_finalization=interrupt_curator_evidence,
      )

    _retry_through_interrupts(
        reconcile_interrupted_outcomes,
        worker_shutdown_event,
        failures,
        "interrupted_outcome_reconciliation",
        catch=Exception,
    )
    _persist_interrupt_and_exit(
        pending_outcome,
        failures,
        worker_shutdown_event,
        "Could not persist interrupted outcome evidence",
    )

  # Keep the exact phase-aware finisher reachable by the public wrapper until
  # every later curator/accounting/certification/CSV step has returned. A late
  # Ctrl-C can then annotate the current persisted gate without rolling it back.
  _ACTIVE_INTERRUPT_FINISHER = finish_interrupted_run

  def checkpoint_result(result: WorkerOutcome) -> None:
    _checkpoint_worker_result(
        result,
        scheduled_by_identity,
        final_log_dir=log_dir,
        credential_snapshot=credential_snapshot,
    )
    if endpoint_watch is not None and result.status != "success":
      # In the worker, before it takes its next case.
      endpoint_watch.stop_run_if_endpoint_gone(result.error_message, task_queue)

  try:
    for i in range(num_workers):
      t = threading.Thread(
          target=run_task_worker,
          args=(task_queue, results_queue, i, resolved_model_names),
          kwargs={
              "harness_type": plan.harness,
              "hermes_self_improving": _hermes_self,
              "hermes_curator_cadence_kind": _cadence_kind,
              "hermes_curator_cadence_interval": _cadence_interval,
              "hermes_persistent_skills": _hermes_persistent_skills,
              "vllm_profile": plan.vllm_profile,
              "vllm_routing_fingerprint": (
                  vllm_routing.get("fingerprint") if vllm_routing else None
              ),
              "credential_snapshot": credential_snapshot,
              "shutdown_event": worker_shutdown_event,
              "shutdown_cleanup_failures": worker_shutdown_cleanup_failures,
              "curator_usage_queue": curator_usage_queue,
              "on_task_completed": checkpoint_result,
              "on_task_started": progress.case_started,
              "on_task_scoring": progress.case_scoring,
          },
          daemon=True,
      )
      # Publish the thread object before start(): an interrupt in start itself
      # must still include every possibly-live worker in the cleanup join.
      threads.append(t)
      t.start()

    # Run task_queue.join() in a background thread.
    join_thread = threading.Thread(target=task_queue.join, daemon=True)
    join_thread.start()

    # Process results and track progress with tqdm progress bar.
    success_count = 0
    error_count = 0

    with tqdm(
        total=total_tasks,
        desc="Samples completed",
        unit="sample",
        smoothing=0,
    ) as pbar:
      # Poll while workers are running, then drain any remaining results.
      while join_thread.is_alive() or not results_queue.empty():
        try:
          result = results_queue.get(timeout=1)
          if result.status == "success":
            success_count += 1
          else:
            error_count += 1
            if (
                endpoint_watch is not None
                and unstarted_after_endpoint_loss is None
            ):
              # The worker that ran a failed case has removed the waiting ones
              # if the endpoint is gone. Cases already running end on their
              # own; nothing is cancelled.
              unstarted_after_endpoint_loss = endpoint_watch.unstarted_cases()
              if unstarted_after_endpoint_loss is not None:
                endpoint_message = endpoint_unreachable_message(
                    endpoint_watch.unreachable_detail,
                    unstarted_after_endpoint_loss,
                )
                tqdm.write(f"[Runner] {endpoint_message}")
                progress.notice("warning", endpoint_message)
          pbar.update(1)
          pbar.set_postfix(ok=success_count, err=error_count)
          progress.case_finished(result, scheduled_by_identity)
        except queue.Empty:
          pbar.refresh()
          continue
  except BaseException as error:
    try:
      tqdm.write(
          "[Runner] Interrupt received; cancelling active evaluator(s) and "
          "waiting for harness teardown..."
      )
    except BaseException:
      pass
    # Completed workers have already checkpointed their validated results.
    # Join any checkpoint in progress before removing unfinished private data.
    if isinstance(error, KeyboardInterrupt):
      finish_interrupted_run(error)
    _cleanup_interrupted_worker_pool(
        threads,
        worker_shutdown_event,
        stage_run_root,
        worker_shutdown_cleanup_failures,
    )
    raise

  try:
    # Gracefully shutdown workers.
    for _ in threads:
      task_queue.put(None)

    # Wait for threads to finish. An interrupt here switches to cooperative
    # cancellation and rejoins every live worker before touching publication.
    for t in threads:
      t.join()

    curator_usage_events.extend(
        _drain_curator_usage_events(curator_usage_queue)
    )

    # Completed tasks are already public. Finalize only cases that did not
    # checkpoint (for example, a worker that never reported an outcome).
    _finalize_staged_tasks(
        [
            task
            for task in scheduled_tasks
            if not task.get("publication_status")
        ],
        final_log_dir=log_dir,
        credential_snapshot=credential_snapshot,
    )
    published = sum(
        task.get("publication_status")
        in {"published", PUBLISHED_INFERENCE_ONLY_STATUS}
        for task in scheduled_tasks
    )
    publication_counts = {
        "published": published,
        "failed": len(scheduled_tasks) - published,
    }
    _attach_runner_log_to_unlogged_failures(scheduled_tasks, runner_log_path)
    _remove_private_stage_tree(stage_run_root)
  except KeyboardInterrupt as error:
    finish_interrupted_run(error)
  # Rebuild the operational summary from publication outcomes rather than the
  # earlier worker queue.
  success_count = 0
  error_details = []
  for task in scheduled_tasks:
    if (
        task.get("worker_status") == "success"
        and task.get("publication_status") == "published"
    ):
      success_count += 1
      continue
    message = (
        task.get("error_message")
        or task.get("publication_status")
        or ("task did not report a terminal worker outcome")
    )
    error_details.append({
        "sample_id": task["sample_id"],
        "model": task["action_model"],
        "log_path": task.get("log_path"),
        "error_message": redact_credential_text(
            str(message), credential_snapshot.credential_values
        ),
        **(
            {"scorer_failure": task["scorer_failure"]}
            if isinstance(task.get("scorer_failure"), dict)
            else {}
        ),
    })
  error_count = len(error_details)
  tqdm.write(
      "[Runner] Output publication:"
      f" {publication_counts['published']} published,"
      f" {publication_counts['failed']} failed"
  )

  # Per-eval cadence finalization. The per-sample containers are gone by
  # now, so we spin up a one-shot Hermes container against the persistent
  # skills dir, run `hermes curator run`, and tear it down. Only fires
  # when self-improving AND cadence=per_eval AND a persistent dir was
  # provided (no point consolidating a worker-tempdir that's about to be
  # deleted).
  from multiverse.harnesses.hermes.backend import resolve_hermes_model_selection
  from multiverse.harnesses.hermes.backend import run_persistent_curator_pass
  from multiverse.harnesses.hermes.backend import should_curate_at_eval_end

  provenance_attestation = {
      "scope": "new_skill_files_created_by_current_invocation",
      "status": "not_required",
  }
  if plan.harness == "hermes" and _hermes_self and _hermes_persistent_skills:
    # Before reading curator evidence below — a root-owned pool could otherwise
    # appear empty. A legitimate task may decide to save no skill, so the gate
    # checks registration of every *new* skill rather than demanding count>0.
    try:
      _hand_back_hermes_skills_pool(_hermes_persistent_skills)
      before_curator = _attest_new_hermes_skill_provenance(
          _hermes_persistent_skills, _hermes_skill_baseline
      )
    except (OSError, RuntimeError) as error:
      before_curator = {
          "scope": "new_skill_files_created_by_current_invocation",
          "status": "failed",
          "reason": f"skills pool inspection failed: {type(error).__name__}",
      }
    provenance_attestation = {
        "scope": "new_skill_files_created_by_current_invocation",
        "status": before_curator["status"],
        "before_curator": before_curator,
    }
    tqdm.write(
        "[hermes] SI skill provenance before final curator:"
        f" {before_curator['status']}"
        f"; new={before_curator.get('new_skill_count', 'unknown')}"
        f"; managed={before_curator.get('managed_new_skill_count', 'unknown')}"
    )

  curator_required = bool(
      plan.harness == "hermes"
      and _hermes_self
      and _hermes_persistent_skills
      and should_curate_at_eval_end(_cadence_kind)
  )
  curator_finalization = {
      "scope": "curator_process_and_llm_completion",
      "cadence": _cadence_kind,
      "required": curator_required,
      "status": "not_required",
      "skill_provenance": provenance_attestation,
  }
  curator_finalization_for_interrupt = curator_finalization
  if provenance_attestation["status"] == "failed":
    provenance_reason = before_curator.get(
        "reason", "new skill ownership metadata did not match the skill files"
    )
    mismatch_detail = ", ".join(before_curator.get("mismatches") or ())
    if mismatch_detail:
      provenance_reason += f" ({mismatch_detail})"
    curator_finalization.update({
        "status": "failed",
        "persistent_pool_state": "possibly_modified",
        "reason": _bounded_curator_gate_reason(
            RuntimeError(
                "Hermes SI skill provenance attestation failed: "
                + provenance_reason
            ),
            credential_snapshot.credential_values,
        ),
    })
    tqdm.write(
        "[hermes] ⚠️ final curator blocked by invalid skill provenance:"
        f" {curator_finalization['reason']}"
    )
  elif curator_required:
    tqdm.write(
        "[hermes] running final curator pass against"
        f" {_hermes_persistent_skills}"
    )
    active_interrupt_phase = "hermes_final_curator"
    try:
      curator_model, curator_model_info = resolve_hermes_model_selection(
          plan.action_models[0]
      )
      final_curator_usage = run_persistent_curator_pass(
          model=curator_model,
          model_info=curator_model_info,
          persistent_skills_dir=_hermes_persistent_skills,
          env_file=credential_snapshot.view_for_model(
              plan.action_models[0]
          ).env_file,
      )
      curator_usage_events.append({
          "schema_version": 1,
          "cadence": "per_eval",
          "action_model": plan.action_models[0],
          "usage": final_curator_usage,
      })
      curator_finalization["status"] = "succeeded"
      tqdm.write("[hermes] final curator pass complete")
    except Exception as e:  # noqa: BLE001
      failed_usage = getattr(e, "curator_usage", None)
      if not isinstance(failed_usage, dict):
        failed_usage = {
            "schema_version": 1,
            "status": "unavailable",
            "source": "hermes_state_db_profile_delta",
            "reason": "curator_usage_evidence_missing",
        }
      curator_usage_events.append({
          "schema_version": 1,
          "cadence": "per_eval",
          "action_model": plan.action_models[0],
          "outcome": "failed",
          "usage": failed_usage,
      })
      curator_finalization.update({
          "status": "failed",
          "persistent_pool_state": "possibly_modified",
          "reason": _bounded_curator_gate_reason(
              e, credential_snapshot.credential_values
          ),
      })
      # tqdm.write so it lands in runner.log — logger lines don't.
      safe_reason = curator_finalization["reason"]
      tqdm.write(f"[hermes] ⚠️ final curator pass FAILED: {safe_reason}")
      logger.error("[hermes] final curator pass failed: %s", safe_reason)
    active_interrupt_phase = "post_hermes_final_curator"
    # The curator container also runs as root and writes .curator_backups/
    # .curator_state AFTER the pre-count normalization — hand the pool back
    # again so the final on-disk state is user-owned.
    try:
      _hand_back_hermes_skills_pool(_hermes_persistent_skills)
      after_curator = _attest_new_hermes_skill_provenance(
          _hermes_persistent_skills, _hermes_skill_baseline
      )
    except (OSError, RuntimeError) as error:
      after_curator = {
          "scope": "new_skill_files_created_by_current_invocation",
          "status": "failed",
          "reason": f"skills pool inspection failed: {type(error).__name__}",
      }
    provenance_attestation["after_curator"] = after_curator
    provenance_attestation["status"] = after_curator["status"]
    curator_finalization["skill_provenance"] = provenance_attestation
    if after_curator["status"] == "failed":
      provenance_reason = after_curator.get(
          "reason", "post-curator skill ownership evidence was invalid"
      )
      mismatch_detail = ", ".join(after_curator.get("mismatches") or ())
      if mismatch_detail:
        provenance_reason += f" ({mismatch_detail})"
      curator_finalization.update({
          "status": "failed",
          "persistent_pool_state": "possibly_modified",
          "reason": _bounded_curator_gate_reason(
              RuntimeError(
                  "Hermes SI post-curator provenance attestation failed: "
                  + provenance_reason
              ),
              credential_snapshot.credential_values,
          ),
      })
      tqdm.write(
          "[hermes] ⚠️ final curator provenance FAILED:"
          f" {curator_finalization['reason']}"
      )
    active_interrupt_phase = "post_curator"

  curator_finalization["usage"] = _curator_usage_accounting(
      curator_usage_events,
      applicable=bool(plan.harness == "hermes" and _hermes_self),
  )
  if curator_finalization["usage"]["status"] != "not_required":
    curator_totals = curator_finalization["usage"]["totals"]
    tqdm.write(
        "[hermes] curator usage:"
        f" status={curator_finalization['usage']['status']}"
        f" calls={curator_totals['model_calls']}"
        f" input_tokens={curator_totals['input_tokens']}"
        f" output_tokens={curator_totals['output_tokens']}"
    )

  logger.info(
      f"✅ Evaluation completed. Success: {success_count}, Errors:"
      f" {error_count}"
  )

  if error_details:
    print("\n" + "=" * 80)
    print(f"❌ ERROR SUMMARY: {error_count} sample(s) failed")
    print("=" * 80)
    for err in error_details:
      print(f"\n  Sample ID: {err['sample_id']}")
      print(f"  Model: {err['model']}")
      print(f"  Error: {err['error_message']}")
      if err["log_path"]:
        print(f"  Log: {err['log_path']}")
    print("\n" + "=" * 80 + "\n")

  # A skip is an infrastructure/setup outcome, not a score. Surface the
  # repeated causes once in the terminal and persist every affected task and
  # experiment configuration in a timestamped Markdown report. This is
  # reporting-only: failures here must not alter evaluation results or exit
  # status, but they are made loud so a missing report is never silent.
  try:
    skip_report = write_skip_report(
        RESULTS_DIR,
        plan.eval_name,
        RUN_TIMESTAMP,
        scheduled_tasks,
        {
            "command": (
                os.environ.get("MULTIVERSE_EVAL_COMMAND")
                or shlex.join([sys.executable] + sys.argv)
            ),
            "agent": plan.agent,
            "harness": plan.harness,
            "user_simulator_model": plan.user_simulator_model,
            "verifier_model": plan.verifier_model,
        },
        error_details,
    )
    _update_run_snapshot(
        RESULTS_DIR,
        plan.eval_name,
        RUN_TIMESTAMP,
        {"skip_report": skip_report},
    )
  except Exception as e:  # noqa: BLE001
    tqdm.write(f"⚠️ Failed to write skipped-case report: {e}")
    logger.warning("Failed to write skipped-case report: %s", e)

  # Reconcile every case this invocation actually scheduled against its exact
  # result path before publishing a new aggregate score. A missing, unreadable,
  # duplicated, mismatched, or only-partially-scored result blocks publication
  # instead of silently shrinking the denominator.
  try:
    outcome_report = _write_outcome_accounting(
        RESULTS_DIR,
        plan.eval_name,
        RUN_TIMESTAMP,
        scheduled_tasks,
        curator_finalization=curator_finalization,
    )
  except Exception as e:  # noqa: BLE001
    outcome_report = {
        "publication_gate_passed": False,
        "reconciled": False,
        "attempted": len(scheduled_tasks),
        "scored": 0,
        "curator_finalization": dict(curator_finalization),
        "error": f"{type(e).__name__}: {e}",
    }
    tqdm.write(f"⚠️ Failed to reconcile current-run outcomes: {e}")
    logger.exception("Failed to reconcile current-run outcomes")
  declared_matrix = _declared_matrix_certification(
      selected_cases,
      outcome_report,
      # Assertion-patched cells keep their stored inference even though their
      # assertion and verifier outputs are recomputed from current task code.
      resume_source_validator=_resume_source_validator,
      semantic_source_validator=_semantic_source_validator,
      scoring_source_validator=_scoring_source_validator,
      exact_resume_source_validator=_exact_resume_source_validator,
      runtime_build_attested=_runtime_build_attested(run_metadata),
      model_deployment_attested=_model_deployment_provenance_attested(
          run_metadata, plan
      ),
  )
  aggregate_publishable, current_outcomes_complete = (
      _aggregate_publication_allowed(
          scheduled_tasks,
          outcome_report,
          declared_matrix,
          curator_finalization=curator_finalization,
      )
  )
  host_checkout_clean_commit_recorded = _host_checkout_clean_commit_recorded(
      run_metadata
  )
  runtime_identity_recorded = (
      aggregate_publishable and declared_matrix["release_certified"]
  )
  unattested_reasons = []
  if not _runtime_build_attested(run_metadata):
    runtime_attestation = run_metadata.get("runtime_build_attestation")
    runtime_reason = (
        runtime_attestation.get("reason")
        if isinstance(runtime_attestation, dict)
        else "same_invocation_build_record_missing"
    )
    unattested_reasons.append(f"runtime_build:{runtime_reason}")
  if not declared_matrix["model_deployment_attested"]:
    unattested_reasons.append("model_deployment_provenance")
  if (
      aggregate_publishable
      and not declared_matrix["current_input_identity_attested"]
  ):
    unattested_reasons.append("mixed_inference_provenance")
    mixed_warning = _mixed_provenance_warning(declared_matrix)
    if mixed_warning is not None:
      logger.warning(mixed_warning)
  if aggregate_publishable:
    unattested_reasons.append("host_source_and_dependencies")
  if curator_finalization["status"] == "failed":
    unattested_reasons.append("curator_finalization_failed")
  certification = {
      "status": (
          "publishable_runtime_identity_recorded"
          if runtime_identity_recorded
          else "publishable_runtime_identity_unattested"
          if aggregate_publishable
          else "blocked"
      ),
      "scope": (
          "declared_selection_semantic_compatibility_with_per_case_"
          "runtime_provenance"
      ),
      "runtime_identity_recorded": runtime_identity_recorded,
      "host_source_content_attested": False,
      "runtime_images_bound_to_host_commit": False,
      "unattested_reasons": unattested_reasons,
      "curator_finalization": dict(curator_finalization),
      "live_execution": (
          bool(scheduled_tasks)
          and all(task.get("do_inference") for task in scheduled_tasks)
      ),
      "live_inference_case_count": sum(
          bool(task.get("do_inference")) for task in scheduled_tasks
      ),
      "rescore_only_case_count": sum(
          not bool(task.get("do_inference")) for task in scheduled_tasks
      ),
      "declared_matrix": declared_matrix,
      "criteria": {
          # Broad dataset/image provenance remains audit evidence for ordinary
          # resume. Verifier route semantics are enforced separately by each
          # persisted scoring identity, with only explicit approved route
          # equivalences normalized.
          "run_input_evidence_complete": _run_input_evidence_complete(
              run_metadata, plan
          ),
          "runtime_build_attested": _runtime_build_attested(run_metadata),
          "model_deployment_attested": declared_matrix[
              "model_deployment_attested"
          ],
          "host_checkout_clean_commit_recorded": (
              host_checkout_clean_commit_recorded
          ),
          "all_scheduled_cases_reconciled": bool(
              outcome_report.get("reconciled")
          ),
          "all_scheduled_cases_scored": bool(
              outcome_report.get("aggregate_complete")
          ),
          "aggregate_publication_gate_passed": aggregate_publishable,
          "scheduled_publication_gate_passed": bool(
              outcome_report.get("scheduled_publication_gate_passed")
          ),
          "current_run_outcomes_complete": current_outcomes_complete,
          "curator_finalization_passed": (
              curator_finalization["status"] in {"not_required", "succeeded"}
          ),
          "skill_provenance_passed": (
              curator_finalization.get("skill_provenance", {}).get("status")
              in {"not_required", "succeeded"}
          ),
          "declared_matrix_fully_scored": declared_matrix["fully_scored"],
          "declared_matrix_current_input_identity_attested": declared_matrix[
              "current_input_identity_attested"
          ],
          "declared_matrix_semantic_input_compatibility_attested": (
              declared_matrix["semantic_input_compatibility_attested"]
          ),
          "declared_matrix_scoring_input_compatibility_attested": (
              declared_matrix["scoring_input_compatibility_attested"]
          ),
          "declared_matrix_exact_current_input_identity_attested": (
              declared_matrix["exact_current_input_identity_attested"]
          ),
          "declared_matrix_mixed_inference_provenance": declared_matrix[
              "mixed_inference_provenance"
          ],
          "declared_matrix_certified": declared_matrix["certified"],
          "declared_matrix_publication_compatible": declared_matrix[
              "publication_compatible"
          ],
      },
  }
  outcome_accounting_snapshot = {
      **{
          key: outcome_report.get(key)
          for key in (
              "path",
              "attempted",
              "scored",
              "ordinary_model_outcome",
              "security_invalid",
              "setup_infra",
              "transient_infra",
              "unresolved",
              "reconciled",
              "aggregate_complete",
              "scheduled_publication_gate_passed",
              "curator_finalization",
              "error",
          )
          if key in outcome_report
      },
      # Eligibility is recorded in the certification above. This field tracks
      # the durable outcome gate itself and stays false until the summary CSV
      # has been atomically replaced.
      "publication_gate_passed": False,
  }
  _update_run_snapshot(
      RESULTS_DIR,
      plan.eval_name,
      RUN_TIMESTAMP,
      {
          "outcome_accounting": outcome_accounting_snapshot,
          "certification": certification,
      },
  )
  if not aggregate_publishable:
    outcome_report = _finalize_outcome_gate_after_certification(
        plan,
        certification,
        run_metadata,
        selected_cases,
        outcome_report,
        declared_matrix,
        aggregate_publishable=False,
    )
    _elapsed_min = (_time.monotonic() - _eval_t0) / 60.0
    _record_run_timing(
        plan.eval_name, _eval_started_at, utc_now(), _elapsed_min
    )
    progress.run_finished(selected_cases, outcome_report, declared_matrix)
    if unstarted_after_endpoint_loss is not None:
      # Repeated here so that it is the last line of the run. The exit status
      # tells `multiverse eval` not to start the remaining task settings.
      print(
          endpoint_unreachable_message(
              endpoint_watch.unreachable_detail,
              unstarted_after_endpoint_loss,
          ),
          file=sys.stderr,
      )
      raise SystemExit(MODEL_ENDPOINT_UNREACHABLE_EXIT_CODE)
    raise SystemExit(_aggregate_publication_block_message(declared_matrix))

  outcome_report = _finalize_outcome_gate_after_certification(
      plan,
      certification,
      run_metadata,
      selected_cases,
      outcome_report,
      declared_matrix,
      aggregate_publishable=False,
      publication_gate_state="summary_pending",
  )
  logger.info("Generating atomic CSV summary behind the closed outcome gate...")
  try:
    _generate_csv_for_pending_gate(plan.eval_name, outcome_report["path"])
  except Exception as error:  # noqa: BLE001
    logger.exception("Atomic CSV summary publication failed")
    raise SystemExit(
        "The CSV summary could not be atomically published; the aggregate"
        " outcome gate remains closed. Per-case results were preserved."
    ) from error

  outcome_report = _finalize_outcome_gate_after_certification(
      plan,
      certification,
      run_metadata,
      selected_cases,
      outcome_report,
      declared_matrix,
      aggregate_publishable=True,
  )
  outcome_accounting_snapshot.update({
      "declared_attempted": outcome_report["declared_attempted"],
      "declared_scored": outcome_report["declared_scored"],
      "publication_gate_passed": True,
      "publication_gate_state": "final",
  })
  _update_run_snapshot(
      RESULTS_DIR,
      plan.eval_name,
      RUN_TIMESTAMP,
      {"outcome_accounting": outcome_accounting_snapshot},
  )
  logger.info("CSV summary atomically published and outcome gate opened.")

  # Summarize results and show view command
  csv_path = f"{RESULTS_DIR}/{plan.eval_name}/result_summary.csv"
  if os.path.exists(csv_path):
    print("\n" + "=" * 60)
    summarize_results_from_csv(csv_path)
    print("=" * 60)
    print(
        "\nTo explore results in the UI, run:\n  uv run multiverse view"
        f" {plan.eval_name}\n"
    )
  else:
    logger.warning(f"Could not find summary CSV at {csv_path}")
  progress.run_finished(
      selected_cases, outcome_report, declared_matrix, summary_csv=csv_path
  )

  # Total wall-clock for the whole eval (inference + scoring + final curator +
  # CSV). Logged once and persisted into run_metadata.json.
  _elapsed_min = (_time.monotonic() - _eval_t0) / 60.0
  logger.info(f"✅ Total evaluation wall-clock: {_elapsed_min:.2f} min")
  print(f"\n⏱  Total evaluation wall-clock: {_elapsed_min:.2f} min\n")
  _record_run_timing(plan.eval_name, _eval_started_at, utc_now(), _elapsed_min)


@credential_snapshot_scope()
def main(args):
  """Run one evaluation and route every late Ctrl-C through gate evidence."""
  global _ACTIVE_INTERRUPT_FINISHER, _EVAL_RUN_LOCK_FD
  prior_model_catalog = os.environ.get(MODEL_CATALOG_SNAPSHOT_ENV)
  prior_api_version = os.environ.get("MULTIVERSE_API_VERSION")
  try:
    return _main_impl(args)
  except KeyboardInterrupt as error:
    finisher = _ACTIVE_INTERRUPT_FINISHER
    if finisher is not None:
      finisher(error)
    raise SystemExit(_termination_exit_code()) from None
  finally:
    _ACTIVE_INTERRUPT_FINISHER = None
    held_lock, _EVAL_RUN_LOCK_FD = _EVAL_RUN_LOCK_FD, None
    release_eval_run_lock(held_lock)
    if prior_model_catalog is None:
      os.environ.pop(MODEL_CATALOG_SNAPSHOT_ENV, None)
    else:
      os.environ[MODEL_CATALOG_SNAPSHOT_ENV] = prior_model_catalog
    if prior_api_version is None:
      os.environ.pop("MULTIVERSE_API_VERSION", None)
    else:
      os.environ["MULTIVERSE_API_VERSION"] = prior_api_version
    get_model_configuration.cache_clear()


if __name__ == "__main__":
  _install_latched_termination_handlers()
  _start_launcher_watchdog_from_environment()
  parser = argparse.ArgumentParser(
      description="Evaluate one model on a dataset in Docker containers"
  )
  parser.add_argument(
      "--api_version",
      type=normalize_api_version,
      default=None,
      help="Public API release (default: MULTIVERSE_API_VERSION or v1.1.0)",
  )
  parser.add_argument(
      "--image_name",
      default="model-eval-runner",
      help="Docker image tag to use",
  )
  parser.add_argument(
      "--agent_model",
      dest="action_model",
      metavar="AGENT_MODEL",
      required=True,
      help=(
          "The agent model to evaluate: a model alias such as 'gpt_5_6_sol',"
          " or a provider/model reference such as 'openai/gpt-5.6-sol'."
      ),
  )
  parser.add_argument(
      "--vllm_profile",
      dest="vllm_profile",
      choices=("local", "hosted"),
      default=None,
      help=(
          "Routing/trust profile for every vLLM model in this run. Default:"
          " local when an agent, user simulator, or verifier model is a vLLM"
          " model. hosted is used only when given."
      ),
  )
  parser.add_argument(
      "--vllm_host",
      default=None,
      help=(
          "Host name or IP address of your own vLLM server, on this machine"
          " or on another one (default 127.0.0.1)."
      ),
  )
  parser.add_argument(
      "--vllm_port",
      type=int,
      default=None,
      help="Port of your own vLLM server (default 8777).",
  )
  parser.add_argument(
      "--max_concurrency",
      type=int,
      default=DEFAULT_MAX_CONCURRENCY,
      help=(
          "Number of tasks to run at once (default:"
          f" {DEFAULT_MAX_CONCURRENCY})."
      ),
  )
  parser.add_argument(
      "--user_simulator_model",
      default=DEFAULT_USER_SIMULATOR_MODEL,
      help="The model that plays the user in multi-turn tasks.",
  )
  parser.add_argument(
      "--verifier_model",
      default=DEFAULT_VERIFIER_MODEL,
      help=(
          "The model for the evaluation verifiers (database, instruction, and"
          " final response)."
      ),
  )
  parser.add_argument(
      "--eval_name",
      default=None,
      help=(
          "Name of the evaluation run. If omitted, a name is auto-generated as"
          " YYMMDD-{dataset}-{model}-{harness}[-{flags}]."
      ),
  )
  rerun_mode = parser.add_mutually_exclusive_group()
  rerun_mode.add_argument(
      "--force",
      action="store_true",
      help=(
          "Force re-run of inference AND scoring for every sample."
          " DESTRUCTIVE: up front (before any task runs) this DELETES every"
          " existing result file — all run timestamps — for the samples"
          " targeted by this invocation. If interrupted, rerun the same"
          " --force command; a plain rerun may reuse targeted results that"
          " survived the interrupted wipe."
      ),
  )
  rerun_mode.add_argument(
      "--force_score",
      action="store_true",
      help=(
          "Copy each sample's newest result to a new timestamped result, run"
          " the current final assertion against its recorded final database"
          " state, and rerun the verifiers. Does not rerun inference or"
          " modify the original result. Missing and skipped samples are"
          " ignored."
      ),
  )
  parser.add_argument(
      "--limit",
      type=int,
      default=None,
      help="Limit the number of samples to evaluate (default: no limit).",
  )
  parser.add_argument(
      "--samples",
      type=str,
      default=None,
      help=(
          "Comma-separated task IDs to evaluate (the task_id values of the"
          " dataset). Default: every task in --input."
      ),
  )
  parser.add_argument(
      "--harness",
      type=str,
      default=None,
      choices=END_USER_HARNESS_NAMES,
      help=(
          "End-user harness that runs the agent model; its lifecycle is"
          " managed per sample. Default: the bare harness."
      ),
  )
  parser.add_argument(
      "--input",
      type=str,
      default=None,
      help=(
          "Dataset reference (required): a Parquet task file, a directory"
          " with the Parquet files of one setting, or"
          " hf://datasets/<repository>[@<revision>]/<path>."
      ),
  )
  parser.add_argument(
      "--hermes_self_improving",
      action="store_true",
      default=False,
      help="Hermes-only: enable skill_manage so the agent can save skills.",
  )
  parser.add_argument(
      "--hermes_curator_cadence",
      type=str,
      default=None,
      help=(
          "Hermes-only: curator schedule. off | per_eval |"
          " per_n_samples=N. Defaults: off when --hermes_self_improving"
          " absent; per_eval when present."
      ),
  )
  parser.add_argument(
      "--hermes_persistent_skills",
      type=str,
      default=None,
      help=(
          "Hermes-only: persistent skills-root host dir. Default (when"
          " --hermes_self_improving is set): the eval's results dir"
          " (<results>/<eval_name>/hermes_skills), so skills survive the run."
      ),
  )
  args = parser.parse_args()
  if not args.input:
    parser.error("--input is required; no default dataset is bundled")

  try:
    main(args)
  except KeyboardInterrupt:
    # Interrupts inside the worker/staging boundary are handled in ``main`` so
    # they can persist exact cleanup evidence. A later signal, after the private
    # stage is gone, still exits with conventional SIGINT status and no
    # traceback.
    raise SystemExit(_termination_exit_code()) from None
