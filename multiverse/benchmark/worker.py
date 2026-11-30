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

"""Per-task evaluation-container execution and worker lifecycle."""

import hashlib
import json
import logging
import os
import queue
from queue import Queue
import re
import subprocess
import threading
import time
from typing import Callable
from typing import Literal
from typing import NamedTuple
from typing import Optional
from typing import Tuple
import uuid

from multiverse_cli.release import DEFAULT_VERIFIER_MODEL
from multiverse_cli.release import DEFAULT_VERIFIER_VOTES
from multiverse_cli.release import get_api_version
from tqdm import tqdm

from multiverse import config
from multiverse.benchmark.docker import docker_inspect_proves_absent
from multiverse.benchmark.docker import run_docker
from multiverse.benchmark.scheduler import ScheduledTask
from multiverse.config import container_eval_env_args
from multiverse.config import EVAL_CONTAINER_DEADLINE_SECONDS
from multiverse.config import LLM_CALL_TIMEOUT_SECONDS
from multiverse.config import MODEL_CALL_TIMEOUT_ENV
from multiverse.config import RUN_TIMESTAMP
from multiverse.credentials.environment import VERTEX_RUNTIME_SETTING_NAMES
from multiverse.credentials.views import CredentialSnapshot
from multiverse.exceptions import EvaluationDisposition
from multiverse.exceptions import EvaluationDispositionError
from multiverse.exceptions import HarnessSecurityError
from multiverse.exceptions import UnresolvedFailure
from multiverse.exceptions import UnscoredExecutionError
from multiverse.exceptions import validate_security_diagnostic_record
from multiverse.execution.prompt_composition import developer_instruction_placement
from multiverse.execution.prompt_composition import DEVELOPER_INSTRUCTION_PLACEMENT_ENV
from multiverse.harnesses.common.lifecycle import build_harness_eval_runtime
from multiverse.harnesses.common.lifecycle import current_run_label_args
from multiverse.harnesses.common.lifecycle import MULTIVERSE_RUN_PID
from multiverse.harnesses.common.lifecycle import start_harness_containers
from multiverse.harnesses.common.lifecycle import stop_harness_containers
from multiverse.harnesses.common.registry import get_harness_definition
from multiverse.harnesses.openclaw.attestation import stamp_host_attestation
from multiverse.harnesses.openclaw.projection import projection_contract
from multiverse.harnesses.openclaw.projection import ProjectionEvidenceError
from multiverse.harnesses.openclaw.projection import side_effect_inventory_digest
from multiverse.model_registry.model_config import MODEL_CATALOG_SNAPSHOT_ENV
from multiverse.model_registry.model_config import RESOLVED_DEFAULT_SETTINGS_ENV
from multiverse.model_registry.model_config import VLLM_PROFILE_ENV
from multiverse.providers.provider_capacity import capacity_policy_environment
from multiverse.providers.provider_capacity import CONTAINER_CAPACITY_DIRECTORY
from multiverse.providers.provider_capacity import ensure_capacity_directory
from multiverse.providers.provider_capacity import resolve_capacity_directory
from multiverse.results.inference_identity import read_inference_identity
from multiverse.results.inference_identity import stamp_inference_identity
from multiverse.results.inference_identity import stamp_scoring_identity
from multiverse.results.paths import find_latest_result
from multiverse.results.paths import result_filename
from multiverse.results.paths import RUN_TS_ENV
from multiverse.results.persistence import atomic_write_json
from multiverse.results.persistence import RESULT_SCHEMA_VERSION
from multiverse.results.persistence import RESULT_SCHEMA_VERSION_FIELD
from multiverse.results.publication import copy_result_into_staging as _copy_result_into_staging
from multiverse.results.publication import record_curator_failure as _record_curator_failure
from multiverse.results.publication import record_teardown_failure as _record_teardown_failure
from multiverse.results.scoring_failure import format_scoring_failure_marker
from multiverse.results.scoring_failure import safe_scoring_failure_kind
from multiverse.results.scoring_failure import ScoringFailure
from multiverse.tool_server.filesystem import DEFAULT_AGENT_FILE_ROOT
from multiverse.tool_server.filesystem import FILESYSTEM_PRODUCERS
from multiverse.utils.secure_output import redact_credential_text
from multiverse.utils.utc_time import utc_now
from multiverse.verification.score_outputs import has_any_verifier_output_fields
from multiverse.verification.score_outputs import strip_verifier_outputs
from multiverse.verification.scoring import run_verifiers
from multiverse.verification.scoring import ScoringCancelledError

logger = logging.getLogger(__name__)
MOUNTED_JSON_PATH = "/content/tool_use_metadata.json"
_DISPOSITION_BY_EXIT_CODE = {
    70: "setup_infra",
    71: "transient_infra",
    72: "security_failure",
}
_UNRESOLVED_EXECUTION_EXIT_CODE = 73
_CURATOR_POOL_ADVISORY = (
    "; persistent skills may be partially modified; inspect or restore the"
    " newest .curator_backups snapshot before rerun"
)
_MAX_CURATOR_DIAGNOSTIC_BYTES = 2048
_MAX_SHUTDOWN_CLEANUP_DIAGNOSTIC_BYTES = 2048


class WorkerOutcome(NamedTuple):
  """One terminal task outcome, reported only after lifecycle cleanup."""

  status: Literal["success", "error"]
  sample_id: str
  action_model: str
  log_path: str | None = None
  error_message: str | None = None
  scorer_failure: dict | None = None


def _run_assertion_recheck_in_container(
    sample_file: str,
    result_path: str,
    image_name: str,
    sample_index: int,
    log_dir: str,
) -> str:
  """Run the current assertion against one private copied result."""
  sample_file = os.path.abspath(sample_file)
  result_path = os.path.abspath(result_path)
  result_dir = os.path.dirname(result_path)
  mounted_result = f"/content/assertion_recheck/{os.path.basename(result_path)}"
  stage_name = re.sub(
      r"[^A-Za-z0-9._-]+",
      "-",
      os.path.basename(os.path.dirname(log_dir)),
  ).strip("-.")
  log_path = os.path.join(
      log_dir,
      f"{stage_name or 'task'}__assertion_recheck_{sample_index}.log",
  )
  container_name = (
      f"multiverse-assertion-recheck-{MULTIVERSE_RUN_PID}-{uuid.uuid4().hex}"
  )

  completed = None
  try:
    completed = run_docker(
        [
            "run",
            "--rm",
            "--name",
            container_name,
            "--user",
            f"{os.getuid()}:{os.getgid()}",
            *current_run_label_args(),
            "--network",
            "none",
            *container_eval_env_args(),
            "--env",
            "HOME=/tmp",
            "--env",
            "PYTHONUNBUFFERED=1",
            "--env",
            f"MULTIVERSE_API_VERSION={get_api_version()}",
            "--env",
            f"MULTIVERSE_AGENT_FILE_ROOT={DEFAULT_AGENT_FILE_ROOT}",
            "-v",
            f"{sample_file}:{MOUNTED_JSON_PATH}:ro",
            "-v",
            f"{result_dir}:/content/assertion_recheck",
            "--entrypoint",
            ".venv/bin/python",
            image_name,
            "-m",
            "multiverse.execution.assertion_recheck",
            "--sample",
            MOUNTED_JSON_PATH,
            "--result",
            mounted_result,
        ],
        capture_output=True,
        text=True,
    )
    with open(log_path, "w", encoding="utf-8") as log_file:
      log_file.write(completed.stdout or "")
      log_file.write(completed.stderr or "")
  finally:
    run_docker(["rm", "-f", container_name], capture_output=True, text=True)
    inspected = run_docker(
        ["inspect", container_name], capture_output=True, text=True
    )
    if not docker_inspect_proves_absent(inspected, resource_type="container"):
      raise RuntimeError(
          "assertion recheck container absence could not be proven: "
          + container_name
      )

  if completed is None:
    raise RuntimeError("assertion recheck container did not return a result")
  if completed.returncode != 0:
    raise RuntimeError(
        "current assertion recheck failed; see " + os.path.basename(log_path)
    )
  return log_path


def _strip_scores_from_copy(result_path: str) -> None:
  """Remove prior verifier output from the private copy only."""
  strip_verifier_outputs(result_path)
  with open(result_path, "r", encoding="utf-8") as result_file:
    result = json.load(result_file)
  if not isinstance(result, dict) or has_any_verifier_output_fields(result):
    raise RuntimeError("old verifier output remains in copied result")


def _openclaw_host_projection_context(
    harness_info: object, *, sample_id: str
) -> dict[str, str]:
  """Read projection identities and route policy from runner-owned state."""
  if not isinstance(harness_info, dict):
    raise ProjectionEvidenceError("projection_context_invalid")
  isolation = harness_info.get("openclaw_isolation")
  session_binding = harness_info.get("openclaw_session_binding")
  if isolation is None or not isinstance(session_binding, dict):
    raise ProjectionEvidenceError("projection_context_invalid")
  try:
    sealed_state = isolation.quiesce_and_seal()
  except EvaluationDispositionError:
    raise
  except (
      subprocess.TimeoutExpired,
      subprocess.CalledProcessError,
      OSError,
  ) as error:
    raise UnscoredExecutionError(
        error_kind="projection_host_context_unavailable",
        phase="trace_projection",
        detail="the host could not read the sealed OpenClaw gate",
    ) from error
  except Exception as error:
    raise ProjectionEvidenceError(
        "projection_host_context_unavailable"
    ) from error
  gate_instance_id = (
      sealed_state.get("gate_instance_id")
      if isinstance(sealed_state, dict)
      else None
  )
  side_effect_policy_digest = getattr(
      isolation, "side_effect_policy_digest", None
  )
  if (
      not isinstance(sealed_state, dict)
      or sealed_state.get("state") != "sealed"
      or not isinstance(gate_instance_id, str)
      or re.fullmatch(r"[0-9a-f]{32}", gate_instance_id) is None
      or not isinstance(side_effect_policy_digest, str)
      or re.fullmatch(r"[0-9a-f]{64}", side_effect_policy_digest) is None
      or set(session_binding)
      != {
          "session_key",
          "session_id",
          "transcript_filename",
      }
      or not isinstance(session_binding.get("session_key"), str)
  ):
    raise ProjectionEvidenceError("projection_host_context_unavailable")
  return {
      "expected_gate_instance_id": gate_instance_id,
      "expected_run_id": f"runner-{MULTIVERSE_RUN_PID}",
      "expected_sample_id": sample_id,
      "expected_session_id": session_binding.get("session_key"),
      "expected_side_effect_policy_digest": side_effect_policy_digest,
  }


class _WorkerShutdownRequested(RuntimeError):
  """Internal cooperative-cancellation signal from the runner main thread."""

  def __init__(self, message: str, *, cleanup_failure=None):
    super().__init__(message)
    self.cleanup_failure = cleanup_failure


def _raise_if_shutdown_requested(shutdown_event) -> None:
  if shutdown_event is not None and shutdown_event.is_set():
    raise _WorkerShutdownRequested("runner shutdown requested")


def _cancel_eval_container(container_name: str, process) -> None:
  """Stop one exact evaluator and prove Docker does not retain it."""
  try:
    run_docker(
        ["rm", "-f", container_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
  finally:
    try:
      process.wait(timeout=5)
    except subprocess.TimeoutExpired:
      process.kill()
      process.wait()
  inspected = run_docker(
      ["inspect", container_name], capture_output=True, text=True
  )
  if not docker_inspect_proves_absent(inspected, resource_type="container"):
    raise RuntimeError(
        "interrupted evaluator container absence could not be proven: "
        + container_name
    )


def _bounded_curator_failure_detail(
    error: BaseException,
    credential_snapshot: CredentialSnapshot | None,
) -> str:
  """Return a terminal-safe curator diagnostic with no raw credential text."""
  safe = redact_credential_text(
      f"{type(error).__name__}: {error}",
      (
          credential_snapshot.credential_values
          if credential_snapshot is not None
          else ()
      ),
  )
  encoded = safe.encode("utf-8", errors="replace")[
      :_MAX_CURATOR_DIAGNOSTIC_BYTES
  ]
  return encoded.decode("utf-8", errors="ignore")


def _report_shutdown_cleanup_failure(
    failures: Queue | None,
    *,
    phase: str,
    error: BaseException,
    credential_snapshot: CredentialSnapshot | None,
) -> None:
  """Publish one bounded/redacted cleanup failure to the runner main thread."""
  if failures is None:
    return
  safe = redact_credential_text(
      f"{type(error).__name__}: {error}",
      (
          credential_snapshot.credential_values
          if credential_snapshot is not None
          else ()
      ),
  )
  encoded = safe.encode("utf-8", errors="replace")[
      :_MAX_SHUTDOWN_CLEANUP_DIAGNOSTIC_BYTES
  ]
  failures.put({
      "phase": phase,
      "reason": encoded.decode("utf-8", errors="ignore"),
  })


def run_docker_for_sample(
    sample_file_path: str,
    index: int,
    sample_id: str,
    agent: str,
    action_model: str,
    user_simulator_model: str,
    docker_image: str,
    eval_name: str,
    log_dir: str = "",
    verifier_model: str = DEFAULT_VERIFIER_MODEL,
    harness_env: dict = None,
    harness_volumes: list = None,
    credential_snapshot: CredentialSnapshot | None = None,
    results_dir: str | os.PathLike[str] | None = None,
    result_model_name: str | None = None,
    vllm_profile: str | None = None,
    vllm_routing_fingerprint: str | None = None,
    shutdown_event: threading.Event | None = None,
) -> tuple:
  """Run a Docker container for a single sample evaluation.

  Args:
      harness_env: Optional dict of HARNESS_* env vars to inject into the container.
          When set, these override any values from .env file.
      harness_volumes: Optional list of `host:container[:opts]` volume specs
          to mount into the eval container (e.g. the OpenClaw config dir).

  Returns:
      Tuple of (success: bool, log_path: str, error_detail: str or None)
  """
  if vllm_profile not in {None, "local", "hosted"}:
    raise ValueError("vLLM profile must be local or hosted")
  if vllm_profile is None:
    if vllm_routing_fingerprint is not None:
      raise ValueError("vLLM routing fingerprint requires a vLLM profile")
  elif (
      re.fullmatch(r"[0-9a-f]{64}", str(vllm_routing_fingerprint or "")) is None
  ):
    raise ValueError(
        "vLLM profile requires a preflight SHA-256 routing fingerprint"
    )

  timestamp = utc_now().strftime("%Y%m%d_%H%M%S")
  log_path = f"{log_dir}/sample_{action_model.replace('/', '_')}_{index}.log"
  container_name = (
      f"eval_s{index}_{action_model.replace('/', '_')}_{timestamp}_p{MULTIVERSE_RUN_PID}"
  )

  tqdm.write(f"[Sample {index}] ({sample_id}) File: {sample_file_path}")
  tqdm.write(f"[Sample {index}] ({sample_id}) Image Name: {docker_image}")

  # Guard: never let `docker run -v` create the sample path as a root-owned
  # directory (the IsADirectoryError failure mode). Report it as a failed
  # sample via the normal error tuple rather than mounting a bad path.
  abs_sample = os.path.abspath(sample_file_path)
  if not os.path.isfile(abs_sample):
    error_detail = f"Sample file missing, refusing to mount: {abs_sample}"
    tqdm.write(f"[Sample {index}] ({sample_id}) {error_detail}")
    return False, log_path, error_detail

  results_dir = (
      os.fspath(results_dir) if results_dir is not None else config.RESULTS_DIR
  )

  credential_env_files = (str(config.PROJECT_ROOT / ".env"),)
  if credential_snapshot is not None:
    harness_type = (harness_env or {}).get("HARNESS_TYPE")
    harness_definition = (
        get_harness_definition(harness_type) if harness_type else None
    )
    eval_models = [user_simulator_model, verifier_model]
    # Local agents and OpenHands execute the action model in this evaluator
    # container. OpenCode, OpenClaw, and Hermes execute it in their separately
    # credentialed action container, so do not duplicate that provider key
    # into the evaluator merely because another cell selected it for the run.
    if (
        harness_definition is None
        or harness_definition.action_runs_in_evaluator
    ):
      eval_models.insert(0, action_model)
    credential_env_files = credential_snapshot.env_files_for_models(
        eval_models,
    )

  # Create results directory on host
  os.makedirs(results_dir, exist_ok=True)
  provider_capacity_dir = ensure_capacity_directory(
      resolve_capacity_directory()
  )
  # Direct runner calls have no CLI settings file. Keep forwarding their
  # process-scoped capacity policy to the model clients in the evaluator.
  settings_env_args = container_eval_env_args() or [
      argument
      for name, value in capacity_policy_environment().items()
      for argument in ("--env", f"{name}={value}")
  ]
  vllm_env_args = (
      ["--env", f"{VLLM_PROFILE_ENV}={vllm_profile}"]
      if vllm_profile is not None
      else []
  )
  model_catalog_env_args = (
      ["--env", MODEL_CATALOG_SNAPSHOT_ENV]
      if MODEL_CATALOG_SNAPSHOT_ENV in os.environ
      else []
  )
  # What the check request found for a model without a configuration: the
  # container sends the settings that the host checked and recorded.
  if RESOLVED_DEFAULT_SETTINGS_ENV in os.environ:
    model_catalog_env_args += ["--env", RESOLVED_DEFAULT_SETTINGS_ENV]
  vertex_scrub_env_args = [
      argument
      for name in VERTEX_RUNTIME_SETTING_NAMES
      for argument in ("--env", f"{name}=")
  ]
  # Forward the resolved placement, never the raw setting: this process
  # already used it to decide what to write into the harness workspace, and
  # the evaluator must compose prompts the same way.
  developer_instruction_env_args = [
      "--env",
      f"{DEVELOPER_INSTRUCTION_PLACEMENT_ENV}={developer_instruction_placement()}",
  ]
  # The limit on one model request that this run selected: the container
  # applies and records the same value as the host.
  model_call_timeout_env_args = [
      "--env",
      f"{MODEL_CALL_TIMEOUT_ENV}={LLM_CALL_TIMEOUT_SECONDS}",
  ]

  cmd = [
      "docker",
      "run",
      "--rm",
      "--user",
      f"{os.getuid()}:{os.getgid()}",
      *[
          argument
          for env_file in credential_env_files
          for argument in ("--env-file", env_file)
      ],
      *settings_env_args,
      "--env",
      "HOME=/content/results",
      "--env",
      f"MULTIVERSE_AGENT_FILE_ROOT={DEFAULT_AGENT_FILE_ROOT}",
      "--env",
      "PIP_LOG_FILE=/dev/null",
      "--env",
      "PYTHONUNBUFFERED=1",
      "--env",
      f"MULTIVERSE_API_VERSION={get_api_version()}",
      # One shared run timestamp for every sample of this runner invocation:
      # the container stamps result filenames with it (results.paths.result_path)
      # so re-runs append `<sample>.<run_ts>.json` instead of overwriting.
      "--env",
      f"{RUN_TS_ENV}={RUN_TIMESTAMP}",
      # When LiteLLM translates Anthropic
      # reasoning_effort=high itself, it uses the budgeted thinking form
      # with a 4096 thinking-token cap (constants.py DEFAULT_REASONING_
      # EFFORT_HIGH_THINKING_BUDGET is 4096 in the image's LiteLLM
      # 1.94.0 and the repo venv's 1.95.0). MultiVerse's LiteLLM paths
      # (OpenHands, LiteLLMClient) send native Anthropic thinking
      # params instead, so this env-overridable constant is only a guard;
      # 32000 stays under Claude max_tokens (64k). Only LiteLLM reads it;
      # the native clients are unaffected. Gemini maps effort to
      # thinkingLevel, not a budget.
      "--env",
      "DEFAULT_REASONING_EFFORT_HIGH_THINKING_BUDGET=32000",
      "--name",
      container_name,
      *current_run_label_args(),
      "--network",
      "host",
      "--env",
      f"MULTIVERSE_PROVIDER_CAPACITY_DIR={CONTAINER_CAPACITY_DIRECTORY}",
      *developer_instruction_env_args,
      *model_call_timeout_env_args,
      "-v",
      f"{provider_capacity_dir}:{CONTAINER_CAPACITY_DIRECTORY}",
      "-v",
      # Read-only: the sample JSON is content-addressed and reused across
      # runs (see the cache dir in run_single_docker_sample), and the eval
      # container's only reader opens it "r". The read-only mount keeps
      # agent-executed task code from changing the shared file. Results are
      # written to the separate /content/results mount below.
      f"{abs_sample}:{MOUNTED_JSON_PATH}:ro",
      "-v",
      f"{os.path.abspath(os.fspath(results_dir))}:/content/results",
      # Defense in depth for a run without a credential snapshot, which
      # passes the raw `.env` file: an explicit empty Docker setting wins over
      # any value in that file. Scored runs use model-scoped snapshot files
      # that omit these settings.
      *vertex_scrub_env_args,
      *vllm_env_args,
      *model_catalog_env_args,
      docker_image,
      "--agent",
      agent,
      "--agent_model",
      action_model,
      "--user_simulator_model",
      user_simulator_model,
      "--eval_name",
      eval_name,
  ]
  if result_model_name:
    cmd += ["--result_model_name", result_model_name]
  if vllm_profile is not None:
    cmd += [
        "--vllm_profile",
        vllm_profile,
        "--vllm_routing_fingerprint",
        vllm_routing_fingerprint,
    ]

  cmd += ["--verifier_model", verifier_model]

  # Inject harness env vars (inserted before the image name)
  docker_cli_environment = os.environ.copy()
  if harness_env:
    img_idx = cmd.index(docker_image)
    env_args = []
    for k, v in harness_env.items():
      # Keep credential-bearing harness values out of the Docker client's
      # argv. ``--env NAME`` reads the value from this subprocess environment
      # while still overriding an earlier --env-file entry.
      docker_cli_environment[k] = str(v)
      env_args.extend(["--env", k])
    cmd = cmd[:img_idx] + env_args + cmd[img_idx:]

  # Inject extra volume mounts (e.g. the OpenClaw config dir), before the image
  if harness_volumes:
    img_idx = cmd.index(docker_image)
    vol_args = []
    for spec in harness_volumes:
      vol_args.extend(["-v", spec])
    cmd = cmd[:img_idx] + vol_args + cmd[img_idx:]

  with open(log_path, "w") as log_file:
    process = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        env=docker_cli_environment,
    )

  # Generous liveness backstop for a wedged eval container. Expiration is
  # emitted as typed transient infrastructure below, never as a model score.
  container_timeout = EVAL_CONTAINER_DEADLINE_SECONDS

  return_code = None
  timed_out = False
  deadline = time.monotonic() + container_timeout
  while return_code is None:
    if shutdown_event is not None and shutdown_event.is_set():
      tqdm.write(
          f"[Sample {index}] ({sample_id}) Runner interrupted. Stopping"
          f" container {container_name} before harness teardown..."
      )
      try:
        _cancel_eval_container(container_name, process)
      except BaseException as error:
        raise _WorkerShutdownRequested(
            "runner shutdown requested; evaluator cleanup failed",
            cleanup_failure=("eval_container_absence_proof", error),
        ) from error
      raise _WorkerShutdownRequested("runner shutdown requested")

    remaining = deadline - time.monotonic()
    if remaining <= 0:
      timed_out = True
      break
    try:
      process.wait(timeout=min(1.0, remaining))
      if shutdown_event is not None and shutdown_event.is_set():
        try:
          _cancel_eval_container(container_name, process)
        except BaseException as error:
          raise _WorkerShutdownRequested(
              "runner shutdown requested; evaluator cleanup failed",
              cleanup_failure=("eval_container_absence_proof", error),
          ) from error
        raise _WorkerShutdownRequested("runner shutdown requested")
      return_code = process.returncode
    except subprocess.TimeoutExpired:
      continue

  if timed_out:
    tqdm.write(
        f"[Sample {index}] ({sample_id}) Execution timed out. Stopping"
        f" container {container_name}..."
    )
    run_docker(
        ["rm", "-f", container_name],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
      process.wait(timeout=5)  # give docker client a moment to exit
    except subprocess.TimeoutExpired:
      process.kill()
      process.wait()
    tqdm.write(
        f"[Sample {index}] ({sample_id}) Container {container_name} stopped due"
        " to timeout."
    )
    return_code = process.returncode

  error_detail = None
  if timed_out:
    error_detail = (
        'OUTPUT_DISPOSITION_JSON: {"disposition":"transient_infra",'
        '"error_kind":"container_timeout","phase":"container"}\n'
        f"Execution timed out ({container_timeout // 60} minutes)"
    )
  elif return_code != 0:
    raw_error_detail = _extract_error_from_log(log_path)
    error_detail = _bind_container_failure_disposition(
        return_code, raw_error_detail
    )
    if credential_snapshot is not None:
      error_detail = redact_credential_text(
          error_detail, credential_snapshot.credential_values
      )
    tqdm.write(
        f"[Sample {index}] ({sample_id}) CONTAINER ERROR: {error_detail}"
    )

  tqdm.write(
      f"[Sample {index}] ({sample_id}) Eval completed. Logs at: {log_path}"
  )

  return (not timed_out and return_code == 0, log_path, error_detail)


def _extract_error_from_log(log_path: str, max_chars: int = 2000) -> str:
  """Read a container log file and extract an error description.

  Prefers the structured OUTPUT_SKIPPED marker from the evaluation worker,
  which carries the exception cause chain and a traceback tail over several
  lines. We take everything from the marker to EOF because the worker exits
  immediately after printing it. Falls back to the last raw traceback block
  for failures that never reach the worker's handler. Output is bounded to
  roughly ``max_chars``.
  """
  try:
    with open(log_path, "r") as f:
      lines = f.readlines()
  except (OSError, IOError):
    return "(see log file)"

  def _bounded(text: str) -> str:
    text = text.strip()
    if len(text) <= max_chars:
      return text
    # Keep the head (classification / "Traceback" marker) and the tail
    # (the actual exception); drop the middle.
    return text[:200] + "\n...[truncated]...\n" + text[-(max_chars - 230) :]

  # The worker exits right after printing OUTPUT_SKIPPED, so everything from
  # the last such marker to EOF is the error description.
  for i in range(len(lines) - 1, -1, -1):
    if lines[i].startswith((
        "OUTPUT_DISPOSITION_JSON:",
        "OUTPUT_UNRESOLVED_JSON:",
        "OUTPUT_SKIPPED:",
        "OUTPUT_SECURITY_INVALID:",
    )):
      return _bounded("".join(lines[i:]))

  # No structured marker — salvage the last raw traceback block.
  for i in range(len(lines) - 1, -1, -1):
    if lines[i].startswith("Traceback (most recent call last):"):
      return _bounded("".join(lines[i:]))

  # Docker, provider, and harness startup failures do not necessarily emit a
  # Python traceback. Preserve a bounded tail rather than pointing only at a
  # private staged log that may be removed after a failed worker outcome.
  raw_tail = "".join(lines).strip()
  return _bounded(raw_tail) if raw_tail else "(see log file)"


def _parse_failure_disposition_marker(error_detail: str):
  """Parse one canonical disposition marker without consulting prose."""
  first_line = next(
      (line for line in (error_detail or "").splitlines() if line.strip()), ""
  )
  if not first_line.startswith("OUTPUT_DISPOSITION_JSON:"):
    return None
  try:
    candidate = json.loads(first_line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  return _validate_failure_disposition(candidate)


def _validate_failure_disposition(candidate):
  """Return a canonical trusted disposition record, or None."""
  disposition = EvaluationDisposition.from_mapping(candidate)
  return disposition.to_record() if disposition is not None else None


def _format_failure_disposition(record: dict, diagnostic: str = "") -> str:
  marker = "OUTPUT_DISPOSITION_JSON: " + json.dumps(record, sort_keys=True)
  diagnostic = (diagnostic or "").strip()
  return marker if not diagnostic else marker + "\n" + diagnostic


def _parse_unresolved_failure_marker(error_detail: str):
  """Parse a bounded unresolved diagnostic without granting skip authority."""
  first_line = next(
      (line for line in (error_detail or "").splitlines() if line.strip()), ""
  )
  if not first_line.startswith("OUTPUT_UNRESOLVED_JSON:"):
    return None
  try:
    candidate = json.loads(first_line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  failure = UnresolvedFailure.from_mapping(candidate)
  return failure.to_record() if failure is not None else None


def _parse_security_diagnostic_marker(
    error_detail: str, *, error_kind: str
) -> dict | None:
  """Read optional bounded evidence following a security disposition marker."""
  prefix = "OUTPUT_SECURITY_DIAGNOSTIC_JSON:"
  line = next(
      (
          item
          for item in (error_detail or "").splitlines()
          if item.strip().startswith(prefix)
      ),
      "",
  ).strip()
  if not line:
    return None
  try:
    candidate = json.loads(line.partition(":")[2].strip())
  except (json.JSONDecodeError, TypeError):
    return None
  return validate_security_diagnostic_record(candidate, error_kind=error_kind)


def _format_unresolved_failure(record: dict, diagnostic: str = "") -> str:
  marker = "OUTPUT_UNRESOLVED_JSON: " + json.dumps(record, sort_keys=True)
  diagnostic = (diagnostic or "").strip()
  return marker if not diagnostic else marker + "\n" + diagnostic


def _bind_container_failure_disposition(
    return_code: int, raw_error_detail: str
) -> str:
  """Bind stdout metadata to the worker's independently owned exit code."""
  expected = _DISPOSITION_BY_EXIT_CODE.get(return_code)
  candidate = _parse_failure_disposition_marker(raw_error_detail)
  if (
      expected is not None
      and candidate is not None
      and (candidate["disposition"] == expected)
  ):
    diagnostic_lines = (raw_error_detail or "").splitlines()[1:]
    return _format_failure_disposition(candidate, "\n".join(diagnostic_lines))

  unresolved_candidate = _parse_unresolved_failure_marker(raw_error_detail)
  if (
      return_code == _UNRESOLVED_EXECUTION_EXIT_CODE
      and unresolved_candidate is not None
  ):
    diagnostic_lines = (raw_error_detail or "").splitlines()[1:]
    return _format_unresolved_failure(
        unresolved_candidate, "\n".join(diagnostic_lines)
    )

  # An unknown exit or marker/code mismatch proves only that execution did
  # not complete normally. It cannot claim infrastructure or publish a skip,
  # but the host can retain a bounded reason on the existing unresolved cell.
  unresolved = UnresolvedFailure(
      error_kind="container_exit_unclassified",
      phase="evaluation_container",
  ).to_record()
  diagnostic = f"Container exited with unclassified code {return_code}."
  if raw_error_detail:
    diagnostic += "\n" + raw_error_detail
  return _format_unresolved_failure(unresolved, diagnostic)


def _write_skeleton_result(
    eval_name: str,
    action_model: str,
    sample_id: str,
    sample_file: str,
    error_detail: str,
    resolved_model_names: dict,
    *,
    results_dir: str | os.PathLike[str] | None = None,
    result_path: str | os.PathLike[str] | None = None,
    credential_values: tuple[str, ...] = (),
    inference_identity: dict | None = None,
    agent_type: str | None = None,
):
  """Write a minimal result only from a validated disposition marker.

  Returns True when a typed skeleton exists, False when disposition evidence
  is absent/invalid or the write fails. Untyped failures must remain unresolved
  so scheduled-outcome accounting blocks aggregate publication.
  """
  resolved_model_name = resolved_model_names.get(
      action_model, action_model.replace("/", "_")
  )
  results_dir = (
      os.fspath(results_dir) if results_dir is not None else config.RESULTS_DIR
  )
  if result_path:
    result_path = os.fspath(result_path)
  else:
    result_path = os.path.join(
        results_dir, eval_name, result_filename(sample_id, RUN_TIMESTAMP)
    )
  os.makedirs(os.path.dirname(result_path), exist_ok=True)

  # Read query from the sample file for context
  query = ""
  try:
    with open(sample_file, "r") as f:
      sample_json = json.load(f)
      query = sample_json.get("query", sample_json.get("case_description", ""))
  except Exception:
    pass

  failure_disposition = _parse_failure_disposition_marker(error_detail)
  if failure_disposition is None:
    tqdm.write(
        f"[Sample {sample_id}] Refusing untyped skeleton result;"
        " scheduled outcome remains unresolved"
    )
    return False
  skip_kind = failure_disposition["disposition"]
  safe_error_detail = redact_credential_text(
      error_detail or "Unknown error", credential_values
  )

  # Inputs-only skeleton — host-side scoring is skipped for skipped:True
  # samples by run_verifiers's guard, so we omit verifier_* fields.
  skeleton = {
      RESULT_SCHEMA_VERSION_FIELD: RESULT_SCHEMA_VERSION,
      "sample_id": sample_id,
      "api_version": get_api_version(),
      "agent": agent_type,
      "model_name": resolved_model_name,
      "query": query,
      "skip_kind": skip_kind,
      "skipped": True,
      "skip_reason": safe_error_detail,
      "trajectory": [],
      "initial_db_state": None,
      "final_db_state": None,
      "final_assertion_verdict": False,
      "final_assertion_errors": None,
      "setup_errors": None,
  }
  skeleton["failure_disposition"] = failure_disposition
  if skip_kind == "security_failure":
    security_diagnostic = _parse_security_diagnostic_marker(
        error_detail,
        error_kind=failure_disposition["error_kind"],
    )
    if security_diagnostic is not None:
      skeleton["security_diagnostic"] = security_diagnostic

  try:
    atomic_write_json(result_path, skeleton)
    if isinstance(inference_identity, dict):
      # Skeletons are host-authored, but use the same validated atomic stamp
      # as normal inference output. This keeps every typed failure bound to
      # the exact run identity even when the exception arose before the
      # evaluation container was launched.
      stamp_inference_identity(result_path, inference_identity)
    tqdm.write(f"[Sample {sample_id}] Wrote skeleton result to {result_path}")
    return True
  except Exception as e:
    tqdm.write(f"[Sample {sample_id}] Failed to write skeleton result: {e}")
    return False


def _run_verifiers_on_host(
    eval_name: str,
    sample_id: str,
    verifier_model: Optional[str],
    agent_type: str,
    sample_file: Optional[str] = None,
    result_path: Optional[str] = None,
    scoring_identity: Optional[dict] = None,
    shutdown_event: threading.Event | None = None,
    reuse_verifier_votes: bool = False,
) -> Tuple[bool, Optional[str], Optional[dict]]:
  """Run host-side scoring. Returns ``(ok, error, failure_details)``.

  The .json is expected to exist (either freshly written by the container's
  save_inference_result, or from a prior run for --score /
  --force_score paths). Skipped samples short-circuit inside
  run_verifiers.
  """
  # Latest-run-wins: score the newest result for this sample (the one the
  # container just wrote on the inference path; the most recent prior run on
  # the --score / --force_score paths).
  result_path = result_path or find_latest_result(
      f"{config.RESULTS_DIR}/{eval_name}", sample_id
  )
  if not result_path:
    return (
        False,
        f"Result file missing for sample: {sample_id}",
        {
            "error_kind": "scoring_input_missing",
            "reason": "the exact inference result was missing before scoring",
        },
    )
  failure_details: dict = {}
  try:
    scoring_identity = scoring_identity or {}
    semantics = scoring_identity.get("scoring_semantics", {})
    ok = run_verifiers(
        result_path,
        verifier_model=verifier_model,
        agent_type=agent_type,
        votes=semantics.get("number_of_verifier_votes", DEFAULT_VERIFIER_VOTES),
        # Rebuild missing rubrics/developer_instruction_text from the task
        # source, which is authoritative over staged result fields.
        source_sample_path=sample_file,
        require_authoritative_source=True,
        expected_sample_scoring_sha256=scoring_identity.get(
            "sample_scoring_sha256"
        ),
        failure_details=failure_details,
        cancel_event=shutdown_event,
        reuse_verifier_votes=reuse_verifier_votes,
    )
  except ScoringCancelledError:
    raise
  except Exception as e:  # noqa: BLE001
    return (
        False,
        f"Scoring raised: {type(e).__name__}: {e}",
        {
            "error_kind": "scorer_exception",
            "reason": f"{type(e).__name__}: {e}",
            "exception_type": type(e).__name__,
        },
    )
  if not ok:
    reason = str(
        failure_details.get("reason")
        or "scoring did not produce a complete verifier result"
    )
    return (False, f"Scoring unresolved: {reason}", failure_details or None)
  return (True, None, None)


def run_task_worker(
    task_queue: Queue,
    results_queue: Queue,
    worker_id: int,
    resolved_model_names: dict,
    harness_type: str = None,
    hermes_self_improving: bool = False,
    hermes_curator_cadence_kind: str = "off",
    hermes_curator_cadence_interval=None,
    hermes_persistent_skills: str = None,
    credential_snapshot: CredentialSnapshot | None = None,
    vllm_profile: str | None = None,
    vllm_routing_fingerprint: str | None = None,
    shutdown_event: threading.Event | None = None,
    shutdown_cleanup_failures: Queue | None = None,
    curator_usage_queue: Queue | None = None,
    on_task_completed: Callable[[WorkerOutcome], None] | None = None,
    on_task_started: Callable[[str, str], None] | None = None,
    on_task_scoring: Callable[[str, str], None] | None = None,
):
  """Worker function that processes tasks from the queue"""

  def report_result(result: WorkerOutcome) -> None:
    # Checkpoint from this worker, not from the main thread: SIGINT is handled
    # there, and its shutdown path joins us before removing private staging.
    try:
      if on_task_completed is not None:
        on_task_completed(result)
    except Exception as error:
      # Keep the worker/queue alive on callback failure.
      detail = redact_credential_text(
          f"{type(error).__name__}: {error}",
          credential_snapshot.credential_values if credential_snapshot else (),
      )
      result = WorkerOutcome(
          "error",
          result.sample_id,
          result.action_model,
          None,
          f"UNRESOLVED_PUBLICATION_FAILURE: {detail}",
      )
      logger.error("Completed task checkpoint failed: %s", detail)
    results_queue.put(result)

  # Once a scheduled curator boundary fails, every later task assigned to this
  # (production: sole Hermes-SI) worker remains unresolved. Otherwise later
  # outputs could publish against an uncurated shared pool and become reusable
  # on resume while the failed boundary disappeared from local counting.
  curator_failure: BaseException | None = None
  while True:
    if shutdown_event is not None and shutdown_event.is_set():
      return
    try:
      item = task_queue.get(timeout=1)  # 1 second timeout
    except queue.Empty:
      continue  # Keep checking for new tasks

    try:
      if item is None:  # Shutdown signal
        break
      if shutdown_event is not None and shutdown_event.is_set():
        break

      spec: ScheduledTask = item
      sample_file = spec.sample_file
      idx = spec.sample_index
      sample_id = spec.sample_id
      agent = spec.agent
      action_model = spec.action_model
      user_simulator_model = spec.user_simulator_model
      image_name = spec.image_name
      eval_name = spec.eval_name
      publication = spec.publication
      log_dir = publication.stage_log_dir
      verifier_model = spec.verifier_model
      do_inference = spec.do_inference
      if on_task_started is not None:
        on_task_started(sample_id, action_model)

      if curator_failure is not None:
        blocked = RuntimeError(
            "a prior Hermes persistent-pool boundary failed in this invocation;"
            f" declared task {spec.selection_ordinal} was not executed"
            f"{_CURATOR_POOL_ADVISORY}"
        )
        try:
          _record_curator_failure(
              publication.stage_dir, blocked, credential_snapshot
          )
        except Exception as marker_error:  # noqa: BLE001
          try:
            _record_teardown_failure(
                publication.stage_dir, marker_error, credential_snapshot
            )
          except Exception:
            logger.exception("Could not record latched curator failure")
        report_result(
            WorkerOutcome(
                "error",
                sample_id,
                action_model,
                None,
                f"UNRESOLVED_CURATOR_FAILURE: {blocked}",
            )
        )
        continue

      harness_info = None
      harness_env = None
      harness_volumes = None
      log_path = None
      error_detail = None
      inference_ok = True  # default for the --score / --force_score path
      # Scheduled curation mutates the persistent Hermes-SI skill pool. If
      # recording that trusted boundary failure itself fails, retain the error
      # until after cleanup and use the teardown marker as a publication
      # backstop.
      curator_record_error = None
      curator_trigger_attempted = False
      shutdown_requested = False
      terminal_result = None
      lifecycle_evidence_failed = False

      try:
        _raise_if_shutdown_requested(shutdown_event)
        if not do_inference:
          if not spec.source_result_path:
            raise RuntimeError("scoring-only task has no exact source result")
          _copy_result_into_staging(
              spec.source_result_path, publication.stage_result_path
          )
          if spec.reuse_verifier_votes:
            with open(publication.stage_result_path, "rb") as staged:
              source_hash = hashlib.file_digest(staged, "sha256").hexdigest()
            if source_hash != spec.source_result_sha256:
              raise RuntimeError(
                  "saved verifier result changed after scheduling"
              )
          if spec.recheck_assertion:
            log_path = _run_assertion_recheck_in_container(
                sample_file,
                publication.stage_result_path,
                image_name,
                idx,
                log_dir,
            )
            _strip_scores_from_copy(publication.stage_result_path)

        if do_inference:
          # Start harness containers if in harness mode
          if harness_type:
            tqdm.write(
                f"[Sample {idx}] Starting {harness_type} harness for"
                f" {sample_id}"
            )
            harness_info = start_harness_containers(
                sample_file,
                sample_id,
                harness_type,
                action_model,
                worker_id,
                hermes_self_improving=hermes_self_improving,
                hermes_persistent_skills=hermes_persistent_skills,
                credential_snapshot=credential_snapshot,
                shutdown_event=shutdown_event,
            )
            _raise_if_shutdown_requested(shutdown_event)
            if harness_type == "openclaw":
              tqdm.write(
                  f"[Sample {idx}] OpenClaw active admission "
                  f"slot={harness_info.get('openclaw_active_slot')} "
                  "wait_seconds="
                  f"{float(harness_info.get('openclaw_active_wait_seconds') or 0):.3f}"
              )
            harness_env, harness_volumes = build_harness_eval_runtime(
                harness_info,
                action_model=action_model,
                sample_id=sample_id,
                hermes_self_improving=hermes_self_improving,
                credential_snapshot=credential_snapshot,
                worker_id=worker_id,
            )

          _raise_if_shutdown_requested(shutdown_event)
          tqdm.write(f"[Sample {idx}] Running Docker with model {action_model}")
          inference_ok, log_path, error_detail = run_docker_for_sample(
              sample_file,
              idx,
              sample_id,
              agent,
              action_model,
              user_simulator_model,
              image_name,
              eval_name,
              log_dir,
              verifier_model=verifier_model,
              harness_env=harness_env,
              harness_volumes=harness_volumes,
              credential_snapshot=credential_snapshot,
              results_dir=publication.stage_results_dir,
              result_model_name=resolved_model_names.get(action_model),
              vllm_profile=vllm_profile,
              vllm_routing_fingerprint=vllm_routing_fingerprint,
              shutdown_event=shutdown_event,
          )
          _raise_if_shutdown_requested(shutdown_event)
          if not inference_ok:
            if _parse_failure_disposition_marker(error_detail) is not None:
              _write_skeleton_result(
                  eval_name,
                  action_model,
                  sample_id,
                  sample_file,
                  error_detail,
                  resolved_model_names,
                  results_dir=publication.stage_results_dir,
                  result_path=publication.stage_result_path,
                  credential_values=(
                      credential_snapshot.credential_values
                      if credential_snapshot is not None
                      else ()
                  ),
                  inference_identity=spec.inference_identity,
                  agent_type=agent,
              )
            terminal_result = WorkerOutcome(
                "error",
                sample_id,
                action_model,
                log_path,
                error_detail,
            )

        # Score the .json on the host. Skipped for samples whose inference
        # just failed (skeleton written above) — they have skipped=True and
        # run_verifiers short-circuits. We also skip the host-side
        # scoring print/queue path so we don't double-report the error.
        if inference_ok:
          _raise_if_shutdown_requested(shutdown_event)
          if isinstance(spec.inference_identity, dict):
            if do_inference:
              # The evaluation container creates the result object. Once it
              # has stopped, overwrite any container-authored value with the
              # exact host-owned identity before a scorer or publisher can
              # trust it.
              stamp_inference_identity(
                  publication.stage_result_path, spec.inference_identity
              )
            elif (
                read_inference_identity(publication.stage_result_path)
                != spec.inference_identity
            ):
              # The scheduler attested the public source before staging. Do
              # not "repair" a different private copy by stamping it: that
              # would launder a source changed between validation and copy
              # into a trusted, newly scored result.
              raise RuntimeError(
                  "scoring-only source inference identity changed after"
                  " scheduling"
              )
          effective_scoring_identity = spec.scoring_identity
          trace_projection = (
              projection_contract(
                  side_effect_digest=side_effect_inventory_digest(
                      FILESYSTEM_PRODUCERS
                  )
              )
              if do_inference
              and isinstance(harness_info, dict)
              and harness_info.get("openclaw_isolation") is not None
              else None
          )
          if isinstance(trace_projection, dict):
            try:
              projection_context = _openclaw_host_projection_context(
                  harness_info, sample_id=sample_id
              )
              stamp_host_attestation(
                  publication.stage_result_path,
                  contract=trace_projection,
                  **projection_context,
              )
            except ProjectionEvidenceError as error:
              if error.code.startswith("validated_but_"):
                raise UnscoredExecutionError(
                    error_kind=error.code,
                    phase="trace_projection",
                    detail=(
                        "validated OpenClaw evidence cannot be represented"
                        " safely by the selected trace format"
                    ),
                ) from error
              raise HarnessSecurityError(error.code) from error
          tqdm.write(
              f"[Sample {idx}] Scoring {sample_id} with verifier"
              f" {verifier_model}"
          )
          if on_task_scoring is not None:
            on_task_scoring(sample_id, action_model)
          scored, score_err, scorer_failure = _run_verifiers_on_host(
              eval_name,
              sample_id,
              verifier_model,
              agent,
              sample_file=sample_file,
              result_path=publication.stage_result_path,
              scoring_identity=effective_scoring_identity,
              shutdown_event=shutdown_event,
              reuse_verifier_votes=spec.reuse_verifier_votes,
          )
          _raise_if_shutdown_requested(shutdown_event)
          if scored:
            if isinstance(effective_scoring_identity, dict):
              # Scoring runs on the trusted host after inference identity has
              # been checked. Bind the completed score to this task's current
              # rubrics/assertions and verifier behavior before publication.
              stamp_scoring_identity(
                  publication.stage_result_path,
                  effective_scoring_identity,
                  reused_score_sha256=spec.source_result_sha256,
              )
            terminal_result = WorkerOutcome(
                "success", sample_id, action_model, log_path
            )
          else:
            # The rollout completed and is host-attested; only scoring did
            # not conclude. The first-line marker lets publication keep the
            # inference artifact (published_inference_only) so a rerun
            # re-scores it instead of re-rolling the whole sample (§3.2).
            scoring_failure = ScoringFailure(
                error_kind=safe_scoring_failure_kind(
                    scorer_failure.get("error_kind")
                    if isinstance(scorer_failure, dict)
                    else None
                )
            )
            terminal_result = WorkerOutcome(
                "error",
                sample_id,
                action_model,
                log_path,
                format_scoring_failure_marker(scoring_failure, score_err),
                scorer_failure,
            )
      except _WorkerShutdownRequested as shutdown_error:
        # The main thread owns the original KeyboardInterrupt. Do not turn a
        # cooperative cancellation into a model/infra result; the pending
        # outcome gate already prevents publication, and the finally block
        # below must finish exact per-sample teardown before this thread exits.
        shutdown_requested = True
        if shutdown_error.cleanup_failure is not None:
          phase, cleanup_error = shutdown_error.cleanup_failure
          _report_shutdown_cleanup_failure(
              shutdown_cleanup_failures,
              phase=phase,
              error=cleanup_error,
              credential_snapshot=credential_snapshot,
          )
      except ScoringCancelledError:
        shutdown_requested = True
      except Exception as e:
        if shutdown_event is not None and shutdown_event.is_set():
          shutdown_requested = True
          startup_cleanup_failure = getattr(e, "shutdown_cleanup_failure", None)
          if startup_cleanup_failure is not None:
            phase, cleanup_error = startup_cleanup_failure
            _report_shutdown_cleanup_failure(
                shutdown_cleanup_failures,
                phase=phase,
                error=cleanup_error,
                credential_snapshot=credential_snapshot,
            )
          # Cancellation owns this task's terminal state. Do not turn an
          # overlapping startup/scorer exception into a publishable worker or
          # model result; the finally block still performs any acquired-harness
          # teardown before the next loop observes the shutdown event.
          continue
        # This catch spans host-owned staging, harness lifecycle, container
        # orchestration, and scoring.  An HTTP-shaped exception here is not
        # evidence that the selected model provider failed.  Provider adapters
        # and evaluators classify at the actual call boundary; this last-resort
        # boundary may only preserve an outcome that is already typed.
        worker_disposition = (
            e.disposition_record()
            if isinstance(e, EvaluationDispositionError)
            else None
        )
        if isinstance(e, UnscoredExecutionError):
          unresolved_failure = e.unresolved_failure_record()
          worker_error = _format_unresolved_failure(unresolved_failure, str(e))
        elif worker_disposition is None:
          unresolved_failure = UnresolvedFailure(
              error_kind="worker_exception",
              phase="host_worker",
          ).to_record()
          worker_error = _format_unresolved_failure(unresolved_failure, str(e))
        else:
          diagnostic = str(e)
          if isinstance(e, HarnessSecurityError):
            diagnostic += "\nOUTPUT_SECURITY_DIAGNOSTIC_JSON: " + json.dumps(
                e.diagnostic_record(), sort_keys=True
            )
          worker_error = _format_failure_disposition(
              worker_disposition, diagnostic
          )
        worker_error = redact_credential_text(
            worker_error,
            (
                credential_snapshot.credential_values
                if credential_snapshot is not None
                else ()
            ),
        )
        if worker_disposition is not None:
          _write_skeleton_result(
              eval_name,
              action_model,
              sample_id,
              sample_file,
              worker_error,
              resolved_model_names,
              results_dir=publication.stage_results_dir,
              result_path=publication.stage_result_path,
              credential_values=(
                  credential_snapshot.credential_values
                  if credential_snapshot is not None
                  else ()
              ),
              inference_identity=spec.inference_identity,
              agent_type=agent,
          )
        terminal_result = WorkerOutcome(
            "error", sample_id, action_model, None, worker_error
        )
        logger.error(
            f"Worker {worker_id}: Failed to process sample {sample_id} with"
            f" model {action_model}: {worker_error}"
        )
      finally:
        # Per-N-samples curator: fire BEFORE we tear the sample's hermes
        # container down so the bridge mutex actually quiesces the just-
        # finished agent. The scheduler is the single mutation gate —
        # see harnesses.hermes.should_curate_after_sample for the
        # decision contract.
        # The whole per-sample teardown is exception-proofed: this finally
        # runs OUTSIDE the worker's `except Exception`, so anything raised
        # here would silently kill the worker thread — task_queue.join()
        # then never returns and the main loop hangs forever.
        try:
          if (
              harness_type == "hermes"
              and harness_info is not None
              and hermes_self_improving
              and curator_failure is None
              and not shutdown_requested
          ):
            from multiverse.harnesses.hermes.backend import should_curate_after_sample
            from multiverse.harnesses.hermes.backend import trigger_curator

            cadence_position = spec.selection_ordinal
            if (
                hermes_curator_cadence_kind == "per_n_samples"
                and cadence_position < 1
            ):
              raise RuntimeError(
                  "Hermes curator cadence is missing its declared task ordinal"
              )
            if should_curate_after_sample(
                cadence_position,
                hermes_curator_cadence_kind,
                hermes_curator_cadence_interval,
            ):
              # A scored task is not complete if its required curator boundary
              # was cancelled. Record that failure instead of silently skipping
              # curation and checkpointing the score.
              _raise_if_shutdown_requested(shutdown_event)
              curator_url = f"http://localhost:{harness_info['agent_port']}"
              try:
                tqdm.write(
                    f"[Sample {idx}] Worker {worker_id}: triggering curator at"
                    f" cadence={hermes_curator_cadence_kind}"
                    f"={hermes_curator_cadence_interval}"
                    f" at declared task {cadence_position}"
                )
              except Exception:  # logging cannot decide curator status
                pass
              curator_trigger_attempted = True
              curator_usage = trigger_curator(harness_url=curator_url)
              if curator_usage_queue is not None:
                curator_usage_queue.put({
                    "schema_version": 1,
                    "cadence": "per_n_samples",
                    "selection_ordinal": cadence_position,
                    "sample_id": sample_id,
                    "action_model": action_model,
                    "usage": curator_usage,
                })
        except Exception as e:  # noqa: BLE001
          # Imports, ordinal validation, cadence predicate, and the request
          # itself are all part of one trusted curator boundary. Any failure
          # latches the worker and blocks this and every later staged result.
          failed_usage = getattr(e, "curator_usage", None)
          if curator_trigger_attempted and not isinstance(failed_usage, dict):
            failed_usage = {
                "schema_version": 1,
                "status": "unavailable",
                "source": "hermes_state_db_profile_delta",
                "reason": "curator_usage_evidence_missing",
            }
          if curator_usage_queue is not None and isinstance(failed_usage, dict):
            curator_usage_queue.put({
                "schema_version": 1,
                "cadence": "per_n_samples",
                "selection_ordinal": spec.selection_ordinal,
                "sample_id": sample_id,
                "action_model": action_model,
                "outcome": "failed",
                "usage": failed_usage,
            })
          curator_failure = e
          safe_curator_error = _bounded_curator_failure_detail(
              e, credential_snapshot
          )
          retained_error = RuntimeError(
              f"{safe_curator_error}{_CURATOR_POOL_ADVISORY}"
          )
          try:
            _record_curator_failure(
                publication.stage_dir, retained_error, credential_snapshot
            )
          except Exception as marker_error:  # noqa: BLE001
            curator_record_error = marker_error
          try:
            tqdm.write(
                f"[Sample {idx}] Worker {worker_id}: curator failed:"
                f" {safe_curator_error}"
                " (publication blocked; cleanup continues)"
            )
          except Exception:
            pass
        finally:
          # Cleanup is independent of every curator/diagnostic branch. Even a
          # marker-write bug cannot strand the per-sample containers.
          try:
            if harness_info:
              stop_harness_containers(
                  harness_info, log_dir=log_dir, sample_id=sample_id
              )
          except Exception as e:  # noqa: BLE001
            if shutdown_event is not None and shutdown_event.is_set():
              _report_shutdown_cleanup_failure(
                  shutdown_cleanup_failures,
                  phase="harness_teardown",
                  error=e,
                  credential_snapshot=credential_snapshot,
              )
            try:
              _record_teardown_failure(
                  publication.stage_dir, e, credential_snapshot
              )
            except Exception as marker_error:  # noqa: BLE001
              lifecycle_evidence_failed = True
              if shutdown_event is not None and shutdown_event.is_set():
                _report_shutdown_cleanup_failure(
                    shutdown_cleanup_failures,
                    phase="harness_teardown_evidence",
                    error=marker_error,
                    credential_snapshot=credential_snapshot,
                )
              logger.exception("Could not record harness teardown failure")
            try:
              tqdm.write(
                  f"[Sample {idx}] Worker {worker_id}: per-sample teardown"
                  f" failed: {e} (publication blocked; worker continues)"
              )
            except Exception:
              pass

        if curator_record_error is not None:
          # The dedicated marker could not be recorded. Reuse the established
          # lifecycle failure backstop after cleanup so publication still
          # cannot proceed.
          try:
            _record_teardown_failure(
                publication.stage_dir,
                RuntimeError(
                    "failed to record trusted curator failure:"
                    f" {type(curator_record_error).__name__}"
                ),
                credential_snapshot,
            )
          except Exception:
            lifecycle_evidence_failed = True
            logger.exception("Could not record curator publication failure")
        if terminal_result is not None:
          if lifecycle_evidence_failed:
            terminal_result = WorkerOutcome(
                "error",
                sample_id,
                action_model,
                log_path,
                (
                    "UNRESOLVED_LIFECYCLE_FAILURE: could not record cleanup"
                    " failure"
                ),
            )
          # Curator and teardown markers must exist before publication sees
          # the terminal result. Reporting earlier can publish a score whose
          # cleanup subsequently fails.
          report_result(terminal_result)
    finally:
      # Only call task_done if we actually got a task (not on queue.Empty)
      task_queue.task_done()
